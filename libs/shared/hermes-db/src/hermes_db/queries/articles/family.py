from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.models.articles.article import Article
from hermes_db.models.articles.article_family import ArticleFamily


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


async def find_best_embedding_match(
    session: AsyncSession,
    *,
    embedding: Sequence[float],
    since: datetime,
    min_similarity: float,
    event_time: datetime | None,
    max_day_delta: timedelta,
) -> FamilyEmbeddingMatch | None:
    """Find the closest syndication family representative by pgvector cosine similarity."""
    if not embedding:
        return None

    representative_time_expr = func.coalesce(
        Article.published_at,
        ArticleFamily.created_at,
    )
    representative_time = representative_time_expr.label("representative_time")
    distance = Article.embedding.cosine_distance(list(embedding))
    similarity_expr = 1.0 - distance
    similarity = similarity_expr.label("similarity")

    stmt = (
        select(
            ArticleFamily.id,
            similarity,
            representative_time,
        )
        .join(
            Article,
            Article.id == ArticleFamily.representative_article_id,
        )
        .where(ArticleFamily.updated_at >= since)
        .where(Article.embedding.is_not(None))
        .where(similarity_expr >= min_similarity)
    )
    if event_time is not None:
        stmt = stmt.where(
            or_(
                representative_time_expr.is_(None),
                and_(
                    representative_time_expr >= event_time - max_day_delta,
                    representative_time_expr <= event_time + max_day_delta,
                ),
            )
        )

    stmt = stmt.order_by(similarity.desc()).limit(1)
    row = (await session.execute(stmt)).first()
    if row is None:
        return None
    return FamilyEmbeddingMatch(
        family_id=row.id,
        similarity=float(row.similarity),
        representative_time=row.representative_time,
    )


async def create(
    session: AsyncSession,
    *,
    article_id: uuid.UUID,
    title_simhash: str,
    body_simhash: str | None,
    origin_group: str,
) -> uuid.UUID:
    """Create a new syndication family seeded by a single representative article."""
    family = ArticleFamily(
        id=uuid.uuid4(),
        representative_article_id=article_id,
        title_simhash=title_simhash,
        body_simhash=body_simhash,
        primary_origin_group=origin_group,
        member_count=1,
    )
    session.add(family)
    await session.flush()
    family_id = family.id
    await session.execute(
        update(Article)
        .where(Article.id == article_id)
        .values(family_id=family_id)
        .execution_options(synchronize_session=False)
    )
    return family_id


async def add_member(
    session: AsyncSession,
    *,
    family_id: uuid.UUID,
    article_id: uuid.UUID,
    title_simhash: str,
    body_simhash: str | None,
    origin_group: str,
    adopt_representative: bool = False,
) -> None:
    """Attach an article to an existing syndication family."""
    values: dict[str, object] = {
        "member_count": ArticleFamily.member_count + 1,
    }
    if adopt_representative:
        values.update(
            {
                "representative_article_id": article_id,
                "title_simhash": title_simhash,
                "body_simhash": body_simhash,
                "primary_origin_group": origin_group,
            }
        )
    await session.execute(
        update(ArticleFamily)
        .where(ArticleFamily.id == family_id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    await session.execute(
        update(Article)
        .where(Article.id == article_id)
        .values(family_id=family_id)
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
