from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence, Set
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, cast

from geoalchemy2.functions import ST_X, ST_Y, ST_MakeEnvelope, ST_Within
from sqlalchemy import Float, Label, Select, and_, func, select, true, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement, SQLColumnExpression

from hermes_db.enums import (
    EventScope,
    EventStatus,
    ImpactLevel,
    SelectionTier,
    VerificationStatus,
)
from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_member import EventMember
from hermes_db.models.events.thread import Thread
from hermes_db.models.source import Source
from hermes_db.queries.events.membership import LabeledMember, latest_label_lateral
from hermes_db.queries.events.relationships import counts_for_events
from hermes_db.utils.datetime import ensure_utc


logger = logging.getLogger(__name__)


class EventOrder(StrEnum):
    RECENT = "RECENT"
    IMPORTANCE = "IMPORTANCE"


@dataclass(frozen=True, slots=True)
class EventSnapshot:
    """Immutable event snapshot omitting heavy embeddings and WKB geometry."""

    id: uuid.UUID
    category: str
    ai_headline: str
    ai_summary: str | None
    impact_level: ImpactLevel
    scope: EventScope
    importance_score: float
    has_location: bool
    location_name: str | None
    country_code: str | None
    locations: tuple[dict[str, object], ...] = ()
    actors: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class EventWithMembers:
    event: EventSnapshot
    members: tuple[LabeledMember, ...]


@dataclass(frozen=True, slots=True)
class EventState:
    """Compact event state row for tiering and priority evaluation."""

    id: uuid.UUID
    impact_level: ImpactLevel
    verification_status: VerificationStatus
    latest_published_at: datetime | None
    event_time: datetime | None
    selection_tier: SelectionTier


class MapEventRow(Protocol):
    Event: Event
    latitude: float
    longitude: float
    thread_name: str | None


def _map_event_select() -> Select[Event, float, float, str | None]:
    return (
        select(
            Event,
            type_coerce(ST_X(Event.location), Float()).label("longitude"),
            type_coerce(ST_Y(Event.location), Float()).label("latitude"),
            cast(Label[str | None], Thread.name.label("thread_name")),
        )
        .outerjoin(Thread, Thread.id == Event.thread_id)
        .where(Event.location.isnot(None))
        .where(Event.status == EventStatus.ACTIVE)
        .where(Event.selection_tier != SelectionTier.DROP)
        .where(Event.merged_into_id.is_(None))
    )


async def get_events(
    session: AsyncSession,
    status: EventStatus | None = EventStatus.ACTIVE,
    scope: EventScope | None = None,
    limit: int = 50,
) -> list[Event]:
    stmt = select(Event).options(selectinload(Event.thread))
    if status:
        stmt = stmt.where(Event.status == status)
    if status == EventStatus.ACTIVE:
        stmt = stmt.where(Event.selection_tier != SelectionTier.DROP)
        stmt = stmt.where(Event.merged_into_id.is_(None))
    if scope:
        stmt = stmt.where(Event.scope == scope)
    stmt = stmt.order_by(
        Event.importance_score.desc(),
        Event.first_reported_at.desc(),
    ).limit(limit)
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_events_by_bbox(
    session: AsyncSession,
    north: float,
    south: float,
    east: float,
    west: float,
    limit: int = 200,
) -> Sequence[MapEventRow]:
    """Load projected active map events inside a bounding box."""
    bbox_poly = ST_MakeEnvelope(west, south, east, north, 4326)
    stmt = (
        _map_event_select()
        .where(ST_Within(Event.location, bbox_poly))
        .order_by(Event.importance_score.desc())
        .limit(limit)
    )
    result = await session.execute(stmt)
    return cast(Sequence[MapEventRow], result.all())


async def get_map_events(
    session: AsyncSession,
    limit: int = 5000,
) -> Sequence[MapEventRow]:
    """Load projected active map events ordered by importance."""
    stmt = _map_event_select().order_by(Event.importance_score.desc()).limit(limit)
    result = await session.execute(stmt)
    return cast(Sequence[MapEventRow], result.all())


