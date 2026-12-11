"""Objects, captions and tags: AI output stays append-only and people's edits win."""

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import Analysis, AuditLog, Caption, Detection, Role, SearchDoc, Tag
from pixelarchive.jobs import JobContext, Worker
from pixelarchive.services import analysis, annotations, users
from pixelarchive.services.ingest import Ingestor
from pixelarchive.services.search import hybrid
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, solid

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
PASSWORD = "annotations tester pw"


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
    src.mkdir()
    files = {
        "red": save(solid((220, 30, 30)), src / "one.png"),
        "blue": save(solid((30, 40, 210), seed=4), src / "two.png"),
        "grey": save(solid((120, 120, 120), seed=5), src / "three.png"),
    }
    settings = app_state.settings
    ingestor = Ingestor(session_factory, LocalStorage(settings.resolved_storage_path), settings)
    ids = {k: ingestor.ingest_file(p).asset_id for k, p in files.items()}
    _work(session_factory, app_state)
    return {k: v for k, v in ids.items() if v}


def test_pipeline_runs_every_module(session: Session, lib: dict[str, uuid.UUID]) -> None:
    modules = session.execute(
        select(Analysis.module, func.count()).where(Analysis.is_current).group_by(Analysis.module)
    ).all()
    assert dict(modules) == {"embed": 3, "detect": 3, "caption": 3, "quality": 3, "ocr": 3}
    red = annotations.for_asset(session, lib["red"], "ms")
    assert annotations.for_asset(session, lib["red"], "en").captions["short"].text == (
        "a mostly red picture"
    )
    assert red.captions["short"].source == "ai"
    assert [t.label for t in red.tags] == ["epal"]  # Malay name of "apple"
    assert [b.label for b in red.boxes] == ["epal"]
    assert red.boxes[0].x == 25.0
    assert annotations.for_asset(session, lib["red"], "en").tags[0].label == "apple"
    assert annotations.for_asset(session, lib["grey"], "en").tags == []  # nothing clear
    doc = session.get(SearchDoc, lib["red"])
    assert doc is not None
    assert "apple" in doc.fields["tags"]
    assert "epal" in doc.fields["tags"]
    assert "mostly red" in doc.fields["caption"]


def test_search_finds_objects_and_captions(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState
) -> None:
    hits = hybrid.search(session, app_state.settings, "epal")
    assert [h.asset.id for h in hits.hits][:1] == [lib["red"]]
    assert "tags" in [r.kind for r in hits.hits[0].reasons]
    words = hybrid.search(session, app_state.settings, "mostly blue")
    assert lib["blue"] in [h.asset.id for h in words.hits]


def test_rerun_is_append_only_and_keeps_human_edits(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState
) -> None:
    aid = lib["red"]
    annotations.set_caption(session, aid, kind="short", lang="ms", text="Epal merah", actor="u")
    annotations.add_tag(session, aid, "  Buah  Segar ", actor="u")
    annotations.remove_tag(session, aid, "apple", actor="u")
    session.commit()

    ctx = JobContext(
        job_id=uuid.uuid4(),
        attempt=1,
        worker_id="test",
        settings=app_state.settings,
        session_factory=app_state.session_factory,
    )
    for module in ("detect", "caption"):
        assert analysis.run_batch(ctx, [aid], module, force=True).done == 1
    _work(app_state.session_factory, app_state)
    session.expire_all()

    # Old AI rows are kept; only the newest run counts.
    assert session.scalar(select(func.count()).where(Detection.asset_id == aid)) == 2
    assert (
        session.scalar(select(func.count()).where(Caption.asset_id == aid)) == 9
    )  # 2 runs x (en + ms) + 1 human
    # People's rows survived the re-run untouched.
    human = session.scalars(select(Tag).where(Tag.asset_id == aid, Tag.source == "human")).all()
    assert sorted((t.name, t.rejected, t.locked) for t in human) == [
        ("apple", True, True),
        ("buah segar", False, True),
    ]

    shown = annotations.for_asset(session, aid, "en")
    assert shown.captions["short"].text == "Epal merah"
    assert shown.captions["short"].source == "human"
    assert shown.captions["detailed"].source == "ai"
    assert [t.name for t in shown.tags] == ["buah segar"]
    assert shown.boxes == []  # the rejected object is not drawn either
    doc = session.get(SearchDoc, aid)
    assert doc is not None
    assert "apple" not in doc.fields["tags"]
    assert "buah segar" in doc.fields["tags"]
    assert "mostly red picture" not in doc.fields["caption"]  # replaced by the person's words

    # Adding the tag back lifts the rejection; clearing the caption shows the AI one again.
    assert annotations.add_tag(session, aid, "apple", actor="u")
    annotations.set_caption(session, aid, kind="short", lang="ms", text="", actor="u")
    session.commit()
    again = annotations.for_asset(session, aid, "en")
    assert {t.name for t in again.tags} == {"apple", "buah segar"}
    assert again.captions["short"].source == "ai"
    actions = session.scalars(
        select(AuditLog.action).where(AuditLog.entity_id == str(aid), AuditLog.actor == "u")
    ).all()
    assert sorted(actions) == ["caption.clear", "caption.set", "tag.add", "tag.add", "tag.remove"]


