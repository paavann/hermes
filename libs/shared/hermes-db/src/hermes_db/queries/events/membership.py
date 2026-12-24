from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Sequence, Set
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    String,
    Uuid,
    and_,
    case,
    column,
    func,
    insert,
    select,
    true,
    update,
    values,
)
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.selectable import LateralFromClause

from hermes_db.enums import (
    ArticleCertainty,
    AssignmentMethod,
    EventScope,
    EventStatus,
    ImpactLevel,
    IngestStatus,
    VerificationStatus,
)
from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_family import ArticleFamily
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_member import EventMember
from hermes_db.models.source import Source
from hermes_db.queries.events.read import event_filter_clauses
from hermes_db.queries.events.verification import (
    MemberEvidence,
    VerificationResult,
    compute_verification,
)
from hermes_db.utils.datetime import ensure_utc


logger = logging.getLogger(__name__)


class VerificationMember(BaseModel):
    """Slim current-member fields required for event verification and timestamps."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    event_id: uuid.UUID
    article_id: uuid.UUID
    family_id: uuid.UUID | None = None
    source_id: uuid.UUID | None = None
    source_origin_group: str | None = None
    source_slug: str | None = None
    published_at: datetime | None = None
    certainty: ArticleCertainty | None = None

    @field_validator("published_at", mode="after")
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None


class DescribeMember(BaseModel):
    """Slim current-member facts required for event synthesis and fallback."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    event_id: uuid.UUID
    article_id: uuid.UUID
    family_id: uuid.UUID | None = None
    source_name: str | None = None
    published_at: datetime | None = None
    fact: str | None = None
    scale_facts: tuple[tuple[str, object], ...] = ()
    entities: tuple[dict[str, object], ...] = ()
    locations: tuple[dict[str, object], ...] = ()

    @field_validator("published_at", mode="after")
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @field_validator("scale_facts", mode="before")
    @classmethod
    def _coerce_scale_facts(cls, value: object) -> object:
        if isinstance(value, dict):
            return tuple(value.items())
        return () if value is None else value

    @field_validator("entities", "locations", mode="before")
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        return () if value is None else value


@dataclass(slots=True)
class DescribeEvent:
    """Mutable event snapshot loaded without vectors for synthesis and geocoding."""

    id: uuid.UUID
    category: str
    ai_headline: str
    ai_summary: str | None
    impact_level: ImpactLevel
    scope: EventScope
    location_name: str | None
    country_code: str | None
    locations: list[dict[str, object]]
    actors: list[dict[str, object]]
    has_location: bool = False
    location: str | None = None
    clear_location: bool = False


@dataclass(frozen=True, slots=True)
class DescribeBatchItem:
    """One candidate event paired with its current member facts."""

    event: DescribeEvent
    members: tuple[DescribeMember, ...]


@dataclass(frozen=True, slots=True)
class EventDescriptionUpdate:
    event_id: uuid.UUID
    ai_headline: str
    ai_summary: str | None
    impact_level: ImpactLevel
    scope: EventScope
    locations: list[dict[str, object]]
    location_name: str | None
    country_code: str | None
    actors: list[dict[str, object]]
    member_hash: str
    location: str | None = None
    clear_location: bool = False
    bump_version: bool = True


@dataclass(frozen=True, slots=True)
class EventAggregate:
    article_count: int
    source_count: int
    family_count: int
    independent_origin_count: int
    verification_status: VerificationStatus
    latest_published_at: datetime | None
    first_published_at: datetime | None


@dataclass(frozen=True, slots=True)
class MemberAssignment:
    event_id: uuid.UUID
    article_id: uuid.UUID
    method: AssignmentMethod
    confidence: float | None
    score_breakdown: dict[str, object]
    assigned_at: datetime


def _latest_label_lateral(
    *columns: InstrumentedAttribute[object],
) -> LateralFromClause:
    return (
        select(*columns)
        .where(ArticleLabel.article_id == Article.id)
        .order_by(ArticleLabel.labeled_at.desc(), ArticleLabel.id)
        .limit(1)
        .correlate(Article)
        .lateral("latest_label")
    )


