"""Faces and people (ADR 0012), with the fake face finder: a coloured picture has one face
whose identity is its colour, so same-colour pictures are the same person."""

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
from pixelarchive.db.models import Analysis, AuditLog, Face, Person, Role
from pixelarchive.jobs import Worker
from pixelarchive.services import library, people, users
from pixelarchive.services.filters import Filters
from pixelarchive.services.ingest import Ingestor
from pixelarchive.storage import LocalStorage
from tests.fixtures.images import save, solid

CSRF_RE = re.compile(r'name="csrf-token" content="([^"]+)"')
REDS = [(220, 30, 30), (210, 40, 35), (225, 25, 40)]
BLUES = [(30, 40, 210), (40, 35, 220)]


def _work(sf: sessionmaker[Session], app_state: AppState) -> None:
    w = Worker(sf, app_state.settings, queues=["cpu", "io", "gpu"], worker_id="test")
    try:
        w.run_until_idle()
    finally:
        w.close()


def _add(
    tmp_path: Path,
    sf: sessionmaker[Session],
    app_state: AppState,
    name: str,
    rgb: tuple[int, int, int],
) -> uuid.UUID:
    settings = app_state.settings
    ingestor = Ingestor(sf, LocalStorage(settings.resolved_storage_path), settings)
    aid = ingestor.ingest_file(save(solid(rgb), tmp_path / f"{name}.png")).asset_id
    assert aid is not None
    return aid


@pytest.fixture
def lib(
    tmp_path: Path, session_factory: sessionmaker[Session], app_state: AppState
) -> dict[str, list[uuid.UUID]]:
    app_state.settings.analysis.modules = [*app_state.settings.analysis.modules, "faces"]
    ids: dict[str, list[uuid.UUID]] = {"red": [], "blue": [], "grey": []}
    for i, rgb in enumerate(REDS):
        ids["red"].append(_add(tmp_path, session_factory, app_state, f"red{i}", rgb))
    for i, rgb in enumerate(BLUES):
        ids["blue"].append(_add(tmp_path, session_factory, app_state, f"blue{i}", rgb))
    ids["grey"].append(_add(tmp_path, session_factory, app_state, "grey", (128, 128, 128)))
    _work(session_factory, app_state)
    return ids


def _person_of(s: Session, asset_id: uuid.UUID) -> uuid.UUID | None:
    face = s.scalar(
        select(Face)
        .join(Analysis, (Analysis.id == Face.analysis_id) & Analysis.is_current)
        .where(Face.asset_id == asset_id)
    )
    assert face is not None
    return face.person_id


def test_faces_are_grouped_into_people(
    tmp_path: Path,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, list[uuid.UUID]],
) -> None:
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Face)) == 5  # grey has nobody
        rows = people.list_people(s)
        assert sorted(r.photos for r in rows) == [2, 3]
        red = {_person_of(s, a) for a in lib["red"]}
        blue = {_person_of(s, a) for a in lib["blue"]}
        assert len(red) == 1
        assert len(blue) == 1
        assert red != blue
        assert all(r.person.cover_face_id for r in rows)
        assert s.scalar(select(AuditLog).where(AuditLog.action == "people.clustered")) is not None
        # Running again changes nothing.
        again = people.cluster(s, app_state.settings)
        assert (again.matched, again.people_created) == (0, 0)
        red_id = red.pop()

    # A new photo of a known person joins them instead of making a new group.
    new = _add(tmp_path, session_factory, app_state, "red-new", (215, 35, 30))
    _work(session_factory, app_state)
    with session_scope(session_factory) as s:
        assert _person_of(s, new) == red_id
        assert s.scalar(select(func.count()).select_from(Person)) == 2
        seen = library.page(s, None, Filters(person=red_id)).assets
        assert {a.id for a in seen} == {*lib["red"], new}
        assert Filters.from_query({"person": str(red_id)}).person == red_id


