import asyncio
import logging
import uuid
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import batched
from hermes_ai import ConfigurationError, HermesAi
from hermes_ai.models.labels import LabelArticleInput
from hermes_db.enums import ArticleBodySource, IngestStatus, SourceFetchPolicy
from hermes_db.queries.articles import (
    AnalysisArticle,
    FamilyCandidate,
)
from hermes_db.queries.articles import (
    article as article_queries,
)
from hermes_db.queries.articles import (
    family as family_queries,
)
from hermes_db.queries.articles import (
    label as label_queries,
)
from hermes_db.queries.articles import (
    queue as queue_queries,
)
from sqlalchemy.ext.asyncio import AsyncSession
from hermes_worker.jobs.context import BudgetExhaustedError, JobContext
from hermes_worker.jobs.errors import format_error
from hermes_worker.jobs.stages.types import StageName, StageStats
from hermes_worker.services.families import (
    MAX_DAY_DELTA,
    MIN_EMBEDDING_SIMILARITY,
    FamilyMatch,
    find_family,
    origin_group,
)
from hermes_worker.services.fetch import BodyFetcher, FetchResult
from hermes_worker.services.labels import (
    GateDecision,
    LabelPayload,
    SelectedText,
    build_embedding_text,
    build_label_input,
    build_text_hashes,
    embedding_input_hash,
    evaluate_gate,
    label_input_hash,
    payload_from_row,
    select_text,
    to_label_payload,
)


logger = logging.getLogger(__name__)

ANALYZE_CONCURRENCY = 3


@dataclass(frozen=True, slots=True)
class _PreparedGroup:
    """In-memory output of slow network/AI work for one batch of articles."""

    articles: tuple[AnalysisArticle, ...]
    payloads: dict[uuid.UUID, LabelPayload]
    decisions: dict[uuid.UUID, GateDecision]
    vectors: dict[uuid.UUID, list[float]]
    embedding_texts: dict[uuid.UUID, str]
    selected: dict[uuid.UUID, SelectedText]
    failures: tuple[tuple[AnalysisArticle, str], ...]


def _apply_candidate_updates(
    candidates: list[FamilyCandidate],
    *,
    created: Sequence[FamilyCandidate],
    adopted: Mapping[uuid.UUID, FamilyCandidate],
) -> None:
    """Merge committed family creations and representative updates into the cache."""
    if created:
        candidates.extend(created)
    if adopted:
        for index, candidate in enumerate(candidates):
            replacement = adopted.get(candidate.family_id)
            if replacement is not None:
                candidates[index] = replacement


def _needs_family_match(prepared: _PreparedGroup) -> bool:
    return any(
        prepared.payloads.get(article.id) is not None
        and not prepared.decisions[article.id].rejected
        and prepared.vectors.get(article.id) is not None
        and article.family_id is None
        for article in prepared.articles
    )


