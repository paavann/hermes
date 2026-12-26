from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from geoalchemy2.functions import ST_X, ST_Y
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from sqlalchemy import Uuid, and_, column, func, or_, select, true, values
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from hermes_db.enums import (
    EventRelationshipType,
    EventStatus,
    ImpactLevel,
    SelectionTier,
)
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_member import EventMember
from hermes_db.models.events.event_relationship import EventRelationship
from hermes_db.utils.datetime import ensure_utc


RelationshipDirection = Literal["OUTGOING", "INCOMING"]


class RelationshipAnchorEvent(BaseModel):
    """Snapshot of an active event evaluated for pairwise relationships."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: uuid.UUID
    ai_headline: str
    ai_summary: str | None = None
    category: str
    country_code: str | None = None
    location_name: str | None = None
    event_time: datetime | None = None
    latest_published_at: datetime | None = None
    first_reported_at: datetime
    member_hash: str | None = None
    version: int
    embedding_model: str | None = None
    entities: frozenset[str] = frozenset()
    actors: tuple[dict[str, object], ...] = ()
    actor_keys: frozenset[str] = frozenset()

    @field_validator(
        "event_time",
        "latest_published_at",
        "first_reported_at",
        mode="after",
    )
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @field_validator("actors", mode="before")
    @classmethod
    def _coerce_actors(cls, value: object) -> object:
        if not isinstance(value, (list, tuple)):
            return ()
        return tuple(dict(item) for item in value if isinstance(item, dict))

    @model_validator(mode="after")
    def _derive_actor_keys(self) -> RelationshipAnchorEvent:
        if not self.actor_keys and self.actors:
            keys = frozenset(
                " ".join(name.strip().casefold().split())
                for item in self.actors
                if isinstance((name := item.get("name")), str) and name.strip()
            )
            object.__setattr__(self, "actor_keys", keys)
        return self


@dataclass(frozen=True, slots=True)
class RelationshipWrite:
    """Validated edge payload for bulk relationship persistence."""

    source_event_id: uuid.UUID
    target_event_id: uuid.UUID
    relationship_type: EventRelationshipType
    confidence: float
    rationale: str
    pair_hash: str


@dataclass(frozen=True, slots=True)
class RelationshipMergeEvent:
    """Live Event fields required for relationship-stage incident merging."""

    id: uuid.UUID
    status: EventStatus
    merged_into_id: uuid.UUID | None
    selection_tier: SelectionTier
    thread_id: uuid.UUID | None
    article_count: int
    importance_score: float
    first_reported_at: datetime
    impact_level: ImpactLevel
    event_time: datetime | None


@dataclass(frozen=True, slots=True)
class EventRelationshipView:
    """Connected counterpart details projected for a single event."""

    id: uuid.UUID
    relationship_type: EventRelationshipType
    direction: RelationshipDirection
    confidence: float
    rationale: str
    related_event_id: uuid.UUID
    related_headline: str
    related_category: str
    related_category_color: str
    related_location_name: str | None
    related_latitude: float | None
    related_longitude: float | None
    related_importance_score: float
    related_event_time: datetime | None


@dataclass(frozen=True, slots=True)
class MapRelationshipView:
    """Pairwise relationship edge with projected coordinates for both endpoints."""

    id: uuid.UUID
    source_event_id: uuid.UUID
    target_event_id: uuid.UUID
    source_headline: str
    source_category: str
    source_category_color: str
    source_location_name: str | None
    source_country_code: str | None
    source_latitude: float
    source_longitude: float
    target_headline: str
    target_category: str
    target_category_color: str
    target_location_name: str | None
    target_country_code: str | None
    target_latitude: float
    target_longitude: float
    relationship_type: EventRelationshipType
    confidence: float
    rationale: str


def canonical_pair_key(
    left_id: uuid.UUID, right_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    """Order two event IDs deterministically for undirected pair lookup."""
    return (left_id, right_id) if left_id <= right_id else (right_id, left_id)


def _extract_entity_names(raw_entities: object) -> set[str]:
    if not isinstance(raw_entities, (list, tuple)):
        return set()
    names: set[str] = set()
    for entity in raw_entities:
        if not isinstance(entity, dict):
            continue
        name = entity.get("name")
        if isinstance(name, str) and name.strip():
            names.add(" ".join(name.strip().casefold().split()))
    return names


async def _event_entities(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, frozenset[str]]:
    if not event_ids:
        return {}
    latest_label = (
        select(ArticleLabel.entities)
        .where(ArticleLabel.article_id == EventMember.article_id)
        .order_by(ArticleLabel.created_at.desc())
        .limit(1)
        .correlate(EventMember)
        .lateral("latest_label")
    )
    stmt = (
        select(
            EventMember.event_id,
            latest_label.c.entities,
        )
        .select_from(EventMember)
        .join(latest_label, true())
        .where(EventMember.event_id.in_(event_ids))
    )
    rows = (await session.execute(stmt)).all()
    grouped: dict[uuid.UUID, set[str]] = {}
    for row in rows:
        names = _extract_entity_names(row.entities)
        if names:
            grouped.setdefault(row.event_id, set()).update(names)
    return {event_id: frozenset(names) for event_id, names in grouped.items()}


def _anchor_select():
    return select(
        Event.id,
        Event.ai_headline,
        Event.ai_summary,
        Event.category,
        Event.country_code,
        Event.location_name,
        Event.event_time,
        Event.latest_published_at,
        Event.first_reported_at,
        Event.member_hash,
        Event.version,
        Event.embedding_model,
        Event.actors,
    )


async def _hydrate_anchors(
    session: AsyncSession,
    rows: Sequence[object],
) -> list[RelationshipAnchorEvent]:
    if not rows:
        return []
    bases = [RelationshipAnchorEvent.model_validate(row) for row in rows]
    entities_by_event = await _event_entities(session, [base.id for base in bases])
    return [
        base.model_copy(update={"entities": entities})
        if (entities := entities_by_event.get(base.id))
        else base
        for base in bases
    ]


async def recent_anchor_events(
    session: AsyncSession,
    *,
    since: datetime,
    limit: int = 100,
) -> list[RelationshipAnchorEvent]:
    """Load recently updated non-DROP active events for relationship discovery."""
    moment = ensure_utc(since)
    stmt = (
        _anchor_select()
        .where(Event.status == EventStatus.ACTIVE)
        .where(Event.merged_into_id.is_(None))
        .where(Event.selection_tier != SelectionTier.DROP)
        .where(
            func.coalesce(
                Event.event_time,
                Event.latest_published_at,
                Event.first_reported_at,
            )
            >= moment
        )
        .order_by(Event.last_updated_at.desc(), Event.importance_score.desc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return await _hydrate_anchors(session, rows)


async def batch_neighbor_candidates(
    session: AsyncSession,
    anchors: Sequence[RelationshipAnchorEvent],
    *,
    since: datetime,
    min_embedding_sim: float = 0.62,
    limit_per_event: int = 8,
) -> tuple[
    list[tuple[uuid.UUID, uuid.UUID, float]],
    dict[uuid.UUID, RelationshipAnchorEvent],
]:
    """Recall vector-similar neighbor events for all anchors via a single LATERAL query."""
    eligible_anchors = [a for a in anchors if a.embedding_model is not None]
    if not eligible_anchors:
        return [], {}

    moment = ensure_utc(since)
    max_distance = max(0.0, 1.0 - min_embedding_sim)
    anchor_ev = aliased(Event, name="anchor_ev")
    cand_ev = aliased(Event, name="cand_ev")

    distance = cand_ev.embedding.cosine_distance(anchor_ev.embedding)
    similarity = (1.0 - distance).label("similarity")

    lateral_neighbors = (
        select(
            cand_ev.id.label("neighbor_id"),
            similarity,
        )
        .select_from(cand_ev)
        .where(cand_ev.id != anchor_ev.id)
        .where(cand_ev.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
        .where(cand_ev.merged_into_id.is_(None))
        .where(cand_ev.selection_tier != SelectionTier.DROP)
        .where(cand_ev.embedding.is_not(None))
        .where(cand_ev.embedding_model == anchor_ev.embedding_model)
        .where(
            func.coalesce(
                cand_ev.event_time,
                cand_ev.latest_published_at,
                cand_ev.first_reported_at,
            )
            >= moment
        )
        .where(distance <= max_distance)
        .order_by(distance)
        .limit(limit_per_event)
        .correlate(anchor_ev)
        .lateral("neighbors")
    )

    stmt = (
        select(
            anchor_ev.id.label("anchor_id"),
            lateral_neighbors.c.neighbor_id,
            lateral_neighbors.c.similarity,
        )
        .select_from(anchor_ev)
        .join(lateral_neighbors, true())
        .where(anchor_ev.id.in_([a.id for a in eligible_anchors]))
        .where(anchor_ev.embedding.is_not(None))
        .where(anchor_ev.embedding_model.is_not(None))
    )
    rows = (await session.execute(stmt)).all()
    pairs: list[tuple[uuid.UUID, uuid.UUID, float]] = [
        (row.anchor_id, row.neighbor_id, float(row.similarity))
        for row in rows
        if row.similarity is not None
    ]

    known_ids = {anchor.id for anchor in anchors}
    missing_ids = sorted(
        {neighbor_id for _, neighbor_id, _ in pairs if neighbor_id not in known_ids},
        key=str,
    )
    extra_by_id: dict[uuid.UUID, RelationshipAnchorEvent] = {}
    if missing_ids:
        extra_stmt = _anchor_select().where(Event.id.in_(missing_ids))
        extra_rows = (await session.execute(extra_stmt)).all()
        for extra in await _hydrate_anchors(session, extra_rows):
            extra_by_id[extra.id] = extra
    return pairs, extra_by_id


async def pair_cosine_similarities(
    session: AsyncSession,
    pair_keys: Sequence[tuple[uuid.UUID, uuid.UUID]],
) -> dict[tuple[uuid.UUID, uuid.UUID], float]:
    if not pair_keys:
        return {}
    unique_pairs = list(dict.fromkeys(pair_keys))
    pairs_tbl = (
        values(
            column("left_id", Uuid),
            column("right_id", Uuid),
            name="pair_keys",
        )
        .data(unique_pairs)
        .alias("pair_keys")
    )
    left_ev = aliased(Event, name="left_ev")
    right_ev = aliased(Event, name="right_ev")
    similarity = (
        1.0 - left_ev.embedding.cosine_distance(right_ev.embedding)
    ).label("similarity")

    stmt = (
        select(
            pairs_tbl.c.left_id,
            pairs_tbl.c.right_id,
            similarity,
        )
        .select_from(pairs_tbl)
        .join(left_ev, left_ev.id == pairs_tbl.c.left_id)
        .join(right_ev, right_ev.id == pairs_tbl.c.right_id)
        .where(left_ev.embedding.is_not(None))
        .where(right_ev.embedding.is_not(None))
        .where(left_ev.embedding_model.is_not(None))
        .where(left_ev.embedding_model == right_ev.embedding_model)
    )
    rows = (await session.execute(stmt)).all()
    return {
        (row.left_id, row.right_id): float(row.similarity)
        for row in rows
        if row.similarity is not None
    }


async def existing_pair_hashes(
    session: AsyncSession,
    pair_keys: Sequence[tuple[uuid.UUID, uuid.UUID]],
) -> dict[tuple[uuid.UUID, uuid.UUID], str]:
    """Load persisted pair_hash values for candidate event pairs."""
    if not pair_keys:
        return {}
    target_keys = {canonical_pair_key(left, right) for left, right in pair_keys}
    all_ids = sorted({event_id for pair in target_keys for event_id in pair})
    stmt = (
        select(
            EventRelationship.source_event_id,
            EventRelationship.target_event_id,
            EventRelationship.pair_hash,
        )
        .where(EventRelationship.source_event_id.in_(all_ids))
        .where(EventRelationship.target_event_id.in_(all_ids))
    )
    rows = (await session.execute(stmt)).all()
    hashes: dict[tuple[uuid.UUID, uuid.UUID], str] = {}
    for source_id, target_id, pair_hash in rows:
        key = canonical_pair_key(source_id, target_id)
        if key in target_keys:
            hashes[key] = pair_hash
    return hashes


def _clean_relationship_fields(
    confidence: float,
    rationale: str,
) -> tuple[float, str]:
    return (
        max(0.0, min(1.0, float(confidence))),
        " ".join(rationale.split())[:300],
    )


async def upsert_relationship(
    session: AsyncSession,
    *,
    source_event_id: uuid.UUID,
    target_event_id: uuid.UUID,
    relationship_type: EventRelationshipType,
    confidence: float,
    rationale: str,
    pair_hash: str,
) -> EventRelationship:
    """Create or update a directed relationship between two distinct events."""
    if source_event_id == target_event_id:
        raise ValueError("source_event_id and target_event_id must be distinct.")

    clamped_confidence, cleaned_rationale = _clean_relationship_fields(
        confidence,
        rationale,
    )

    stmt = select(EventRelationship).where(
        or_(
            and_(
                EventRelationship.source_event_id == source_event_id,
                EventRelationship.target_event_id == target_event_id,
            ),
            and_(
                EventRelationship.source_event_id == target_event_id,
                EventRelationship.target_event_id == source_event_id,
            ),
        )
    )
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing is not None:
        existing.source_event_id = source_event_id
        existing.target_event_id = target_event_id
        existing.relationship_type = relationship_type
        existing.confidence = clamped_confidence
        existing.rationale = cleaned_rationale
        existing.pair_hash = pair_hash
        existing.updated_at = datetime.now(UTC)
        await session.flush()
        return existing

    relationship = EventRelationship(
        source_event_id=source_event_id,
        target_event_id=target_event_id,
        relationship_type=relationship_type,
        confidence=clamped_confidence,
        rationale=cleaned_rationale,
        pair_hash=pair_hash,
    )
    session.add(relationship)
    await session.flush()
    return relationship


async def upsert_relationships(
    session: AsyncSession,
    entries: Sequence[RelationshipWrite],
    *,
    now: datetime | None = None,
) -> None:
    """Bulk-upsert directed event relationships on the unordered pair key."""
    if not entries:
        return
    moment = ensure_utc(now) if now is not None else datetime.now(UTC)
    deduped: dict[tuple[uuid.UUID, uuid.UUID], dict[str, object]] = {}
    for entry in entries:
        if entry.source_event_id == entry.target_event_id:
            raise ValueError("source_event_id and target_event_id must be distinct.")
        confidence, rationale = _clean_relationship_fields(
            entry.confidence,
            entry.rationale,
        )
        key = canonical_pair_key(entry.source_event_id, entry.target_event_id)
        deduped[key] = {
            "id": uuid.uuid4(),
            "source_event_id": entry.source_event_id,
            "target_event_id": entry.target_event_id,
            "relationship_type": entry.relationship_type,
            "confidence": confidence,
            "rationale": rationale,
            "pair_hash": entry.pair_hash,
        }

    stmt = pg_insert(EventRelationship).values(list(deduped.values()))
    stmt = stmt.on_conflict_do_update(
        index_elements=[
            func.least(
                EventRelationship.source_event_id,
                EventRelationship.target_event_id,
            ),
            func.greatest(
                EventRelationship.source_event_id,
                EventRelationship.target_event_id,
            ),
        ],
        set_={
            "source_event_id": stmt.excluded.source_event_id,
            "target_event_id": stmt.excluded.target_event_id,
            "relationship_type": stmt.excluded.relationship_type,
            "confidence": stmt.excluded.confidence,
            "rationale": stmt.excluded.rationale,
            "pair_hash": stmt.excluded.pair_hash,
            "updated_at": moment,
        },
    )
    await session.execute(stmt)


async def live_merge_events(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, RelationshipMergeEvent]:
    """Load live guard and survivor-selection columns for merge candidates."""
    unique_ids = list(dict.fromkeys(event_ids))
    if not unique_ids:
        return {}
    stmt = select(
        Event.id,
        Event.status,
        Event.merged_into_id,
        Event.selection_tier,
        Event.thread_id,
        Event.article_count,
        Event.importance_score,
        Event.first_reported_at,
        Event.impact_level,
        Event.event_time,
    ).where(Event.id.in_(unique_ids))
    rows = (await session.execute(stmt)).all()
    return {
        row.id: RelationshipMergeEvent(
            id=row.id,
            status=row.status,
            merged_into_id=row.merged_into_id,
            selection_tier=row.selection_tier,
            thread_id=row.thread_id,
            article_count=row.article_count,
            importance_score=float(row.importance_score),
            first_reported_at=ensure_utc(row.first_reported_at),
            impact_level=row.impact_level,
            event_time=(
                ensure_utc(row.event_time) if row.event_time is not None else None
            ),
        )
        for row in rows
    }


async def relationships_for_event(
    session: AsyncSession,
    event_id: uuid.UUID,
) -> list[EventRelationshipView]:
    """Load incoming and outgoing relationship views for one event."""
    source_ev = aliased(Event)
    target_ev = aliased(Event)
    stmt = (
        select(
            EventRelationship.id,
            EventRelationship.source_event_id,
            EventRelationship.target_event_id,
            EventRelationship.relationship_type,
            EventRelationship.confidence,
            EventRelationship.rationale,
            source_ev.ai_headline.label("src_headline"),
            source_ev.category.label("src_category"),
            source_ev.category_color.label("src_color"),
            source_ev.location_name.label("src_location"),
            ST_Y(source_ev.location).label("src_lat"),
            ST_X(source_ev.location).label("src_lng"),
            source_ev.importance_score.label("src_score"),
            source_ev.event_time.label("src_time"),
            target_ev.ai_headline.label("tgt_headline"),
            target_ev.category.label("tgt_category"),
            target_ev.category_color.label("tgt_color"),
            target_ev.location_name.label("tgt_location"),
            ST_Y(target_ev.location).label("tgt_lat"),
            ST_X(target_ev.location).label("tgt_lng"),
            target_ev.importance_score.label("tgt_score"),
            target_ev.event_time.label("tgt_time"),
        )
        .join(source_ev, source_ev.id == EventRelationship.source_event_id)
        .join(target_ev, target_ev.id == EventRelationship.target_event_id)
        .where(
            or_(
                EventRelationship.source_event_id == event_id,
                EventRelationship.target_event_id == event_id,
            )
        )
        .where(source_ev.merged_into_id.is_(None))
        .where(target_ev.merged_into_id.is_(None))
        .where(source_ev.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
        .where(target_ev.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
        .where(source_ev.selection_tier != SelectionTier.DROP)
        .where(target_ev.selection_tier != SelectionTier.DROP)
        .order_by(EventRelationship.confidence.desc())
    )
    rows = (await session.execute(stmt)).all()
    views: list[EventRelationshipView] = []
    for row in rows:
        is_outgoing = row.source_event_id == event_id
        direction: RelationshipDirection = "OUTGOING" if is_outgoing else "INCOMING"
        related_id = row.target_event_id if is_outgoing else row.source_event_id
        related_headline = row.tgt_headline if is_outgoing else row.src_headline
        related_category = row.tgt_category if is_outgoing else row.src_category
        related_color = row.tgt_color if is_outgoing else row.src_color
        related_location = row.tgt_location if is_outgoing else row.src_location
        related_lat = row.tgt_lat if is_outgoing else row.src_lat
        related_lng = row.tgt_lng if is_outgoing else row.src_lng
        related_score = row.tgt_score if is_outgoing else row.src_score
        related_time = row.tgt_time if is_outgoing else row.src_time
        views.append(
            EventRelationshipView(
                id=row.id,
                relationship_type=EventRelationshipType(row.relationship_type),
                direction=direction,
                confidence=float(row.confidence),
                rationale=row.rationale,
                related_event_id=related_id,
                related_headline=related_headline,
                related_category=related_category,
                related_category_color=related_color,
                related_location_name=related_location,
                related_latitude=(
                    float(related_lat) if related_lat is not None else None
                ),
                related_longitude=(
                    float(related_lng) if related_lng is not None else None
                ),
                related_importance_score=float(related_score),
                related_event_time=(
                    ensure_utc(related_time) if related_time is not None else None
                ),
            )
        )
    views.sort(
        key=lambda item: (item.confidence, item.related_importance_score),
        reverse=True,
    )
    return views


async def relationships_for_event_ids(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
    *,
    limit: int = 400,
    require_both: bool = False,
) -> list[MapRelationshipView]:
    """Load projected map relationship edges touching the given event IDs."""
    if not event_ids:
        return []
    source_ev = aliased(Event)
    target_ev = aliased(Event)
    endpoint_filter = (
        and_(
            EventRelationship.source_event_id.in_(event_ids),
            EventRelationship.target_event_id.in_(event_ids),
        )
        if require_both
        else or_(
            EventRelationship.source_event_id.in_(event_ids),
            EventRelationship.target_event_id.in_(event_ids),
        )
    )
    stmt = (
        select(
            EventRelationship.id,
            EventRelationship.source_event_id,
            EventRelationship.target_event_id,
            EventRelationship.relationship_type,
            EventRelationship.confidence,
            EventRelationship.rationale,
            source_ev.ai_headline.label("src_headline"),
            source_ev.category.label("src_category"),
            source_ev.category_color.label("src_color"),
            source_ev.location_name.label("src_location"),
            source_ev.country_code.label("src_country"),
            ST_Y(source_ev.location).label("src_lat"),
            ST_X(source_ev.location).label("src_lng"),
            target_ev.ai_headline.label("tgt_headline"),
            target_ev.category.label("tgt_category"),
            target_ev.category_color.label("tgt_color"),
            target_ev.location_name.label("tgt_location"),
            target_ev.country_code.label("tgt_country"),
            ST_Y(target_ev.location).label("tgt_lat"),
            ST_X(target_ev.location).label("tgt_lng"),
        )
        .join(source_ev, source_ev.id == EventRelationship.source_event_id)
        .join(target_ev, target_ev.id == EventRelationship.target_event_id)
        .where(endpoint_filter)
        .where(source_ev.merged_into_id.is_(None))
        .where(target_ev.merged_into_id.is_(None))
        .where(source_ev.status == EventStatus.ACTIVE)
        .where(target_ev.status == EventStatus.ACTIVE)
        .where(source_ev.selection_tier != SelectionTier.DROP)
        .where(target_ev.selection_tier != SelectionTier.DROP)
        .where(source_ev.location.is_not(None))
        .where(target_ev.location.is_not(None))
        .order_by(EventRelationship.confidence.desc())
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()
    return [
        MapRelationshipView(
            id=row.id,
            source_event_id=row.source_event_id,
            target_event_id=row.target_event_id,
            source_headline=row.src_headline,
            source_category=row.src_category,
            source_category_color=row.src_color,
            source_location_name=row.src_location,
            source_country_code=row.src_country,
            source_latitude=float(row.src_lat),
            source_longitude=float(row.src_lng),
            target_headline=row.tgt_headline,
            target_category=row.tgt_category,
            target_category_color=row.tgt_color,
            target_location_name=row.tgt_location,
            target_country_code=row.tgt_country,
            target_latitude=float(row.tgt_lat),
            target_longitude=float(row.tgt_lng),
            relationship_type=EventRelationshipType(row.relationship_type),
            confidence=float(row.confidence),
            rationale=row.rationale,
        )
        for row in rows
        if row.src_lat is not None
        and row.src_lng is not None
        and row.tgt_lat is not None
        and row.tgt_lng is not None
    ]


async def counts_for_events(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, int]:
    """Count active non-DROP relationship edges incident on each event."""
    if not event_ids:
        return {}
    target_ids = set(event_ids)
    source_ev = aliased(Event)
    target_ev = aliased(Event)
    stmt = (
        select(
            EventRelationship.source_event_id,
            EventRelationship.target_event_id,
        )
        .join(source_ev, source_ev.id == EventRelationship.source_event_id)
        .join(target_ev, target_ev.id == EventRelationship.target_event_id)
        .where(
            or_(
                EventRelationship.source_event_id.in_(event_ids),
                EventRelationship.target_event_id.in_(event_ids),
            )
        )
        .where(source_ev.merged_into_id.is_(None))
        .where(target_ev.merged_into_id.is_(None))
        .where(source_ev.status == EventStatus.ACTIVE)
        .where(target_ev.status == EventStatus.ACTIVE)
        .where(source_ev.selection_tier != SelectionTier.DROP)
        .where(target_ev.selection_tier != SelectionTier.DROP)
    )
    counts: dict[uuid.UUID, int] = {event_id: 0 for event_id in target_ids}
    for source_id, target_id in (await session.execute(stmt)).all():
        if source_id in counts:
            counts[source_id] += 1
        if target_id in counts:
            counts[target_id] += 1
    return counts
