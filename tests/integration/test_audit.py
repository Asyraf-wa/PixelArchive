from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pixelarchive.db.engine import session_scope
from pixelarchive.db.models import AuditLog, Collection
from pixelarchive.services import audit


def test_audit_commits_with_change(session_factory: sessionmaker[Session]) -> None:
    with session_scope(session_factory) as s:
        c = Collection(name="Events 2024", slug="events-2024")
        s.add(c)
        s.flush()
        audit.record(
            s,
            actor="system",
            action="collection.create",
            entity="collection",
            entity_id=c.id,
            after={"name": c.name, "at": datetime(2024, 1, 1, tzinfo=UTC), "tags": ("a", "b")},
        )
    with session_factory() as s:
        entry = s.scalars(select(AuditLog)).one()
        assert entry.entity_id == str(c.id)
        assert entry.after == {
            "name": "Events 2024",
            "at": "2024-01-01 00:00:00+00:00",
            "tags": ["a", "b"],
        }
        assert entry.at.tzinfo is not None


def test_audit_rolls_back_with_change(session_factory: sessionmaker[Session]) -> None:
    try:
        with session_scope(session_factory) as s:
            s.add(Collection(name="x", slug="x"))
            audit.record(s, actor="system", action="collection.create", entity="collection")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    with session_factory() as s:
        assert s.scalars(select(AuditLog)).all() == []
        assert s.scalars(select(Collection)).all() == []
