from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence, Set
from typing import Protocol, cast

from geoalchemy2.functions import ST_X, ST_Y, ST_MakeEnvelope, ST_Within
from sqlalchemy import Float, Label, Select, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from hermes_db.enums import EventScope, EventStatus, SelectionTier
from hermes_db.models.articles.article import Article
from hermes_db.models.events.event import Event
from hermes_db.models.events.thread import Thread
from hermes_db.queries.events.relationships import counts_for_events


logger = logging.getLogger(__name__)


class MapEventRow(Protocol):
    """Projected row returned by the shared map event select.

    SQLAlchemy types result rows positionally, so the labeled coordinate
    columns and joined thread name are invisible to static checkers even though
    they exist at runtime. Query helpers cast results to this contract.
    """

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
    """List events filtered by optional status and scope."""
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
    stmt = (
        _map_event_select()
        .order_by(Event.importance_score.desc())
        .limit(limit)
    )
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


def _event_filter_clauses(
    *,
    statuses: Sequence[EventStatus] | None = None,
    include_merged: bool = False,
    unhashed_only: bool = False,
    exclude: Sequence[uuid.UUID] | Set[uuid.UUID] = (),
) -> list[ColumnElement[bool]]:
    clauses: list[ColumnElement[bool]] = []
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
    limit: int | None = None,
) -> list[uuid.UUID]:
    """Fetch event IDs filtered by optional status, merge state, and member_hash."""
    if statuses is not None and not statuses:
        return []
    clauses = _event_filter_clauses(
        statuses=statuses,
        include_merged=include_merged,
        unhashed_only=unhashed_only,
        exclude=exclude,
    )
    stmt = (
        select(Event.id)
        .where(*clauses)
        .order_by(
            Event.event_time.desc().nulls_last(),
            Event.latest_published_at.desc().nulls_last(),
            Event.first_reported_at.desc(),
            Event.id,
        )
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def count_events(
    session: AsyncSession,
    *,
    statuses: Sequence[EventStatus] | None = None,
    include_merged: bool = False,
    unhashed_only: bool = False,
) -> int:
    """Count events matching status, merge state, and member_hash filters."""
    if statuses is not None and not statuses:
        return 0
    clauses = _event_filter_clauses(
        statuses=statuses,
        include_merged=include_merged,
        unhashed_only=unhashed_only,
    )
    return int(
        await session.scalar(select(func.count()).select_from(Event).where(*clauses))
        or 0
    )
