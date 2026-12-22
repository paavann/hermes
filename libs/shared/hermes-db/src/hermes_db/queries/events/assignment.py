from __future__ import annotations

import hashlib
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from typing import cast as typing_cast

from geoalchemy2.functions import ST_X, ST_Y
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import (
    CTE,
    Boolean,
    DateTime,
    Float,
    Label,
    Select,
    String,
    Uuid,
    and_,
    case,
    cast,
    column,
    func,
    insert,
    literal,
    select,
    text,
    true,
    type_coerce,
    union_all,
    values,
)
from sqlalchemy.dialects.postgresql import JSONB, aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement, SQLColumnExpression
from sqlalchemy.sql.selectable import FromClause, LateralFromClause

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
    published_at: datetime | None = None
    has_embedding: bool = False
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


@dataclass(frozen=True, slots=True)
class ArticlePromptText:
    title: str
    feed_summary: str | None = None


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


@dataclass(frozen=True, slots=True)
class EventSeed:
    headline: str
    summary: str
    category: str
    category_color: str
    impact_level: ImpactLevel
    scope: EventScope
    event_time: datetime | None
    first_reported_at: datetime
    latest_published_at: datetime | None
    now: datetime
    location_name: str | None = None
    country_code: str | None = None
    locations: tuple[dict[str, object], ...] = ()


_UNCLUSTERED_ARTICLE_COLUMNS = (
    Article.id,
    Article.published_at,
    cast(Article.embedding_model.is_not(None), Boolean).label("has_embedding"),
    ArticleLabel.fact,
    ArticleLabel.event_time,
    ArticleLabel.category,
    ArticleLabel.event_form,
    ArticleLabel.severity,
    ArticleLabel.scope,
    ArticleLabel.entities,
    ArticleLabel.locations,
)


def _unclustered_articles_cte(
    *,
    limit: int,
    since: datetime | None = None,
) -> CTE:
    latest_label = (
        select(
            ArticleLabel.id.label("label_id"),
            ArticleLabel.event_time,
            ArticleLabel.fact.is_not(None).label("has_fact"),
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
            Article.id.label("article_id"),
            latest_label.c.label_id,
            order_time.label("order_time"),
        )
        .join(latest_label, true())
        .where(
            Article.ingest_status == IngestStatus.LABELED,
            Article.event_id.is_(None),
            Article.reject_stage.is_(None),
            latest_label.c.has_fact.is_(True),
        )
    )
    if since is not None:
        stmt = stmt.where(order_time >= ensure_utc(since))
    return (
        stmt.order_by(order_time, Article.id)
        .limit(limit)
        .cte("unclustered_articles")
    )


async def get_unclustered_articles(
    session: AsyncSession,
    limit: int,
    since: datetime | None = None,
) -> list[AssignableArticle]:
    unclustered = _unclustered_articles_cte(limit=limit, since=since)
    stmt = (
        select(*_UNCLUSTERED_ARTICLE_COLUMNS)
        .select_from(
            unclustered.join(Article, Article.id == unclustered.c.article_id).join(
                ArticleLabel, ArticleLabel.id == unclustered.c.label_id
            )
        )
        .order_by(unclustered.c.order_time, Article.id)
    )
    rows = (await session.execute(stmt)).all()
    return [AssignableArticle.model_validate(row) for row in rows]


async def get_article_prompt_texts(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, ArticlePromptText]:
    """Load title and bounded feed summary only for articles needing LLM prompts."""
    unique_ids = list(dict.fromkeys(article_ids))
    if not unique_ids:
        return {}
    stmt = select(
        Article.id,
        Article.title,
        func.left(Article.feed_summary, 1500).label("feed_summary"),
    ).where(Article.id.in_(unique_ids))
    rows = (await session.execute(stmt)).all()
    return {
        row.id: ArticlePromptText(title=row.title, feed_summary=row.feed_summary)
        for row in rows
    }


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


def _candidate_signals_lateral() -> LateralFromClause:
    latest_label = (
        select(
            ArticleLabel.entities,
            ArticleLabel.event_form,
        )
        .where(ArticleLabel.article_id == EventMember.article_id)
        .order_by(ArticleLabel.labeled_at.desc(), ArticleLabel.id)
        .limit(1)
        .correlate(EventMember)
        .lateral("latest_label")
    )
    return (
        select(
            func.coalesce(
                func.jsonb_agg(latest_label.c.entities).filter(
                    latest_label.c.entities.is_not(None),
                    latest_label.c.entities != text("'[]'::jsonb"),
                ),
                text("'[]'::jsonb"),
            ).label("member_entities"),
            func.coalesce(
                func.jsonb_agg(latest_label.c.event_form).filter(
                    latest_label.c.event_form.is_not(None)
                ),
                text("'[]'::jsonb"),
            ).label("member_forms"),
        )
        .select_from(EventMember)
        .join(latest_label, true())
        .where(
            EventMember.event_id == Event.id,
            EventMember.is_current.is_(True),
        )
        .correlate(Event)
        .lateral("member_signals")
    )


