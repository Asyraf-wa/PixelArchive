import re
import unicodedata

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.db.models import Collection, CompressionMode
from pixelarchive.services import audit


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-") or "collection"


def create_collection(
    session: Session,
    name: str,
    *,
    actor: str,
    slug: str | None = None,
    mode: CompressionMode = CompressionMode.ARCHIVAL,
    remove_originals: bool = False,
    quality_threshold: float | None = None,
    description: str | None = None,
) -> Collection:
    slug = slug or slugify(name)
    if session.scalar(select(Collection).where(Collection.slug == slug)):
        raise ValueError(f"collection {slug!r} already exists")
    c = Collection(
        name=name,
        slug=slug,
        description=description,
        compression_mode=CompressionMode(mode),
        remove_originals=remove_originals,
        quality_threshold=quality_threshold,
    )
    session.add(c)
    session.flush()
    audit.record(
        session,
        actor=actor,
        action="collection.create",
        entity="collection",
        entity_id=c.id,
        after={
            "name": name,
            "slug": slug,
            "mode": c.compression_mode,
            "remove_originals": remove_originals,
        },
    )
    return c


def get_collection(session: Session, slug: str) -> Collection:
    c = session.scalar(select(Collection).where(Collection.slug == slug))
    if c is None:
        raise LookupError(f"no collection {slug!r}")
    return c
