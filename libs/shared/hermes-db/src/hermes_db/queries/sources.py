import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Required, TypedDict
from urllib.parse import urlsplit

from sqlalchemy import case, column, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hermes_db.enums import (
    CredibilityTier,
    SourceFeedProvider,
    SourceFetchPolicy,
    SourceType,
)
from hermes_db.models.source import Source
from hermes_db.queries._values import typed_values
from hermes_db.utils.datetime import ensure_utc


logger = logging.getLogger(__name__)
DEFAULT_SOURCES_PATH = Path(__file__).resolve().parent.parent / "data" / "sources.json"
MAX_BACKOFF_MINUTES = 6 * 60
MAX_SOURCE_ERROR_CHARS = 1000
_BACKOFF_EXPONENT_CAP = 8


class SourceConfigEntry(TypedDict, total=False):
    slug: Required[str]
    name: Required[str]
    url: Required[str]
    feed_url: str | None
    fallback_feed_url: str | None
    feed_provider: str
    source_type: str
    credibility: str
    origin_group: str | None
    country_code: str | None
    language: str | None
    paywall: bool
    fetch_policy: str


@dataclass(frozen=True, slots=True)
class SourceSyncResult:
    inserted: int
    updated: int
    disabled: int
    sources: tuple[Source, ...]


@dataclass(frozen=True, slots=True)
class SourceFetchResult:
    source_id: uuid.UUID
    error: str | None = None


@dataclass(frozen=True, slots=True)
class DueSource:
    id: uuid.UUID
    name: str
    feed_url: str | None
    credibility: CredibilityTier
    fetch_interval_minutes: int = 15
    source_type: SourceType = SourceType.RSS
    url: str | None = None
    slug: str | None = None
    last_fetched_at: datetime | None = None
    origin_group: str | None = None
    country_code: str | None = None
    language: str | None = None
    consecutive_failures: int = 0
    fallback_feed_url: str | None = None


def _fetch_delay(source: Source) -> timedelta:
    minutes = source.fetch_interval_minutes
    failures = source.consecutive_failures or 0
    if failures > 0:
        exponent = min(failures, _BACKOFF_EXPONENT_CAP)
        minutes = min(minutes * 2**exponent, MAX_BACKOFF_MINUTES)
    return timedelta(minutes=minutes)


def _to_due_source(source: Source, last_fetched_at: datetime | None) -> DueSource:
    return DueSource(
        id=source.id,
        name=source.name,
        feed_url=source.feed_url,
        credibility=source.credibility,
        fetch_interval_minutes=source.fetch_interval_minutes,
        source_type=source.source_type,
        url=source.url,
        slug=source.slug,
        last_fetched_at=last_fetched_at,
        origin_group=source.origin_group,
        country_code=source.country_code,
        language=source.language,
        consecutive_failures=source.consecutive_failures or 0,
        fallback_feed_url=source.fallback_feed_url,
    )


def due_sources(
    sources: Sequence[Source],
    *,
    force: bool = False,
    now: datetime | None = None,
) -> list[DueSource]:
    """Filter active sources to those due for fetching."""
    current = ensure_utc(now) if now is not None else datetime.now(UTC)
    due: list[DueSource] = []
    for source in sources:
        if not source.is_active:
            continue
        if source.source_type == SourceType.RSS and not source.feed_url:
            continue
        last = source.last_fetched_at
        if last is None:
            due.append(_to_due_source(source, last_fetched_at=None))
            continue
        last = ensure_utc(last)
        if force or current >= last + _fetch_delay(source):
            due.append(_to_due_source(source, last_fetched_at=last))
    return due


async def get_due_sources(
    session: AsyncSession,
    force: bool = False,
) -> list[DueSource]:
    stmt = select(Source).where(
        Source.is_active.is_(True),
    )
    result = await session.execute(stmt)
    return due_sources(result.scalars().all(), force=force)