async def get_event_by_id(
    session: AsyncSession,
    event_id: uuid.UUID,
) -> Event | None:
    """Load one event with articles and thread, following merge redirects."""
    current = event_id
    seen: set[uuid.UUID] = set()
    while current not in seen:
        seen.add(current)
        stmt = (
            select(Event)
            .options(
                selectinload(Event.articles).joinedload(Article.source),
                selectinload(Event.thread),
            )
            .where(Event.id == current)
        )
        event = (await session.execute(stmt)).scalar_one_or_none()
        if event is None:
            return None
        if event.merged_into_id is None:
            return event
        current = event.merged_into_id
    logger.warning("merge redirect cycle detected for event %s.", event_id)
    return None


async def get_active_events(session: AsyncSession) -> list[dict[str, str]]:
    """Return compact summaries of top active events."""
    stmt = (
        select(
            Event.id,
            Event.ai_headline,
            Event.location_name,
            Event.category,
        )
        .where(Event.status == EventStatus.ACTIVE)
        .where(Event.selection_tier != SelectionTier.DROP)
        .where(Event.merged_into_id.is_(None))
        .order_by(Event.importance_score.desc())
        .limit(100)
    )
    result = await session.execute(stmt)
    return [
        {
            "id": str(event_id),
            "headline": headline,
            "location_name": location_name or "N/A",
            "category": category,
        }
        for event_id, headline, location_name, category in result.all()
    ]


async def get_active_events_by_embeddings(
    session: AsyncSession,
    embeddings: Sequence[Sequence[float] | None],
) -> list[dict[str, str]]:
    """Find distinct active events close to any of the provided embeddings."""
    if not embeddings:
        return []
    unique_events: dict[str, dict[str, str]] = {}
    for emb in embeddings:
        if not emb:
            continue
        stmt = (
            select(
                Event.id,
                Event.ai_headline,
                Event.location_name,
                Event.category,
            )
            .where(Event.status == EventStatus.ACTIVE)
            .where(Event.merged_into_id.is_(None))
            .where(Event.embedding.is_not(None))
            .where(Event.embedding.cosine_distance(emb) < 0.25)
            .order_by(Event.embedding.cosine_distance(emb))
            .limit(5)
        )
        result = await session.execute(stmt)
        for event_id, headline, location_name, category in result.all():
            row_id = str(event_id)
            if row_id not in unique_events:
                unique_events[row_id] = {
                    "id": row_id,
                    "headline": headline,
                    "location_name": location_name or "N/A",
                    "category": category,
                }

    return list(unique_events.values())


async def relationship_counts(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, int]:
    """Count active incident relationships for each event ID."""
    return await counts_for_events(session, event_ids)


def _order_clauses(
    order_by: EventOrder,
    *,
    importance_score: SQLColumnExpression[object],
    event_time: SQLColumnExpression[object],
    latest_published_at: SQLColumnExpression[object],
    first_reported_at: SQLColumnExpression[object],
    event_id: SQLColumnExpression[object],
) -> tuple[SQLColumnExpression[object], ...]:
    if order_by is EventOrder.IMPORTANCE:
        return (
            importance_score.desc(),
            event_time.desc().nulls_last(),
            event_id,
        )
    return (
        event_time.desc().nulls_last(),
        latest_published_at.desc().nulls_last(),
        first_reported_at.desc(),
        event_id,
    )


def event_filter_clauses(
    *,
    event_ids: Sequence[uuid.UUID] | None = None,
    statuses: Sequence[EventStatus] | None = None,
    include_merged: bool = False,
    unhashed_only: bool = False,
    exclude: Sequence[uuid.UUID] | Set[uuid.UUID] = (),
) -> list[ColumnElement[bool]]:
    clauses: list[ColumnElement[bool]] = []
    if event_ids is not None:
        clauses.append(Event.id.in_(event_ids))
    if statuses is not None:
        clauses.append(Event.status.in_(statuses))
    if not include_merged:
        clauses.append(Event.merged_into_id.is_(None))
    if unhashed_only:
        clauses.append(Event.member_hash.is_(None))
    if exclude:
        clauses.append(Event.id.notin_(exclude))
    return clauses