def test_tag_rules(session: Session, lib: dict[str, uuid.UUID]) -> None:
    aid = lib["blue"]
    assert annotations.add_tag(session, aid, "Laut", actor="u")
    assert not annotations.add_tag(session, aid, "laut", actor="u")  # already there
    assert not annotations.remove_tag(session, aid, "nothing here", actor="u")
    with pytest.raises(ValueError, match="Type a tag"):
        annotations.add_tag(session, aid, "   ", actor="u")
    with pytest.raises(ValueError, match="at most 100"):
        annotations.add_tag(session, aid, "x" * 101, actor="u")
    with pytest.raises(ValueError, match="Unknown caption kind"):
        annotations.set_caption(session, aid, kind="poem", lang="en", text="hi", actor="u")


# ---------- web ----------


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _login(client: TestClient, sf: sessionmaker[Session], role: Role) -> str:
    email = f"{role.value}@example.org"
    with session_scope(sf) as s:
        users.create_user(s, email, PASSWORD, name="T", role=role, actor="t")
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": email, "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    return CSRF_RE.search(client.get("/photos").text).group(1)  # type: ignore[union-attr]


def test_viewer_shows_and_edits(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    aid = lib["red"]
    token = _login(client, session_factory, Role.CONTRIBUTOR)
    page = client.get(f"/photos/{aid}")
    assert "a mostly red picture" in page.text
    assert "data-boxes-toggle" in page.text
    assert 'class="pa-box"' in page.text
    assert f'action="/photos/{aid}/tags"' in page.text

    r = client.post(
        f"/photos/{aid}/tags",
        data={"csrf_token": token, "name": "<b>kenduri</b>", "next": f"/photos/{aid}"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    r = client.post(
        f"/photos/{aid}/caption",
        data={"csrf_token": token, "kind": "short", "text": "Kenduri di kampung"},
    )
    assert r.status_code == 200
    page = client.get(f"/photos/{aid}")
    assert "Kenduri di kampung" in page.text
    assert "&lt;b&gt;kenduri&lt;/b&gt;" in page.text  # escaped
    assert "<b>kenduri</b>" not in page.text
    # Without the CSRF token nothing changes.
    assert client.post(f"/photos/{aid}/tags", data={"name": "x"}).status_code == 403
    assert (
        client.post(
            f"/photos/{uuid.uuid4()}/tags", data={"csrf_token": token, "name": "x"}
        ).status_code
        == 404
    )


def test_viewers_cannot_edit(
    client: TestClient, session_factory: sessionmaker[Session], lib: dict[str, uuid.UUID]
) -> None:
    aid = lib["red"]
    token = _login(client, session_factory, Role.VIEWER)
    page = client.get(f"/photos/{aid}")
    assert "a mostly red picture" in page.text
    assert f'action="/photos/{aid}/tags"' not in page.text
    r = client.post(
        f"/photos/{aid}/tags", data={"csrf_token": token, "name": "x"}, follow_redirects=False
    )
    assert r.status_code in (302, 303, 403)
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).where(Tag.name == "x")) == 0


def test_captions_are_translated_to_malay(
    session: Session, lib: dict[str, uuid.UUID], app_state: AppState
) -> None:
    run = session.scalar(
        select(Analysis).where(
            Analysis.asset_id == lib["red"], Analysis.module == "caption", Analysis.is_current
        )
    )
    assert run is not None
    assert run.model_version == "1+ms"
    assert run.params["translator"] == "fake-words-ms"
    ms = annotations.for_asset(session, lib["red"], "ms")
    assert ms.captions["short"].lang == "ms"
    assert ms.captions["short"].text == "kebanyakannya merah gambar"
    assert ms.captions["short"].original == "a mostly red picture"
    en = annotations.for_asset(session, lib["red"], "en").captions["short"]
    assert (en.lang, en.original) == ("en", None)
    # Machine translations are shown, not searched: a wrong word must not match searches.
    doc = session.get(SearchDoc, lib["red"])
    assert doc is not None
    assert "kebanyakannya" not in doc.text
    assert "mostly red" in doc.fields["caption"]
    # Turning translation off makes the captions due again under the plain version.
    off = app_state.settings.model_copy(deep=True)
    off.analysis.caption_languages = []
    assert set(analysis.missing(session, off, "caption")) == set(lib.values())
    assert analysis.missing(session, app_state.settings, "caption") == []


def test_short_words_do_not_match_as_prefixes(session: Session, lib: dict[str, uuid.UUID]) -> None:
    from pixelarchive.services.search import fulltext

    annotations.set_caption(
        session, lib["blue"], kind="short", lang="en", text="an eye-catching sea", actor="u"
    )
    session.commit()
    from pixelarchive.services.search import docs

    docs.refresh(session, [lib["blue"]])
    session.commit()
    assert fulltext.search(session, "cat") == []
    assert {h.asset_id for h in fulltext.search(session, "catc")} == {lib["blue"]}