def _extract_candidate_signals(
    row: _CandidateEventRow,
) -> tuple[frozenset[str], EventForm | None]:
    entities: set[str] = set()
    raw_member_entities = getattr(row, "member_entities", None) or ()
    for raw_entities in raw_member_entities:
        for entity in raw_entities or ():
            if not isinstance(entity, dict):
                continue
            name = entity.get("name")
            if isinstance(name, str) and name.strip():
                entities.add(name.strip().casefold())
    form_counts: Counter[EventForm] = Counter()
    for raw_form in getattr(row, "member_forms", None) or ():
        if raw_form is not None:
            form_counts[EventForm(raw_form)] += 1
    event_form = form_counts.most_common(1)[0][0] if form_counts else None
    return frozenset(entities), event_form


def _build_candidates(
    event_rows: Sequence[_CandidateEventRow],
) -> dict[uuid.UUID, EventCandidate]:
    candidates: dict[uuid.UUID, EventCandidate] = {}
    for row in event_rows:
        entities, event_form = _extract_candidate_signals(row)
        candidates[row.id] = EventCandidate(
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
            entities=entities,
            event_form=event_form,
        )
    return candidates


async def _load_candidates_by_ids(
    session: AsyncSession,
    event_ids: Sequence[uuid.UUID],
) -> dict[uuid.UUID, EventCandidate]:
    if not event_ids:
        return {}
    signals = _candidate_signals_lateral()
    stmt = (
        select(
            *_CANDIDATE_EVENT_COLUMNS,
            signals.c.member_entities,
            signals.c.member_forms,
        )
        .select_from(Event)
        .outerjoin(signals, true())
        .where(Event.id.in_(event_ids))
    )
    rows = typing_cast(
        Sequence[_CandidateEventRow],
        (await session.execute(stmt)).all(),
    )
    return _build_candidates(rows)


def _article_country_lateral() -> LateralFromClause:
    elem = func.jsonb_array_elements(
        case(
            (
                func.jsonb_typeof(ArticleLabel.locations) == "array",
                ArticleLabel.locations,
            ),
            else_=text("'[]'::jsonb"),
        )
    ).table_valued(
        column("value", JSONB),
        with_ordinality="ord",
    )
    return (
        select(
            func.upper(elem.c.value.op("->>")("country_code")).label("country_code")
        )
        .select_from(elem)
        .where(
            func.jsonb_typeof(elem.c.value) == "object",
            func.jsonb_typeof(elem.c.value.op("->")("country_code")) == "string",
            func.char_length(elem.c.value.op("->>")("country_code")) == 2,
        )
        .order_by(elem.c.ord)
        .limit(1)
        .correlate(ArticleLabel)
        .lateral("article_country")
    )


