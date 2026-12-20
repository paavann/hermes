from __future__ import annotations

import hashlib
import uuid
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Protocol
from typing import cast as typing_cast

from geoalchemy2.functions import ST_X, ST_Y
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import (
    Float,
    Label,
    String,
    Uuid,
    and_,
    case,
    cast,
    column,
    func,
    literal,
    select,
    true,
    union,
    values,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement, SQLColumnExpression

from hermes_db.enums import (
    ArticleCategory,
    EventForm,
    EventScope,
    EventStatus,
    ImpactLevel,
    IngestStatus,
)
from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.models.events.event import Event
from hermes_db.models.events.event_member import EventMember
from hermes_db.utils.datetime import ensure_utc


class AssignableArticle(BaseModel):
    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: uuid.UUID
    title: str
    feed_summary: str | None = None
    published_at: datetime | None = None
    embedding_model: str | None = None
    fact: str
    event_time: datetime | None = None
    category: ArticleCategory = ArticleCategory.OTHER
    event_form: EventForm | None = None
    severity: int | None = None
    scope: EventScope | None = None
    entities: tuple[dict[str, object], ...] = ()
    locations: tuple[dict[str, object], ...] = ()

    @field_validator("published_at", "event_time", mode="after")
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @field_validator("category", mode="before")
    @classmethod
    def _default_category(cls, value: object) -> object:
        return ArticleCategory.OTHER if value is None else value

    @field_validator("entities", "locations", mode="before")
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        return () if value is None else value

    @property
    def effective_time(self) -> datetime | None:
        return self.event_time or self.published_at


class EventCandidate(BaseModel):
    model_config = ConfigDict(from_attributes=True, frozen=True)

    id: uuid.UUID
    ai_headline: str
    ai_summary: str | None = None
    category: str
    scope: EventScope
    event_time: datetime | None = None
    latest_published_at: datetime | None = None
    country_code: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    member_hash: str | None = None
    embedding_similarity: float = 0.0
    locations: tuple[dict[str, object], ...] = ()
    entities: frozenset[str] = frozenset()
    event_form: EventForm | None = None

    @field_validator("event_time", "latest_published_at", mode="after")
    @classmethod
    def _to_utc(cls, value: datetime | None) -> datetime | None:
        return ensure_utc(value) if value is not None else None

    @field_validator("embedding_similarity", mode="before")
    @classmethod
    def _default_similarity(cls, value: object) -> object:
        return 0.0 if value is None else value

    @field_validator("locations", mode="before")
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        return () if value is None else value


async def get_unclustered_articles(
    session: AsyncSession,
    limit: int,
    since: datetime | None = None,
) -> list[AssignableArticle]:
    latest_label = (
        select(
            ArticleLabel.fact,
            ArticleLabel.event_time,
            ArticleLabel.category,
            ArticleLabel.event_form,
            ArticleLabel.severity,
            ArticleLabel.scope,
            ArticleLabel.entities,
            ArticleLabel.locations,
        )
        .where(ArticleLabel.article_id == Article.id)
        .order_by(ArticleLabel.labeled_at.desc(), ArticleLabel.id)
        .limit(1)
        .lateral("latest_label")
    )
    order_time = func.coalesce(
        latest_label.c.event_time,
        Article.published_at,
        Article.ingested_at,
    )
    stmt = (
        select(
            Article.id,
            Article.title,
            func.left(Article.feed_summary, 1500).label("feed_summary"),
            Article.published_at,
            Article.embedding_model,
            latest_label.c.fact,
            latest_label.c.event_time,
            latest_label.c.category,
            latest_label.c.event_form,
            latest_label.c.severity,
            latest_label.c.scope,
            latest_label.c.entities,
            latest_label.c.locations,
        )
        .join(latest_label, true())
        .where(
            Article.ingest_status == IngestStatus.LABELED,
            Article.event_id.is_(None),
            Article.reject_stage.is_(None),
            latest_label.c.fact.is_not(None),
        )
    )
    if since is not None:
        stmt = stmt.where(order_time >= ensure_utc(since))
    stmt = stmt.order_by(order_time, Article.id).limit(limit)
    rows = (await session.execute(stmt)).all()
    return [AssignableArticle.model_validate(row) for row in rows]


def member_hash(article_ids: Sequence[uuid.UUID]) -> str:
    """Compute a deterministic hash over an event's member article IDs."""
    payload = "|".join(str(article_id) for article_id in sorted(article_ids))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def article_country(article: AssignableArticle) -> str | None:
    for location in article.locations:
        code = location.get("country_code")
        if isinstance(code, str) and len(code) == 2:
            return code.upper()
    return None





async def _candidate_signals(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> tuple[dict[uuid.UUID, frozenset[str]], dict[uuid.UUID, EventForm]]:
    if not event_ids:
        return {}, {}
    latest_label = (
        select(
            ArticleLabel.entities,
            ArticleLabel.event_form,
        )
        .where(ArticleLabel.article_id == EventMember.article_id)
        .order_by(ArticleLabel.labeled_at.desc(), ArticleLabel.id)
        .limit(1)
        .lateral("latest_label")
    )
    stmt = (
        select(
            EventMember.event_id,
            latest_label.c.entities,
            latest_label.c.event_form,
        )
        .join(latest_label, true())
        .where(EventMember.event_id.in_(event_ids))
        .where(EventMember.is_current.is_(True))
    )
    grouped: dict[uuid.UUID, set[str]] = defaultdict(set)
    form_counts: dict[uuid.UUID, Counter[EventForm]] = defaultdict(Counter)
    rows = (await session.execute(stmt)).all()
    for event_id, raw_entities, raw_form in rows:
        for entity in raw_entities or []:
            name = entity.get("name")
            if isinstance(name, str) and name.strip():
                grouped[event_id].add(name.strip().casefold())
        if raw_form is not None:
            form_counts[event_id][EventForm(raw_form)] += 1
    forms = {
        event_id: counts.most_common(1)[0][0]
        for event_id, counts in form_counts.items()
    }
    return {event_id: frozenset(names) for event_id, names in grouped.items()}, forms


_ACTIVE_EVENT_FILTERS: tuple[ColumnElement[bool], ...] = (
    Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]),
    Event.merged_into_id.is_(None),
)


