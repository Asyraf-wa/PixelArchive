"""Audit trail. Call `record()` inside the same session/transaction as the change it describes,
so the change and its audit row commit or roll back together (AGENTS.md rule 5)."""

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session

from pixelarchive.db.models import AuditLog

SYSTEM = "system"


def record(
    session: Session,
    *,
    actor: str,
    action: str,
    entity: str,
    entity_id: str | uuid.UUID | None = None,
    before: Mapping[str, Any] | None = None,
    after: Mapping[str, Any] | None = None,
    ip: str | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor=actor,
        action=action,
        entity=entity,
        entity_id=str(entity_id) if entity_id is not None else None,
        before=_jsonable(before),
        after=_jsonable(after),
        ip=ip,
    )
    session.add(entry)
    return entry


def _jsonable(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return {k: _scalar(v) for k, v in value.items()}


def _scalar(v: Any) -> Any:
    if isinstance(v, str | int | float | bool) or v is None:
        return v
    if isinstance(v, Mapping):
        return {str(k): _scalar(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_scalar(x) for x in v]
    return str(v)  # UUID, datetime, Path, enums
