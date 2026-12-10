import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from hermes_ai.models.labels import (
    ArticleLabelBatchResponse,
    ArticleLabelExtraction,
    LabelArticleInput,
)
from hermes_db.enums import (
    ArticleBodySource,
    ArticleCategory,
    ArticleCertainty,
    ArticleType,
    EventForm,
    EventScope,
    IngestStatus,
    SourceFetchPolicy,
)
from hermes_db.services import (
    AnalysisArticle,
    FamilyCandidate,
    FamilyEmbeddingMatch,
)
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.ingestion.analyze import AnalyzeStage
from hermes_worker.services.fetch import FetchResult
from hermes_worker.services.fingerprints import simhash_hex
from hermes_worker.services.labels import build_label_input, label_input_hash


NOW = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)
PROMPT_VERSION = "label-v1"


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        DB_PASSWORD="worker-secret-pass",
        LLM_MODEL="test/label-model",
        EMBED_MODEL="test/embed-model",
        ARTICLE_LABEL_BATCH_SIZE=10,
        ARTICLE_ANALYZE_BATCH_SIZE=50,
    )


def _article(
    *,
    fetch_policy: SourceFetchPolicy = SourceFetchPolicy.SUMMARY_ONLY,
    paywall: bool = False,
    family_id: uuid.UUID | None = None,
    attempt_count: int = 0,
) -> AnalysisArticle:
    return AnalysisArticle(
        id=uuid.uuid4(),
        title="Earthquake strikes coastal city",
        url="https://news.example.com/story",
        feed_summary="Twelve people died after a magnitude 6.1 earthquake.",
        published_at=NOW,
        language="en",
        attempt_count=attempt_count,
        family_id=family_id,
        source_name="Example News",
        source_slug="example-news",
        source_origin_group="example",
        fetch_policy=fetch_policy,
        paywall=paywall,
    )


def _label(
    *,
    index: int = 0,
    is_event: bool = True,
    article_type: ArticleType = ArticleType.BREAKING,
    specificity: int = 4,
    reject_reason: str | None = None,
) -> ArticleLabelExtraction:
    return ArticleLabelExtraction(
        index=index,
        is_event=is_event,
        article_type=article_type.value,
        event_form=EventForm.INCIDENT.value if is_event else None,
        category=ArticleCategory.DISASTER.value,
        specificity=specificity,
        consequence=4,
        certainty=ArticleCertainty.REPORTED.value,
        fact=(
            "A magnitude 6.1 earthquake struck the coastal city on Tuesday."
            if is_event
            else None
        ),
        event_time=NOW,
        locations=[{"name": "Coastal City", "country_code": "EX"}],
        entities=[{"name": "Coastal City", "kind": "LOCATION"}],
        scale_facts={"deaths": 12},
        severity=4,
        scope=EventScope.CITY.value,
        confidence=0.9,
        evidence_quote="A magnitude 6.1 earthquake struck the coastal city.",
        reject_reason=reject_reason,
    )


class _Labeler:
    prompt_version = PROMPT_VERSION
    model_name = "test/label-model"

    def __init__(self, response: ArticleLabelBatchResponse | None) -> None:
        self.response = response
        self.calls: list[list[LabelArticleInput]] = []

    async def label(
        self,
        inputs: list[LabelArticleInput],
    ) -> ArticleLabelBatchResponse | None:
        self.calls.append(inputs)
        return self.response


class _Embedder:
    def __init__(self, *, available: bool = True) -> None:
        self.calls: list[list[str]] = []
        self.input_types: list[str] = []
        self._available = available

    async def gen_embeddings(
        self, texts: list[str], input_type: str = "passage"
    ) -> list[list[float] | None]:
        self.calls.append(texts)
        self.input_types.append(input_type)
        if not self._available:
            return [None] * len(texts)
        return [[1.0, 0.0, 0.0] for _ in texts]


class _Ai:
    def __init__(
        self,
        response: ArticleLabelBatchResponse | None,
        *,
        embedding_available: bool = True,
    ) -> None:
        self.labels = _Labeler(response)
        self.llm = _Embedder(available=embedding_available)