class _CandidateEventRow(Protocol):
    id: uuid.UUID
    ai_headline: str
    ai_summary: str | None
    category: str
    scope: EventScope | str
    event_time: datetime | None
    latest_published_at: datetime | None
    country_code: str | None
    latitude: float | None
    longitude: float | None
    member_hash: str | None
    locations: Sequence[dict[str, object]] | None


_CANDIDATE_EVENT_COLUMNS = (
    Event.id,
    Event.ai_headline,
    Event.ai_summary,
    Event.category,
    Event.scope,
    Event.event_time,
    Event.latest_published_at,
    Event.country_code,
    ST_Y(Event.location).label("latitude"),
    ST_X(Event.location).label("longitude"),
    Event.member_hash,
    Event.locations,
)


def _cosine_similarity_expr(
    article_embedding: SQLColumnExpression[list[float] | None],
    article_embedding_model: SQLColumnExpression[str | None] | str,
) -> Label[float]:
    model_checks: list[ColumnElement[bool]] = [
        Event.embedding.is_not(None),
        Event.embedding_model == article_embedding_model,
    ]
    if not isinstance(article_embedding_model, str):
        model_checks.insert(0, article_embedding_model.is_not(None))
    distance = Event.embedding.cosine_distance(article_embedding)
    return case(
        (
            and_(*model_checks),
            func.greatest(
                0.0,
                func.coalesce(1.0 - cast(distance, Float), 0.0),
            ),
        ),
        else_=0.0,
    ).label("embedding_similarity")