def test_name_hide_merge_and_purge(
    session_factory: sessionmaker[Session], app_state: AppState, lib: dict[str, list[uuid.UUID]]
) -> None:
    with session_scope(session_factory) as s:
        red = s.get(Person, _person_of(s, lib["red"][0]))
        blue = s.get(Person, _person_of(s, lib["blue"][0]))
        assert red is not None
        assert blue is not None
        people.rename(s, blue, "  Siti   Aminah ", actor="user:1")
        assert blue.name == "Siti Aminah"
        people.set_hidden(s, red, True, actor="user:1")
        assert [r.person.id for r in people.list_people(s)] == [blue.id]
        assert [r.person.id for r in people.list_people(s, hidden=True)] == [red.id]
        people.set_hidden(s, red, False, actor="user:1")

        with pytest.raises(ValueError, match="at least one"):
            people.merge(s, red, [red], actor="user:1")
        moved = people.merge(s, red, [blue], actor="user:1")
        assert moved == 2
        red_id = red.id
    with session_scope(session_factory) as s:
        red = s.get(Person, red_id)
        assert red is not None
        assert red.name == "Siti Aminah"  # the merged group's name is kept
        faces = s.scalars(select(Face).where(Face.person_id == red_id)).all()
        assert len(faces) == 5
        assert {f.assigned_by for f in faces} == {"human"}
        assert s.scalar(select(func.count()).select_from(Person)) == 1
        # People's decisions survive regrouping (AGENTS.md rule 4).
        people.cluster(s, app_state.settings)
        assert len(s.scalars(select(Face).where(Face.person_id == red_id)).all()) == 5

        out = people.purge_all(s, actor="user:1")
        assert out == {"faces": 5, "people": 1, "runs": 6}
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Face)) == 0
        assert s.scalar(select(func.count()).select_from(Person)) == 0
        left = s.scalar(
            select(func.count()).select_from(Analysis).where(Analysis.module == "faces")
        )
        assert left == 0
        assert s.scalar(select(AuditLog).where(AuditLog.action == "faces.purged")) is not None
        # Other analysis is untouched.
        assert s.scalar(
            select(func.count()).select_from(Analysis).where(Analysis.module == "embed")
        )


@pytest.fixture
def client(app_state: AppState) -> Iterator[TestClient]:
    with TestClient(create_app(app_state)) as c:
        yield c


def _login(client: TestClient, s: Session, email: str, role: Role) -> str:
    users.create_user(s, email, "people tester pw", name="P", role=role, actor="t")
    s.commit()
    token = CSRF_RE.search(client.get("/login").text).group(1)  # type: ignore[union-attr]
    client.post(
        "/login",
        data={"email": email, "password": "people tester pw", "csrf_token": token},
        follow_redirects=False,
    )
    return CSRF_RE.search(client.get("/people").text).group(1)  # type: ignore[union-attr]


def test_people_pages(
    client: TestClient,
    session_factory: sessionmaker[Session],
    app_state: AppState,
    lib: dict[str, list[uuid.UUID]],
) -> None:
    with session_scope(session_factory) as s:
        red = _person_of(s, lib["red"][0])
        token = _login(client, s, "c@example.org", Role.CONTRIBUTOR)
        cover = s.scalar(select(Person.cover_face_id).where(Person.id == red))
    page = client.get("/people").text
    assert f'href="/people/{red}"' in page
    assert 'href="/people"' in page  # in the menu
    img = client.get(f"/people/faces/{cover}.jpg")
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/jpeg"
    assert img.headers["cache-control"].startswith("private")
    assert img.content[:2] == b"\xff\xd8"
    assert client.get(f"/people/faces/{uuid.uuid4()}.jpg").status_code == 404

    r = client.post(
        f"/people/{red}/name", data={"name": "Ali", "csrf_token": token}, follow_redirects=False
    )
    assert r.status_code == 303
    detail = client.get(f"/people/{red}").text
    assert "Ali" in detail
    assert f"/photos/{lib['red'][0]}" in detail
    # Deleting all face data is for admins only.
    denied = client.post("/people/purge", data={"csrf_token": token}, follow_redirects=False)
    assert denied.status_code == 403

    # With the module off, the page offers to delete what is left.
    app_state.settings.analysis.modules = ["embed"]
    assert "Delete all face data" not in client.get("/people").text  # not an admin
    with session_scope(session_factory) as s:
        assert s.scalar(select(func.count()).select_from(Face)) == 5
