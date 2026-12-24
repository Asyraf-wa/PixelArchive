import re
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from pixelarchive.config import Settings
from pixelarchive.db.models import Collection, CompressionMode, Setting
from pixelarchive.i18n import N_
from pixelarchive.ids import uuid7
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
    remove_originals: bool = True,
    quality_threshold: float | None = None,
    description: str | None = None,
    max_edge: int | None = None,
) -> Collection:
    check_size(mode, max_edge)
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
        max_edge=max_edge,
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
            "max_edge": max_edge,
        },
    )
    return c


def get_collection(session: Session, slug: str) -> Collection:
    c = session.scalar(select(Collection).where(Collection.slug == slug))
    if c is None:
        raise LookupError(f"no collection {slug!r}")
    return c


# ---------- policy ----------

DEFAULT_KEY = "compression.default"  # in the settings table
LOSSY = (CompressionMode.BALANCED, CompressionMode.AGGRESSIVE)
# Longest side a collection may shrink photos to (ADR 0018). 2048 matches the viewing copy.
MAX_EDGES = (4000, 3000, 2048)


def deletes_pixels(mode: str, remove_originals: bool) -> bool:
    """A lossy mode (with or without a size limit) that also removes originals: the photo's
    original pixels are gone for good once the trash is purged. People must confirm this."""
    return remove_originals and CompressionMode(mode) in LOSSY


def check_size(mode: str, max_edge: int | None) -> None:
    if max_edge is None:
        return
    if max_edge not in MAX_EDGES:
        raise ValueError(N_("Choose one of the sizes offered."))
    if CompressionMode(mode) not in LOSSY:
        # A shrunk photo saved losslessly is often bigger than the original JPEG.
        raise ValueError(N_("A maximum size needs the balanced or aggressive mode."))


def shrinks(mode: str, remove_originals: bool, max_edge: int | None) -> bool:
    """Full-size pixels are deleted for good once the trash is purged."""
    return deletes_pixels(mode, remove_originals) and max_edge is not None


@dataclass(frozen=True)
class DefaultPolicy:
    """What happens to photos in no collection (ADR 0023). Has the fields of a Collection that
    make up its policy, so both can be used alike; `id` is None like their collection_id."""

    compression_mode: str = CompressionMode.ARCHIVAL
    remove_originals: bool = True
    quality_threshold: float | None = None
    max_edge: int | None = None
    id: None = None
    name: str = ""
    description: str | None = None


Policy = Collection | DefaultPolicy


def default_policy(s: Session, settings: Settings) -> DefaultPolicy:
    """Set on the Storage page; until then archival, with `compression.remove_originals`."""
    row = s.get(Setting, DEFAULT_KEY)
    if row is None:
        return DefaultPolicy(remove_originals=settings.compression.remove_originals)
    v = row.value
    return DefaultPolicy(
        compression_mode=CompressionMode(v["mode"]),
        remove_originals=bool(v["remove_originals"]),
        quality_threshold=v.get("quality_threshold"),
        max_edge=v.get("max_edge"),
    )


def policy_for(s: Session, settings: Settings, collection_id: uuid.UUID | None) -> Policy:
    c = s.get(Collection, collection_id) if collection_id else None
    return c or default_policy(s, settings)


def set_default_policy(
    s: Session,
    settings: Settings,
    *,
    mode: str,
    remove_originals: bool,
    quality_threshold: float | None,
    max_edge: int | None,
    confirmed: bool,
    actor: str,
) -> bool:
    """Change the policy of photos in no collection. Returns whether anything changed."""
    old = default_policy(s, settings)
    try:
        new_mode = CompressionMode(mode)
    except ValueError as e:
        raise ValueError(N_("Choose a compression mode.")) from e
    _check_threshold(quality_threshold)
    _check_change(old, new_mode, remove_originals, max_edge, confirmed)
    new = DefaultPolicy(
        compression_mode=new_mode,
        remove_originals=remove_originals,
        quality_threshold=quality_threshold if new_mode in LOSSY else None,
        max_edge=max_edge,
    )
    if new == old:
        return False
    value = {k: v for k, v in _policy(new).items() if k != "name"}
    row = s.get(Setting, DEFAULT_KEY)
    if row is None:
        s.add(Setting(key=DEFAULT_KEY, value=value))
    else:
        row.value = value
    audit.record(
        s,
        actor=actor,
        action="storage.default",
        entity="setting",
        entity_id=DEFAULT_KEY,
        before=_policy(old),
        after=_policy(new),
    )
    return True


def _check_threshold(value: float | None) -> None:
    if value is not None and not 0 <= value <= 100:
        raise ValueError(N_("The quality bar is a score from 0 to 100."))