class _Fetcher:
    def __init__(self) -> None:
        self.calls = 0

    async def fetch(self, url: str) -> FetchResult:
        self.calls += 1
        raise AssertionError(f"unexpected fetch for {url}")


def _session_factory(
    sessions: list[AsyncMock],
) -> Callable[[], AsyncMock]:
    def factory() -> AsyncMock:
        session = AsyncMock()
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)
        sessions.append(session)
        return cm

    return factory


def _context(ai: _Ai) -> JobContext:
    sessions: list[AsyncMock] = []
    return JobContext(
        settings=_settings(),
        engine=MagicMock(),
        session_factory=_session_factory(sessions),
        identity=WorkerId(hostname="host", pid=1),
        budget=LlmBudget(max_llm_calls=10),
        ai=ai,
    )


def _patch_services(
    *,
    articles: list[AnalysisArticle],
    label_rows: list[object] | None = None,
    candidates: list[object] | None = None,
) -> tuple[MagicMock, MagicMock, MagicMock, MagicMock]:
    analysis = MagicMock()
    analysis.load_for_analysis = AsyncMock(return_value=articles)
    analysis.save_text = AsyncMock()
    analysis.save_embedding = AsyncMock()
    analysis.finalize = AsyncMock()

    labels = MagicMock()
    labels.list_labels = AsyncMock(return_value=label_rows or [])
    labels.upsert_label = AsyncMock()

    families = MagicMock()
    families.recent_candidates = AsyncMock(return_value=candidates or [])
    families.find_best_embedding_match = AsyncMock(return_value=None)
    families.create = AsyncMock(return_value=uuid.uuid4())
    families.add_member = AsyncMock()

    queue = MagicMock()
    queue.claim_ids = AsyncMock(
        return_value=[article.id for article in articles]
    )
    queue.fail_id = AsyncMock(return_value=IngestStatus.NEW)
    queue.release = AsyncMock()
    return analysis, labels, families, queue


def _run(
    stage: AnalyzeStage,
    ctx: JobContext,
    *,
    analysis: MagicMock,
    labels: MagicMock,
    families: MagicMock,
    queue: MagicMock,
) -> dict[str, int]:
    with (
        patch(
            "hermes_worker.jobs.stages.ingestion.analyze.ArticleQueue",
            return_value=queue,
        ),
        patch(
            "hermes_worker.jobs.stages.ingestion.analyze.ArticleService",
            return_value=analysis,
        ),
        patch(
            "hermes_worker.jobs.stages.ingestion.analyze.ArticleLabelService",
            return_value=labels,
        ),
        patch(
            "hermes_worker.jobs.stages.ingestion.analyze.ArticleFamilyService",
            return_value=families,
        ),
    ):
        return asyncio.run(stage.run(ctx)).counters


def test_analyze_accepts_event_and_creates_family() -> None:
    article = _article()
    ai = _Ai(ArticleLabelBatchResponse(labels=[_label()]))
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(articles=[article])

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["claimed"] == 1
    assert stats["loaded"] == 1
    assert stats["fetch_skipped"] == 1
    assert stats["text_feed_summary"] == 1
    assert stats["labels_new"] == 1
    assert stats["label_calls"] == 1
    assert stats["embedded"] == 1
    assert stats["families_created"] == 1
    assert ai.llm.input_types == ["passage"]

    analysis.save_text.assert_awaited_once()
    save_text_kwargs = analysis.save_text.await_args.kwargs
    assert save_text_kwargs["body_source"] == ArticleBodySource.FEED_SUMMARY

    labels.upsert_label.assert_awaited_once()
    assert labels.upsert_label.await_args.args[1] == PROMPT_VERSION
    assert labels.upsert_label.await_args.kwargs["returning"] is False

    analysis.save_embedding.assert_awaited_once()
    assert analysis.save_embedding.await_args.kwargs["model"] == "test/embed-model"

    families.create.assert_awaited_once()
    analysis.finalize.assert_awaited_once()
    assert analysis.finalize.await_args.kwargs["status"] == IngestStatus.LABELED
    assert len(ai.llm.calls) == 1