async def _hydrate_candidates(
    session: AsyncSession,
    event_rows: Sequence[_CandidateEventRow],
) -> dict[uuid.UUID, EventCandidate]:
    if not event_rows:
        return {}
    event_ids = [row.id for row in event_rows]
    entities, forms = await _candidate_signals(session, event_ids)
    return {
        row.id: EventCandidate(
            id=row.id,
            ai_headline=row.ai_headline,
            ai_summary=row.ai_summary,
            category=row.category,
            scope=EventScope(row.scope),
            event_time=row.event_time,
            latest_published_at=row.latest_published_at,
            country_code=row.country_code,
            latitude=row.latitude,
            longitude=row.longitude,
            member_hash=row.member_hash,
            embedding_similarity=float(getattr(row, "embedding_similarity", 0.0) or 0.0),
            locations=tuple(row.locations or ()),
            entities=entities.get(row.id, frozenset()),
            event_form=forms.get(row.id),
        )
        for row in event_rows
    }


async def _fetch_candidate_pairs(
    session: AsyncSession,
    articles: Sequence[AssignableArticle],
    *,
    ann_limit: int,
    country_limit: int,
    cap: int,
) -> Sequence[tuple[uuid.UUID, uuid.UUID, float]]:
    batch = values(
        column("article_id", Uuid),
        column("country_code", String(2)),
        name="batch_articles",
    ).data([(article.id, article_country(article)) for article in articles])

    distance = Event.embedding.cosine_distance(Article.embedding)
    ann_stmt = (
        select(Event.id.label("event_id"))
        .where(*_ACTIVE_EVENT_FILTERS)
        .where(
            Article.embedding_model.is_not(None),
            Event.embedding.is_not(None),
            Event.embedding_model == Article.embedding_model,
        )
        .order_by(distance)
        .limit(ann_limit)
        .correlate(Article)
    )
    country_stmt = (
        select(Event.id.label("event_id"))
        .where(*_ACTIVE_EVENT_FILTERS)
        .where(
            batch.c.country_code.is_not(None),
            Event.country_code == batch.c.country_code,
        )
        .order_by(Event.last_updated_at.desc())
        .limit(country_limit)
        .correlate(batch)
    )
    fallback_stmt = (
        select(Event.id.label("event_id"))
        .where(*_ACTIVE_EVENT_FILTERS)
        .where(
            Article.embedding_model.is_(None),
            batch.c.country_code.is_(None),
        )
        .order_by(Event.last_updated_at.desc())
        .limit(ann_limit)
        .correlate(batch, Article)
    )

    candidate_ids = union(ann_stmt, country_stmt, fallback_stmt).subquery(
        "candidate_ids"
    )
    similarity_expr = _cosine_similarity_expr(
        Article.embedding,
        Article.embedding_model,
    )
    lateral_candidates = (
        select(candidate_ids.c.event_id, similarity_expr)
        .select_from(candidate_ids.join(Event, Event.id == candidate_ids.c.event_id))
        # deterministic ordering ensures cap drops lowest-ranked candidates if ann + country > cap.
        .order_by(similarity_expr.desc(), Event.last_updated_at.desc())
        .limit(cap)
        .correlate(batch, Article)
        .lateral("cand")
    )

    pair_stmt = select(
        batch.c.article_id,
        lateral_candidates.c.event_id,
        lateral_candidates.c.embedding_similarity,
    ).select_from(
        batch.join(Article, Article.id == batch.c.article_id).join(
            lateral_candidates, true()
        )
    )
    rows = (await session.execute(pair_stmt)).all()
    return typing_cast(Sequence[tuple[uuid.UUID, uuid.UUID, float]], rows)


