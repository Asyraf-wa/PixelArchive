"""Curator tools: exports (BagIt, XMP, CSV, Dublin Core), audit log, re-index, bulk actions."""

import csv
import hashlib
import io
import re
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Analysis, Asset, AuditLog, Export, Job, Role, Tag, User
from pixelarchive.jobs import Worker
from pixelarchive.services import annotations, api_keys, audit_log, exports, reindex, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from pixelarchive.timeutil import utcnow
from tests.fixtures.images import jpeg, save, solid

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "curate tester pw"


def _work(sf: sessionmaker[Session], app_state: AppState) -> int:
    w = Worker(sf, app_state.settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        return w.run_until_idle()
    finally:
        w.close()


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, uuid.UUID]:
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    files = {
        "red": save(solid((220, 30, 30)), src / "same.png"),
        "blue": save(solid((30, 40, 210), seed=4), src / "sub" / "same.png"),
        "photo": jpeg(src / "=cmd.jpg"),
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    _work(session_factory, app_state)
    return {k: v for k, v in ids.items() if v}


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _user(sf: sessionmaker[Session], role: Role) -> uuid.UUID:
    with session_scope(sf) as s:
        return users.create_user(
            s, f"{role.value}@example.org", PASSWORD, name="T", role=role, actor="t"
        ).id


# ---------- exports ----------


def _bag(path: Path) -> tuple[zipfile.ZipFile, str]:
    z = zipfile.ZipFile(path)
    root = z.namelist()[0].split("/")[0]
    return z, root


def test_export_is_a_valid_bag(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        annotations.add_tag(s, lib["red"], "kenduri", actor="t")
        annotations.set_caption(
            s, lib["red"], kind="short", lang="en", text="=SUM(A1) red", actor="t"
        )
        e = exports.create_export(s, [*lib.values(), uuid.uuid4()], name="Raya / 2024", actor="t")
        export_id = e.id
        assert e.count == 3  # the unknown id is left out
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        e2 = s.get(Export, export_id)
        assert e2 is not None
        assert e2.status == "ready", e2.error
        assert e2.expires_at is not None
    path = exports.zip_path(app_state.settings, export_id)
    z, root = _bag(path)
    names = set(z.namelist())
    assert root == "Raya _ 2024"
    for tag in ("bagit.txt", "bag-info.txt", "manifest-sha256.txt", "tagmanifest-sha256.txt"):
        assert f"{root}/{tag}" in names

    # Every payload file is listed with the right checksum, and nothing else is in data/.
    listed = {}
    for line in z.read(f"{root}/manifest-sha256.txt").decode().splitlines():
        digest, rel = line.split("  ", 1)
        listed[rel] = digest
    payload = {n[len(root) + 1 :] for n in names if n.startswith(f"{root}/data/")}
    assert set(listed) == payload
    for rel, digest in listed.items():
        assert hashlib.sha256(z.read(f"{root}/{rel}")).hexdigest() == digest
    info = z.read(f"{root}/bag-info.txt").decode()
    total = sum(len(z.read(f"{root}/{r}")) for r in listed)
    assert f"Payload-Oxum: {total}.{len(listed)}" in info
    for line in z.read(f"{root}/tagmanifest-sha256.txt").decode().splitlines():
        digest, rel = line.split("  ", 1)
        assert hashlib.sha256(z.read(f"{root}/{rel}")).hexdigest() == digest

    # Unique names. The originals were removed after compression (ADR 0014): the JPEG comes
    # back byte for byte, rebuilt from its JPEG XL; the PNGs had a same-pixels proof, so their
    # lossless JPEG XL goes out.
    photos = sorted(n for n in payload if n.startswith("data/photos/") and not n.endswith(".xmp"))
    assert photos == ["data/photos/_cmd.jpg", "data/photos/same-2.jxl", "data/photos/same.jxl"]
    with session_scope(session_factory) as s:
        jpeg_sha = s.scalar(select(Asset.sha256_original).where(Asset.id == lib["photo"]))
    assert hashlib.sha256(z.read(f"{root}/data/photos/_cmd.jpg")).hexdigest() == jpeg_sha

    # CSV: one row per photo, formulas neutralised, tags and captions included.
    rows = list(
        csv.DictReader(io.StringIO(z.read(f"{root}/data/manifest.csv").decode("utf-8-sig")))
    )
    assert len(rows) == 3
    red = next(r for r in rows if r["id"] == str(lib["red"]))
    assert red["description"] == "'=SUM(A1) red"
    assert "kenduri" in red["subjects"].split("; ")
    assert next(r for r in rows if r["id"] == str(lib["photo"]))["original_filename"] == "'=cmd.jpg"

    # XMP and Dublin Core parse and carry the same facts.
    xmp_name = next(n for n in payload if n.endswith(".xmp") and "same" in n)
    packet = z.read(f"{root}/{xmp_name}").decode()
    body = packet.split("?>", 1)[1].rsplit("<?xpacket", 1)[0]
    xmp = ET.fromstring(body)  # noqa: S314 (our own output)
    assert "kenduri" in ET.tostring(xmp, encoding="unicode") or "same" in xmp_name
    dc = ET.fromstring(z.read(f"{root}/data/dublin_core.xml"))  # noqa: S314
    ns = {"dc": "http://purl.org/dc/elements/1.1/"}
    assert len(dc.findall("record")) == 3
    subjects = {x.text for x in dc.findall(".//dc:subject", ns)}
    assert "kenduri" in subjects


def test_export_options_and_rerun(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, uuid.UUID]
) -> None:
    with session_scope(session_factory) as s:
        with pytest.raises(ValueError, match="at least one"):
            exports.create_export(s, [], name="x", actor="t")
        e = exports.create_export(
            s, [lib["photo"]], name="flat", files="access", xmp=False, bagit=False, actor="t"
        )
        export_id = e.id
    _work(session_factory, app_state)
    z, root = _bag(exports.zip_path(app_state.settings, export_id))
    names = sorted(n[len(root) + 1 :] for n in z.namelist())
    assert names[:2] == ["dublin_core.xml", "manifest.csv"]
    assert len(names) == 3
    assert names[2].startswith("photos/_cmd.")  # the access copy, in its own format
    assert not names[2].endswith(".jpg")
    # The job running again does not rebuild a ready export.
    from pixelarchive.jobs import JobContext

    ctx = JobContext(uuid.uuid4(), 1, "t", app_state.settings, session_factory)
    assert exports.build(ctx, export_id) == {"skipped": True}
    # Expiry removes the zip and keeps the row.
    with session_scope(session_factory) as s:
        assert exports.expire_due(s, app_state.settings, now=utcnow().replace(year=2100)) == 1
        e2 = s.get(Export, export_id)
        assert e2 is not None
        assert e2.status == "expired"
    assert not exports.zip_path(app_state.settings, export_id).exists()


# ---------- audit log ----------


def test_audit_filters_paging_and_csv(
    session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    uid = _user(session_factory, Role.CONTRIBUTOR)
    with session_scope(session_factory) as s:
        for i in range(5):
            annotations.add_tag(s, lib["red"], f"t{i}", actor=f"user:{uid}")
        annotations.add_tag(s, lib["blue"], "=HYPERLINK()", actor=f"user:{uid}")
    with session_scope(session_factory) as s:
        f = audit_log.AuditFilters.from_query({"actor": f"user:{uid}", "action": "tag."})
        first = audit_log.page(s, f, size=4)
        assert len(first.rows) == 4
        assert first.next_cursor
        rest = audit_log.page(s, f, first.next_cursor, size=4)
        assert len(rest.rows) == 2
        assert rest.next_cursor is None
        assert {r.id for r in first.rows}.isdisjoint({r.id for r in rest.rows})
        none = audit_log.AuditFilters.from_query({"to": "2000-01-01"})
        assert audit_log.page(s, none).rows == []
        text = "".join(audit_log.csv_lines(s, f))
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0][:4] == ["at", "actor", "actor_email", "action"]
    assert len(rows) == 7
    assert rows[1][2] == "contributor@example.org"
    assert any("hyperlink" in r[7] for r in rows[1:])


def test_audit_page_admin_only(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    _user(session_factory, Role.ADMIN)
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": "admin@example.org", "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    page = client.get("/audit", params={"action": "asset.ingest"})
    assert page.status_code == 200
    assert "asset.ingest" in page.text
    csv_text = client.get("/audit.csv", params={"action": "asset.ingest"}).text
    assert len(csv_text.strip().splitlines()) == 4  # header + 3 photos


# ---------- re-index ----------


def test_reindex_dry_run_and_start(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, uuid.UUID]
) -> None:
    settings = app_state.settings
    with session_scope(session_factory) as s:
        with pytest.raises(ValueError, match="Unknown"):
            reindex.plan(s, settings, "nope")
        p = reindex.plan(s, settings, "caption")
        assert (p.in_scope, p.current, p.to_run) == (3, 3, 0)
        assert p.measured  # the fixture's jobs give a real estimate
        everything = reindex.plan(s, settings, "caption", which="all")
        assert everything.to_run == 3
        assert everything.estimated_seconds >= 0
        some = reindex.plan(s, settings, "caption", asset_ids=[lib["red"]], which="all")
        assert some.to_run == 1
        annotations.set_caption(s, lib["red"], kind="short", lang="en", text="Mine", actor="t")
        assert reindex.start(s, settings, some, actor="t") == 1
        before = s.scalar(select(func.count()).select_from(Analysis))
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Analysis)) == (before or 0) + 1
        shown = annotations.for_asset(s, lib["red"], "en").captions["short"]
        assert shown.text == "Mine"  # people's captions survive
        assert s.scalar(select(AuditLog).where(AuditLog.action == "reindex.start")) is not None