def test_analyze_persists_rejected_label_without_embedding() -> None:
    article = _article()
    ai = _Ai(
        ArticleLabelBatchResponse(
            labels=[
                _label(
                    is_event=False,
                    article_type=ArticleType.OPINION,
                    specificity=1,
                    reject_reason="opinion column",
                )
            ]
        )
    )
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(articles=[article])

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["rejected_label"] == 1
    assert "embedded" not in stats
    labels.upsert_label.assert_awaited_once()
    families.create.assert_not_awaited()
    analysis.save_embedding.assert_not_awaited()
    analysis.finalize.assert_awaited_once()
    assert analysis.finalize.await_args.kwargs["status"] == IngestStatus.REJECTED
    assert analysis.finalize.await_args.kwargs["reject_reason"].startswith("not_event:")
    assert ai.llm.calls == []


def test_analyze_reuses_matching_label_without_calling_llm() -> None:
    article = _article()
    label_input = build_label_input(index=0, article=article, body=None)
    digest = label_input_hash(label_input)
    row = SimpleNamespace(
        article_id=article.id,
        is_event=True,
        article_type=ArticleType.BREAKING,
        event_time=NOW,
        severity=4,
        scope=EventScope.CITY,
        confidence=0.9,
        fact="A magnitude 6.1 earthquake struck the coastal city.",
        scale_facts={"deaths": 12},
        entities=[{"name": "Coastal City", "kind": "LOCATION"}],
        locations=[{"name": "Coastal City", "country_code": "EX"}],
        category=ArticleCategory.DISASTER,
        event_form=EventForm.INCIDENT,
        specificity=4,
        consequence=4,
        certainty=ArticleCertainty.REPORTED,
        reject_reason=None,
        input_hash=digest,
        evidence_quote="A magnitude 6.1 earthquake struck the coastal city.",
    )
    ai = _Ai(None)
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(
        articles=[article],
        label_rows=[row],
    )

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["labels_reused"] == 1
    assert "label_calls" not in stats
    assert ctx.budget.used_llm_calls == 0
    assert ai.labels.calls == []
    labels.upsert_label.assert_awaited_once()
    analysis.finalize.assert_awaited_once()
    assert analysis.finalize.await_args.kwargs["status"] == IngestStatus.LABELED


def test_analyze_requeues_when_embedding_is_unavailable() -> None:
    article = _article()

    ai = _Ai(
        ArticleLabelBatchResponse(labels=[_label()]),
        embedding_available=False,
    )
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(articles=[article])

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["embed_failed"] == 1
    assert stats["embed_retry"] == 1
    families.create.assert_not_awaited()
    analysis.finalize.assert_awaited_once()
    assert analysis.finalize.await_args.kwargs["status"] == IngestStatus.NEW
    assert analysis.finalize.await_args.kwargs["error"] == "embedding unavailable"


def test_analyze_marks_terminal_after_max_attempts() -> None:
    article = _article(attempt_count=5)

    ai = _Ai(
        ArticleLabelBatchResponse(labels=[_label()]),
        embedding_available=False,
    )
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(articles=[article])

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["embed_terminal"] == 1
    assert analysis.finalize.await_args.kwargs["status"] == IngestStatus.FAILED


def test_analyze_skips_when_budget_is_empty() -> None:
    article = _article()
    ai = _Ai(ArticleLabelBatchResponse(labels=[_label()]))
    ctx = _context(ai)
    ctx.budget = LlmBudget(max_llm_calls=0)
    analysis, labels, families, queue = _patch_services(articles=[article])

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats == {"budget_empty": 1}
    queue.claim_ids.assert_not_awaited()


def test_analyze_adds_member_to_existing_family() -> None:
    family_id = uuid.uuid4()
    article = _article(family_id=family_id)
    ai = _Ai(ArticleLabelBatchResponse(labels=[_label()]))
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(articles=[article])

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["family_existing"] == 1
    families.add_member.assert_not_awaited()
    families.create.assert_not_awaited()
    analysis.finalize.assert_awaited_once()
    assert analysis.finalize.await_args.kwargs["status"] == IngestStatus.LABELED


