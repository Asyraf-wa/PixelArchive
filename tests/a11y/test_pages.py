"""Accessibility and smoke test of every main page in a real browser (AGENTS.md: axe-core must
report 0 violations).

A small library is built (photos, an album, a collection, share links, a file failing its
checksum), the app is served on a free port, and headless Chromium visits each page signed
in, then the public pages signed out. On every page axe-core checks WCAG 2.1 A and AA, and
the console must stay free of errors; both in the light and the dark theme. Skipped when
Playwright's Chromium is not installed (it is in the dev Docker image).
"""

import socket
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from sqlalchemy import select

from pixelarchive.api.app import create_app
from pixelarchive.app_state import AppState
from pixelarchive.config import Settings
from pixelarchive.db.engine import session_scope
from pixelarchive.db.migrate import upgrade
from pixelarchive.db.models import CompressionMode, Event, File, FileRole, Role
from pixelarchive.jobs import Worker
from pixelarchive.services import (
    albums,
    collections,
    events,
    fixity,
    invites,
    model_trial,
    reindex,
    resets,
    shares,
    users,
)
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import CAMERA_TAGS, jpeg

sync_api = pytest.importorskip("playwright.sync_api")

AXE = Path(__file__).parent / "vendor" / "axe.min.js"
TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"]
EMAIL, PASSWORD = "a11y@example.org", "a11y tester password"
LINK_PASSWORD = "rahsia123"


@dataclass
class Library:
    base: str
    photos: list[uuid.UUID]
    album: uuid.UUID
    collection: uuid.UUID
    lossy: uuid.UUID
    open_link: str
    locked_link: str
    invite: str
    reset: str
    ended_link: str
    share_id: uuid.UUID
    trial: uuid.UUID
    event: uuid.UUID


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _build(root: Path) -> tuple[AppState, dict[str, Any]]:
    settings = Settings(
        library_path=root / "library",
        database_url=f"sqlite:///{root / 'a11y.db'}",
        worker={"poll_interval": 0.01, "embedded": "off"},  # type: ignore[arg-type]
        analysis={
            "embed_provider": "fake",
            "detect_provider": "fake",
            "caption_provider": "fake",
            "ocr_provider": "fake",
            "faces_provider": "fake",
            "translate_provider": "fake",
        },  # type: ignore[arg-type]
    )
    upgrade(settings.resolved_database_url)
    state = AppState(settings)
    sf = state.session_factory
    store = LocalStorage(settings.resolved_storage_path)
    with session_scope(sf) as s:
        coll = collections.create_collection(s, "Rekod rasmi", actor="t")
        coll_id = coll.id
        lossy_id = collections.create_collection(
            s, "Ringan", actor="t", mode=CompressionMode.AGGRESSIVE, remove_originals=True
        ).id
    ingestor = Ingestor(sf, store, settings)
    photos = []
    for i in range(4):
        src = jpeg(root / f"majlis_{i}.jpg", width=1200 + 40 * i, seed=i * 0.5, tags=CAMERA_TAGS)
        asset_id = ingestor.ingest_file(src, collection_id=coll_id if i < 2 else None).asset_id
        assert asset_id is not None
        photos.append(asset_id)
    worker = Worker(sf, settings, queues=["cpu", "io"], worker_id="a11y")
    try:
        worker.run_until_idle()
    finally:
        worker.close()
    with session_scope(sf) as s:
        admin = users.create_user(s, EMAIL, PASSWORD, name="A11y", role=Role.ADMIN, actor="t")
        users.create_user(s, "siti@example.org", PASSWORD, name="Siti", role=Role.VIEWER, actor="t")
        invite = invites.create(s, "new@example.org", name="", role=Role.VIEWER, by=admin)
        album = albums.create_album(s, "Majlis", actor="t", user_id=admin.id)
        albums.add_assets(s, album, photos, actor="t")
        open_link = shares.create_link(
            s,
            user=admin,
            actor="t",
            title="",
            album=album,
            watermark_text="© Arkib",
            allow_download=True,
        )
        locked = shares.create_link(
            s,
            user=admin,
            actor="t",
            title="Untuk media",
            asset_ids=photos[:2],
            password=LINK_PASSWORD,
        )
        ended = shares.create_link(s, user=admin, actor="t", title="Lama", asset_ids=photos[:1])
        shares.revoke(s, settings, ended, actor="t")
        thumb = s.scalar(
            select(File).where(File.asset_id == photos[3], File.role == FileRole.THUMB_S)
        )
        assert thumb is not None
        store.local_path(thumb.storage_key).write_bytes(b"corrupt")
        ids = {
            "photos": photos,
            "album": album.id,
            "collection": coll_id,
            "lossy": lossy_id,
            "open_link": open_link.token,
            "locked_link": locked.token,
            "invite": invites.token(settings, invite),
            "reset": resets.token(settings, admin, 4102444800),  # 2100
            "ended_link": ended.token,
            "share_id": open_link.id,
        }
    with session_scope(sf) as s:
        fixity.check_due(s, store, settings, check_all=True)
        p = reindex.plan(s, settings, "caption", which="all")
        assert events.rebuild(s, settings).created == 1  # all four carry the same EXIF date
        ids["event"] = s.scalar(select(Event.id))
        ids["trial"] = model_trial.start(s, settings, p, actor="t")
    worker = Worker(sf, settings, queues=["cpu", "io", "gpu"], worker_id="a11y-trial")
    try:
        worker.run_until_idle()
    finally:
        worker.close()
    return state, ids