async def record_fetch_results(
    session: AsyncSession,
    results: Sequence[SourceFetchResult],
    *,
    recorded_at: datetime | None = None,
) -> None:
    """Record fetch outcomes for a batch of sources in one statement."""
    if not results:
        return
    now = ensure_utc(recorded_at) if recorded_at is not None else datetime.now(UTC)
    rows = [
        (
            result.source_id,
            now,
            None if result.error is None else result.error[:MAX_SOURCE_ERROR_CHARS],
        )
        for result in results
    ]
    v = typed_values(
        "source_fetch_results",
        (
            column("source_id", Source.id.type),
            column("last_fetched_at", Source.last_fetched_at.type),
            column("last_error", Source.last_error.type),
        ),
        rows,
    )
    await session.execute(
        update(Source)
        .where(Source.id == v.c.source_id)
        .values(
            last_fetched_at=v.c.last_fetched_at,
            last_error=v.c.last_error,
            consecutive_failures=case(
                (v.c.last_error.is_not(None), Source.consecutive_failures + 1),
                else_=0,
            ),
        )
        .execution_options(synchronize_session=False)
    )


async def load_sources_config(
    config_path: Path | None = None,
) -> list[SourceConfigEntry]:
    path = config_path or DEFAULT_SOURCES_PATH
    config_text = path.read_text(encoding="utf-8")
    data = json.loads(config_text)

    if not isinstance(data, list):
        raise ValueError(
            f"sources.json must contain a JSON array, got {type(data).__name__}."
        )
    return data


def canonical_domain_from_url(raw: object) -> str | None:
    """Return the registrable host used to label a source's articles."""
    if not isinstance(raw, str) or not (host := urlsplit(raw.strip()).hostname):
        return None
    return host.lower().removeprefix("www.")


async def sync_sources_from_config(
    session: AsyncSession, config_path: Path | None = None
) -> SourceSyncResult:
    all_sources = list((await session.execute(select(Source))).scalars().all())
    by_slug = {source.slug: source for source in all_sources}
    try:
        config_sources = await load_sources_config(config_path)
    except (FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
        logger.error("failed to load sources config: %s. skipping source sync.", exc)
        return SourceSyncResult(
            inserted=0,
            updated=0,
            disabled=0,
            sources=tuple(source for source in all_sources if source.is_active),
        )

    inserted = 0
    updated = 0
    disabled = 0
    config_slugs: set[str] = set()
    active_sources: list[Source] = []

    for entry in config_sources:
        slug = entry["slug"]
        fields: dict[str, object] = {
            "name": entry["name"],
            "url": entry["url"],
            "feed_url": entry.get("feed_url"),
            "fallback_feed_url": entry.get("fallback_feed_url"),
            "feed_provider": SourceFeedProvider(entry.get("feed_provider", "PUBLISHER")),
            "fetch_policy": SourceFetchPolicy(entry.get("fetch_policy", "FULL_TEXT")),
            "paywall": bool(entry.get("paywall", False)),
            "canonical_domain": canonical_domain_from_url(entry["url"]),
            "source_type": SourceType(entry.get("source_type", "RSS")),
            "credibility": CredibilityTier(entry.get("credibility", "TIER_3")),
            "origin_group": entry.get("origin_group"),
            "country_code": entry.get("country_code"),
            "language": entry.get("language"),
            "is_active": True,
        }

        source = by_slug.get(slug)
        if source is None:
            source = Source(slug=slug, **fields)
            session.add(source)
            by_slug[slug] = source
            inserted += 1
            logger.info("inserted new source: %s.", slug)
        else:
            changed = False
            for field, value in fields.items():
                if getattr(source, field) != value:
                    setattr(source, field, value)
                    changed = True
            if changed:
                updated += 1
                logger.info("updated source: %s.", slug)

        if slug not in config_slugs:
            active_sources.append(source)
            config_slugs.add(slug)

    for source in all_sources:
        if source.slug not in config_slugs and source.is_active:
            source.is_active = False
            disabled += 1
            logger.info("disabled source not in config: %s.", source.slug)

    logger.info(
        "source sync prepared: %s inserted, %s updated, %s disabled.",
        inserted,
        updated,
        disabled,
    )
    return SourceSyncResult(
        inserted=inserted,
        updated=updated,
        disabled=disabled,
        sources=tuple(active_sources),
    )