async def get_event_ids(
    session: AsyncSession,
    *,
    statuses: Sequence[EventStatus] | None = None,
    include_merged: bool = False,
    unhashed_only: bool = False,
    exclude: Sequence[uuid.UUID] | Set[uuid.UUID] = (),
    order_by: EventOrder = EventOrder.RECENT,
    limit: int | None = None,
) -> list[uuid.UUID]:
    """Fetch event IDs filtered by optional status, merge state, and member_hash."""
    if statuses is not None and not statuses:
        return []
    clauses = event_filter_clauses(
        statuses=statuses,
        include_merged=include_merged,
        unhashed_only=unhashed_only,
        exclude=exclude,
    )
    stmt = (
        select(Event.id)
        .where(*clauses)
        .order_by(
            *_order_clauses(
                order_by,
                importance_score=Event.importance_score,
                event_time=Event.event_time,
                latest_published_at=Event.latest_published_at,
                first_reported_at=Event.first_reported_at,
                event_id=Event.id,
            )
        )
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def get_events_with_members(
    session: AsyncSession,
    *,
    event_ids: Sequence[uuid.UUID] | None = None,
    statuses: Sequence[EventStatus] | None = None,
    include_merged: bool = False,
    unhashed_only: bool = False,
    exclude: Sequence[uuid.UUID] | Set[uuid.UUID] = (),
    order_by: EventOrder = EventOrder.RECENT,
    limit: int | None = None,
) -> list[EventWithMembers]:
    if (event_ids is not None and not event_ids) or (
        statuses is not None and not statuses
    ):
        return []
    clauses = event_filter_clauses(
        event_ids=event_ids,
        statuses=statuses,
        include_merged=include_merged,
        unhashed_only=unhashed_only,
        exclude=exclude,
    )
    selected = (
        select(
            Event.id,
            Event.category,
            Event.ai_headline,
            Event.ai_summary,
            Event.impact_level,
            Event.scope,
            Event.importance_score,
            Event.location.is_not(None).label("has_location"),
            Event.location_name,
            Event.country_code,
            Event.locations,
            Event.actors,
            Event.event_time,
            Event.latest_published_at,
            Event.first_reported_at,
        )
        .where(*clauses)
        .order_by(
            *_order_clauses(
                order_by,
                importance_score=Event.importance_score,
                event_time=Event.event_time,
                latest_published_at=Event.latest_published_at,
                first_reported_at=Event.first_reported_at,
                event_id=Event.id,
            )
        )
    )
    if limit is not None:
        selected = selected.limit(limit)
    selected_cte = selected.cte("selected_events")

    latest_label = latest_label_lateral(
        ArticleLabel.fact,
        ArticleLabel.scale_facts,
        ArticleLabel.entities,
        ArticleLabel.locations,
    )
    stmt = (
        select(
            selected_cte.c.id,
            selected_cte.c.category,
            selected_cte.c.ai_headline,
            selected_cte.c.ai_summary,
            selected_cte.c.impact_level,
            selected_cte.c.scope,
            selected_cte.c.importance_score,
            selected_cte.c.has_location,
            selected_cte.c.location_name,
            selected_cte.c.country_code,
            selected_cte.c.locations,
            selected_cte.c.actors,
            Article.id.label("article_id"),
            Article.family_id,
            Source.name.label("source_name"),
            Article.published_at,
            latest_label.c.fact,
            latest_label.c.scale_facts,
            latest_label.c.entities,
            latest_label.c.locations.label("member_locations"),
        )
        .select_from(selected_cte)
        .outerjoin(
            EventMember,
            and_(
                EventMember.event_id == selected_cte.c.id,
                EventMember.is_current.is_(True),
            ),
        )
        .outerjoin(Article, Article.id == EventMember.article_id)
        .outerjoin(Source, Source.id == Article.source_id)
        .outerjoin(latest_label, true())
        .order_by(
            *_order_clauses(
                order_by,
                importance_score=selected_cte.c.importance_score,
                event_time=selected_cte.c.event_time,
                latest_published_at=selected_cte.c.latest_published_at,
                first_reported_at=selected_cte.c.first_reported_at,
                event_id=selected_cte.c.id,
            ),
            Article.published_at.nullslast(),
            Article.id,
        )
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return []

    grouped: dict[uuid.UUID, tuple[EventSnapshot, list[LabeledMember]]] = {}
    for row in rows:
        event_id = row.id
        entry = grouped.get(event_id)
        if entry is None:
            event = EventSnapshot(
                id=event_id,
                category=row.category,
                ai_headline=row.ai_headline,
                ai_summary=row.ai_summary,
                impact_level=ImpactLevel(row.impact_level),
                scope=EventScope(row.scope),
                importance_score=float(row.importance_score or 0.0),
                has_location=bool(row.has_location),
                location_name=row.location_name,
                country_code=row.country_code,
                locations=tuple(dict(loc) for loc in (row.locations or ())),
                actors=tuple(dict(actor) for actor in (row.actors or ())),
            )
            members_list: list[LabeledMember] = []
            grouped[event_id] = (event, members_list)
        else:
            members_list = entry[1]
        if row.article_id is not None:
            members_list.append(
                LabeledMember.model_validate(
                    {
                        "event_id": event_id,
                        "article_id": row.article_id,
                        "family_id": row.family_id,
                        "source_name": row.source_name,
                        "published_at": row.published_at,
                        "fact": row.fact,
                        "scale_facts": row.scale_facts,
                        "entities": row.entities,
                        "locations": row.member_locations,
                    }
                )
            )
    return [
        EventWithMembers(event=event, members=tuple(members_list))
        for event, members_list in grouped.values()
    ]


async def count_events(
    session: AsyncSession,
    *,
    statuses: Sequence[EventStatus] | None = None,
    include_merged: bool = False,
    unhashed_only: bool = False,
) -> int:
    if statuses is not None and not statuses:
        return 0
    clauses = event_filter_clauses(
        statuses=statuses,
        include_merged=include_merged,
        unhashed_only=unhashed_only,
    )
    return int(
        await session.scalar(select(func.count()).select_from(Event).where(*clauses))
        or 0
    )


def _event_state_select() -> Select[
    tuple[
        uuid.UUID,
        ImpactLevel,
        VerificationStatus,
        datetime | None,
        datetime | None,
        SelectionTier,
    ]
]:
    return select(
        Event.id,
        Event.impact_level,
        Event.verification_status,
        Event.latest_published_at,
        Event.event_time,
        Event.selection_tier,
    )


def _to_event_state(
    row: tuple[
        uuid.UUID,
        ImpactLevel,
        VerificationStatus,
        datetime | None,
        datetime | None,
        SelectionTier,
    ],
) -> EventState:
    event_id, impact, verification, latest_pub, event_time, tier = row
    return EventState(
        id=event_id,
        impact_level=impact,
        verification_status=verification,
        latest_published_at=(
            ensure_utc(latest_pub) if latest_pub is not None else None
        ),
        event_time=ensure_utc(event_time) if event_time is not None else None,
        selection_tier=tier,
    )


async def active_event_states(
    session: AsyncSession,
    *,
    after_id: uuid.UUID | None = None,
    limit: int = 500,
) -> list[EventState]:
    stmt = (
        _event_state_select()
        .where(Event.status == EventStatus.ACTIVE)
        .where(Event.merged_into_id.is_(None))
        .order_by(Event.id)
        .limit(limit)
    )
    if after_id is not None:
        stmt = stmt.where(Event.id > after_id)
    rows = (await session.execute(stmt)).all()
    return [_to_event_state(row.tuple()) for row in rows]


async def get_event_state(
    session: AsyncSession,
    event_id: uuid.UUID,
) -> EventState | None:
    """Load compact state for a single event by ID."""
    stmt = _event_state_select().where(Event.id == event_id)
    row = (await session.execute(stmt)).first()
    return _to_event_state(row.tuple()) if row is not None else None
