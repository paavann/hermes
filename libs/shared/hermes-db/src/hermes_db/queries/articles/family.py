from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, case, column, func, insert, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_family import ArticleFamily
from hermes_db.queries.articles._values import typed_values


@dataclass(frozen=True, slots=True)
class FamilyCandidate:
    family_id: uuid.UUID
    representative_article_id: uuid.UUID | None
    title_simhash: str
    body_simhash: str | None
    origin_group: str
    representative_time: datetime | None
    representative_embedding: tuple[float, ...] | None


@dataclass(frozen=True, slots=True)
class FamilyEmbeddingMatch:
    family_id: uuid.UUID
    similarity: float
    representative_time: datetime | None


@dataclass(frozen=True, slots=True)
class FamilyEmbeddingQuery:
    article_id: uuid.UUID
    embedding: Sequence[float]
    event_time: datetime | None


@dataclass(frozen=True, slots=True)
class FamilyCreation:
    family_id: uuid.UUID
    representative_article_id: uuid.UUID
    title_simhash: str
    body_simhash: str | None
    origin_group: str
    member_count: int = 1


@dataclass(frozen=True, slots=True)
class FamilyUpdate:
    family_id: uuid.UUID
    added_members: int
    representative_article_id: uuid.UUID | None = None
    title_simhash: str | None = None
    body_simhash: str | None = None
    origin_group: str | None = None


@dataclass(frozen=True, slots=True)
class ArticleFamilyAssignment:
    article_id: uuid.UUID
    family_id: uuid.UUID