class _SequenceLabeler:
    prompt_version = PROMPT_VERSION
    model_name = "test/label-model"

    def __init__(self, responses: list[ArticleLabelBatchResponse]) -> None:
        self._responses = list(responses)

    async def label(
        self,
        _inputs: list[LabelArticleInput],
    ) -> ArticleLabelBatchResponse | None:
        return self._responses.pop(0)


def _batch_context(
    ai: _Ai,
    *,
    label_batch_size: int = 1,
    sessions: list[AsyncMock] | None = None,
) -> JobContext:
    settings = Settings(
        _env_file=None,
        DB_PASSWORD="worker-secret-pass",
        LLM_MODEL="test/label-model",
        EMBED_MODEL="test/embed-model",
        ARTICLE_LABEL_BATCH_SIZE=label_batch_size,
        ARTICLE_ANALYZE_BATCH_SIZE=50,
    )
    session_list = sessions if sessions is not None else []
    return JobContext(
        settings=settings,
        engine=MagicMock(),
        session_factory=_session_factory(session_list),
        identity=WorkerId(hostname="host", pid=1),
        budget=LlmBudget(max_llm_calls=10),
        ai=ai,
    )


def test_analyze_loads_recent_candidates_once_across_batches() -> None:
    articles = [_article(), _article()]
    ai = _Ai(ArticleLabelBatchResponse(labels=[_label(index=0)]))
    ctx = _batch_context(ai, label_batch_size=1)
    analysis, labels, families, queue = _patch_services(articles=articles)

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert families.recent_candidates.await_count == 1
    assert families.recent_candidates.await_args.kwargs["limit"] is None
    assert (
        families.recent_candidates.await_args.kwargs["include_embeddings"] is False
    )
    assert stats["families_created"] == 1
    assert stats["family_members"] == 1


def test_analyze_does_not_leak_uncommitted_families_on_rollback() -> None:
    articles = [_article(), _article()]
    sessions: list[AsyncMock] = []
    ai = _Ai(ArticleLabelBatchResponse(labels=[_label(index=0)]))
    ctx = _batch_context(ai, label_batch_size=1, sessions=sessions)
    analysis, labels, families, queue = _patch_services(articles=articles)

    # Sessions opened in order: claim, load, group1 save_text, group1 list_labels,
    # group2 save_text, group2 list_labels, read_candidates, group1 persist (fail),
    # group2 persist, failures persist.
    def _factory() -> AsyncMock:
        session = AsyncMock()
        if len(sessions) == 7:
            session.commit.side_effect = RuntimeError("commit failed")
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)
        sessions.append(session)
        return cm

    ctx.session_factory = _factory
    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["failed_retry"] == 1
    assert families.create.await_count == 2
    families.add_member.assert_not_awaited()


def test_analyze_updates_adopted_representative_across_batches() -> None:
    earlier = NOW - timedelta(hours=4)
    middle = NOW - timedelta(hours=3)
    article_1 = _article()
    article_2 = _article()
    title_hash = simhash_hex(article_1.title)
    assert title_hash is not None
    existing = FamilyCandidate(
        family_id=uuid.uuid4(),
        representative_article_id=uuid.uuid4(),
        title_simhash=title_hash,
        body_simhash=None,
        origin_group="wire",
        representative_time=NOW,
        representative_embedding=(1.0, 0.0, 0.0),
    )

    label_1 = _label(index=0)
    label_1.event_time = earlier
    label_2 = _label(index=0)
    label_2.event_time = middle
    ai = _Ai(None)
    ai.labels = _SequenceLabeler(
        [
            ArticleLabelBatchResponse(labels=[label_1]),
            ArticleLabelBatchResponse(labels=[label_2]),
        ]
    )
    ctx = _batch_context(ai, label_batch_size=1)
    analysis, labels, families, queue = _patch_services(
        articles=[article_1, article_2],
        candidates=[existing],
    )

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["family_members"] == 2
    assert families.recent_candidates.await_count == 1
    assert families.add_member.await_args_list[0].kwargs["adopt_representative"] is True
    assert (
        families.add_member.await_args_list[1].kwargs["adopt_representative"] is False
    )


