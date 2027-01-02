"""Tests for the CLUSTER stage decision and bulk persistence phases."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from hermes_ai import (
    DEFAULT_CATEGORY_COLOR,
    PREDEFINED_CATEGORIES,
    PairDecision,
    PairJudgeResponse,
    PairJudgment,
)
from hermes_db.enums import (
    ArticleCategory,
    AssignmentMethod,
    ClusterDecisionKind,
    EventForm,
    EventScope,
    ImpactLevel,
    VerificationStatus,
)
from hermes_db.queries.events import AssignableArticle, EventCandidate
from hermes_db.queries.events.membership import EventAggregate
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.events.cluster import ClusterStage
from hermes_worker.services.pair_hashes import cluster_pair_hash


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "DB_PASSWORD": "worker-secret-pass",
        "EVENT_CLUSTER_BATCH_SIZE": 100,
        "EVENT_CLUSTER_WINDOW_DAYS": 7,
        "EVENT_CLUSTER_JUDGE_BATCH_SIZE": 10,
        "EVENT_CLUSTER_LLM_PAIRS_PER_RUN": 40,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


class _SessionFactory:
    def __init__(self) -> None:
        self.sessions: list[AsyncMock] = []

    def __call__(self) -> AsyncMock:
        session = AsyncMock()
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)
        self.sessions.append(session)
        return cm


def _context(
    settings: Settings,
    *,
    budget: int = 10,
    ai: object | None = None,
) -> tuple[JobContext, _SessionFactory]:
    factory = _SessionFactory()
    ctx = JobContext(
        settings=settings,
        engine=MagicMock(),
        session_factory=factory,  # type: ignore[arg-type]
        identity=WorkerId(hostname="host", pid=1),
        budget=LlmBudget(max_llm_calls=budget),
        ai=ai,  # type: ignore[arg-type]
    )
    return ctx, factory


def _article(
    *,
    fact: str = "Explosion struck the market.",
    published_at: datetime = NOW,
    event_time: datetime | None = NOW,
    has_embedding: bool = True,
    category: ArticleCategory = ArticleCategory.CONFLICT,
    scope: EventScope = EventScope.CITY,
    severity: int | None = 4,
    locations: tuple[dict[str, object], ...] = (
        {"name": "Kyiv", "country_code": "UA"},
    ),
    entities: tuple[dict[str, object], ...] = ({"name": "Kyiv"},),
) -> AssignableArticle:
    return AssignableArticle(
        id=uuid.uuid4(),
        title="Market explosion",
        published_at=published_at,
        has_embedding=has_embedding,
        fact=fact,
        event_time=event_time,
        category=category,
        event_form=EventForm.INCIDENT,
        severity=severity,
        scope=scope,
        entities=entities,
        locations=locations,
    )


def _candidate(
    *,
    embedding_similarity: float = 1.0,
    member_hash: str | None = "hash",
    locations: tuple[dict[str, object], ...] = (
        {"name": "Kyiv", "country_code": "UA"},
    ),
    entities: frozenset[str] = frozenset({"kyiv"}),
) -> EventCandidate:
    return EventCandidate(
        id=uuid.uuid4(),
        ai_headline="Explosion struck market",
        ai_summary="Explosion struck the market.",
        category="CONFLICT",
        scope=EventScope.CITY,
        event_time=NOW,
        latest_published_at=NOW,
        country_code="UA",
        latitude=None,
        longitude=None,
        member_hash=member_hash,
        embedding_similarity=embedding_similarity,
        locations=locations,
        entities=entities,
        event_form=EventForm.INCIDENT,
    )


def _ai(
    response: PairJudgeResponse | None,
    *,
    prompt_version: str = "v1",
    model_name: str = "test-model",
) -> tuple[MagicMock, MagicMock]:
    judge = MagicMock()
    judge.prompt_version = prompt_version
    judge.model_name = model_name
    judge.decide = AsyncMock(return_value=response)
    ai = MagicMock()
    ai.judge = judge
    return ai, judge


def _response(
    *decisions: tuple[int, PairDecision, float],
) -> PairJudgeResponse:
    return PairJudgeResponse(
        decisions=[
            PairJudgment(index=index, decision=decision, confidence=confidence)
            for index, decision, confidence in decisions
        ]
    )


def _aggregates(*event_ids: uuid.UUID) -> dict[uuid.UUID, EventAggregate]:
    return {
        event_id: EventAggregate(
            article_count=1,
            source_count=1,
            family_count=1,
            independent_origin_count=1,
            verification_status=VerificationStatus.SINGLE_SOURCE,
            latest_published_at=NOW,
            first_published_at=NOW,
        )
        for event_id in event_ids
    }


class TestDecisionAndApply:
    def test_auto_attachments_and_new_clusters_persist_in_one_transaction(
        self,
    ) -> None:
        article = _article()
        candidate = _candidate()
        new_article = _article(
            fact="Flooding closed the highway.",
            category=ArticleCategory.DISASTER,
            locations=({"name": "Lviv", "country_code": "UA"},),
            entities=({"name": "Lviv"},),
        )
        new_event_id = uuid.uuid4()
        ctx, factory = _context(_settings())

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(
                    return_value=(
                        [article, new_article],
                        {article.id: [candidate], new_article.id: []},
                    )
                ),
            ) as load_batch,
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.get_batch_similarities",
                new=AsyncMock(),
            ) as similarities,
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(return_value=[new_event_id]),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(
                    return_value=_aggregates(candidate.id, new_event_id),
                ),
            ) as recompute_many,
            patch(
                "hermes_worker.jobs.stages.events.cluster.save_cached_decisions",
                new=AsyncMock(),
            ) as save_cached,
        ):
            stats = _run_stage(ctx)

        similarities.assert_not_awaited()
        load_batch.assert_awaited_once()
        save_cached.assert_not_awaited()
        create_events.assert_awaited_once()
        seeds = create_events.await_args.args[1]
        assert len(seeds) == 1
        seed = seeds[0]
        assert seed.headline == new_article.fact
        assert seed.summary == new_article.fact
        assert seed.category == "DISASTER"
        assert seed.category_color == PREDEFINED_CATEGORIES["DISASTER"]["color"]
        assert seed.impact_level is ImpactLevel.MAJOR
        assert seed.scope is EventScope.CITY
        assert seed.event_time == NOW
        assert seed.first_reported_at == NOW
        assert seed.latest_published_at == NOW
        assert seed.location_name == "Lviv"
        assert seed.country_code == "UA"
        assert seed.locations == ({"name": "Lviv", "country_code": "UA"},)

        assign_members.assert_awaited_once()
        assignments = {
            item.article_id: item for item in assign_members.await_args.args[1]
        }
        assert set(assignments) == {article.id, new_article.id}
        attached = assignments[article.id]
        assert attached.event_id == candidate.id
        assert attached.method is AssignmentMethod.AUTO
        assert attached.confidence == pytest.approx(1.0)
        created = assignments[new_article.id]
        assert created.event_id == new_event_id
        assert created.method is AssignmentMethod.AUTO
        assert created.confidence == 1.0
        assert created.score_breakdown == {"band": "new_event"}

        recompute_many.assert_awaited_once()
        assert recompute_many.await_args.args[1] == [candidate.id, new_event_id]
        assert recompute_many.await_args.kwargs["finalize"] is True
        assert isinstance(recompute_many.await_args.kwargs["now"], datetime)

        assert len(factory.sessions) == 2
        apply_session = factory.sessions[-1]
        apply_session.commit.assert_awaited_once()
        apply_session.rollback.assert_not_awaited()
        apply_session.execute.assert_not_awaited()

        assert stats.counters == {
            "articles": 2,
            "attached_auto": 1,
            "events_created": 1,
        }

    def test_gray_pair_same_attaches_and_caches_only_new_decisions(self) -> None:
        article = _article()
        candidate = _candidate(embedding_similarity=0.1)
        ai, judge = _ai(_response((0, PairDecision.SAME, 0.9)))
        ctx, factory = _context(_settings(), ai=ai)

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(return_value=([article], {article.id: [candidate]})),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(return_value=_aggregates(candidate.id)),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.save_cached_decisions",
                new=AsyncMock(),
            ) as save_cached,
            patch(
                "hermes_worker.jobs.stages.events.cluster.load_cached_decisions",
                new=AsyncMock(return_value={}),
            ),
        ):
            stats = _run_stage(ctx)

        judge.decide.assert_awaited_once()
        inputs = judge.decide.await_args.args[0]
        assert len(inputs) == 1
        assert inputs[0].index == 0
        assert inputs[0].left.headline == article.title
        assert inputs[0].left.summary is None
        assert inputs[0].left.fact == article.fact
        assert inputs[0].right.headline == candidate.ai_headline

        save_cached.assert_awaited_once()
        entries = save_cached.await_args.args[1]
        assert len(entries) == 1
        assert entries[0] == {
            "pair_hash": cluster_pair_hash(
                article.id,
                candidate.id,
                candidate.member_hash,
                "v1",
            ),
            "decision": ClusterDecisionKind.SAME,
            "confidence": 0.9,
            "model": "test-model",
            "prompt_version": "v1",
        }

        create_events.assert_not_awaited()
        assignments = assign_members.await_args.args[1]
        assert len(assignments) == 1
        assert assignments[0].event_id == candidate.id
        assert assignments[0].method is AssignmentMethod.LLM
        assert assignments[0].confidence == 0.9

        assert len(factory.sessions) == 2
        assert factory.sessions[-1].commit.await_count == 1
        assert stats.counters == {
            "articles": 1,
            "judge_calls": 1,
            "decision_same": 1,
            "attached_llm": 1,
        }

    def test_budget_exhaustion_defers_existing_gray_article(self) -> None:
        article = _article()
        candidate = _candidate(embedding_similarity=0.1)
        ai, judge = _ai(_response((0, PairDecision.SAME, 0.9)))
        ctx, factory = _context(_settings(), budget=0, ai=ai)

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(return_value=([article], {article.id: [candidate]})),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(),
            ) as recompute_many,
            patch(
                "hermes_worker.jobs.stages.events.cluster.save_cached_decisions",
                new=AsyncMock(),
            ) as save_cached,
            patch(
                "hermes_worker.jobs.stages.events.cluster.load_cached_decisions",
                new=AsyncMock(return_value={}),
            ),
        ):
            stats = _run_stage(ctx)

        judge.decide.assert_not_awaited()
        create_events.assert_not_awaited()
        assign_members.assert_not_awaited()
        recompute_many.assert_not_awaited()
        save_cached.assert_not_awaited()
        assert len(factory.sessions) == 1
        assert all(session.commit.await_count == 0 for session in factory.sessions)
        assert stats.counters == {
            "articles": 1,
            "judge_deferred": 1,
        }

    def test_cached_same_decision_attaches_without_llm_call(self) -> None:
        article = _article()
        candidate = _candidate(embedding_similarity=0.1)
        pair_hash = cluster_pair_hash(
            article.id,
            candidate.id,
            candidate.member_hash,
            "v1",
        )
        ai, judge = _ai(None)
        ctx, factory = _context(_settings(), ai=ai)

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(return_value=([article], {article.id: [candidate]})),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(return_value=_aggregates(candidate.id)),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.save_cached_decisions",
                new=AsyncMock(),
            ) as save_cached,
            patch(
                "hermes_worker.jobs.stages.events.cluster.load_cached_decisions",
                new=AsyncMock(
                    return_value={
                        pair_hash: SimpleNamespace(
                            decision=ClusterDecisionKind.SAME,
                            confidence=0.88,
                        )
                    }
                ),
            ),
        ):
            stats = _run_stage(ctx)

        judge.decide.assert_not_awaited()
        create_events.assert_not_awaited()
        save_cached.assert_not_awaited()
        assignments = assign_members.await_args.args[1]
        assert len(assignments) == 1
        assert assignments[0].method is AssignmentMethod.LLM
        assert assignments[0].confidence == 0.88
        assert len(factory.sessions) == 2
        assert factory.sessions[-1].commit.await_count == 1
        assert stats.counters == {
            "articles": 1,
            "judge_cached": 1,
            "attached_llm": 1,
        }

    def test_persistence_failure_rolls_back_whole_batch_and_propagates(self) -> None:
        article = _article()
        candidate = _candidate()
        new_article = _article(
            fact="Flooding closed the highway.",
            category=ArticleCategory.DISASTER,
            locations=({"name": "Lviv", "country_code": "UA"},),
            entities=({"name": "Lviv"},),
        )
        new_event_id = uuid.uuid4()
        ctx, factory = _context(_settings())

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(
                    return_value=(
                        [article, new_article],
                        {article.id: [candidate], new_article.id: []},
                    )
                ),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(return_value=[new_event_id]),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(side_effect=RuntimeError("db down")),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(),
            ),
            pytest.raises(RuntimeError, match="db down"),
        ):
            _run_stage(ctx)

        create_events.assert_awaited_once()
        apply_session = factory.sessions[-1]
        apply_session.rollback.assert_awaited_once()
        apply_session.commit.assert_not_awaited()


class TestSameRunFormation:
    def _pair(self) -> tuple[AssignableArticle, AssignableArticle]:
        earlier = _article(event_time=NOW - timedelta(hours=1))
        later = _article()
        return earlier, later

    def test_same_run_gray_same_joins_single_new_cluster(self) -> None:
        earlier, later = self._pair()
        new_event_id = uuid.uuid4()
        ai, judge = _ai(_response((0, PairDecision.SAME, 0.85)))
        ctx, factory = _context(_settings(), ai=ai)

        with (
            patch.object(
                JobContext,
                "require_geocoder",
                side_effect=AssertionError("clustering must not geocode"),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(
                    return_value=(
                        [later, earlier],
                        {later.id: [], earlier.id: []},
                    )
                ),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.get_batch_similarities",
                new=AsyncMock(
                    return_value={
                        frozenset({earlier.id, later.id}): 0.1,
                    }
                ),
            ) as similarities,
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(return_value=[new_event_id]),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(return_value=_aggregates(new_event_id)),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.save_cached_decisions",
                new=AsyncMock(),
            ) as save_cached,
            patch(
                "hermes_worker.jobs.stages.events.cluster.load_cached_decisions",
                new=AsyncMock(),
            ) as load_cached,
        ):
            stats = _run_stage(ctx)

        similarities.assert_awaited_once()
        assert set(similarities.await_args.args[1]) == {earlier.id, later.id}
        load_cached.assert_not_awaited()
        judge.decide.assert_awaited_once()
        save_cached.assert_not_awaited()
        assert ctx.geocoder is None
        assert ctx.geocode_session is None

        create_events.assert_awaited_once()
        seeds = create_events.await_args.args[1]
        assert len(seeds) == 1
        assert seeds[0].headline == earlier.fact
        assert seeds[0].locations == ({"name": "Kyiv", "country_code": "UA"},)

        assignments = {
            item.article_id: item for item in assign_members.await_args.args[1]
        }
        assert set(assignments) == {earlier.id, later.id}
        seed_assignment = assignments[earlier.id]
        assert seed_assignment.event_id == new_event_id
        assert seed_assignment.method is AssignmentMethod.AUTO
        assert seed_assignment.confidence == 1.0
        assert seed_assignment.score_breakdown == {"band": "new_event"}
        member_assignment = assignments[later.id]
        assert member_assignment.event_id == new_event_id
        assert member_assignment.method is AssignmentMethod.LLM
        assert member_assignment.confidence == 0.85

        assert factory.sessions[-1].commit.await_count == 1
        assert stats.counters == {
            "articles": 2,
            "judge_calls": 1,
            "decision_same": 1,
            "attached_llm": 1,
            "events_created": 1,
        }

    def test_same_run_budget_exhaustion_defers_article_without_duplicate_event(
        self,
    ) -> None:
        earlier, later = self._pair()
        new_event_id = uuid.uuid4()
        ai, judge = _ai(_response((0, PairDecision.SAME, 0.85)))
        ctx, factory = _context(_settings(), budget=0, ai=ai)

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(
                    return_value=(
                        [later, earlier],
                        {later.id: [], earlier.id: []},
                    )
                ),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.get_batch_similarities",
                new=AsyncMock(return_value={frozenset({earlier.id, later.id}): 0.1}),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(return_value=[new_event_id]),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(return_value=_aggregates(new_event_id)),
            ),
        ):
            stats = _run_stage(ctx)

        judge.decide.assert_not_awaited()
        create_events.assert_awaited_once()
        seeds = create_events.await_args.args[1]
        assert len(seeds) == 1
        assert seeds[0].headline == earlier.fact
        assignments = assign_members.await_args.args[1]
        assert len(assignments) == 1
        assert assignments[0].article_id == earlier.id
        assert factory.sessions[-1].commit.await_count == 1
        assert stats.counters == {
            "articles": 2,
            "judge_deferred": 1,
            "events_created": 1,
        }

    def test_same_run_different_plus_deferred_pair_still_defers_article(self) -> None:
        seed_a = _article(
            event_time=NOW - timedelta(hours=2),
            entities=({"name": "Alpha"},),
        )
        seed_b = _article(
            event_time=NOW - timedelta(hours=1),
            entities=({"name": "Beta"},),
        )
        later = _article(
            entities=({"name": "Alpha"}, {"name": "Beta"}),
        )
        new_event_id = uuid.uuid4()
        ai, judge = _ai(_response((0, PairDecision.DIFFERENT, 0.9)))
        ctx, factory = _context(
            _settings(EVENT_CLUSTER_JUDGE_BATCH_SIZE=1),
            budget=1,
            ai=ai,
        )

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(
                    return_value=(
                        [later, seed_b, seed_a],
                        {later.id: [], seed_b.id: [], seed_a.id: []},
                    )
                ),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.get_batch_similarities",
                new=AsyncMock(
                    return_value={
                        frozenset({seed_a.id, later.id}): 0.5,
                        frozenset({seed_b.id, later.id}): 0.4,
                    }
                ),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(return_value=[new_event_id, uuid.uuid4()]),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(),
            ),
        ):
            stats = _run_stage(ctx)

        judge.decide.assert_awaited_once()
        seeds = create_events.await_args.args[1]
        assert len(seeds) == 2
        assignments = assign_members.await_args.args[1]
        assert {item.article_id for item in assignments} == {seed_a.id, seed_b.id}
        assert factory.sessions[-1].commit.await_count == 1
        assert stats.counters == {
            "articles": 3,
            "judge_deferred": 1,
            "judge_calls": 1,
            "decision_different": 1,
            "events_created": 2,
        }

    def test_same_run_failed_judge_forms_separate_clusters(self) -> None:
        earlier, later = self._pair()
        first_event_id, second_event_id = uuid.uuid4(), uuid.uuid4()
        ai, judge = _ai(None)
        ctx, factory = _context(_settings(), ai=ai)

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(
                    return_value=(
                        [later, earlier],
                        {later.id: [], earlier.id: []},
                    )
                ),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.get_batch_similarities",
                new=AsyncMock(return_value={frozenset({earlier.id, later.id}): 0.1}),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(return_value=[first_event_id, second_event_id]),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(
                    return_value=_aggregates(first_event_id, second_event_id)
                ),
            ),
        ):
            stats = _run_stage(ctx)

        judge.decide.assert_awaited_once()
        create_events.assert_awaited_once()
        assert len(create_events.await_args.args[1]) == 2
        assignments = assign_members.await_args.args[1]
        assert len(assignments) == 2
        assert {item.event_id for item in assignments} == {
            first_event_id,
            second_event_id,
        }
        assert factory.sessions[-1].commit.await_count == 1
        assert stats.counters == {
            "articles": 2,
            "judge_calls": 1,
            "judge_failed": 1,
            "events_created": 2,
        }

    def test_later_article_auto_attaches_to_earlier_seed(self) -> None:
        earlier = _article(event_time=NOW - timedelta(hours=1))
        later = _article()
        new_event_id = uuid.uuid4()
        ctx, factory = _context(_settings())

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(
                    return_value=(
                        [later, earlier],
                        {later.id: [], earlier.id: []},
                    )
                ),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.get_batch_similarities",
                new=AsyncMock(return_value={frozenset({earlier.id, later.id}): 1.0}),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(return_value=[new_event_id]),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ) as assign_members,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(return_value=_aggregates(new_event_id)),
            ),
        ):
            stats = _run_stage(ctx)

        create_events.assert_awaited_once()
        assert len(create_events.await_args.args[1]) == 1
        assignments = assign_members.await_args.args[1]
        assert len(assignments) == 2
        assert factory.sessions[-1].commit.await_count == 1
        assert stats.counters == {
            "articles": 2,
            "attached_auto": 1,
            "events_created": 1,
        }


class TestStageBoundaries:
    def test_no_articles_returns_empty_stats_without_ai(self) -> None:
        ctx, factory = _context(_settings())

        with patch(
            "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
            new=AsyncMock(return_value=([], {})),
        ):
            stats = _run_stage(ctx)

        assert stats.counters == {}
        assert len(factory.sessions) == 1
        assert factory.sessions[0].commit.await_count == 0

    def test_unmatched_cluster_seed_uses_category_color_and_severity(self) -> None:
        article = _article(
            category=ArticleCategory.HEALTH,
            severity=5,
            locations=(),
            entities=(),
        )
        new_event_id = uuid.uuid4()
        ctx, _factory = _context(_settings())

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.load_clustering_batch",
                new=AsyncMock(return_value=([article], {article.id: []})),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.assignment.create_events",
                new=AsyncMock(return_value=[new_event_id]),
            ) as create_events,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.assign_members",
                new=AsyncMock(),
            ),
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute_many",
                new=AsyncMock(return_value=_aggregates(new_event_id)),
            ),
        ):
            _run_stage(ctx)

        seed = create_events.await_args.args[1][0]
        assert seed.category == "HEALTH"
        assert seed.category_color == PREDEFINED_CATEGORIES["HEALTH"]["color"]
        assert seed.impact_level is ImpactLevel.CRITICAL
        assert seed.location_name is None
        assert seed.country_code is None
        assert seed.locations == ()
        assert seed.category_color != DEFAULT_CATEGORY_COLOR


def _run_stage(ctx: JobContext):
    return asyncio.run(ClusterStage().run(ctx))