async def get_event_candidates(
    session: AsyncSession,
    articles: Sequence[AssignableArticle],
    *,
    ann_limit: int = 20,
    country_limit: int = 20,
    cap: int = 40,
) -> dict[uuid.UUID, list[EventCandidate]]:
    if not articles:
        return {}

    pair_rows = await _fetch_candidate_pairs(
        session,
        articles,
        ann_limit=ann_limit,
        country_limit=country_limit,
        cap=cap,
    )
    grouped: dict[uuid.UUID, list[EventCandidate]] = {
        article.id: [] for article in articles
    }
    if not pair_rows:
        return grouped

    unique_event_ids = list({event_id for _, event_id, _ in pair_rows})
    event_stmt = select(*_CANDIDATE_EVENT_COLUMNS).where(
        Event.id.in_(unique_event_ids)
    )
    event_rows = typing_cast(
        Sequence[_CandidateEventRow],
        (await session.execute(event_stmt)).all(),
    )
    by_event_id = await _hydrate_candidates(session, event_rows)
    for article_id, event_id, similarity in pair_rows:
        candidate = by_event_id.get(event_id)
        if candidate is None:
            continue
        grouped[article_id].append(
            candidate.model_copy(
                update={"embedding_similarity": float(similarity or 0.0)}
            )
        )
    return grouped


async def get_event_candidates_by_ids(
    session: AsyncSession,
    article: AssignableArticle,
    event_ids: Sequence[uuid.UUID],
) -> list[EventCandidate]:
    unique_ids = list(dict.fromkeys(event_ids))
    if not unique_ids:
        return []

    if article.embedding_model is not None:
        article_emb = (
            select(Article.embedding)
            .where(Article.id == article.id)
            .scalar_subquery()
        )
        similarity_expr = _cosine_similarity_expr(
            article_emb,
            article.embedding_model,
        )
    else:
        similarity_expr = literal(0.0, Float).label("embedding_similarity")

    stmt = (
        select(*_CANDIDATE_EVENT_COLUMNS, similarity_expr)
        .where(Event.id.in_(unique_ids))
        .where(*_ACTIVE_EVENT_FILTERS)
    )
    rows = typing_cast(
        Sequence[_CandidateEventRow],
        (await session.execute(stmt)).all(),
    )
    by_event_id = await _hydrate_candidates(session, rows)
    return [by_event_id[row.id] for row in rows if row.id in by_event_id]


async def create_event(
    session: AsyncSession,
    article: AssignableArticle,
    *,
    headline: str,
    summary: str,
    category: str,
    category_color: str,
    impact_level: ImpactLevel,
    scope: EventScope,
    latitude: float | None,
    longitude: float | None,
    location_name: str | None,
    country_code: str | None,
    first_reported_at: datetime,
    latest_published_at: datetime | None,
    now: datetime,
) -> Event:
    location = None
    if latitude is not None and longitude is not None:
        location = f"SRID=4326;POINT({longitude} {latitude})"
    event = Event(
        ai_headline=headline[:500],
        ai_summary=summary,
        category=category[:100],
        category_color=category_color[:7],
        impact_level=impact_level,
        scope=scope,
        location=location,
        location_name=location_name[:255] if location_name else None,
        country_code=country_code,
        event_time=article.effective_time,
        first_reported_at=first_reported_at,
        latest_published_at=latest_published_at,
        first_seen_at=now,
        last_updated_at=now,
        last_member_added_at=now,
        embedding=(
            select(Article.embedding)
            .where(Article.id == article.id)
            .scalar_subquery()
            if article.embedding_model is not None
            else None
        ),
        embedding_model=article.embedding_model,
        # the describe stage owns this key; null means "describe me".
        member_hash=None,
        article_count=0,
        source_count=0,
        family_count=0,
        independent_origin_count=0,
        locations=[
            {
                "name": location_name,
                "country_code": country_code,
            }
        ]
        if location_name
        else [],
    )
    session.add(event)
    await session.flush()
    return event


async def event_location(
    session: AsyncSession,
    event_id: uuid.UUID,
) -> tuple[float | None, float | None, str | None]:
    """Fetch projected (latitude, longitude, location_name) for an event."""
    stmt = select(
        ST_Y(Event.location),
        ST_X(Event.location),
        Event.location_name,
    ).where(Event.id == event_id)
    row = (await session.execute(stmt)).first()
    if row is None:
        return None, None, None
    return (
        float(row[0]) if row[0] is not None else None,
        float(row[1]) if row[1] is not None else None,
        row[2],
    )
