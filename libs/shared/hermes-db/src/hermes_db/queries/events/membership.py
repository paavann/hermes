from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import func, select, true, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import (
    ArticleCertainty,
    ArticleType,
    AssignmentMethod,
    CredibilityTier,
    EventStatus,
    IngestStatus,
    VerificationStatus,
)
from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_family import ArticleFamily
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_member import EventMember
from hermes_db.models.source import Source
from hermes_db.queries.events.verification import (
    MemberEvidence,
    VerificationResult,
    compute_verification,
)
from hermes_db.utils.datetime import ensure_utc


logger = logging.getLogger(__name__)


class MemberRecord(BaseModel):
    """One current member with the fields aggregation and scoring need."""

    model_config = ConfigDict(from_attributes=True, frozen=True)

    event_id: uuid.UUID
    article_id: uuid.UUID
    family_id: uuid.UUID | None = None
    source_id: uuid.UUID | None = None
    source_name: str | None = None
    source_origin_group: str | None = None
    source_slug: str | None = None
    source_credibility: CredibilityTier | None = None
    published_at: datetime | None = None
    article_type: ArticleType | None = None
    fact: str | None = None
    certainty: ArticleCertainty | None = None
    consequence: int | None = None
    specificity: int | None = None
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


@dataclass(frozen=True, slots=True)
class EventAggregate:
    article_count: int
    source_count: int
    family_count: int
    independent_origin_count: int
    verification_status: VerificationStatus
    latest_published_at: datetime | None
    first_published_at: datetime | None


async def current_members(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> list[MemberRecord]:
    """Load current member articles and latest labels for the given events."""
    if not event_ids:
        return []
    latest_label = (
        select(
            ArticleLabel.fact,
            ArticleLabel.certainty,
            ArticleLabel.consequence,
            ArticleLabel.specificity,
            ArticleLabel.article_type,
            ArticleLabel.scale_facts,
            ArticleLabel.entities,
            ArticleLabel.locations,
        )
        .where(ArticleLabel.article_id == Article.id)
        .order_by(ArticleLabel.labeled_at.desc(), ArticleLabel.id)
        .limit(1)
        .lateral("latest_label")
    )
    stmt = (
        select(
            EventMember.event_id,
            Article.id.label("article_id"),
            Article.family_id,
            Article.source_id,
            Source.name.label("source_name"),
            Source.origin_group.label("source_origin_group"),
            Source.slug.label("source_slug"),
            Source.credibility.label("source_credibility"),
            Article.published_at,
            latest_label.c.fact,
            latest_label.c.certainty,
            latest_label.c.consequence,
            latest_label.c.specificity,
            latest_label.c.article_type,
            latest_label.c.scale_facts,
            latest_label.c.entities,
            latest_label.c.locations,
        )
        .join(Article, Article.id == EventMember.article_id)
        .outerjoin(Source, Source.id == Article.source_id)
        .outerjoin(latest_label, true())
        .where(EventMember.event_id.in_(event_ids))
        .where(EventMember.is_current.is_(True))
        .order_by(EventMember.event_id, Article.published_at.nullslast(), Article.id)
    )
    rows = (await session.execute(stmt)).all()
    return [MemberRecord.model_validate(row) for row in rows]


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


async def add_member(
    session: AsyncSession,
    *,
    event_id: uuid.UUID,
    article_id: uuid.UUID,
    method: AssignmentMethod,
    confidence: float | None,
    score_breakdown: dict[str, object],
    assigned_at: datetime | None = None,
    ingest_status: IngestStatus | None = None,
) -> EventMember:
    """Attach an article to an event as a current member."""
    now = assigned_at or datetime.now(UTC)
    member = EventMember(
        event_id=event_id,
        article_id=article_id,
        assigned_at=now,
        method=method,
        confidence=confidence,
        score_breakdown=score_breakdown,
        is_current=True,
    )
    session.add(member)
    article_values: dict[str, object] = {
        "event_id": event_id,
        "assigned_at": now,
        "assignment_method": method,
        "assignment_confidence": confidence,
    }
    if ingest_status is not None:
        article_values.update(
            {
                "ingest_status": ingest_status,
                "claimed_at": None,
                "claimed_by": None,
                "last_error": None,
                "reject_stage": None,
                "reject_reason": None,
                "rejected_at": None,
            }
        )
    await session.execute(
        update(Article)
        .where(Article.id == article_id)
        .values(**article_values)
        .execution_options(synchronize_session=False)
    )
    return member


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


async def recompute(session: AsyncSession, event_id: uuid.UUID) -> EventAggregate:
    members = await current_members(session, [event_id])
    family_ids = [m.family_id for m in members if m.family_id is not None]
    family_origins = await family_origin_groups(session, family_ids)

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
        for member in members
    ]
    verification: VerificationResult = compute_verification(evidence)

    published = [m.published_at for m in members if m.published_at is not None]
    latest = max(published) if published else None
    earliest = min(published) if published else None

    centroid_sq = (
        select(func.avg(Article.embedding))
        .join(EventMember, EventMember.article_id == Article.id)
        .where(
            EventMember.event_id == event_id,
            EventMember.is_current.is_(True),
            Article.embedding.is_not(None),
        )
        .scalar_subquery()
    )
    embedding_model_sq = (
        select(Article.embedding_model)
        .join(EventMember, EventMember.article_id == Article.id)
        .where(
            EventMember.event_id == event_id,
            EventMember.is_current.is_(True),
            Article.embedding_model.is_not(None),
        )
        .order_by(Article.published_at.nullslast(), Article.id)
        .limit(1)
        .scalar_subquery()
    )

    await session.execute(
        update(Event)
        .where(Event.id == event_id)
        .values(
            article_count=len(members),
            source_count=verification.source_count,
            family_count=verification.family_count,
            independent_origin_count=verification.independent_origin_count,
            verification_status=verification.status,
            latest_published_at=latest,
            last_member_added_at=datetime.now(UTC),
            embedding=centroid_sq,
            embedding_model=embedding_model_sq,
        )
        .execution_options(synchronize_session=False)
    )
    return EventAggregate(
        article_count=len(members),
        source_count=verification.source_count,
        family_count=verification.family_count,
        independent_origin_count=verification.independent_origin_count,
        verification_status=verification.status,
        latest_published_at=latest,
        first_published_at=earliest,
    )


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