def test_analyze_applies_same_batch_create_and_adopt_to_next_batch() -> None:
    later = NOW
    earlier = NOW - timedelta(hours=4)
    middle = NOW - timedelta(hours=3)
    articles = [_article(), _article(), _article()]

    g1_label_0 = _label(index=0)
    g1_label_0.event_time = later
    g1_label_1 = _label(index=1)
    g1_label_1.event_time = earlier
    g2_label_0 = _label(index=0)
    g2_label_0.event_time = middle

    ai = _Ai(None)
    ai.labels = _SequenceLabeler(
        [
            ArticleLabelBatchResponse(labels=[g1_label_0, g1_label_1]),
            ArticleLabelBatchResponse(labels=[g2_label_0]),
        ]
    )
    ctx = _batch_context(ai, label_batch_size=2)
    analysis, labels, families, queue = _patch_services(articles=articles)

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["families_created"] == 1
    assert stats["family_members"] == 2
    assert families.add_member.await_args_list[0].kwargs["adopt_representative"] is True
    assert (
        families.add_member.await_args_list[1].kwargs["adopt_representative"] is False
    )


def test_analyze_uses_sql_embedding_match_when_simhash_misses() -> None:
    article = _article()
    matched_family_id = uuid.uuid4()
    ai = _Ai(ArticleLabelBatchResponse(labels=[_label()]))
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(articles=[article])
    families.find_best_embedding_match = AsyncMock(
        return_value=FamilyEmbeddingMatch(
            family_id=matched_family_id,
            similarity=0.985,
            representative_time=NOW,
        )
    )

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["family_members"] == 1
    assert "families_created" not in stats
    families.create.assert_not_awaited()
    families.find_best_embedding_match.assert_awaited_once()
    assert families.add_member.await_args.kwargs["family_id"] == matched_family_id


def test_analyze_skips_sql_embedding_lookup_on_exact_simhash_match() -> None:
    article = _article()
    title_hash = simhash_hex(article.title)
    assert title_hash is not None
    existing = FamilyCandidate(
        family_id=uuid.uuid4(),
        representative_article_id=uuid.uuid4(),
        title_simhash=title_hash,
        body_simhash=None,
        origin_group="wire",
        representative_time=NOW,
        representative_embedding=None,
    )
    ai = _Ai(ArticleLabelBatchResponse(labels=[_label()]))
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(
        articles=[article],
        candidates=[existing],
    )

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["family_members"] == 1
    families.find_best_embedding_match.assert_not_awaited()


def test_analyze_prefers_higher_scoring_sql_embedding_over_partial_simhash() -> None:
    article = _article()
    body_hash = simhash_hex(article.feed_summary or "")
    assert body_hash is not None
    partial_family_id = uuid.uuid4()
    better_family_id = uuid.uuid4()
    flipped_body_hash = f"{(int(body_hash, 16) ^ 0x1):016x}"
    unrelated_title_hash = simhash_hex("Central bank monetary policy announcement")
    assert unrelated_title_hash is not None
    partial = FamilyCandidate(
        family_id=partial_family_id,
        representative_article_id=uuid.uuid4(),
        title_simhash=unrelated_title_hash,
        body_simhash=flipped_body_hash,
        origin_group="wire",
        representative_time=NOW,
        representative_embedding=None,
    )
    ai = _Ai(ArticleLabelBatchResponse(labels=[_label()]))
    ctx = _context(ai)
    analysis, labels, families, queue = _patch_services(
        articles=[article],
        candidates=[partial],
    )
    families.find_best_embedding_match = AsyncMock(
        return_value=FamilyEmbeddingMatch(
            family_id=better_family_id,
            similarity=0.99,
            representative_time=NOW,
        )
    )

    stats = _run(
        AnalyzeStage(fetcher=_Fetcher()),
        ctx,
        analysis=analysis,
        labels=labels,
        families=families,
        queue=queue,
    )

    assert stats["family_members"] == 1
    assert (
        families.find_best_embedding_match.await_args.kwargs["min_similarity"]
        == 1.0 - 1 / 64
    )
    assert families.add_member.await_args.kwargs["family_id"] == better_family_id