def _candidate_pairs_select(
    *,
    article_embedding: SQLColumnExpression[list[float] | None],
    article_embedding_model: SQLColumnExpression[str | None],
    article_country_code: SQLColumnExpression[str | None],
    correlate_tables: Sequence[FromClause],
    ann_limit: int,
    country_limit: int,
    cap: int,
) -> Select[uuid.UUID, float, datetime]:
    distance = Event.embedding.cosine_distance(article_embedding)
    ann_sim = func.greatest(
        0.0,
        func.coalesce(1.0 - cast(distance, Float), 0.0),
    ).label("embedding_similarity")
    ann_stmt = (
        select(
            Event.id.label("event_id"),
            ann_sim,
            Event.last_updated_at.label("last_updated_at"),
        )
        .where(*_ACTIVE_EVENT_FILTERS)
        .where(
            article_embedding_model.is_not(None),
            Event.embedding.is_not(None),
            Event.embedding_model == article_embedding_model,
        )
        .order_by(distance)
        .limit(ann_limit)
        .correlate(*correlate_tables)
    )
    country_sim = _cosine_similarity_expr(
        article_embedding,
        article_embedding_model,
    )
    country_stmt = (
        select(
            Event.id.label("event_id"),
            country_sim,
            Event.last_updated_at.label("last_updated_at"),
        )
        .where(*_ACTIVE_EVENT_FILTERS)
        .where(
            article_country_code.is_not(None),
            Event.country_code == article_country_code,
        )
        .order_by(Event.last_updated_at.desc())
        .limit(country_limit)
        .correlate(*correlate_tables)
    )
    fallback_stmt = (
        select(
            Event.id.label("event_id"),
            literal(0.0, Float).label("embedding_similarity"),
            Event.last_updated_at.label("last_updated_at"),
        )
        .where(*_ACTIVE_EVENT_FILTERS)
        .where(
            article_embedding_model.is_(None),
            article_country_code.is_(None),
        )
        .order_by(Event.last_updated_at.desc())
        .limit(ann_limit)
        .correlate(*correlate_tables)
    )
    raw = union_all(ann_stmt, country_stmt, fallback_stmt).subquery("raw_candidates")
    event_id_col = type_coerce(raw.c.event_id, Uuid()).label("event_id")
    sim_max = type_coerce(
        func.max(raw.c.embedding_similarity), Float()
    ).label("embedding_similarity")
    updated_max = type_coerce(
        func.max(raw.c.last_updated_at), DateTime(timezone=True)
    ).label("last_updated_at")
    return (
        select(
            event_id_col,
            sim_max,
            updated_max,
        )
        .group_by(raw.c.event_id)
        .order_by(sim_max.desc(), updated_max.desc())
        .limit(cap)
    )


def _group_candidates_by_article(
    articles: Sequence[AssignableArticle],
    pair_rows: Sequence[tuple[uuid.UUID, uuid.UUID, float]],
    by_event_id: dict[uuid.UUID, EventCandidate],
) -> dict[uuid.UUID, list[EventCandidate]]:
    grouped: dict[uuid.UUID, list[EventCandidate]] = {
        article.id: [] for article in articles
    }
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


async def get_unclustered_articles_with_candidates(
    session: AsyncSession,
    *,
    limit: int,
    since: datetime | None = None,
    ann_limit: int = 20,
    country_limit: int = 20,
    cap: int = 40,
) -> tuple[list[AssignableArticle], dict[uuid.UUID, list[EventCandidate]]]:
    unclustered = _unclustered_articles_cte(limit=limit, since=since)
    article_country_lat = _article_country_lateral()
    ranked = _candidate_pairs_select(
        article_embedding=Article.embedding,
        article_embedding_model=Article.embedding_model,
        article_country_code=article_country_lat.c.country_code,
        correlate_tables=(Article.__table__, article_country_lat),
        ann_limit=ann_limit,
        country_limit=country_limit,
        cap=cap,
    ).subquery("ranked_candidates")
    cand_agg = (
        select(
            func.coalesce(
                func.jsonb_agg(
                    aggregate_order_by(
                        func.jsonb_build_array(
                            cast(ranked.c.event_id, String),
                            ranked.c.embedding_similarity,
                        ),
                        ranked.c.embedding_similarity.desc(),
                        ranked.c.last_updated_at.desc(),
                    )
                ),
                text("'[]'::jsonb"),
            ).label("candidate_pairs")
        )
        .select_from(ranked)
        .lateral("cand_agg")
    )
    stmt = (
        select(*_UNCLUSTERED_ARTICLE_COLUMNS, cand_agg.c.candidate_pairs)
        .select_from(
            unclustered.join(Article, Article.id == unclustered.c.article_id)
            .join(ArticleLabel, ArticleLabel.id == unclustered.c.label_id)
            .outerjoin(article_country_lat, true())
            .join(cand_agg, true())
        )
        .order_by(unclustered.c.order_time, Article.id)
    )
    rows = (await session.execute(stmt)).all()
    if not rows:
        return [], {}

    articles: list[AssignableArticle] = []
    pair_rows: list[tuple[uuid.UUID, uuid.UUID, float]] = []
    for row in rows:
        article = AssignableArticle.model_validate(row)
        articles.append(article)
        for raw_pair in getattr(row, "candidate_pairs", None) or ():
            raw_event_id, raw_similarity = raw_pair
            event_id = (
                raw_event_id
                if isinstance(raw_event_id, uuid.UUID)
                else uuid.UUID(str(raw_event_id))
            )
            pair_rows.append((article.id, event_id, float(raw_similarity or 0.0)))

    if not pair_rows:
        return articles, {article.id: [] for article in articles}

    unique_event_ids = list(dict.fromkeys(event_id for _, event_id, _ in pair_rows))
    by_event_id = await _load_candidates_by_ids(session, unique_event_ids)
    return articles, _group_candidates_by_article(articles, pair_rows, by_event_id)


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

    lateral_candidates = _candidate_pairs_select(
        article_embedding=Article.embedding,
        article_embedding_model=Article.embedding_model,
        article_country_code=batch.c.country_code,
        correlate_tables=(batch, Article.__table__),
        ann_limit=ann_limit,
        country_limit=country_limit,
        cap=cap,
    ).lateral("cand")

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
    if not pair_rows:
        return {article.id: [] for article in articles}

    unique_event_ids = list(dict.fromkeys(event_id for _, event_id, _ in pair_rows))
    by_event_id = await _load_candidates_by_ids(session, unique_event_ids)
    return _group_candidates_by_article(articles, pair_rows, by_event_id)