def _check_change(
    old: Policy, mode: str, remove_originals: bool, max_edge: int | None, confirmed: bool
) -> None:
    """A change that lets original pixels be deleted for good must be confirmed."""
    check_size(mode, max_edge)
    was_lossy = deletes_pixels(old.compression_mode, old.remove_originals)
    newly_lossy = deletes_pixels(mode, remove_originals) and not was_lossy
    smaller = max_edge is not None and (old.max_edge is None or max_edge < old.max_edge)
    newly_shrinks = shrinks(mode, remove_originals, max_edge) and (smaller or not was_lossy)
    if (newly_lossy or newly_shrinks) and not confirmed:
        raise ValueError(N_("Confirm that originals in this collection may be deleted for good."))


def update_policy(
    s: Session,
    c: Collection,
    *,
    name: str,
    description: str | None,
    mode: str,
    remove_originals: bool,
    quality_threshold: float | None,
    confirmed: bool,
    actor: str,
    max_edge: int | None = None,
) -> bool:
    """Change a collection's name and compression policy. Returns whether the policy (mode,
    originals, threshold) changed, so callers can offer to apply it to photos already here."""
    clean = " ".join(name.split())[:200]
    if not clean:
        raise ValueError(N_("Give the collection a name."))
    try:
        new_mode = CompressionMode(mode)
    except ValueError as e:
        raise ValueError(N_("Choose a compression mode.")) from e
    _check_threshold(quality_threshold)
    _check_change(c, new_mode, remove_originals, max_edge, confirmed)
    before = _policy(c)
    c.name, c.description = clean, (description or "").strip()[:2000] or None
    c.compression_mode, c.remove_originals = new_mode, remove_originals
    c.quality_threshold = quality_threshold if new_mode in LOSSY else None
    c.max_edge = max_edge
    after = _policy(c)
    audit.record(
        s,
        actor=actor,
        action="collection.update",
        entity="collection",
        entity_id=c.id,
        before=before,
        after=after,
    )
    return {k: v for k, v in before.items() if k != "name"} != {
        k: v for k, v in after.items() if k != "name"
    }


def _policy(c: Policy) -> dict[str, object]:
    return {
        "name": c.name,
        "mode": str(c.compression_mode),
        "remove_originals": c.remove_originals,
        "quality_threshold": c.quality_threshold,
        "max_edge": c.max_edge,
    }


def apply_policy(s: Session, c: Collection | None, *, actor: str) -> int:
    """Queue compression for every photo in the collection (None: photos in no collection) so
    they follow its policy now: recompressed if the mode changed, and originals the policy
    lets go moved to trash. Jobs skip photos already in line. Returns the number queued."""
    from pixelarchive.db.models import Asset, AssetStatus
    from pixelarchive.jobs import enqueue

    q = select(Asset.id).where(Asset.status == AssetStatus.READY)
    q = q.where(Asset.collection_id.is_(None) if c is None else Asset.collection_id == c.id)
    ids = list(s.scalars(q))
    run = uuid7()  # one key per request: an earlier, finished request must not swallow it
    for asset_id in ids:
        enqueue(
            s,
            "asset.compress",
            {"asset_id": str(asset_id)},
            dedupe_key=f"{asset_id}:policy:{run}",
        )
    audit.record(
        s,
        actor=actor,
        action="collection.apply",
        entity="collection",
        entity_id=c.id if c else None,
        after={"photos": len(ids)},
    )
    return len(ids)


def move_assets(
    s: Session,
    asset_ids: Iterable[uuid.UUID],
    target: Collection | None,
    *,
    settings: Settings,
    confirmed: bool,
    actor: str,
) -> int:
    """Move photos to another collection (None: no collection) so its compression policy
    applies to them: each is queued for compression again. A policy that removes originals
    after a lossy encode must be confirmed. Returns how many photos moved."""
    from pixelarchive.db.models import Asset, AssetStatus
    from pixelarchive.jobs import enqueue
    from pixelarchive.services.search import docs as search_docs

    policy = target or default_policy(s, settings)
    if deletes_pixels(policy.compression_mode, policy.remove_originals) and not confirmed:
        raise ValueError(N_("Confirm that originals of the moved photos may be deleted for good."))
    new_id = target.id if target else None
    run = uuid7()  # one key per request, like apply_policy
    moved: list[uuid.UUID] = []
    for asset in s.scalars(select(Asset).where(Asset.id.in_(list(asset_ids)))):
        if asset.collection_id == new_id:
            continue
        before = asset.collection_id
        asset.collection_id = new_id
        audit.record(
            s,
            actor=actor,
            action="asset.collection",
            entity="asset",
            entity_id=asset.id,
            before={"collection_id": str(before) if before else None},
            after={"collection_id": str(new_id) if new_id else None},
        )
        if asset.status == AssetStatus.READY:  # others get the new policy when processed
            enqueue(
                s,
                "asset.compress",
                {"asset_id": str(asset.id)},
                dedupe_key=f"{asset.id}:move:{run}",
            )
        moved.append(asset.id)
    if moved:
        search_docs.enqueue_refresh(s, moved)
    return len(moved)
