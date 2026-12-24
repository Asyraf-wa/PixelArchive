"""The whole database as one compressed text file, readable by PostgreSQL and SQLite alike.

Each table starts with a header naming its columns and how their values are written, so a dump
loads by its own description, not by the models of whatever version reads it (ADR 0026).
Needs no pg_dump, whose version would have to match the server's.
"""

import base64
import gzip
import json
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Connection,
    Float,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    Text,
    Uuid,
    cast,
    insert,
    select,
    text,
    type_coerce,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import TypeDecorator, TypeEngine

from pixelarchive.db import models  # noqa: F401  (register tables on Base.metadata)
from pixelarchive.db.base import Base
from pixelarchive.db.types import UTCDateTime, VectorType

BATCH = 500


class DumpError(Exception):
    pass


class _JsonText(TypeDecorator[str]):
    """JSON kept as text, so SQL NULL and a JSON null stay different things."""

    impl = Text
    cache_ok = True

    def bind_expression(self, bindvalue: Any) -> Any:
        return cast(type_coerce(bindvalue, Text), JSONB)


# Order matters: the first match wins (Text is a String, BigInteger an Integer).
_KINDS: list[tuple[type[Any], str]] = [
    (UTCDateTime, "datetime"),
    (VectorType, "vector"),
    (JSON, "json"),
    (LargeBinary, "bytes"),
    (Uuid, "uuid"),
    (Boolean, "bool"),
    (Integer, "int"),
    (Float, "float"),
    (String, "text"),
]


def _kind(column: Column[Any]) -> str:
    for cls, kind in _KINDS:
        if isinstance(column.type, cls):
            return kind
    raise DumpError(f"column type not supported: {column}")  # a new type needs a line above


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


_WRITE: dict[str, Callable[[Any], Any]] = {
    "datetime": lambda v: v.isoformat(),
    "vector": lambda v: _b64(np.asarray(v, dtype="<f4").tobytes()),
    "bytes": _b64,
    "uuid": lambda v: v.hex,
}
_READ: dict[str, Callable[[Any], Any]] = {
    "datetime": datetime.fromisoformat,
    "vector": lambda v: np.frombuffer(base64.b64decode(v), dtype="<f4"),
    "bytes": base64.b64decode,
    "uuid": lambda v: uuid.UUID(hex=v),
}


def write(conn: Connection, path: Path) -> dict[str, int]:
    """Write every table to `path`. Returns rows per table. The caller opens a transaction
    that sees one moment in time (`services/backup.py`)."""
    postgres = conn.dialect.name == "postgresql"
    counts: dict[str, int] = {}
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as out:
        for table in Base.metadata.sorted_tables:  # parents before children
            kinds = [_kind(c) for c in table.columns]
            header = [[c.name, k] for c, k in zip(table.columns, kinds, strict=True)]
            out.write(json.dumps({"table": table.name, "columns": header}) + "\n")
            wanted: list[Any] = [
                c if k != "json" else (cast(c, Text) if postgres else type_coerce(c, Text))
                for c, k in zip(table.columns, kinds, strict=True)
            ]
            writers = [_WRITE.get(k) for k in kinds]
            q = select(*wanted).order_by(*table.primary_key.columns)
            n = 0
            for row in conn.execute(q, execution_options={"yield_per": BATCH}):
                values = [
                    w(v) if w is not None and v is not None else v
                    for w, v in zip(writers, row, strict=True)
                ]
                out.write(json.dumps(values, ensure_ascii=False) + "\n")
                n += 1
            counts[table.name] = n
    return counts


def _type(kind: str, *, postgres: bool) -> TypeEngine[Any]:
    types: dict[str, TypeEngine[Any]] = {
        "datetime": UTCDateTime(),
        "vector": VectorType(),
        "json": _JsonText() if postgres else Text(),
        "bytes": LargeBinary(),
        "uuid": Uuid(),
        "bool": Boolean(),
        "int": BigInteger(),
        "float": Float(),
        "text": Text(),
    }
    if kind not in types:
        raise DumpError(f"unknown column kind {kind!r}")
    return types[kind]


def _reader(kind: str, *, postgres: bool) -> Callable[[Any], Any] | None:
    if postgres and kind == "text":  # SQLite accepts NUL characters, Postgres does not
        return lambda v: v.replace("\x00", "")
    if postgres and kind == "json":
        return lambda v: v.replace("\\u0000", "")
    return _READ.get(kind)


def _tables(path: Path) -> Iterator[tuple[str, list[list[str]] | None, list[Any]]]:
    """(table, columns, []) for each header, then (table, None, values) for each row."""
    name = ""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            item = json.loads(line)
            if isinstance(item, dict):
                name = str(item["table"])
                yield name, item["columns"], []
            else:
                yield name, None, item


def load(conn: Connection, path: Path) -> dict[str, int]:
    """Replace every row with the dump's, in the caller's transaction. The schema must be at
    the revision the dump was made with."""
    postgres = conn.dialect.name == "postgresql"
    meta = MetaData()
    tables = [
        (
            name,
            Table(name, meta, *(Column(c, _type(k, postgres=postgres)) for c, k in columns)),
            [_reader(k, postgres=postgres) for _, k in columns],
        )
        for name, columns, _ in _tables(path)
        if columns is not None
    ]
    quote = conn.dialect.identifier_preparer.quote
    for name, _, _ in reversed(tables):  # children first; migrations may have added rows
        conn.execute(text(f"DELETE FROM {quote(name)}"))  # noqa: S608  (quoted identifier)
    by_name = {name: (table, readers) for name, table, readers in tables}
    counts = dict.fromkeys(by_name, 0)
    batch: list[dict[str, Any]] = []
    current = ""

    def flush() -> None:
        if batch:
            conn.execute(insert(by_name[current][0]), batch)
            counts[current] += len(batch)
            batch.clear()

    for name, columns, values in _tables(path):
        if columns is not None:
            flush()
            current = name
            continue
        table, readers = by_name[name]
        batch.append(
            {
                c.name: r(v) if r is not None and v is not None else v
                for c, r, v in zip(table.columns, readers, values, strict=True)
            }
        )
        if len(batch) >= BATCH:
            flush()
    flush()
    return counts