class AnalyzeStage:
    name = StageName.ANALYZE

    def __init__(self, *, fetcher: BodyFetcher | None = None) -> None:
        self._fetcher = fetcher

    async def run(self, ctx: JobContext) -> StageStats:
        settings = ctx.settings
        stats = StageStats()
        max_articles = min(
            settings.ARTICLE_ANALYZE_BATCH_SIZE,
            ctx.budget.remaining_llm_calls * settings.ARTICLE_LABEL_BATCH_SIZE,
        )
        if max_articles <= 0:
            stats.add("budget_empty")
            return stats

        # 1. claim new articles and load their source fetch policies.
        article_ids = await self._claim(ctx, max_articles)
        stats.add("claimed", len(article_ids))
        if not article_ids:
            return stats

        async with ctx.session_factory() as session:
            articles = await article_queries.load_for_analysis(
                session,
                article_ids,
            )
        stats.add("loaded", len(articles))

        # 2. split into prompt-sized groups and run http/llm work concurrently
        # with no DB connections held open.
        groups = [
            list(group)
            for group in batched(
                articles,
                settings.ARTICLE_LABEL_BATCH_SIZE,
                strict=False,
            )
        ]
        results = await self._prepare_groups(ctx, groups, stats)

        # 3. Persist each group sequentially so syndication families stay consistent.
        failures: list[tuple[AnalysisArticle, str]] = []
        budget_exhausted = False
        cached_candidates: list[FamilyCandidate] | None = None
        candidate_since = datetime.now(UTC) - timedelta(
            days=settings.ARTICLE_FAMILY_WINDOW_DAYS
        )

        for group, result in zip(groups, results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                if isinstance(result, BudgetExhaustedError):
                    async with ctx.session_factory() as session:
                        await queue_queries.release(
                            session,
                            [article.id for article in group],
                        )
                        await session.commit()
                    budget_exhausted = True
                    continue
                if isinstance(result, ConfigurationError):
                    raise result
                logger.error(
                    "analyze group failed: %s.",
                    format_error(result),
                    exc_info=True,
                )
                failures.extend((article, format_error(result)) for article in group)
                continue
            if result is None:
                continue

            try:
                if _needs_family_match(result) and cached_candidates is None:
                    async with ctx.session_factory() as read_session:
                        cached_candidates = await family_queries.recent_candidates(
                            read_session,
                            since=candidate_since,
                            limit=None,
                            include_embeddings=False,
                        )
                await self._persist_group(
                    ctx,
                    result,
                    candidate_since=candidate_since,
                    cached_candidates=cached_candidates,
                    stats=stats,
                )
                if result.failures:
                    failures.extend(result.failures)
            except Exception as exc:
                logger.error(
                    "analyze persistence failed: %s.",
                    format_error(exc),
                    exc_info=True,
                )
                failures.extend((article, format_error(exc)) for article in group)

        # 4. Requeue or fail any articles that errored in steps 2–3.
        if failures:
            await self._fail_articles(ctx, failures, stats)
        if budget_exhausted:
            stats.add("budget_exhausted")
            logger.warning("llm budget exhausted during analyze.")

        return stats

    async def _claim(
        self,
        ctx: JobContext,
        limit: int,
    ) -> list[uuid.UUID]:
        async with ctx.session_factory() as session:
            claimed_ids = await queue_queries.claim_ids(
                session,
                status=IngestStatus.NEW,
                limit=limit,
                worker_id=ctx.identity.id,
                max_attempts=ctx.settings.ARTICLE_MAX_ATTEMPTS,
            )
            await session.commit()
        return claimed_ids

    async def _prepare_groups(
        self,
        ctx: JobContext,
        groups: list[list[AnalysisArticle]],
        stats: StageStats,
    ) -> list[_PreparedGroup | None | BaseException]:
        """Fetch bodies, reuse or compute labels, gate, and embed groups concurrently."""
        settings = ctx.settings
        semaphore = asyncio.Semaphore(ANALYZE_CONCURRENCY)

        async def prepare_one(
            group: list[AnalysisArticle],
            fetcher: BodyFetcher,
        ) -> _PreparedGroup | None:
            if not group:
                return None
            async with semaphore:
                ai = ctx.require_ai()
                selected_by_id = await self._fetch_and_save_text(
                    ctx, group, fetcher, stats
                )
                payloads, group_failures = await self._label_group(
                    ctx,
                    ai=ai,
                    group=group,
                    selected_by_id=selected_by_id,
                    stats=stats,
                )
                decisions, accepted = self._apply_gate(group, payloads, stats)
                vectors, embedding_texts = await self._embed_accepted(
                    ai, accepted, stats
                )
                return _PreparedGroup(
                    articles=tuple(group),
                    payloads=payloads,
                    decisions=decisions,
                    vectors=vectors,
                    embedding_texts=embedding_texts,
                    selected=selected_by_id,
                    failures=tuple(group_failures),
                )

        fetcher_ctx = (
            nullcontext(self._fetcher)
            if self._fetcher is not None
            else BodyFetcher(
                user_agent=settings.article_fetch_user_agent,
                connect_timeout=settings.ARTICLE_FETCH_CONNECT_TIMEOUT_SECONDS,
                read_timeout=settings.ARTICLE_FETCH_READ_TIMEOUT_SECONDS,
                max_bytes=settings.ARTICLE_FETCH_MAX_BYTES,
                max_redirects=settings.ARTICLE_FETCH_MAX_REDIRECTS,
                per_host_concurrency=settings.ARTICLE_FETCH_PER_HOST_CONCURRENCY,
                min_body_chars=settings.ARTICLE_BODY_MIN_CHARS,
            )
        )
        async with fetcher_ctx as fetcher:
            return await asyncio.gather(
                *(prepare_one(group, fetcher) for group in groups),
                return_exceptions=True,
            )

    async def _fetch_and_save_text(
        self,
        ctx: JobContext,
        group: list[AnalysisArticle],
        fetcher: BodyFetcher,
        stats: StageStats,
    ) -> dict[uuid.UUID, SelectedText]:
        async def fetch_one(article: AnalysisArticle) -> FetchResult | None:
            if (
                article.paywall
                or article.fetch_policy != SourceFetchPolicy.FULL_TEXT
            ):
                stats.add("fetch_skipped")
                return None
            result = await fetcher.fetch(article.url)
            stats.add("fetch_attempted")
            stats.add(f"fetch_{result.reason.value}")
            return result

        fetched = await asyncio.gather(*(fetch_one(article) for article in group))
        selected = [
            select_text(article, result)
            for article, result in zip(group, fetched, strict=True)
        ]

        async with ctx.session_factory() as session:
            for article, text in zip(group, selected, strict=True):
                stats.add(
                    f"text_{text.body_source.value.lower()}"
                    if text.body_source is not None
                    else "text_missing"
                )
                title_hash, body_hash = build_text_hashes(
                    title=article.title,
                    text=text.text,
                )
                await article_queries.save_text(
                    session,
                    article.id,
                    body_source=text.body_source,
                    body_simhash=body_hash,
                    title_simhash=title_hash,
                    word_count=text.word_count,
                    input_quality=text.input_quality,
                    fetch_http_status=text.http_status,
                )
            await session.commit()

        return {
            article.id: text
            for article, text in zip(group, selected, strict=True)
        }

    async def _label_group(
        self,
        ctx: JobContext,
        *,
        ai: HermesAi,
        group: list[AnalysisArticle],
        selected_by_id: Mapping[uuid.UUID, SelectedText],
        stats: StageStats,
    ) -> tuple[dict[uuid.UUID, LabelPayload], list[tuple[AnalysisArticle, str]]]:
        labeler = ai.labels
        async with ctx.session_factory() as session:
            rows = await label_queries.list_labels(
                session,
                [article.id for article in group],
                labeler.prompt_version,
            )
        existing = {row.article_id: row for row in rows}

        digest_by_id: dict[uuid.UUID, str] = {}
        inputs_to_label: list[LabelArticleInput] = []
        owner_by_index: dict[int, uuid.UUID] = {}
        payloads: dict[uuid.UUID, LabelPayload] = {}
        reused = 0

        for index, article in enumerate(group):
            text = selected_by_id[article.id]
            label_input = build_label_input(
                index=index,
                article=article,
                body=(
                    text.text
                    if text.body_source == ArticleBodySource.FULL_TEXT
                    else None
                ),
            )
            digest = label_input_hash(label_input)
            digest_by_id[article.id] = digest

            row = existing.get(article.id)
            if row is not None and row.input_hash == digest:
                payloads[article.id] = payload_from_row(row)
                reused += 1
                continue

            inputs_to_label.append(label_input)
            owner_by_index[label_input.index] = article.id

        stats.add("labels_reused", reused)
        failures: list[tuple[AnalysisArticle, str]] = []
        if not inputs_to_label:
            return payloads, failures

        ctx.budget.reserve_llm_calls(1)
        stats.add("label_calls")
        response = await labeler.label(inputs_to_label)
        article_by_id = {article.id: article for article in group}

        if response is None:
            for article_id in owner_by_index.values():
                failures.append((article_by_id[article_id], "labeler failed"))
            return payloads, failures

        before = len(payloads)
        for extraction in response.labels:
            article_id = owner_by_index.get(extraction.index)
            if article_id is None:
                logger.warning(
                    "dropping label for unknown batch index %s.",
                    extraction.index,
                )
                continue
            payloads[article_id] = to_label_payload(
                extraction,
                input_hash=digest_by_id[article_id],
            )
        stats.add("labels_new", len(payloads) - before)

        for article_id in owner_by_index.values():
            if article_id not in payloads:
                failures.append((article_by_id[article_id], "labeler missing index"))

        return payloads, failures

    @staticmethod
    def _apply_gate(
        group: Sequence[AnalysisArticle],
        payloads: Mapping[uuid.UUID, LabelPayload],
        stats: StageStats,
    ) -> tuple[dict[uuid.UUID, GateDecision], list[tuple[AnalysisArticle, LabelPayload]]]:
        decisions: dict[uuid.UUID, GateDecision] = {}
        accepted: list[tuple[AnalysisArticle, LabelPayload]] = []

        for article in group:
            payload = payloads.get(article.id)
            if payload is None:
                continue
            decision = evaluate_gate(payload)
            decisions[article.id] = decision
            if decision.rejected:
                stage_name = decision.stage.value.lower() if decision.stage else "gate"
                stats.add(f"rejected_{stage_name}")
            else:
                accepted.append((article, payload))

        return decisions, accepted

    @staticmethod
    async def _embed_accepted(
        ai: HermesAi,
        accepted: Sequence[tuple[AnalysisArticle, LabelPayload]],
        stats: StageStats,
    ) -> tuple[dict[uuid.UUID, list[float]], dict[uuid.UUID, str]]:
        vectors: dict[uuid.UUID, list[float]] = {}
        embedding_texts: dict[uuid.UUID, str] = {}
        if not accepted:
            return vectors, embedding_texts

        texts: list[str] = []
        for article, payload in accepted:
            text = build_embedding_text(payload, title=article.title)
            embedding_texts[article.id] = text
            texts.append(text)

        embed_results = await ai.llm.gen_embeddings(texts, input_type="passage")
        stats.add("embed_calls")

        for (article, _payload), vector in zip(accepted, embed_results, strict=True):
            if vector is None:
                stats.add("embed_failed")
            else:
                vectors[article.id] = vector
                stats.add("embedded")

        return vectors, embedding_texts

    async def _persist_group(
        self,
        ctx: JobContext,
        prepared: _PreparedGroup,
        *,
        candidate_since: datetime,
        cached_candidates: list[FamilyCandidate] | None,
        stats: StageStats,
    ) -> None:
        settings = ctx.settings
        labeler = ctx.require_ai().labels
        model_name = labeler.model_name or settings.LLM_MODEL or "unknown"

        # Work on a per-transaction copy so a failed commit never pollutes the shared cache.
        group_candidates = (
            list(cached_candidates) if cached_candidates is not None else []
        )
        created_candidates: list[FamilyCandidate] = []
        adopted_candidates: dict[uuid.UUID, FamilyCandidate] = {}

        async with ctx.session_factory() as session:
            for article in prepared.articles:
                payload = prepared.payloads.get(article.id)
                if payload is None:
                    continue

                await label_queries.upsert_label(
                    session,
                    article.id,
                    labeler.prompt_version,
                    model_name,
                    payload,
                    returning=False,
                )
                decision = prepared.decisions[article.id]
                if decision.rejected:
                    await article_queries.finalize(
                        session,
                        article.id,
                        status=IngestStatus.REJECTED,
                        reject_stage=decision.stage,
                        reject_reason=decision.reason,
                    )
                    continue

                vector = prepared.vectors.get(article.id)
                if vector is None:
                    await self._finalize_missing_embedding(
                        session,
                        article,
                        max_attempts=settings.ARTICLE_MAX_ATTEMPTS,
                        stats=stats,
                    )
                    continue

                await article_queries.save_embedding(
                    session,
                    article.id,
                    model=settings.EMBED_MODEL or "unknown",
                    embedding=vector,
                    input_hash=embedding_input_hash(
                        prepared.embedding_texts[article.id]
                    ),
                )
                await self._assign_family(
                    session,
                    article=article,
                    payload=payload,
                    text=prepared.selected[article.id],
                    vector=vector,
                    candidate_since=candidate_since,
                    group_candidates=group_candidates,
                    created_candidates=created_candidates,
                    adopted_candidates=adopted_candidates,
                    stats=stats,
                )
                await article_queries.finalize(
                    session,
                    article.id,
                    status=IngestStatus.LABELED,
                )

            await session.commit()

        if cached_candidates is not None and (created_candidates or adopted_candidates):
            _apply_candidate_updates(
                cached_candidates,
                created=created_candidates,
                adopted=adopted_candidates,
            )

    @staticmethod
    async def _finalize_missing_embedding(
        session: AsyncSession,
        article: AnalysisArticle,
        *,
        max_attempts: int,
        stats: StageStats,
    ) -> None:
        retry_status = (
            IngestStatus.NEW
            if article.attempt_count < max_attempts
            else IngestStatus.FAILED
        )
        stats.add(
            "embed_retry" if retry_status == IngestStatus.NEW else "embed_terminal"
        )
        await article_queries.finalize(
            session,
            article.id,
            status=retry_status,
            error="embedding unavailable",
        )

    @staticmethod
    async def _assign_family(
        session: AsyncSession,
        *,
        article: AnalysisArticle,
        payload: LabelPayload,
        text: SelectedText,
        vector: Sequence[float],
        candidate_since: datetime,
        group_candidates: list[FamilyCandidate],
        created_candidates: list[FamilyCandidate],
        adopted_candidates: dict[uuid.UUID, FamilyCandidate],
        stats: StageStats,
    ) -> None:
        title_hash, body_hash = build_text_hashes(
            title=article.title,
            text=text.text,
        )
        if article.family_id is not None:
            stats.add("family_existing")
            return
        if title_hash is None:
            stats.add("family_skipped")
            return

        origin = origin_group(
            source_origin_group=article.source_origin_group,
            source_slug=article.source_slug,
        )
        event_time = payload.event_time or article.published_at
        match = find_family(
            group_candidates,
            title_simhash=title_hash,
            body_simhash=body_hash,
            embedding=vector,
            event_time=event_time,
        )
        if match is None or match.score < 1.0:
            min_similarity = max(
                MIN_EMBEDDING_SIMILARITY,
                match.score if match is not None else 0.0,
            )
            embedding_match = await family_queries.find_best_embedding_match(
                session,
                embedding=vector,
                since=candidate_since,
                min_similarity=min_similarity,
                event_time=event_time,
                max_day_delta=MAX_DAY_DELTA,
            )
            if embedding_match is not None and (
                match is None or embedding_match.similarity > match.score
            ):
                match = FamilyMatch(
                    family_id=embedding_match.family_id,
                    rule="embedding",
                    score=embedding_match.similarity,
                    representative_time=embedding_match.representative_time,
                )

        def make_candidate(family_id: uuid.UUID) -> FamilyCandidate:
            return FamilyCandidate(
                family_id=family_id,
                representative_article_id=article.id,
                title_simhash=title_hash,
                body_simhash=body_hash,
                origin_group=origin,
                representative_time=event_time,
                representative_embedding=tuple(vector),
            )

        if match is not None:
            adopt = (
                event_time is not None
                and match.representative_time is not None
                and event_time < match.representative_time
            )
            await family_queries.add_member(
                session,
                family_id=match.family_id,
                article_id=article.id,
                title_simhash=title_hash,
                body_simhash=body_hash,
                origin_group=origin,
                adopt_representative=adopt,
            )
            if adopt:
                updated = make_candidate(match.family_id)
                adopted_candidates[match.family_id] = updated
                _apply_candidate_updates(
                    group_candidates,
                    created=(),
                    adopted={match.family_id: updated},
                )
            stats.add("family_members")
            return

        family_id = await family_queries.create(
            session,
            article_id=article.id,
            title_simhash=title_hash,
            body_simhash=body_hash,
            origin_group=origin,
        )
        new_candidate = make_candidate(family_id)
        created_candidates.append(new_candidate)
        group_candidates.append(new_candidate)
        stats.add("families_created")

    @staticmethod
    async def _fail_articles(
        ctx: JobContext,
        failures: Sequence[tuple[AnalysisArticle, str]],
        stats: StageStats,
    ) -> None:
        async with ctx.session_factory() as session:
            for article, error in failures:
                status = await queue_queries.fail_id(
                    session,
                    article_id=article.id,
                    attempt_count=article.attempt_count,
                    error=error[:2000],
                    max_attempts=ctx.settings.ARTICLE_MAX_ATTEMPTS,
                )
                stats.add(
                    "failed_terminal"
                    if status == IngestStatus.FAILED
                    else "failed_retry"
                )
            await session.commit()
