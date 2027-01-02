from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.models.articles.article_label import ArticleLabel
from hermes_db.protocols import ArticleLabelData
from hermes_db.utils.datetime import ensure_utc


@dataclass(frozen=True, slots=True)
class LabelUpsert:
    article_id: uuid.UUID
    label: ArticleLabelData


async def get_label(
    session: AsyncSession,
    article_id: uuid.UUID,
    prompt_version: str,
) -> ArticleLabel | None:
    """Fetch a stored label for an article and prompt version."""
    stmt = (
        select(ArticleLabel)
        .where(ArticleLabel.article_id == article_id)
        .where(ArticleLabel.prompt_version == prompt_version)
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none()


async def has_label(
    session: AsyncSession,
    article_id: uuid.UUID,
    prompt_version: str,
) -> bool:
    """Return True when a label exists for an article and prompt version."""
    stmt = (
        select(ArticleLabel.id)
        .where(ArticleLabel.article_id == article_id)
        .where(ArticleLabel.prompt_version == prompt_version)
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none() is not None


async def upsert_labels(
    session: AsyncSession,
    rows: Sequence[LabelUpsert],
    *,
    prompt_version: str,
    model: str,
) -> None:
    """Insert or update article labels keyed by (article_id, prompt_version)."""
    if not rows:
        return
    payloads = [
        {
            "id": uuid.uuid4(),
            "article_id": row.article_id,
            "prompt_version": prompt_version,
            "model": model,
            "is_event": row.label.is_event,
            "article_type": row.label.article_type,
            "event_time": (
                ensure_utc(row.label.event_time)
                if row.label.event_time is not None
                else None
            ),
            "severity": row.label.severity,
            "scope": row.label.scope,
            "confidence": row.label.confidence,
            "fact": row.label.fact,
            "scale_facts": row.label.scale_facts,
            "category": row.label.category,
            "event_form": row.label.event_form,
            "specificity": row.label.specificity,
            "consequence": row.label.consequence,
            "certainty": row.label.certainty,
            "reject_reason": row.label.reject_reason,
            "input_hash": row.label.input_hash,
            "evidence_quote": row.label.evidence_quote,
            "entities": row.label.entities,
            "locations": row.label.locations,
        }
        for row in rows
    ]
    stmt = pg_insert(ArticleLabel).values(payloads)
    update_keys = [
        key for key in payloads[0] if key not in {"id", "article_id", "prompt_version"}
    ]
    await session.execute(
        stmt.on_conflict_do_update(
            constraint="uq_article_labels_article_prompt",
            set_={
                **{key: stmt.excluded[key] for key in update_keys},
                "labeled_at": func.now(),
            },
        )
    )


async def list_labels(
    session: AsyncSession,
    article_ids: Sequence[uuid.UUID],
    prompt_version: str,
) -> list[ArticleLabel]:
    if not article_ids:
        return []
    stmt = (
        select(ArticleLabel)
        .where(ArticleLabel.article_id.in_(article_ids))
        .where(ArticleLabel.prompt_version == prompt_version)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())
