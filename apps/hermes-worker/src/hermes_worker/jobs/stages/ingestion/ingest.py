import asyncio
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from hermes_ai.utils.sanitization import strip_html_text
from hermes_db.enums import SourceType
from hermes_db.queries import sources as source_queries
from hermes_db.queries.articles import ArticleLedgerRow
from hermes_db.queries.articles import article as article_queries
from hermes_db.queries.sources import DueSource
from hermes_db.utils.datetime import ensure_utc
from hermes_worker.jobs.context import JobContext
from hermes_worker.jobs.errors import format_error
from hermes_worker.jobs.stages.types import StageName, StageStats
from hermes_worker.services.fetchers import (
    BaseFetcher,
    GDELTFetcher,
    ParsedArticle,
    RSSFetcher,
    SitemapFetcher,
)
from hermes_worker.services.urls import canonical_url_hash, canonicalize_url


logger = logging.getLogger(__name__)

MAX_SUMMARY_CHARS: int = 4000


def _is_redundant_summary(title: str, summary: str) -> bool:
    norm_title = " ".join(title.lower().split())
    norm_summary = " ".join(summary.lower().split())
    if not norm_summary or norm_summary == norm_title:
        return True
    if norm_summary.startswith(norm_title):
        remainder = norm_summary.removeprefix(norm_title).lstrip(" -–—|·•")
        return len(remainder) <= 45 and len(remainder.split()) <= 5
    return False


def _select_feed_summary(
    title: str,
    description: str,
    content: str | None,
) -> str | None:
    clean_desc = strip_html_text(description, limit=MAX_SUMMARY_CHARS)
    clean_content = strip_html_text(content, limit=MAX_SUMMARY_CHARS) if content else ""
    if _is_redundant_summary(title, clean_desc):
        if clean_content and not _is_redundant_summary(title, clean_content):
            return clean_content
        return None
    if clean_content and len(clean_content) > len(clean_desc):
        return clean_content
    return clean_desc or None


def normalize_published_at(
    published_at: datetime | None,
    *,
    now: datetime,
    max_age: timedelta,
    future_skew: timedelta,
) -> tuple[datetime | None, bool]:
    if published_at is None:
        return None, False

    value = ensure_utc(published_at)
    if value < now - max_age:
        return None, True
    if value > now + future_skew:
        return now, False
    return value, False


def prepare_rows(
    source: DueSource,
    articles: Sequence[ParsedArticle],
    *,
    now: datetime,
    max_age: timedelta,
    future_skew: timedelta,
) -> tuple[list[ArticleLedgerRow], int, int]:
    rows: list[ArticleLedgerRow] = []
    seen: set[str] = set()
    stale = 0
    invalid = 0

    for article in articles:
        title = " ".join(article.title.split())
        canonical = canonicalize_url(article.url)
        if not title or canonical is None:
            invalid += 1
            continue

        published_at, too_old = normalize_published_at(
            article.published_at,
            now=now,
            max_age=max_age,
            future_skew=future_skew,
        )
        if too_old:
            stale += 1
            continue

        digest = canonical_url_hash(canonical)
        if digest in seen:
            continue
        seen.add(digest)
        summary = _select_feed_summary(title, article.description, article.content)
        rows.append(
            {
                "source_id": source.id,
                "title": title,
                "url": article.url,
                "canonical_url": canonical,
                "canonical_url_hash": digest,
                "feed_summary": summary,
                "published_at": published_at,
                "language": source.language,
            }
        )

    return rows, stale, invalid


class IngestStage:
    name = StageName.INGEST

    def __init__(
        self,
        force: bool = False,
        fetchers: Mapping[SourceType, BaseFetcher] | None = None,
    ) -> None:
        self._force = force
        self._fetchers = fetchers

    async def run(self, ctx: JobContext) -> StageStats:
        stats = StageStats()

        async with ctx.session_factory() as session:
            sync_stats = await source_queries.sync_sources_from_config(session)
            await session.commit()
            sources = await source_queries.get_due_sources(session, force=self._force)
        stats.add("sources_inserted", sync_stats["inserted"])
        stats.add("sources_updated", sync_stats["updated"])
        stats.add("sources_disabled", sync_stats["disabled"])
        stats.add("sources_due", len(sources))
        if not sources:
            return stats

        fetchers: dict[SourceType, BaseFetcher] = (
            dict(self._fetchers)
            if self._fetchers is not None
            else {
                SourceType.RSS: RSSFetcher(
                    user_agent=ctx.settings.article_fetch_user_agent
                ),
                SourceType.GDELT: GDELTFetcher(settings=ctx.settings),
                SourceType.SCRAPE: SitemapFetcher(settings=ctx.settings),
            }
        )
        semaphore = asyncio.Semaphore(ctx.settings.SOURCE_FETCH_CONCURRENCY)
        now = datetime.now(UTC)
        max_age = timedelta(hours=ctx.settings.ARTICLE_MAX_AGE_HOURS)
        future_skew = timedelta(hours=ctx.settings.ARTICLE_FUTURE_SKEW_HOURS)

        async def run_source(source: DueSource) -> dict[str, int]:
            async with semaphore:
                return await self._ingest_source(
                    ctx,
                    source,
                    fetchers,
                    now=now,
                    max_age=max_age,
                    future_skew=future_skew,
                )

        results = await asyncio.gather(*(run_source(source) for source in sources))
        for counters in results:
            for name, value in counters.items():
                stats.add(name, value)

        return stats

    async def _ingest_source(
        self,
        ctx: JobContext,
        source: DueSource,
        fetchers: Mapping[SourceType, BaseFetcher],
        *,
        now: datetime,
        max_age: timedelta,
        future_skew: timedelta,
    ) -> dict[str, int]:
        counters: dict[str, int] = dict.fromkeys(
            (
                "fetched",
                "entries",
                "inserted",
                "duplicates",
                "stale",
                "invalid",
                "errors",
            ),
            0,
        )

        try:
            fetcher = fetchers.get(source.source_type)
            if fetcher is None:
                raise LookupError(
                    f"no fetcher for source type {source.source_type.value}"
                )
            articles = await fetcher.fetch_articles(source)
        except Exception as exc:
            return await self._fail_source(ctx, source, counters, exc)

        counters["fetched"] = 1
        counters["entries"] = len(articles)
        rows, counters["stale"], counters["invalid"] = prepare_rows(
            source,
            articles,
            now=now,
            max_age=max_age,
            future_skew=future_skew,
        )

        inserted = 0
        if rows:
            try:
                async with ctx.session_factory() as session:
                    inserted = await article_queries.insert_ledger_rows(session, rows)
                    await session.commit()
            except Exception as exc:
                return await self._fail_source(ctx, source, counters, exc)

        counters["inserted"] = inserted
        counters["duplicates"] = len(rows) - inserted
        await self._record_health(ctx, source, error=None)
        return counters

    async def _fail_source(
        self,
        ctx: JobContext,
        source: DueSource,
        counters: dict[str, int],
        exc: Exception,
    ) -> dict[str, int]:
        message = format_error(exc)
        logger.warning("source '%s' failed: %s.", source.name, message)
        counters["errors"] += 1
        await self._record_health(ctx, source, error=message)
        return counters

    async def _record_health(
        self,
        ctx: JobContext,
        source: DueSource,
        error: str | None,
    ) -> None:
        try:
            async with ctx.session_factory() as session:
                await source_queries.record_fetch_result(
                    session, source.id, error=error
                )
                await session.commit()
        except Exception as exc:
            logger.warning(
                "failed to record fetch health for source '%s': %s.",
                source.name,
                exc,
            )
