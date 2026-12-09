"""Nearest neighbours over current embeddings of one model.

PostgreSQL: pgvector cosine distance with a partial HNSW index per model, cast to the model's
dimension (the column has none, so several models share the table).
SQLite (lite mode): brute force with numpy over a cached matrix. Fine for tens of thousands of
photos; see ADR 0007.
"""

import hashlib
import threading
import uuid
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from pixelarchive.db.models import Analysis, Embedding


@dataclass(frozen=True)
class Neighbour:
    asset_id: uuid.UUID
    score: float  # cosine similarity, -1..1


def _index_name(model: str) -> str:
    return "ix_embeddings_hnsw_" + hashlib.sha256(model.encode()).hexdigest()[:12]


def _literal(model: str) -> str:
    return "'" + model.replace("'", "''") + "'"


def ensure_index(s: Session, model: str, dim: int) -> None:
    """Create the HNSW index for `model` once (Postgres only; no-op on SQLite)."""
    if s.get_bind().dialect.name != "postgresql":
        return
    if not 1 <= dim <= 4000:
        raise ValueError(f"unsupported embedding size {dim}")
    # DDL cannot take bind parameters; the model id is quoted as a literal.
    s.execute(
        text(
            f"CREATE INDEX IF NOT EXISTS {_index_name(model)} ON embeddings "
            f"USING hnsw ((vector::vector({dim})) vector_cosine_ops) "
            f"WHERE model = {_literal(model)}"
        )
    )


def current_vector(s: Session, asset_id: uuid.UUID, model: str) -> npt.NDArray[np.float32] | None:
    row = s.scalar(
        select(Embedding.vector)
        .join(Analysis, Analysis.id == Embedding.analysis_id)
        .where(Embedding.asset_id == asset_id, Embedding.model == model, Analysis.is_current)
    )
    return None if row is None else np.asarray(row, dtype=np.float32)


def nearest(
    s: Session,
    model: str,
    query: npt.ArrayLike,
    *,
    k: int = 500,
    min_score: float | None = None,
) -> list[Neighbour]:
    q = np.asarray(query, dtype=np.float32)
    if s.get_bind().dialect.name == "postgresql":
        found = _nearest_pg(s, model, q, k)
    else:
        found = _nearest_numpy(s, model, q, k)
    if min_score is not None:
        found = [n for n in found if n.score >= min_score]
    return found


def _nearest_pg(s: Session, model: str, q: npt.NDArray[np.float32], k: int) -> list[Neighbour]:
    dim = int(q.shape[0])
    # Same expression as the index, so the planner can use it.
    expr = f"(e.vector::vector({dim})) <=> CAST(:q AS vector({dim}))"
    # Only the integer dimension is formatted into the SQL; every value is bound.
    sql = (
        f"SELECT e.asset_id, 1 - ({expr}) AS score FROM embeddings e "  # noqa: S608
        "JOIN analyses a ON a.id = e.analysis_id AND a.is_current "
        f"WHERE e.model = :model ORDER BY {expr} LIMIT :k"
    )
    vector = "[" + ",".join(f"{x:.7g}" for x in q) + "]"
    rows = s.execute(text(sql), {"q": vector, "model": model, "k": k}).all()
    return [Neighbour(r[0], float(r[1])) for r in rows]


@dataclass
class _Matrix:
    stamp: tuple[object, ...]
    ids: list[uuid.UUID]
    vectors: npt.NDArray[np.float32]


_cache: dict[tuple[str, str], _Matrix] = {}
_lock = threading.Lock()


def matrix(s: Session, model: str) -> _Matrix:
    """All current vectors of `model` (cached until they change)."""
    current = (
        select(Embedding)
        .join(Analysis, Analysis.id == Embedding.analysis_id)
        .where(Embedding.model == model, Analysis.is_current)
    )
    stamp_row = s.execute(
        select(func.count(), func.max(Analysis.created_at), func.max(Analysis.finished_at))
        .select_from(Embedding)
        .join(Analysis, Analysis.id == Embedding.analysis_id)
        .where(Embedding.model == model, Analysis.is_current)
    ).one()
    stamp = tuple(stamp_row)
    key = (str(s.get_bind().engine.url), model)
    with _lock:
        hit = _cache.get(key)
        if hit is not None and hit.stamp == stamp:
            return hit
    ids: list[uuid.UUID] = []
    rows: list[list[float]] = []
    for e in s.scalars(current):
        ids.append(e.asset_id)
        rows.append(e.vector)
    vectors = np.asarray(rows, dtype=np.float32) if rows else np.zeros((0, 0), np.float32)
    m = _Matrix(stamp, ids, vectors)
    with _lock:
        _cache[key] = m
    return m


def _nearest_numpy(s: Session, model: str, q: npt.NDArray[np.float32], k: int) -> list[Neighbour]:
    m = matrix(s, model)
    if not m.ids or m.vectors.shape[1] != q.shape[0]:
        return []
    scores = m.vectors @ q
    top = np.argsort(-scores)[:k]
    return [Neighbour(m.ids[i], float(scores[i])) for i in top]