async def recent_candidates(
    session: AsyncSession,
    since: datetime,
    limit: int | None = None,
    include_embeddings: bool = True,
) -> list[FamilyCandidate]:
    """Load recent syndication families for deduplication."""
    representative_time = func.coalesce(
        Article.published_at,
        ArticleFamily.created_at,
    ).label("representative_time")
    columns = [
        ArticleFamily.id,
        ArticleFamily.representative_article_id,
        ArticleFamily.title_simhash,
        ArticleFamily.body_simhash,
        ArticleFamily.primary_origin_group,
        representative_time,
    ]
    if include_embeddings:
        columns.append(Article.embedding)

    stmt = (
        select(*columns)
        .join(
            Article,
            Article.id == ArticleFamily.representative_article_id,
            isouter=True,
        )
        .where(ArticleFamily.updated_at >= since)
        .order_by(ArticleFamily.updated_at.desc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)

    rows = (await session.execute(stmt)).all()
    candidates: list[FamilyCandidate] = []
    for row in rows:
        embedding: tuple[float, ...] | None = None
        if include_embeddings and row.embedding is not None:
            embedding = tuple(float(value) for value in row.embedding)
        candidates.append(
            FamilyCandidate(
                family_id=row.id,
                representative_article_id=row.representative_article_id,
                title_simhash=row.title_simhash,
                body_simhash=row.body_simhash,
                origin_group=row.primary_origin_group,
                representative_time=row.representative_time,
                representative_embedding=embedding,
            )
        )
    return candidates


async def find_embedding_matches(
    session: AsyncSession,
    queries: Sequence[FamilyEmbeddingQuery],
    *,
    since: datetime,
    min_similarity: float,
    max_day_delta: timedelta,
) -> dict[uuid.UUID, FamilyEmbeddingMatch]:
    """Find each query's closest recent family representative by cosine similarity."""
    rows = [
        (query.article_id, list(query.embedding), query.event_time)
        for query in queries
        if query.embedding
    ]
    if not rows:
        return {}

    query_values = typed_values(
        "family_match_queries",
        (
            column("article_id", Article.id.type),
            column("embedding", Article.embedding.type),
            column("event_time", Article.published_at.type),
        ),
        rows,
    )
    representative_time_expr = func.coalesce(
        Article.published_at,
        ArticleFamily.created_at,
    )
    similarity_expr = 1.0 - Article.embedding.cosine_distance(query_values.c.embedding)
    representative_time = representative_time_expr.label("representative_time")
    similarity = similarity_expr.label("similarity")
    match = (
        select(
            ArticleFamily.id.label("family_id"),
            similarity,
            representative_time,
        )
        .join(Article, Article.id == ArticleFamily.representative_article_id)
        .where(ArticleFamily.updated_at >= since)
        .where(Article.embedding.is_not(None))
        .where(similarity_expr >= min_similarity)
        .where(
            or_(
                query_values.c.event_time.is_(None),
                representative_time_expr.is_(None),
                and_(
                    representative_time_expr
                    >= query_values.c.event_time - max_day_delta,
                    representative_time_expr
                    <= query_values.c.event_time + max_day_delta,
                ),
            )
        )
        .order_by(similarity.desc(), ArticleFamily.id)
        .limit(1)
        .correlate(query_values)
        .lateral("best_family")
    )
    stmt = select(
        query_values.c.article_id,
        match.c.family_id,
        match.c.similarity,
        match.c.representative_time,
    ).select_from(query_values.outerjoin(match, true()))
    matches: dict[uuid.UUID, FamilyEmbeddingMatch] = {}
    for row in (await session.execute(stmt)).all():
        if row.family_id is None:
            continue
        matches[row.article_id] = FamilyEmbeddingMatch(
            family_id=row.family_id,
            similarity=float(row.similarity),
            representative_time=row.representative_time,
        )
    return matches


async def apply_family_assignments(
    session: AsyncSession,
    *,
    creations: Sequence[FamilyCreation] = (),
    updates: Sequence[FamilyUpdate] = (),
    assignments: Sequence[ArticleFamilyAssignment] = (),
) -> None:
    """Persist new families, member counts, and article-family links in batches."""
    if creations:
        await session.execute(
            insert(ArticleFamily).values(
                [
                    {
                        "id": item.family_id,
                        "representative_article_id": item.representative_article_id,
                        "title_simhash": item.title_simhash,
                        "body_simhash": item.body_simhash,
                        "primary_origin_group": item.origin_group,
                        "member_count": item.member_count,
                    }
                    for item in creations
                ]
            )
        )
    if updates:
        v = typed_values(
            "family_updates",
            (
                column("family_id", ArticleFamily.id.type),
                column("added_members", ArticleFamily.member_count.type),
                column(
                    "representative_article_id",
                    ArticleFamily.representative_article_id.type,
                ),
                column("title_simhash", ArticleFamily.title_simhash.type),
                column("body_simhash", ArticleFamily.body_simhash.type),
                column("origin_group", ArticleFamily.primary_origin_group.type),
            ),
            [
                (
                    item.family_id,
                    item.added_members,
                    item.representative_article_id,
                    item.title_simhash,
                    item.body_simhash,
                    item.origin_group,
                )
                for item in updates
            ],
        )
        adopt = v.c.representative_article_id.is_not(None)
        await session.execute(
            update(ArticleFamily)
            .where(ArticleFamily.id == v.c.family_id)
            .values(
                member_count=ArticleFamily.member_count + v.c.added_members,
                representative_article_id=case(
                    (adopt, v.c.representative_article_id),
                    else_=ArticleFamily.representative_article_id,
                ),
                title_simhash=case(
                    (adopt, v.c.title_simhash),
                    else_=ArticleFamily.title_simhash,
                ),
                body_simhash=case(
                    (adopt, v.c.body_simhash),
                    else_=ArticleFamily.body_simhash,
                ),
                primary_origin_group=case(
                    (adopt, v.c.origin_group),
                    else_=ArticleFamily.primary_origin_group,
                ),
            )
            .execution_options(synchronize_session=False)
        )
    if assignments:
        v = typed_values(
            "family_assignments",
            (
                column("article_id", Article.id.type),
                column("family_id", Article.family_id.type),
            ),
            [(item.article_id, item.family_id) for item in assignments],
        )
        await session.execute(
            update(Article)
            .where(Article.id == v.c.article_id)
            .values(family_id=v.c.family_id)
            .execution_options(synchronize_session=False)
        )


async def list_for_articles(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
) -> list[ArticleFamily]:
    """Load syndication family rows joined from the given article IDs."""
    if not article_ids:
        return []
    stmt = (
        select(ArticleFamily)
        .join(
            Article,
            Article.family_id == ArticleFamily.id,
        )
        .where(Article.id.in_(article_ids))
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())