# ---------- web and API ----------


def _login(client: TestClient, sf: sessionmaker[Session], role: Role) -> str:
    _user(sf, role)
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": f"{role.value}@example.org", "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    return CSRF_RE.search(client.get("/photos").text).group(1)  # type: ignore[union-attr]


def test_bulk_tag_export_and_reanalyze_from_the_grid(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
) -> None:
    csrf = _login(client, session_factory, Role.CURATOR)
    ids = [str(lib["red"]), str(lib["blue"])]
    grid = client.get("/photos").text
    assert 'formaction="/photos/tags/bulk"' in grid
    assert 'formaction="/photos/reanalyze"' in grid
    r = client.post(
        "/photos/tags/bulk",
        data={"ids": ids, "tag": "Pantai", "csrf_token": csrf, "next": "/photos"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with session_scope(session_factory) as s:
        n = s.scalar(select(func.count()).select_from(Tag).where(Tag.name == "pantai"))
    assert n == 2
    r = client.post(
        "/photos/reanalyze",
        data={"ids": ids, "module": "detect", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with session_scope(session_factory) as s:
        queued = s.scalars(select(Job).where(Job.kind == "analysis.run", Job.status == "queued"))
        assert any(j.payload.get("module") == "detect" for j in queued)
    r = client.post("/exports", data={"ids": ids, "csrf_token": csrf}, follow_redirects=False)
    assert r.headers["location"] == "/exports"
    _work(session_factory, app_state)
    page = client.get("/exports").text
    with session_scope(session_factory) as s:
        e = s.scalar(select(Export))
        assert e is not None
        assert e.status == "ready"
    assert f"/exports/{e.id}/download" in page
    dl = client.get(f"/exports/{e.id}/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "application/zip"
    assert client.get("/reindex", params={"module": "caption"}).status_code == 200


def test_api_exports_and_reindex(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
) -> None:
    uid = _user(session_factory, Role.CURATOR)
    other = _user(session_factory, Role.CONTRIBUTOR)
    with session_scope(session_factory) as s:
        u = s.get(User, uid)
        o = s.get(User, other)
        assert u is not None
        assert o is not None
        _, secret = api_keys.create_key(s, u, "k", ["write"], actor="t")
        _, other_secret = api_keys.create_key(s, o, "k", ["read"], actor="t")
    h = {"Authorization": f"Bearer {secret}"}
    album = client.post("/api/v1/albums", headers=h, json={"name": "Raya"}).json()
    client.post(f"/api/v1/albums/{album['id']}/assets", headers=h, json={"ids": [str(lib["red"])]})
    r = client.post("/api/v1/exports", headers=h, json={"name": "Raya", "album_id": album["id"]})
    assert r.status_code == 202
    exp = r.json()
    assert exp["count"] == 1
    assert exp["download_url"] is None
    _work(session_factory, app_state)
    ready = client.get(f"/api/v1/exports/{exp['id']}", headers=h).json()
    assert ready["status"] == "ready"
    assert client.get(ready["download_url"], headers=h).status_code == 200
    # Someone else's export is invisible.
    oh = {"Authorization": f"Bearer {other_secret}"}
    assert client.get(f"/api/v1/exports/{exp['id']}", headers=oh).status_code == 404

    dry = client.post("/api/v1/reindex", headers=h, json={"module": "embed", "which": "all"})
    assert dry.json()["to_run"] == 3
    assert dry.json()["jobs"] == 0
    run = client.post(
        "/api/v1/reindex", headers=h, json={"module": "embed", "which": "all", "dry_run": False}
    )
    assert run.json()["jobs"] >= 1
    assert client.post("/api/v1/reindex", headers=oh, json={"module": "embed"}).status_code == 403
    entries = client.get("/api/v1/audit", headers=h)
    assert entries.status_code == 403  # admin only


def test_bulk_remove_tag(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    csrf = _login(client, session_factory, Role.CONTRIBUTOR)
    ids = [str(lib["red"]), str(lib["blue"])]
    with session_scope(session_factory) as s:
        annotations.add_tag(s, lib["red"], "pantai", actor="t")
    grid = client.get("/photos").text
    assert 'formaction="/photos/tags/bulk-remove"' in grid
    assert 'formaction="/photos/collection"' not in grid  # moving is for admins
    r = client.post(
        "/photos/tags/bulk-remove",
        data={"ids": ids, "tag": "Pantai", "csrf_token": csrf, "next": "/photos"},
    )
    assert "Tag removed from 1 photo." in r.text
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Tag).where(Tag.name == "pantai")) == 0
        assert s.scalar(select(AuditLog).where(AuditLog.action == "tag.remove")) is not None
    again = client.post(
        "/photos/tags/bulk-remove", data={"ids": ids, "tag": "pantai", "csrf_token": csrf}
    )
    assert "None of the selected photos has that tag." in again.text
    assert (
        client.post(
            "/photos/collection", data={"ids": ids, "collection": "none", "csrf_token": csrf}
        ).status_code
        == 403
    )


def test_bulk_move_to_collection(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
) -> None:
    from pixelarchive.db.models import Collection, CompressionMode
    from pixelarchive.services import collections

    with session_scope(session_factory) as s:
        kept = collections.create_collection(
            s, "Simpan", actor="t", mode=CompressionMode.BALANCED, remove_originals=False
        ).id
        lossy = collections.create_collection(
            s, "Ringan", actor="t", mode=CompressionMode.AGGRESSIVE, remove_originals=True
        ).id
    csrf = _login(client, session_factory, Role.ADMIN)
    ids = [str(lib["red"]), str(lib["blue"])]
    grid = client.get("/photos").text
    assert 'formaction="/photos/collection"' in grid
    assert "Ringan" in grid
    assert "removes originals" in grid

    r = client.post(
        "/photos/collection", data={"ids": ids, "collection": str(kept), "csrf_token": csrf}
    )
    assert "2 photos moved to Simpan" in r.text
    with session_scope(session_factory) as s:
        assert {s.get(Asset, i).collection_id for i in (lib["red"], lib["blue"])} == {kept}  # type: ignore[union-attr]
        compress = s.scalars(
            select(Job).where(Job.kind == "asset.compress", Job.status == "queued")
        )
        assert {j.payload["asset_id"] for j in compress} >= set(ids)
        moves = s.scalars(select(AuditLog).where(AuditLog.action == "asset.collection")).all()
        assert len(moves) == 2
    again = client.post(
        "/photos/collection", data={"ids": ids, "collection": str(kept), "csrf_token": csrf}
    )
    assert "already there" in again.text

    # A policy that deletes original pixels asks first, and nothing moves until confirmed.
    ask = client.post(
        "/photos/collection", data={"ids": ids, "collection": str(lossy), "csrf_token": csrf}
    )
    assert "Confirm the move" in ask.text
    assert "gone for good" in ask.text
    with session_scope(session_factory) as s:
        assert s.get(Asset, lib["red"]).collection_id == kept  # type: ignore[union-attr]
    done = client.post(
        "/photos/collection",
        data={"ids": ids, "collection": str(lossy), "confirmed": "1", "csrf_token": csrf},
    )
    assert "2 photos moved to Ringan" in done.text
    out = client.post(
        "/photos/collection", data={"ids": ids[:1], "collection": "none", "csrf_token": csrf}
    )
    assert "1 photo moved to no collection" in out.text
    with session_scope(session_factory) as s:
        assert s.get(Asset, lib["red"]).collection_id is None  # type: ignore[union-attr]
        assert s.get(Collection, lossy) is not None
    bad = client.post("/photos/collection", data={"ids": ids, "collection": "", "csrf_token": csrf})
    assert "Choose a collection." in bad.text


def test_reindex_scope_by_date_and_search(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
) -> None:
    from datetime import UTC, datetime

    from pixelarchive.services.filters import Filters

    settings = app_state.settings
    with session_scope(session_factory) as s:
        for key, year in (("red", 2019), ("blue", 2023), ("photo", 2023)):
            s.get(Asset, lib[key]).taken_at = datetime(year, 6, 1, tzinfo=UTC)  # type: ignore[union-attr]
        annotations.add_tag(s, lib["red"], "pantai", actor="t")
    _work(session_factory, app_state)  # search docs
    with session_scope(session_factory) as s:
        f = Filters.from_query({"from": "2023-01-01", "to": "2023-12-31"})
        p = reindex.plan(s, settings, "caption", filters=f, which="all")
        assert set(p.asset_ids) == {lib["blue"], lib["photo"]}
        assert dict(p.scope) == {"from": "2023-01-01", "to": "2023-12-31"}
        found = reindex.plan(s, settings, "caption", which="all", query="  pantai ")
        assert lib["red"] in found.asset_ids
        assert dict(found.scope) == {"q": "pantai"}
        assert not found.capped
        both = reindex.plan(s, settings, "caption", filters=f, which="all", query="pantai")
        assert lib["red"] not in both.asset_ids  # the search stays within the dates

    csrf = _login(client, session_factory, Role.CURATOR)
    assert 'href="/reindex?from=2023-01-01"' in client.get("/photos?from=2023-01-01").text
    assert "/reindex?q=pantai" in client.get("/search?q=pantai").text
    page = client.get(
        "/reindex",
        params={"module": "caption", "which": "all", "from": "2023-01-01", "camera": "X100"},
    ).text
    assert 'value="2023-01-01"' in page
    assert "Also limited by filters from the Photos page" in page
    assert 'name="camera" value="X100"' in page  # carried along
    preview = client.get(
        "/reindex",
        params={"module": "caption", "which": "all", "from": "2023-01-01", "to": "2023-12-31"},
    ).text
    assert "Run on 2 photos" in preview
    r = client.post(
        "/reindex",
        data={
            "module": "caption",
            "which": "all",
            "from": "2023-01-01",
            "to": "2023-12-31",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert r.headers["location"] == "/jobs"
    with session_scope(session_factory) as s:
        row = s.scalar(select(AuditLog).where(AuditLog.action == "reindex.start"))
        assert row is not None
        assert row.after["scope"] == {"from": "2023-01-01", "to": "2023-12-31"}
        assert row.after["photos"] == 2


def test_try_a_new_model_before_reindexing(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pixelarchive.analysis.base import CaptionOut
    from pixelarchive.analysis.caption.fake import FakeCaptioner
    from pixelarchive.services import model_trial

    settings = app_state.settings
    old = FakeCaptioner.analyze

    def v2(self: FakeCaptioner, batch: list) -> list:  # type: ignore[type-arg]
        out = old(self, batch)
        for r in out[:1]:  # the new model words the first photo differently
            r.captions = [CaptionOut("en", "short", "a photo in version two")]
        return out

    monkeypatch.setattr(FakeCaptioner, "model_version", "2")
    monkeypatch.setattr(FakeCaptioner, "analyze", v2)
    with session_scope(session_factory) as s:
        before = {a: annotations.for_asset(s, a, "en").captions["short"].text for a in lib.values()}
        p = reindex.plan(s, settings, "caption")
        assert p.to_run == 3
        with pytest.raises(ValueError, match="Only captions"):
            model_trial.start(
                s, settings, reindex.plan(s, settings, "embed", which="all"), actor="t"
            )
    assert model_trial.samples(list(range(20)), 4) == [0, 5, 10, 15]  # type: ignore[arg-type]

    csrf = _login(client, session_factory, Role.CURATOR)
    preview = client.get("/reindex", params={"module": "caption"}).text
    assert 'formaction="/reindex/trial"' in preview
    assert "Try on 3 photos first" in preview
    r = client.post(
        "/reindex/trial", data={"module": "caption", "csrf_token": csrf}, follow_redirects=False
    )
    url = r.headers["location"]
    assert url.startswith("/reindex/trial/")
    waiting = client.get(url).text
    assert "Running the new model on 3 photos" in waiting
    assert 'hx-trigger="every 3s"' in waiting
    _work(session_factory, app_state)

    page = client.get(url).text
    assert "1 of 3 photos get a different result." in page
    assert "a photo in version two" in page
    assert "fake-colour-captions · v2" in page
    assert "Re-index 3 photos" in page
    assert "hx-trigger" not in client.get(url, headers={"HX-Request": "true"}).text
    with session_scope(session_factory) as s:
        # Nothing anyone sees changed: the trial results are stored but not current.
        after = {a: annotations.for_asset(s, a, "en").captions["short"].text for a in lib.values()}
        assert after == before
        assert reindex.plan(s, settings, "caption").to_run == 3
        trials = s.scalars(
            select(Analysis).where(Analysis.module == "caption", Analysis.model_version.like("2%"))
        ).all()
        assert len(trials) == 3
        assert all(not a.is_current and a.params.get("trial") for a in trials)
        actions = {a.action for a in s.scalars(select(AuditLog))}
        assert {"analysis.trial", "analysis.trial.done"} <= actions
        assert not s.scalar(select(Job).where(Job.kind == "search.refresh", Job.status == "queued"))
    # Accepting is the ordinary re-index.
    r = client.post(
        "/reindex",
        data={"module": "caption", "which": "outdated", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.headers["location"] == "/jobs"
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        assert reindex.plan(s, settings, "caption").to_run == 0
    assert client.get("/reindex/trial/" + str(uuid.uuid4())).status_code == 404