async def get_batch_similarities(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
) -> dict[frozenset[uuid.UUID], float]:
    ids = list(dict.fromkeys(article_ids))
    if len(ids) < 2:
        return {}
    left = aliased(Article)
    right = aliased(Article)
    distance = left.embedding.cosine_distance(right.embedding)
    similarity = func.greatest(
        0.0,
        func.coalesce(1.0 - cast(distance, Float), 0.0),
    ).label("similarity")
    stmt = select(left.id, right.id, similarity).where(
        left.id.in_(ids),
        right.id.in_(ids),
        left.id < right.id,
        left.embedding.is_not(None),
        right.embedding.is_not(None),
        left.embedding_model.is_not(None),
        right.embedding_model.is_not(None),
        left.embedding_model == right.embedding_model,
    )
    rows = (await session.execute(stmt)).all()
    return {
        frozenset({left_id, right_id}): float(similarity or 0.0)
        for left_id, right_id, similarity in rows
    }


async def get_event_candidates_by_ids(
    session: AsyncSession,
    article: AssignableArticle,
    event_ids: Sequence[uuid.UUID],
) -> list[EventCandidate]:
    unique_ids = list(dict.fromkeys(event_ids))
    if not unique_ids:
        return []

    if article.has_embedding:
        article_emb = (
            select(Article.embedding)
            .where(Article.id == article.id)
            .scalar_subquery()
        )
        article_model = (
            select(Article.embedding_model)
            .where(Article.id == article.id)
            .scalar_subquery()
        )
        similarity_expr = _cosine_similarity_expr(
            article_emb,
            article_model,
        )
    else:
        similarity_expr = literal(0.0, Float).label("embedding_similarity")

    signals = _candidate_signals_lateral()
    stmt = (
        select(
            *_CANDIDATE_EVENT_COLUMNS,
            similarity_expr,
            signals.c.member_entities,
            signals.c.member_forms,
        )
        .select_from(Event)
        .outerjoin(signals, true())
        .where(Event.id.in_(unique_ids))
        .where(*_ACTIVE_EVENT_FILTERS)
    )
    rows = typing_cast(
        Sequence[_CandidateEventRow],
        (await session.execute(stmt)).all(),
    )
    by_event_id = _build_candidates(rows)
    return [by_event_id[row.id] for row in rows if row.id in by_event_id]


async def create_events(
    session: AsyncSession,
    seeds: Sequence[EventSeed],
) -> list[uuid.UUID]:
    if not seeds:
        return []
    event_ids: list[uuid.UUID] = []
    rows: list[dict[str, object]] = []
    for seed in seeds:
        event_id = uuid.uuid4()
        event_ids.append(event_id)
        rows.append(
            {
                "id": event_id,
                "ai_headline": seed.headline[:500],
                "ai_summary": seed.summary,
                "category": seed.category[:100],
                "category_color": seed.category_color[:7],
                "impact_level": seed.impact_level,
                "scope": seed.scope,
                "status": EventStatus.ACTIVE,
                "location_name": (
                    seed.location_name[:255] if seed.location_name else None
                ),
                "country_code": seed.country_code,
                "event_time": seed.event_time,
                "first_reported_at": seed.first_reported_at,
                "latest_published_at": seed.latest_published_at,
                "first_seen_at": seed.now,
                "last_updated_at": seed.now,
                "last_member_added_at": seed.now,
                "member_hash": None,
                "article_count": 0,
                "source_count": 0,
                "family_count": 0,
                "independent_origin_count": 0,
                "locations": [dict(location) for location in seed.locations],
            }
        )
    await session.execute(insert(Event).values(rows))
    return event_ids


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