async def verification_members(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> list[VerificationMember]:
    """Load verification-only fields for current members of the given events."""
    if not event_ids:
        return []
    latest_label = _latest_label_lateral(ArticleLabel.certainty)
    stmt = (
        select(
            EventMember.event_id,
            Article.id.label("article_id"),
            Article.family_id,
            Article.source_id,
            Source.origin_group.label("source_origin_group"),
            Source.slug.label("source_slug"),
            Article.published_at,
            latest_label.c.certainty,
        )
        .join(Article, Article.id == EventMember.article_id)
        .outerjoin(Source, Source.id == Article.source_id)
        .outerjoin(latest_label, true())
        .where(EventMember.event_id.in_(event_ids))
        .where(EventMember.is_current.is_(True))
        .order_by(EventMember.event_id, Article.published_at.nullslast(), Article.id)
    )
    rows = (await session.execute(stmt)).all()
    return [VerificationMember.model_validate(row) for row in rows]


async def load_describe_batch(
    session: AsyncSession,
    *,
    statuses: Sequence[EventStatus] | None = None,
    include_merged: bool = False,
    unhashed_only: bool = False,
    exclude: Sequence[uuid.UUID] | Set[uuid.UUID] = (),
    limit: int | None = None,
) -> list[DescribeBatchItem]:
    """Load candidate events and their current member facts in one round-trip."""
    if statuses is not None and not statuses:
        return []
    clauses = event_filter_clauses(
        statuses=statuses,
        include_merged=include_merged,
        unhashed_only=unhashed_only,
        exclude=exclude,
    )
    pending = (
        select(
            Event.id,
            Event.category,
            Event.ai_headline,
            Event.ai_summary,
            Event.impact_level,
            Event.scope,
            Event.location.is_not(None).label("has_location"),
            Event.location_name,
            Event.country_code,
            Event.locations,
            Event.actors,
            Event.importance_score,
        )
        .where(*clauses)
        .order_by(
            Event.event_time.desc().nulls_last(),
            Event.latest_published_at.desc().nulls_last(),
            Event.first_reported_at.desc(),
            Event.id,
        )
    )
    if limit is not None:
        pending = pending.limit(limit)
    pending_cte = pending.cte("pending_describe_events")

    latest_label = _latest_label_lateral(
        ArticleLabel.fact,
        ArticleLabel.scale_facts,
        ArticleLabel.entities,
        ArticleLabel.locations,
    )
    stmt = (
        select(
            pending_cte.c.id,
            pending_cte.c.category,
            pending_cte.c.ai_headline,
            pending_cte.c.ai_summary,
            pending_cte.c.impact_level,
            pending_cte.c.scope,
            pending_cte.c.has_location,
            pending_cte.c.location_name,
            pending_cte.c.country_code,
            pending_cte.c.locations,
            pending_cte.c.actors,
            Article.id.label("article_id"),
            Article.family_id,
            Source.name.label("source_name"),
            Article.published_at,
            latest_label.c.fact,
            latest_label.c.scale_facts,
            latest_label.c.entities,
            latest_label.c.locations.label("member_locations"),
        )
        .select_from(pending_cte)
        .outerjoin(
            EventMember,
            and_(
                EventMember.event_id == pending_cte.c.id,
                EventMember.is_current.is_(True),
            ),
        )
        .outerjoin(Article, Article.id == EventMember.article_id)
        .outerjoin(Source, Source.id == Article.source_id)
        .outerjoin(latest_label, true())
        .order_by(
            pending_cte.c.importance_score.desc(),
            pending_cte.c.id,
            Article.published_at.nullslast(),
            Article.id,
        )
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return []

    grouped: dict[uuid.UUID, tuple[DescribeEvent, list[DescribeMember]]] = {}
    for row in rows:
        event_id = row.id
        entry = grouped.get(event_id)
        if entry is None:
            event = DescribeEvent(
                id=event_id,
                category=row.category,
                ai_headline=row.ai_headline,
                ai_summary=row.ai_summary,
                impact_level=ImpactLevel(row.impact_level),
                scope=EventScope(row.scope),
                has_location=bool(row.has_location),
                location_name=row.location_name,
                country_code=row.country_code,
                locations=[dict(loc) for loc in (row.locations or ())],
                actors=[dict(actor) for actor in (row.actors or ())],
            )
            members_list: list[DescribeMember] = []
            grouped[event_id] = (event, members_list)
        else:
            members_list = entry[1]
        if row.article_id is not None:
            members_list.append(
                DescribeMember.model_validate(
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
        DescribeBatchItem(event=event, members=tuple(members_list))
        for event, members_list in grouped.values()
    ]


async def save_descriptions(
    session: AsyncSession,
    updates: Sequence[EventDescriptionUpdate],
    *,
    now: datetime,
) -> None:
    """Persist synthesized descriptions, actors, geocoded points, and hashes."""
    updated_at = ensure_utc(now)
    for item in updates:
        stmt = (
            update(Event)
            .where(Event.id == item.event_id)
            .values(
                ai_headline=item.ai_headline,
                ai_summary=item.ai_summary,
                impact_level=item.impact_level,
                scope=item.scope,
                locations=item.locations,
                location_name=item.location_name,
                country_code=item.country_code,
                actors=item.actors,
                member_hash=item.member_hash,
                last_updated_at=updated_at,
            )
            .execution_options(synchronize_session=False)
        )
        if item.location is not None:
            stmt = stmt.values(location=item.location)
        elif item.clear_location:
            stmt = stmt.values(location=None)
        if item.bump_version:
            stmt = stmt.values(version=Event.version + 1)
        await session.execute(stmt)


async def family_origin_groups(
    session: AsyncSession,
    family_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """Load the primary origin group for each syndication family."""
    if not family_ids:
        return {}
    stmt = select(ArticleFamily.id, ArticleFamily.primary_origin_group).where(
        ArticleFamily.id.in_(family_ids)
    )
    rows = (await session.execute(stmt)).all()
    return {row.id: row.primary_origin_group for row in rows}


async def assign_members(
    session: AsyncSession,
    assignments: Sequence[MemberAssignment],
) -> None:
    if not assignments:
        return
    member_rows = [
        {
            "id": uuid.uuid4(),
            "event_id": assignment.event_id,
            "article_id": assignment.article_id,
            "assigned_at": assignment.assigned_at,
            "method": assignment.method,
            "confidence": assignment.confidence,
            "score_breakdown": assignment.score_breakdown,
            "is_current": True,
        }
        for assignment in assignments
    ]
    await session.execute(insert(EventMember).values(member_rows))

    article_assignments = values(
        column("article_id", Uuid),
        column("event_id", Uuid),
        column("assigned_at", DateTime(timezone=True)),
        column("assignment_method", String),
        column("assignment_confidence", Float),
        name="member_assignments",
    ).data(
        [
            (
                assignment.article_id,
                assignment.event_id,
                assignment.assigned_at,
                assignment.method.value,
                assignment.confidence,
            )
            for assignment in assignments
        ]
    )
    await session.execute(
        update(Article)
        .where(Article.id == article_assignments.c.article_id)
        .values(
            event_id=article_assignments.c.event_id,
            assigned_at=article_assignments.c.assigned_at,
            assignment_method=article_assignments.c.assignment_method,
            assignment_confidence=article_assignments.c.assignment_confidence,
            ingest_status=IngestStatus.CLUSTERED,
            claimed_at=None,
            claimed_by=None,
            last_error=None,
            reject_stage=None,
            reject_reason=None,
            rejected_at=None,
        )
        .execution_options(synchronize_session=False)
    )


async def remove_members(
    session: AsyncSession,
    event_id: uuid.UUID,
    article_ids: Sequence[uuid.UUID],
    *,
    removed_at: datetime | None = None,
) -> int:
    """Mark current event members as removed."""
    if not article_ids:
        return 0
    now = removed_at or datetime.now(UTC)
    stmt = (
        update(EventMember)
        .where(EventMember.event_id == event_id)
        .where(EventMember.article_id.in_(article_ids))
        .where(EventMember.is_current.is_(True))
        .values(is_current=False, removed_at=now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    if isinstance(result, CursorResult):
        return int(result.rowcount or 0)
    return 0


async def recompute_many(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
    *,
    finalize: bool = False,
    now: datetime | None = None,
) -> dict[uuid.UUID, EventAggregate]:
    unique_ids = list(dict.fromkeys(event_ids))
    if not unique_ids:
        return {}
    members = await verification_members(session, unique_ids)
    family_ids = [m.family_id for m in members if m.family_id is not None]
    family_origins = await family_origin_groups(session, family_ids)

    members_by_event: dict[uuid.UUID, list[VerificationMember]] = defaultdict(list)
    for member in members:
        members_by_event[member.event_id].append(member)

    aggregates: dict[uuid.UUID, EventAggregate] = {}
    aggregate_rows: list[
        tuple[uuid.UUID, int, int, int, int, str, datetime | None, datetime | None]
    ] = []
    for event_id in unique_ids:
        event_members = members_by_event.get(event_id, [])
        evidence = [
            MemberEvidence(
                article_id=member.article_id,
                family_id=member.family_id,
                family_origin_group=(
                    family_origins.get(member.family_id)
                    if member.family_id is not None
                    else None
                ),
                source_id=member.source_id,
                source_origin_group=member.source_origin_group,
                source_slug=member.source_slug,
                certainty=member.certainty,
            )
            for member in event_members
        ]
        verification: VerificationResult = compute_verification(evidence)
        published = [
            member.published_at
            for member in event_members
            if member.published_at is not None
        ]
        latest = max(published) if published else None
        earliest = min(published) if published else None
        aggregate = EventAggregate(
            article_count=len(event_members),
            source_count=verification.source_count,
            family_count=verification.family_count,
            independent_origin_count=verification.independent_origin_count,
            verification_status=verification.status,
            latest_published_at=latest,
            first_published_at=earliest,
        )
        aggregates[event_id] = aggregate
        aggregate_rows.append(
            (
                event_id,
                aggregate.article_count,
                aggregate.source_count,
                aggregate.family_count,
                aggregate.independent_origin_count,
                aggregate.verification_status.value,
                aggregate.latest_published_at,
                aggregate.first_published_at,
            )
        )

    aggregate_values = values(
        column("event_id", Uuid),
        column("article_count", Integer),
        column("source_count", Integer),
        column("family_count", Integer),
        column("independent_origin_count", Integer),
        column("verification_status", String),
        column("latest_published_at", DateTime(timezone=True)),
        column("first_published_at", DateTime(timezone=True)),
        name="event_aggregates",
    ).data(aggregate_rows)
    centroid_sq = (
        select(func.avg(Article.embedding))
        .join(EventMember, EventMember.article_id == Article.id)
        .where(
            EventMember.event_id == Event.id,
            EventMember.is_current.is_(True),
            Article.embedding.is_not(None),
        )
        .scalar_subquery()
    )
    embedding_model_sq = (
        select(Article.embedding_model)
        .join(EventMember, EventMember.article_id == Article.id)
        .where(
            EventMember.event_id == Event.id,
            EventMember.is_current.is_(True),
            Article.embedding_model.is_not(None),
        )
        .order_by(Article.published_at.nullslast(), Article.id)
        .limit(1)
        .scalar_subquery()
    )
    updated_at = ensure_utc(now) if now is not None else datetime.now(UTC)
    stmt = (
        update(Event)
        .where(Event.id == aggregate_values.c.event_id)
        .values(
            article_count=aggregate_values.c.article_count,
            source_count=aggregate_values.c.source_count,
            family_count=aggregate_values.c.family_count,
            independent_origin_count=aggregate_values.c.independent_origin_count,
            verification_status=aggregate_values.c.verification_status,
            latest_published_at=aggregate_values.c.latest_published_at,
            last_member_added_at=updated_at,
            embedding=centroid_sq,
            embedding_model=embedding_model_sq,
        )
        .execution_options(synchronize_session=False)
    )
    if finalize:
        stmt = stmt.values(
            member_hash=None,
            status=case(
                (Event.status == EventStatus.STALE, EventStatus.ACTIVE),
                else_=Event.status,
            ),
            first_reported_at=func.least(
                Event.first_reported_at,
                func.coalesce(
                    aggregate_values.c.first_published_at,
                    Event.first_reported_at,
                ),
            ),
            last_updated_at=updated_at,
        )
    await session.execute(stmt)
    return aggregates


async def recompute(session: AsyncSession, event_id: uuid.UUID) -> EventAggregate:
    aggregates = await recompute_many(session, [event_id])
    return aggregates[event_id]


async def reactivate(session: AsyncSession, event_id: uuid.UUID) -> bool:
    stmt = (
        update(Event)
        .where(Event.id == event_id)
        .where(Event.status == EventStatus.STALE)
        .values(status=EventStatus.ACTIVE)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(stmt)
    return bool(isinstance(result, CursorResult) and result.rowcount)