@pytest.fixture(scope="module")
def library(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Library]:
    state, ids = _build(tmp_path_factory.mktemp("a11y"))
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(create_app(state), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("test server did not start")
        time.sleep(0.05)
    try:
        yield Library(base=f"http://127.0.0.1:{port}", **ids)
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with sync_api.sync_playwright() as pw:
        try:
            chromium = pw.chromium.launch()
        except sync_api.Error as e:  # browser not installed here
            pytest.skip(f"Playwright Chromium is not installed: {e}")
        yield chromium
        chromium.close()


def _scan(page: Any) -> list[str]:
    """axe-core's WCAG 2.1 A/AA violations on the open page, one line per element."""
    page.add_script_tag(path=str(AXE))
    result = page.evaluate(
        "tags => axe.run(document, "
        "{runOnly: {type: 'tag', values: tags}, resultTypes: ['violations']})",
        TAGS,
    )
    lines = []
    for v in result["violations"]:
        for node in v["nodes"][:5]:
            lines.append(f"{v['id']} ({v['impact']}): {v['help']} at {' '.join(node['target'])}")
    return lines


def _visit(page: Any, base: str, path: str, errors: list[str]) -> list[str]:
    errors.clear()
    response = page.goto(base + path, wait_until="networkidle")
    problems = []
    if response is None or response.status >= 500:
        problems.append(f"HTTP {response.status if response else 'no response'}")
    problems += _scan(page)
    problems += [f"console: {e}" for e in errors]
    return problems


def _watch(page: Any) -> list[str]:
    errors: list[str] = []

    def on_console(m: Any) -> None:
        # A page answering 401/410 on purpose (wrong link password, ended link) is logged as a
        # failed load of the document itself: not a broken asset or script.
        if m.type == "error" and m.location.get("url") != page.url:
            errors.append(f"{m.text} ({m.location.get('url')})")

    page.on("console", on_console)
    page.on("pageerror", lambda e: errors.append(str(e)))
    return errors


def _report(found: dict[str, list[str]]) -> str:
    return "\n".join(f"{path}\n  " + "\n  ".join(lines) for path, lines in found.items() if lines)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_signed_in_pages(library: Library, browser: Any, scheme: str) -> None:
    lib = library
    a, b = lib.photos[0], lib.photos[1]
    paths = [
        "/photos",
        f"/albums/{lib.album}",
        "/events",
        "/events?hidden=1",
        f"/photos?event={lib.event}",
        "/people/unknown",
        "/chat",
        f"/photos/{a}",
        "/search?q=majlis",
        "/timeline",
        "/map",
        "/albums",
        f"/albums/{lib.album}/sharing",
        "/people",
        "/upload",
        "/duplicates",
        "/concepts",
        "/exports",
        "/shares",
        f"/shares/new?album={lib.album}",
        f"/shares/{lib.share_id}",
        "/reindex",
        "/reindex?module=embed&which=all&from=2020-01-01&q=majlis&camera=Canon",
        "/reindex?module=caption&which=all",
        f"/reindex/trial/{lib.trial}",
        "/storage",
        f"/storage/collections/{lib.collection}",
        "/storage/collections/default",
        "/storage/fixity",
        f"/compare?ids={a}&ids={b}",
        "/compare?ids=not-a-photo",
        f"/storage/collections/{lib.collection}/preview?mode=balanced&max_edge=2048&quality_threshold=",
        "/watch",
        "/jobs",
        "/users",
        "/webhooks",
        "/audit",
        "/account",
    ]
    context = browser.new_context(color_scheme=scheme)  # the theme follows it
    page = context.new_page()
    errors = _watch(page)
    page.goto(lib.base + "/login")
    page.fill("input[name=email]", EMAIL)
    page.fill("input[name=password]", PASSWORD)
    with page.expect_navigation():
        page.click("form button[type=submit]")
    found = {path: _visit(page, lib.base, path, errors) for path in paths}
    # Moving photos to a collection that deletes originals asks first (a POST answer).
    page.goto(lib.base + "/photos", wait_until="networkidle")
    errors.clear()
    with page.expect_navigation(wait_until="networkidle"):
        page.evaluate(
            """([ids, collection]) => {
                const f = document.createElement('form');
                f.method = 'post';
                f.action = '/photos/collection';
                const add = (n, v) => {
                    const i = document.createElement('input');
                    i.type = 'hidden'; i.name = n; i.value = v; f.append(i);
                };
                add('csrf_token', document.querySelector('meta[name=csrf-token]').content);
                add('collection', collection);
                ids.forEach(id => add('ids', id));
                document.body.append(f);
                f.submit();
            }""",
            [[str(i) for i in lib.photos[:2]], str(lib.lossy)],
        )
    assert "Confirm the move" in page.content()
    found["/photos/collection (confirm)"] = _scan(page) + [f"console: {e}" for e in errors]
    # A password reset link, shown once in the answer to a form.
    page.goto(lib.base + "/users", wait_until="networkidle")
    page.click('form[action$="/reset"] button')
    page.wait_for_selector("#reset-link")
    found["/users/<id>/reset"] = _scan(page)
    context.close()
    assert not any(found.values()), "accessibility or console problems:\n" + _report(found)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_public_pages(library: Library, browser: Any, scheme: str) -> None:
    lib = library
    context = browser.new_context(color_scheme=scheme)  # the theme follows it
    page = context.new_page()
    errors = _watch(page)
    found = {
        path: _visit(page, lib.base, path, errors)
        for path in [
            "/login",
            f"/s/{lib.open_link}",
            f"/s/{lib.locked_link}",
            f"/s/{lib.ended_link}",
            f"/invite/{lib.invite}",
            "/invite/wrong",
            "/forgot",
            f"/reset/{lib.reset}",
            "/reset/wrong",
        ]
    }
    # The share viewer, opened on a photo.
    page.goto(f"{lib.base}/s/{lib.open_link}", wait_until="networkidle")
    assert page.locator(".pa-share-all a").is_visible()
    page.click("[data-share-photo]")
    page.wait_for_selector("[data-share-viewer][open]")
    found["/s/<link> viewer"] = _scan(page)
    # The password gate, wrong then right.
    page.goto(f"{lib.base}/s/{lib.locked_link}")
    page.fill("input[name=password]", "salah")
    page.click("form button[type=submit]")
    page.wait_for_selector("[role=alert]")
    found["/s/<locked> wrong password"] = _scan(page)
    page.fill("input[name=password]", LINK_PASSWORD)
    page.click("form button[type=submit]")
    page.wait_for_selector("[data-share-gallery]")
    found["/s/<locked> opened"] = _scan(page) + [f"console: {e}" for e in errors]
    context.close()
    assert not any(found.values()), "accessibility or console problems:\n" + _report(found)


def test_photo_filters(library: Library, browser: Any) -> None:
    """The filter bar above the grid: at once with a pointer, "Apply" with the keyboard."""
    lib = library
    context = browser.new_context(viewport={"width": 1280, "height": 800})
    page = context.new_page()
    errors = _watch(page)
    page.goto(lib.base + "/login")
    page.fill("input[name=email]", EMAIL)
    page.fill("input[name=password]", PASSWORD)
    with page.expect_navigation():
        page.click("form button[type=submit]")

    page.goto(lib.base + f"/photos?event={lib.event}", wait_until="networkidle")
    year = page.locator("#flt-year option").nth(1).get_attribute("value")
    with page.expect_navigation(wait_until="networkidle"):
        page.select_option("#flt-year", year)
    # The event stays, unused filters are left out.
    query = page.url.split("?", 1)[1]
    assert sorted(query.split("&")) == [f"event={lib.event}", f"year={year}"]

    page.goto(lib.base + "/photos", wait_until="networkidle")
    assert not page.is_visible("#filter-more")
    page.focus("#flt-year")
    page.keyboard.press("ArrowDown")
    page.wait_for_selector("[data-filter-apply]", state="visible")
    assert page.url == lib.base + "/photos"  # nothing jumps while choosing
    page.click("[data-filter-more]")
    page.wait_for_selector("#filter-more", state="visible")
    found = {"/photos more filters": _scan(page)}
    page.select_option("#flt-orientation", "landscape")
    with page.expect_navigation(wait_until="networkidle"):
        page.click("#filter-more button[type=submit]")
    assert "orientation=landscape" in page.url
    assert f"year={year}" in page.url

    page.set_viewport_size({"width": 390, "height": 800})
    page.goto(lib.base + "/photos", wait_until="networkidle")
    assert not page.is_visible("#flt-year")
    page.click("[data-filter-phone]")
    page.wait_for_selector("#flt-year", state="visible")
    assert page.is_visible("#flt-orientation")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    found["/photos filters on a phone"] = _scan(page) + [f"console: {e}" for e in errors]
    context.close()
    assert not any(found.values()), "accessibility or console problems:\n" + _report(found)
