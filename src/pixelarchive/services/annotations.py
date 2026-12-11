"""Captions, tags and objects of an asset: what AI found and what people wrote.

AI rows belong to an analysis run and count only while that run is current. People's edits are
separate rows (`source = 'human'`, locked) that win over AI output and are never touched by
analyzers (AGENTS.md rules 3 and 4). Removing an AI tag adds a human "rejected" row instead of
changing AI output.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from pixelarchive.analysis import labels
from pixelarchive.db.models import Analysis, Asset, Caption, Detection, OcrBlock, Source, Tag
from pixelarchive.i18n import N_
from pixelarchive.services import audit, webhooks
from pixelarchive.services.search import docs as search_docs

KINDS = ("short", "detailed")
MAX_CAPTION = 2000
MAX_TAG = 100


@dataclass(frozen=True)
class ShownCaption:
    kind: str
    lang: str
    text: str
    source: str
    model: str | None  # AI model id; None for people
    by: str | None  # who wrote it; None for AI
    original: str | None = None  # the English caption a machine translation came from


@dataclass(frozen=True)
class ShownTag:
    name: str  # stored name, used to remove it
    label: str  # shown in the reader's language
    source: str
    confidence: float | None
    model: str | None


@dataclass(frozen=True)
class ShownBox:
    label: str
    x: float  # percentages of the image, for CSS
    y: float
    w: float
    h: float
    confidence: float
    sensitive: str = ""  # OCR lines: the kind of ID number in it (services/sensitive.py)


@dataclass
class Annotations:
    captions: dict[str, ShownCaption] = field(default_factory=dict)  # by kind
    tags: list[ShownTag] = field(default_factory=list)
    boxes: list[ShownBox] = field(default_factory=list)
    text: list[ShownBox] = field(default_factory=list)  # lines read by OCR, top to bottom
    models: dict[str, str] = field(default_factory=dict)  # module -> model of the current run


def _current_runs(s: Session, asset_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Analysis]:
    ids = list(asset_ids)
    if not ids:
        return {}
    runs = s.scalars(select(Analysis).where(Analysis.asset_id.in_(ids), Analysis.is_current))
    return {r.id: r for r in runs}


def _pick_caption(rows: list[Caption], lang: str) -> Caption | None:
    """People's words first, then the reader's language, then English, then anything."""

    def rank(c: Caption) -> tuple[int, int, int]:
        return (
            0 if c.source == Source.HUMAN else 1,
            0 if c.lang == lang else 1 if c.lang == "en" else 2,
            -int(c.created_at.timestamp()),
        )

    return min(rows, key=rank) if rows else None


def _visible_captions(
    s: Session, asset_id: uuid.UUID, runs: dict[uuid.UUID, Analysis]
) -> list[Caption]:
    rows = s.scalars(select(Caption).where(Caption.asset_id == asset_id)).all()
    return [c for c in rows if c.analysis_id is None or c.analysis_id in runs]


def _visible_tags(
    s: Session, asset_id: uuid.UUID, runs: dict[uuid.UUID, Analysis]
) -> tuple[list[Tag], list[Tag]]:
    """(human tags, AI tags still shown), most confident first."""
    rows = s.scalars(select(Tag).where(Tag.asset_id == asset_id)).all()
    rejected = {t.name for t in rows if t.source == Source.HUMAN and t.rejected}
    human = sorted(
        (t for t in rows if t.source == Source.HUMAN and not t.rejected), key=lambda t: t.name
    )
    names = {t.name for t in human}
    ai: dict[str, Tag] = {}
    for t in rows:
        if t.analysis_id not in runs or t.name in rejected or t.name in names:
            continue
        if t.name not in ai or (t.confidence or 0) > (ai[t.name].confidence or 0):
            ai[t.name] = t
    return human, sorted(ai.values(), key=lambda t: -(t.confidence or 0))


def for_asset(s: Session, asset_id: uuid.UUID, lang: str) -> Annotations:
    runs = _current_runs(s, [asset_id])
    out = Annotations(models={r.module: r.model for r in runs.values()})
    captions = _visible_captions(s, asset_id, runs)
    for kind in KINDS:
        same_kind = [x for x in captions if x.kind == kind]
        c = _pick_caption(same_kind, lang)
        if c is not None:
            model = runs[c.analysis_id].model if c.analysis_id else None
            original = None
            if _machine_translated(c):
                source = next(
                    (x for x in same_kind if x.analysis_id == c.analysis_id and x.lang == "en"),
                    None,
                )
                original = source.text if source else None
            out.captions[kind] = ShownCaption(
                kind, c.lang, c.text, c.source, model, c.created_by, original
            )
    human, ai = _visible_tags(s, asset_id, runs)
    for t in human:
        out.tags.append(ShownTag(t.name, t.name, t.source, None, None))
    for t in ai:
        model = runs[t.analysis_id].model if t.analysis_id else None
        out.tags.append(
            ShownTag(t.name, labels.translate(t.name, lang), t.source, t.confidence, model)
        )
    rejected = {
        t.name for t in s.scalars(select(Tag).where(Tag.asset_id == asset_id, Tag.rejected))
    }
    dets = s.scalars(
        select(Detection)
        .where(Detection.asset_id == asset_id, Detection.analysis_id.in_(list(runs)))
        .order_by(Detection.confidence.desc())
    )
    for d in dets:
        if d.label.lower() in rejected:
            continue
        x, y, w, h = (round(v * 100, 2) for v in d.bbox)
        out.boxes.append(
            ShownBox(labels.translate(d.label.lower(), lang), x, y, w, h, d.confidence)
        )
    for block in _text_blocks(s, asset_id, runs):
        x, y, w, h = (round(v * 100, 2) for v in block.bbox)
        out.text.append(ShownBox(block.text, x, y, w, h, block.confidence, block.sensitive))
    return out


def _text_blocks(
    s: Session, asset_id: uuid.UUID, runs: dict[uuid.UUID, Analysis]
) -> list[OcrBlock]:
    rows = s.scalars(
        select(OcrBlock).where(OcrBlock.asset_id == asset_id, OcrBlock.analysis_id.in_(list(runs)))
    ).all()
    return sorted(rows, key=lambda b: (round(b.bbox[1], 2), b.bbox[0]))


def _machine_translated(c: Caption) -> bool:
    """AI captions are written in English; other languages are machine translations."""
    return c.source == Source.AI and c.lang != "en"


def search_fields(s: Session, asset: Asset) -> dict[str, str]:
    """Caption and tag words for the search text, in every language we know."""
    runs = _current_runs(s, [asset.id])
    fields: dict[str, str] = {}
    captions = _visible_captions(s, asset.id, runs)
    human_kinds = {c.kind for c in captions if c.source == Source.HUMAN}
    # Machine translations stay out of search: a wrong word ("kapal" for a cap) would match
    # searches it has nothing to do with. Malay queries still work through the embeddings.
    texts = [
        c.text
        for c in captions
        if c.source == Source.HUMAN or (c.kind not in human_kinds and not _machine_translated(c))
    ]
    if texts:
        fields["caption"] = " · ".join(dict.fromkeys(texts))
    human, ai = _visible_tags(s, asset.id, runs)
    words = [t.name for t in human] + [n for t in ai for n in labels.all_names(t.name)]
    if words:
        fields["tags"] = " · ".join(dict.fromkeys(words))
    lines = [b.text for b in _text_blocks(s, asset.id, runs)]
    if lines:
        fields["text"] = "\n".join(lines)[:20_000]
    return fields


def _clean_tag(name: str) -> str:
    tag = " ".join(name.split()).lower()
    if not tag:
        raise ValueError(N_("Type a tag."))
    if len(tag) > MAX_TAG:
        raise ValueError(N_("Tags can be at most 100 characters."))
    return tag


def set_caption(
    s: Session, asset_id: uuid.UUID, *, kind: str, lang: str, text: str, actor: str
) -> None:
    """Save a person's caption (locked). Empty text removes it, so the AI caption shows again."""
    if kind not in KINDS:
        raise ValueError(N_("Unknown caption kind."))
    text = text.strip()
    if len(text) > MAX_CAPTION:
        raise ValueError(N_("Captions can be at most 2000 characters."))
    old = s.scalars(
        select(Caption).where(
            Caption.asset_id == asset_id, Caption.kind == kind, Caption.source == Source.HUMAN
        )
    ).all()
    before = {"text": old[0].text} if old else None
    if before and before["text"] == text:
        return
    for c in old:
        s.delete(c)
    if text:
        s.add(
            Caption(
                asset_id=asset_id,
                lang=lang,
                kind=kind,
                text=text,
                source=Source.HUMAN,
                locked=True,
                created_by=actor,
            )
        )
    audit.record(
        s,
        actor=actor,
        action="caption.set" if text else "caption.clear",
        entity="asset",
        entity_id=asset_id,
        before=before,
        after={"kind": kind, "lang": lang, "text": text} if text else None,
    )
    webhooks.emit(s, "asset.annotated", {"asset_id": asset_id, "caption": kind, "text": text})
    search_docs.enqueue_refresh(s, [asset_id])


