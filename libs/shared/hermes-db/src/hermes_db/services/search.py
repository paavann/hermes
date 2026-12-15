from __future__ import annotations

import enum
import logging
import math
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Self

from geoalchemy2.functions import ST_X, ST_Y, ST_MakeEnvelope, ST_Within
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)
from sqlalchemy import (
    Float,
    Integer,
    cast,
    func,
    literal,
    literal_column,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement, SQLColumnExpression
from sqlalchemy.sql.selectable import ExecutableReturnsRows

from hermes_db.enums import EventStatus, EventTlStatus, ImpactLevel
from hermes_db.models.articles.article import Article
from hermes_db.models.events.event import Event, event_fts_expression
from hermes_db.models.events.event_tl import EventTl
from hermes_db.models.source import Source
from hermes_db.utils.datetime import ensure_utc


logger = logging.getLogger(__name__)

RRF_K = 60
RECENCY_WEIGHT = 0.15
IMPORTANCE_WEIGHT = 0.10
RECENCY_WINDOW_HOURS = 168.0
MAX_QUERY_CHARS = 400

REG_CONFIG = literal_column("'english'::regconfig")


class SearchScope(enum.StrEnum):
    EVENT = "event"
    VIEWPORT = "viewport"
    GLOBAL = "global"


class CoverageLevel(enum.StrEnum):
    EMPTY = "empty"
    THIN = "thin"
    SUFFICIENT = "sufficient"


class SearchDegradedFlag(enum.StrEnum):
    SEMANTIC_UNAVAILABLE = "semantic_unavailable"


class BoundingBox(BaseModel):
    north: float
    south: float
    east: float
    west: float

    @model_validator(mode="after")
    def _validate_bounds(self) -> Self:
        if self.north < self.south:
            raise ValueError("north must be greater than or equal to south.")
        if not -90.0 <= self.south <= 90.0 or not -90.0 <= self.north <= 90.0:
            raise ValueError("latitudes must be within [-90, 90].")
        if not -180.0 <= self.west <= 180.0 or not -180.0 <= self.east <= 180.0:
            raise ValueError("longitudes must be within [-180, 180].")
        return self


class SearchFilters(BaseModel):
    category: str | None = None
    start: datetime | None = None
    end: datetime | None = None

    @model_validator(mode="after")
    def _validate_range(self) -> Self:
        if self.start and self.end and self.start > self.end:
            raise ValueError("start must be before or equal to end.")
        return self


class SearchArticle(BaseModel):
    id: uuid.UUID
    event_id: uuid.UUID
    title: str
    url: str
    source_name: str | None = None
    published_at: datetime | None = None


class SearchTimelineNode(BaseModel):
    id: str
    date: str
    headline: str
    summary: str
    location_name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    category_color: str | None = None


class SearchTimelineEdge(BaseModel):
    source_node_id: str
    target_node_id: str
    relationship: str


class SearchTimeline(BaseModel):
    summary: str = ""
    nodes: list[SearchTimelineNode] = Field(default_factory=list)
    edges: list[SearchTimelineEdge] = Field(default_factory=list)


def _reject_bool(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("expected a numeric value.")
    return value


NonBoolFloat = Annotated[float, BeforeValidator(_reject_bool)]
NonBoolInt = Annotated[int, BeforeValidator(_reject_bool)]
UtcDatetime = Annotated[datetime, AfterValidator(ensure_utc)]


class SearchEvent(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ai_headline: str
    ai_summary: str | None = None
    category: str
    category_color: str
    impact_level: ImpactLevel
    status: EventStatus
    importance_score: NonBoolFloat
    last_updated_at: UtcDatetime
    first_reported_at: UtcDatetime
    location_name: str | None = None
    latitude: NonBoolFloat | None = None
    longitude: NonBoolFloat | None = None
    lexical_rank: NonBoolInt | None = None
    semantic_rank: NonBoolInt | None = None
    semantic_similarity: NonBoolFloat | None = None
    rrf: NonBoolFloat = 0.0
    age_hours: NonBoolFloat = 0.0
    importance_norm: NonBoolFloat = 0.0
    boost: NonBoolFloat = 1.0
    score: NonBoolFloat = 0.0
    articles: list[SearchArticle] = Field(default_factory=list)
    timeline: SearchTimeline | None = None


class Coverage(BaseModel):
    level: CoverageLevel
    result_count: int
    best_semantic_similarity: float | None = None
    best_lexical_rank: int | None = None
    newest_age_hours: float | None = None
    recency_stale: bool = False


class SearchResult(BaseModel):
    events: list[SearchEvent] = Field(default_factory=list)
    coverage: Coverage
    degraded: list[SearchDegradedFlag] = Field(default_factory=list)


def reciprocal_rank_fusion(
    lexical_rank: int | None,
    semantic_rank: int | None,
    *,
    k: int = RRF_K,
) -> float:
    score = 0.0
    if lexical_rank is not None:
        score += 1.0 / (k + lexical_rank)
    if semantic_rank is not None:
        score += 1.0 / (k + semantic_rank)
    return score


def boost_multiplier(
    age_hours: float,
    importance_score: float,
    max_importance_score: float,
) -> float:
    recency = math.exp(-max(age_hours, 0.0) / RECENCY_WINDOW_HOURS)
    importance_norm = (
        min(1.0, importance_score / max_importance_score)
        if max_importance_score > 0
        else 0.0
    )
    return 1.0 + RECENCY_WEIGHT * recency + IMPORTANCE_WEIGHT * importance_norm


def classify_coverage(
    events: Sequence[SearchEvent],
    *,
    min_local_results: int,
    min_semantic_similarity: float,
    freshness_hours: float,
    recency_intent: bool,
    browse: bool = False,
) -> Coverage:
    count = len(events)
    semantics = [
        event.semantic_similarity
        for event in events
        if event.semantic_similarity is not None
    ]
    lexical = [event.lexical_rank for event in events if event.lexical_rank is not None]
    ages = [event.age_hours for event in events]

    best_semantic = max(semantics) if semantics else None
    best_lexical = min(lexical) if lexical else None
    newest_age = min(ages) if ages else None
    recency_stale = (
        recency_intent and newest_age is not None and newest_age > freshness_hours
    )

    strong = (browse and count >= 1) or (
        count >= min_local_results
        and (
            (best_semantic is not None and best_semantic >= min_semantic_similarity)
            or (best_lexical is not None and best_lexical <= 3)
        )
    )
    if count == 0:
        level = CoverageLevel.EMPTY
    elif strong and not recency_stale:
        level = CoverageLevel.SUFFICIENT
    else:
        level = CoverageLevel.THIN

    return Coverage(
        level=level,
        result_count=count,
        best_semantic_similarity=best_semantic,
        best_lexical_rank=best_lexical,
        newest_age_hours=newest_age,
        recency_stale=recency_stale,
    )


def _relaxed_query(query: str) -> str | None:
    """Join query terms with OR so verbose planner rewrites still match."""
    terms = [
        term.strip('"')
        for term in query.split()
        if term.strip('"') and term.casefold() not in {"and", "or", "not"}
    ]
    if len(terms) < 2:
        return None
    return " or ".join(terms)[:MAX_QUERY_CHARS]


def _age_hours_expr(now: datetime) -> ColumnElement[float]:
    return func.greatest(
        0.0,
        cast(
            func.extract("epoch", literal(now) - Event.last_updated_at),
            Float,
        )
        / 3600.0,
    )


def _event_columns(
    age_hours: ColumnElement[float],
) -> tuple[SQLColumnExpression[object], ...]:
    return (
        Event.id,
        Event.ai_headline,
        Event.ai_summary,
        Event.category,
        Event.category_color,
        Event.impact_level,
        Event.status,
        Event.importance_score,
        Event.last_updated_at,
        Event.first_reported_at,
        Event.location_name,
        ST_Y(Event.location).label("latitude"),
        ST_X(Event.location).label("longitude"),
        age_hours.label("age_hours"),
    )


class SearchService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        top_k: int = 8,
        lexical_limit: int = 40,
        semantic_limit: int = 40,
        min_local_results: int = 2,
        min_semantic_similarity: float = 0.20,
        freshness_hours: float = 24.0,
        lookback_days: int = 7,
        articles_per_event: int = 5,
        rrf_k: int = RRF_K,
    ) -> None:
        if top_k < 1:
            raise ValueError("top_k must be positive.")
        self._session = session
        self._top_k = top_k
        self._lexical_limit = lexical_limit
        self._semantic_limit = semantic_limit
        self._min_local_results = min_local_results
        self._min_semantic_similarity = min_semantic_similarity
        self._freshness_hours = freshness_hours
        self._lookback_days = lookback_days
        self._articles_per_event = articles_per_event
        self._rrf_k = rrf_k

    async def _load_context(self, events: list[SearchEvent]) -> None:
        if not events:
            return
        event_ids = [event.id for event in events]
        articles = await self._load_articles(event_ids)
        timelines = await self._load_timelines(event_ids)
        for event in events:
            event.articles = articles.get(event.id, [])
            event.timeline = timelines.get(event.id)

    async def _retrieve_selected_event(
        self,
        *,
        event_id: uuid.UUID | None,
        now: datetime,
        cutoff: datetime,
        recency_intent: bool,
    ) -> SearchResult:
        if event_id is None:
            raise ValueError("event scope requires event_id.")
        stmt = (
            select(*_event_columns(_age_hours_expr(now)))
            .where(Event.id == event_id)
            .where(Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]))
            .where(Event.last_updated_at >= cutoff)
        )
        result = await self._session.execute(stmt)
        row = result.mappings().first()
        events = [SearchEvent.model_validate(row)] if row is not None else []
        await self._load_context(events)
        return self._build_result(events, recency_intent=recency_intent)

    async def retrieve(
        self,
        query: str,
        *,
        scope: SearchScope = SearchScope.GLOBAL,
        event_id: uuid.UUID | None = None,
        bbox: BoundingBox | None = None,
        filters: SearchFilters | None = None,
        embedding: Sequence[float] | None = None,
        recency_intent: bool = False,
        browse: bool = False,
    ) -> SearchResult:
        query = query.strip()
        if not query and not browse:
            raise ValueError("query must not be empty.")
        query = query[:MAX_QUERY_CHARS]
        self._validate_scope(scope=scope, event_id=event_id, bbox=bbox)

        now = datetime.now(UTC)
        cutoff = now - timedelta(days=self._lookback_days)

        if scope is SearchScope.EVENT:
            return await self._retrieve_selected_event(
                event_id=event_id,
                now=now,
                cutoff=cutoff,
                recency_intent=recency_intent,
            )

        if browse:
            stmt = self._build_browse_statement(
                scope=scope,
                bbox=bbox,
                filters=filters,
                now=now,
                cutoff=cutoff,
            )
            result = await self._session.execute(stmt)
            rows = result.mappings().all()
            events = [SearchEvent.model_validate(row) for row in rows]
            await self._load_context(events)
            return self._build_result(
                events,
                recency_intent=recency_intent,
                browse=True,
            )

        stmt = self._build_statement(
            query=query,
            embedding=embedding,
            scope=scope,
            bbox=bbox,
            filters=filters,
            now=now,
            cutoff=cutoff,
        )
        result = await self._session.execute(stmt)
        rows = result.mappings().all()
        if not rows:
            relaxed = _relaxed_query(query)
            if relaxed is not None:
                logger.debug(
                    "strict retrieval matched no events; retrying with OR terms."
                )
                stmt = self._build_statement(
                    query=relaxed,
                    embedding=embedding,
                    scope=scope,
                    bbox=bbox,
                    filters=filters,
                    now=now,
                    cutoff=cutoff,
                )
                result = await self._session.execute(stmt)
                rows = result.mappings().all()
        events = [SearchEvent.model_validate(row) for row in rows]
        await self._load_context(events)

        degraded: list[SearchDegradedFlag] = []
        if not embedding:
            degraded.append(SearchDegradedFlag.SEMANTIC_UNAVAILABLE)

        return self._build_result(
            events,
            recency_intent=recency_intent,
            degraded=degraded,
        )

    def _build_result(
        self,
        events: list[SearchEvent],
        *,
        recency_intent: bool,
        degraded: Sequence[SearchDegradedFlag] = (),
        browse: bool = False,
    ) -> SearchResult:
        return SearchResult(
            events=events,
            coverage=classify_coverage(
                events,
                min_local_results=self._min_local_results,
                min_semantic_similarity=self._min_semantic_similarity,
                freshness_hours=self._freshness_hours,
                recency_intent=recency_intent,
                browse=browse,
            ),
            degraded=list(degraded),
        )

    def _validate_scope(
        self,
        *,
        scope: SearchScope,
        event_id: uuid.UUID | None,
        bbox: BoundingBox | None,
    ) -> None:
        if scope is SearchScope.EVENT and event_id is None:
            raise ValueError("event scope requires event_id.")
        if scope is SearchScope.VIEWPORT and bbox is None:
            raise ValueError("viewport scope requires bbox.")

    def _build_browse_statement(
        self,
        *,
        scope: SearchScope,
        bbox: BoundingBox | None,
        filters: SearchFilters | None,
        now: datetime,
        cutoff: datetime,
    ) -> ExecutableReturnsRows:
        conditions = self._eligibility_conditions(
            scope=scope,
            bbox=bbox,
            filters=filters,
            now=now,
            cutoff=cutoff,
        )
        age_hours = _age_hours_expr(now)
        max_importance = func.max(Event.importance_score).over()
        importance_norm = func.least(
            1.0,
            Event.importance_score / func.greatest(max_importance, literal(1.0)),
        )
        boost = (
            1.0
            + RECENCY_WEIGHT * func.exp(-age_hours / RECENCY_WINDOW_HOURS)
            + IMPORTANCE_WEIGHT * importance_norm
        )
        return (
            select(
                *_event_columns(age_hours),
                cast(literal(None), Integer).label("lexical_rank"),
                cast(literal(None), Integer).label("semantic_rank"),
                cast(literal(None), Float).label("semantic_similarity"),
                literal(0.0).label("rrf"),
                importance_norm.label("importance_norm"),
                boost.label("boost"),
                boost.label("score"),
            )
            .where(*conditions)
            .order_by(Event.importance_score.desc(), Event.last_updated_at.desc())
            .limit(self._top_k)
        )

    def _build_statement(
        self,
        *,
        query: str,
        embedding: Sequence[float] | None,
        scope: SearchScope,
        bbox: BoundingBox | None,
        filters: SearchFilters | None,
        now: datetime,
        cutoff: datetime,
    ) -> ExecutableReturnsRows:
        conditions = self._eligibility_conditions(
            scope=scope,
            bbox=bbox,
            filters=filters,
            now=now,
            cutoff=cutoff,
        )
        fts = event_fts_expression(
            Event.ai_headline,
            Event.ai_summary,
            Event.location_name,
            Event.category,
        )
        ts_query = func.websearch_to_tsquery(
            REG_CONFIG, query
        )
        lexical = (
            select(
                Event.id.label("id"),
                func.row_number()
                .over(order_by=func.ts_rank_cd(fts, ts_query).desc())
                .label("rank"),
            )
            .where(*conditions)
            .where(fts.op("@@")(ts_query))
            .order_by(func.ts_rank_cd(fts, ts_query).desc())
            .limit(self._lexical_limit)
            .cte("lexical")
        )

        if embedding:
            distance = Event.embedding.cosine_distance(list(embedding))
            semantic = (
                select(
                    Event.id.label("id"),
                    func.row_number().over(order_by=distance).label("rank"),
                    distance.label("distance"),
                )
                .where(*conditions)
                .where(Event.embedding.is_not(None))
                .order_by(distance)
                .limit(self._semantic_limit)
                .cte("semantic")
            )
            fused = (
                select(
                    func.coalesce(lexical.c.id, semantic.c.id).label("id"),
                    lexical.c.rank.label("lexical_rank"),
                    semantic.c.rank.label("semantic_rank"),
                    (1.0 - semantic.c.distance).label("semantic_similarity"),
                    (
                        func.coalesce(1.0 / (self._rrf_k + lexical.c.rank), 0.0)
                        + func.coalesce(1.0 / (self._rrf_k + semantic.c.rank), 0.0)
                    ).label("rrf"),
                )
                .select_from(
                    lexical.join(semantic, lexical.c.id == semantic.c.id, full=True)
                )
                .cte("fused")
            )
        else:
            fused = select(
                lexical.c.id.label("id"),
                lexical.c.rank.label("lexical_rank"),
                cast(literal(None), Integer).label("semantic_rank"),
                cast(literal(None), Float).label("semantic_similarity"),
                (1.0 / (self._rrf_k + lexical.c.rank)).label("rrf"),
            ).cte("fused")

        max_importance = func.max(Event.importance_score).over()
        age_hours = _age_hours_expr(now)
        importance_norm = func.least(
            1.0,
            Event.importance_score / func.greatest(max_importance, literal(1.0)),
        )
        boost = (
            1.0
            + RECENCY_WEIGHT * func.exp(-age_hours / RECENCY_WINDOW_HOURS)
            + IMPORTANCE_WEIGHT * importance_norm
        )
        score = fused.c.rrf * boost

        return (
            select(
                *_event_columns(age_hours),
                fused.c.lexical_rank,
                fused.c.semantic_rank,
                fused.c.semantic_similarity,
                fused.c.rrf,
                importance_norm.label("importance_norm"),
                boost.label("boost"),
                score.label("score"),
            )
            .select_from(fused.join(Event, fused.c.id == Event.id))
            .order_by(score.desc())
            .limit(self._top_k)
        )

    def _eligibility_conditions(
        self,
        *,
        scope: SearchScope,
        bbox: BoundingBox | None,
        filters: SearchFilters | None,
        now: datetime,
        cutoff: datetime,
    ) -> list[ColumnElement[bool]]:
        conditions: list[ColumnElement[bool]] = [
            Event.status.in_([EventStatus.ACTIVE, EventStatus.STALE]),
            Event.last_updated_at >= cutoff,
        ]

        if scope is SearchScope.VIEWPORT and bbox is not None:
            conditions.append(Event.location.is_not(None))
            conditions.append(self._bbox_predicate(bbox))

        if filters is not None:
            if filters.category:
                conditions.append(
                    func.upper(Event.category) == filters.category.upper()
                )
            if filters.start:
                conditions.append(
                    Event.last_updated_at
                    >= max(ensure_utc(filters.start), ensure_utc(cutoff))
                )
            if filters.end:
                conditions.append(
                    Event.first_reported_at
                    <= min(ensure_utc(filters.end), ensure_utc(now))
                )

        return conditions

    def _bbox_predicate(self, bbox: BoundingBox) -> ColumnElement[bool]:
        if bbox.west > bbox.east:
            return or_(
                ST_Within(
                    Event.location,
                    ST_MakeEnvelope(bbox.west, bbox.south, 180.0, bbox.north, 4326),
                ),
                ST_Within(
                    Event.location,
                    ST_MakeEnvelope(-180.0, bbox.south, bbox.east, bbox.north, 4326),
                ),
            )
        return ST_Within(
            Event.location,
            ST_MakeEnvelope(bbox.west, bbox.south, bbox.east, bbox.north, 4326),
        )

    async def _load_articles(
        self, event_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, list[SearchArticle]]:
        rank = (
            func.row_number()
            .over(
                partition_by=Article.event_id,
                order_by=(
                    Article.published_at.desc().nullslast(),
                    Article.ingested_at.desc(),
                    Article.id,
                ),
            )
            .label("rank")
        )
        ranked = (
            select(
                Article.id.label("id"),
                Article.event_id.label("event_id"),
                Article.title.label("title"),
                Article.url.label("url"),
                Article.published_at.label("published_at"),
                Source.name.label("source_name"),
                rank,
            )
            .join(Source, Source.id == Article.source_id)
            .where(Article.event_id.in_(event_ids))
            .subquery("ranked_articles")
        )
        stmt = (
            select(
                ranked.c.id,
                ranked.c.event_id,
                ranked.c.title,
                ranked.c.url,
                ranked.c.published_at,
                ranked.c.source_name,
            )
            .where(ranked.c.rank <= self._articles_per_event)
            .order_by(ranked.c.event_id, ranked.c.rank)
        )
        result = await self._session.execute(stmt)
        grouped: dict[uuid.UUID, list[SearchArticle]] = {}
        for article_id, event_id, title, url, published_at, source_name in result.all():
            article = SearchArticle(
                id=article_id,
                event_id=event_id,
                title=title,
                url=url,
                published_at=(
                    ensure_utc(published_at) if published_at is not None else None
                ),
                source_name=source_name,
            )
            grouped.setdefault(event_id, []).append(article)
        return grouped

    async def _load_timelines(
        self, event_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, SearchTimeline]:
        stmt = select(
            EventTl.event_id,
            EventTl.nodes,
            EventTl.edges,
            EventTl.tl_summary,
        ).where(
            EventTl.event_id.in_(event_ids),
            EventTl.status == EventTlStatus.READY,
        )
        result = await self._session.execute(stmt)
        timelines: dict[uuid.UUID, SearchTimeline] = {}
        for event_id, nodes, edges, summary in result.all():
            parsed = self._parse_timeline(
                event_id=event_id, nodes=nodes, edges=edges, summary=summary
            )
            if parsed is not None:
                timelines[event_id] = parsed
        return timelines

    def _parse_timeline(
        self,
        *,
        event_id: uuid.UUID,
        nodes: object,
        edges: object,
        summary: object,
    ) -> SearchTimeline | None:
        parsed_nodes: list[SearchTimelineNode] = []
        if isinstance(nodes, list):
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                try:
                    parsed_nodes.append(SearchTimelineNode.model_validate(node))
                except ValidationError as exc:
                    logger.warning(
                        "skipping malformed timeline node for event %s: %s.",
                        event_id,
                        exc,
                    )

        parsed_edges: list[SearchTimelineEdge] = []
        if isinstance(edges, list):
            for edge in edges:
                if not isinstance(edge, dict):
                    continue
                try:
                    parsed_edges.append(SearchTimelineEdge.model_validate(edge))
                except ValidationError as exc:
                    logger.warning(
                        "skipping malformed timeline edge for event %s: %s.",
                        event_id,
                        exc,
                    )

        summary_text = summary if isinstance(summary, str) else ""
        if not parsed_nodes and not parsed_edges and not summary_text.strip():
            return None
        return SearchTimeline(
            summary=summary_text,
            nodes=parsed_nodes,
            edges=parsed_edges,
        )
