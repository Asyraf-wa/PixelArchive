"""Reading the audit trail: filters, paging and CSV. (Writing it is `services.audit`.)"""

import base64
import csv
import io
import json
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Select, select, tuple_
from sqlalchemy.orm import Session

from pixelarchive.db.models import AuditLog, User
from pixelarchive.services.csvutil import cell

PAGE = 100
CSV_MAX = 100_000
CSV_COLUMNS = (
    "at",
    "actor",
    "actor_email",
    "action",
    "entity",
    "entity_id",
    "before",
    "after",
    "ip",
)


@dataclass(frozen=True)
class AuditFilters:
    actor: str | None = None  # "user:<id>", "system", "cli", …
    action: str | None = None  # exact, or a prefix ending in "." ("album.")
    entity: str | None = None
    entity_id: str | None = None
    date_from: date | None = None
    date_to: date | None = None

    @classmethod
    def from_query(cls, q: Mapping[str, str]) -> "AuditFilters":
        def text(k: str, n: int) -> str | None:
            return (q.get(k) or "").strip()[:n] or None

        return cls(
            actor=text("actor", 320),
            action=text("action", 100),
            entity=text("entity", 50),
            entity_id=text("entity_id", 100),
            date_from=_date(q.get("from")),
            date_to=_date(q.get("to")),
        )

    def to_query(self) -> dict[str, str]:
        out = {
            "actor": self.actor,
            "action": self.action,
            "entity": self.entity,
            "entity_id": self.entity_id,
            "from": self.date_from.isoformat() if self.date_from else None,
            "to": self.date_to.isoformat() if self.date_to else None,
        }
        return {k: v for k, v in out.items() if v}

    def apply[*Ts](self, q: Select[*Ts]) -> Select[*Ts]:
        if self.actor:
            q = q.where(AuditLog.actor == self.actor)
        if self.action:
            if self.action.endswith("."):
                q = q.where(AuditLog.action.startswith(self.action, autoescape=True))
            else:
                q = q.where(AuditLog.action == self.action)
        if self.entity:
            q = q.where(AuditLog.entity == self.entity)
        if self.entity_id:
            q = q.where(AuditLog.entity_id == self.entity_id)
        if self.date_from:
            q = q.where(AuditLog.at >= datetime.combine(self.date_from, datetime.min.time(), UTC))
        if self.date_to:
            end = datetime.combine(self.date_to + timedelta(days=1), datetime.min.time(), UTC)
            q = q.where(AuditLog.at < end)
        return q


def _date(v: str | None) -> date | None:
    try:
        return date.fromisoformat(v) if v else None
    except ValueError:
        return None


def _encode(row: AuditLog) -> str:
    return base64.urlsafe_b64encode(f"{row.at.isoformat()}|{row.id}".encode()).decode()


def _decode(cursor: str) -> tuple[datetime, uuid.UUID] | None:
    try:
        at, rid = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
        return datetime.fromisoformat(at), uuid.UUID(rid)
    except (ValueError, UnicodeDecodeError):
        return None


@dataclass
class AuditPage:
    rows: list[AuditLog]
    next_cursor: str | None


def page(s: Session, f: AuditFilters, cursor: str | None = None, size: int = PAGE) -> AuditPage:
    """Newest first, `size` rows after `cursor`."""
    q = f.apply(select(AuditLog))
    if cursor and (pos := _decode(cursor)):
        q = q.where(tuple_(AuditLog.at, AuditLog.id) < tuple_(*pos))
    rows = list(s.scalars(q.order_by(AuditLog.at.desc(), AuditLog.id.desc()).limit(size + 1)))
    more = len(rows) > size
    rows = rows[:size]
    return AuditPage(rows, _encode(rows[-1]) if more and rows else None)


def actions(s: Session) -> list[str]:
    """Every action seen, for the filter menu."""
    return sorted(s.scalars(select(AuditLog.action).distinct()))


def actor_names(s: Session) -> dict[str, str]:
    """ "user:<id>" → email, for showing actors to people."""
    return {f"user:{u.id}": u.email for u in s.scalars(select(User))}


def _json(v: dict[str, Any] | None) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True) if v else ""


def csv_lines(s: Session, f: AuditFilters) -> Iterator[str]:
    """The filtered log as CSV text, a chunk at a time (newest first, at most CSV_MAX rows)."""
    names = actor_names(s)
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(CSV_COLUMNS)
    cursor: str | None = None
    written = 0
    while written < CSV_MAX:
        p = page(s, f, cursor, size=1000)
        for r in p.rows:
            row = (
                r.at.isoformat(),
                r.actor,
                names.get(r.actor, ""),
                r.action,
                r.entity,
                r.entity_id or "",
                _json(r.before),
                _json(r.after),
                r.ip or "",
            )
            out.writerow([cell(v) for v in row])
        written += len(p.rows)
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate()
        if p.next_cursor is None:
            break
        cursor = p.next_cursor