def add_tag(s: Session, asset_id: uuid.UUID, name: str, *, actor: str) -> bool:
    """Tag a photo by hand. Re-adding a removed AI tag brings it back. False when it was there."""
    tag = _clean_tag(name)
    rows = s.scalars(
        select(Tag).where(Tag.asset_id == asset_id, Tag.name == tag, Tag.source == Source.HUMAN)
    ).all()
    if any(not t.rejected for t in rows):
        return False
    for t in rows:  # a rejection of this name: drop it
        s.delete(t)
    s.add(
        Tag(
            asset_id=asset_id,
            name=tag,
            lang="",
            source=Source.HUMAN,
            locked=True,
            created_by=actor,
        )
    )
    audit.record(
        s, actor=actor, action="tag.add", entity="asset", entity_id=asset_id, after={"tag": tag}
    )
    webhooks.emit(s, "asset.annotated", {"asset_id": asset_id, "tag_added": tag})
    search_docs.enqueue_refresh(s, [asset_id])
    return True


def remove_tag(s: Session, asset_id: uuid.UUID, name: str, *, actor: str) -> bool:
    """Remove a tag. A person's tag is deleted; an AI tag is hidden by a rejection row."""
    tag = _clean_tag(name)
    mine = s.scalars(
        select(Tag.id).where(
            Tag.asset_id == asset_id,
            Tag.name == tag,
            Tag.source == Source.HUMAN,
            Tag.rejected.is_(False),
        )
    ).all()
    if mine:
        s.execute(delete(Tag).where(Tag.id.in_(mine)))
    removed = len(mine)
    runs = _current_runs(s, [asset_id])
    ai = s.scalar(
        select(Tag.id).where(
            Tag.asset_id == asset_id, Tag.name == tag, Tag.analysis_id.in_(list(runs))
        )
    )
    already = s.scalar(
        select(Tag.id).where(Tag.asset_id == asset_id, Tag.name == tag, Tag.rejected)
    )
    if ai is not None and already is None:
        s.add(
            Tag(
                asset_id=asset_id,
                name=tag,
                lang="",
                source=Source.HUMAN,
                locked=True,
                rejected=True,
                created_by=actor,
            )
        )
    elif not removed:
        return False
    audit.record(
        s, actor=actor, action="tag.remove", entity="asset", entity_id=asset_id, before={"tag": tag}
    )
    webhooks.emit(s, "asset.annotated", {"asset_id": asset_id, "tag_removed": tag})
    search_docs.enqueue_refresh(s, [asset_id])
    return True
