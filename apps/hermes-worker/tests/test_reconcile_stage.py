"""Tests for reconcile merge selection, survivor choice, and budget handling."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from hermes_ai import (
    PairDecision,
    PairJudgeResponse,
    PairJudgment,
)
from hermes_db.enums import EventScope, EventStatus, VerificationStatus
from hermes_db.queries.events import (
    EventAggregate,
    EventPairState,
    MergeRedirect,
    canonical_pair_key,
)
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.events.reconcile import (
    ReconcileStage,
    _candidate_pairs,
    _event_side,
    _pair_hash,
    _survivor_rank,
)


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "DB_PASSWORD": "worker-secret-pass",
        "EVENT_RECONCILE_LIMIT": 200,
        "EVENT_RECONCILE_WINDOW_HOURS": 72,
        "EVENT_MERGE_LLM_PAIRS_PER_RUN": 25,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def _context(
    settings: Settings,
    *,
    budget: int = 10,
    ai: object | None = None,
) -> tuple[JobContext, AsyncMock]:
    session = AsyncMock()
    session_cm = AsyncMock()
    session_cm.__aenter__ = AsyncMock(return_value=session)
    session_cm.__aexit__ = AsyncMock(return_value=False)

    ctx = JobContext(
        settings=settings,
        engine=MagicMock(),
        session_factory=MagicMock(return_value=session_cm),
        identity=WorkerId(hostname="host", pid=1),
        budget=LlmBudget(max_llm_calls=budget),
        ai=ai,  # type: ignore[arg-type]
    )
    return ctx, session


def _state(
    *,
    article_count: int = 2,
    first_reported_at: datetime = NOW,
    country_code: str | None = "UA",
    latitude: float | None = 50.45,
    longitude: float | None = 30.52,
    location_name: str | None = "Kyiv",
    event_time: datetime = NOW,
    embedding_model: str | None = "test-embed",
    category: str = "CONFLICT",
    scope: EventScope = EventScope.CITY,
    actors: tuple[dict[str, object], ...] = (),
) -> EventPairState:
    return EventPairState(
        id=uuid.uuid4(),
        ai_headline="Explosion hits market",
        ai_summary="An explosion struck the central market.",
        category=category,
        event_time=event_time,
        latest_published_at=event_time,
        first_reported_at=first_reported_at,
        country_code=country_code,
        location_name=location_name,
        latitude=latitude,
        longitude=longitude,
        embedding_model=embedding_model,
        member_hash="hash",
        article_count=article_count,
        thread_id=None,
        status=EventStatus.ACTIVE,
        scope=scope,
        actors=actors,
    )


class TestCandidatePairs:
    def test_keeps_duplicate_pairs_sorted_by_score(self) -> None:
        first = _state()
        second = _state()
        third = _state()

        pairs = _candidate_pairs(
            [first, second, third],
            families={},
            entities={
                first.id: {"kyiv"},
                second.id: {"kyiv"},
                third.id: {"kyiv"},
            },
            cosines={
                canonical_pair_key(first.id, second.id): 1.0,
                canonical_pair_key(first.id, third.id): 0.72,
                canonical_pair_key(second.id, third.id): 0.72,
            },
        )

        assert len(pairs) >= 1
        scores = [pair.score.score for pair in pairs]
        assert scores == sorted(scores, reverse=True)

    def test_drops_pairs_below_gray_threshold(self) -> None:
        left = _state()
        right = _state(
            category="POLITICS",
            location_name="Lviv",
            latitude=49.84,
            longitude=24.03,
        )

        pairs = _candidate_pairs(
            [left, right],
            families={},
            entities={left.id: {"kyiv"}, right.id: {"kyiv"}},
            cosines={canonical_pair_key(left.id, right.id): 0.0},
        )

        assert pairs == []

    def test_recalls_cross_category_partial_entity_tiangong_pair(self) -> None:
        left = _state(
            country_code="CN",
            location_name="China",
            latitude=34.79,
            longitude=103.71,
            category="SCIENCE",
            scope=EventScope.COUNTRY,
        )
        right = _state(
            country_code="CN",
            location_name="China",
            latitude=34.79,
            longitude=103.71,
            category="TECHNOLOGY",
            scope=EventScope.COUNTRY,
        )

        pairs = _candidate_pairs(
            [left, right],
            families={},
            entities={
                left.id: {"muhammad zeeshan ali", "tiangong"},
                right.id: {"zeeshan ali", "tiangong"},
            },
            cosines={canonical_pair_key(left.id, right.id): 0.86},
        )

        assert len(pairs) == 1
        assert pairs[0].score.band == "llm"

    def test_drops_vetoed_pairs(self) -> None:
        left = _state(country_code="UA")
        right = _state(country_code="PL")

        pairs = _candidate_pairs(
            [left, right],
            families={},
            entities={left.id: {"kyiv"}, right.id: {"kyiv"}},
        )

        assert pairs == []


class TestSurvivor:
    def test_prefers_more_members(self) -> None:
        left = _state(article_count=1)
        right = _state(article_count=5)

        assert max([left, right], key=_survivor_rank) is right

    def test_breaks_ties_by_older_first_report(self) -> None:
        older = _state(article_count=2, first_reported_at=NOW - timedelta(hours=2))
        newer = _state(article_count=2, first_reported_at=NOW)

        assert max([newer, older], key=_survivor_rank) is older


class TestPairHash:
    def test_is_order_independent(self) -> None:
        left = _state()
        right = _state()
        pair = MagicMock(left=left, right=right)
        reversed_pair = MagicMock(left=right, right=left)

        assert _pair_hash(pair, "v1") == _pair_hash(reversed_pair, "v1")

    def test_changes_when_member_hash_changes(self) -> None:
        left = _state()
        right = _state()
        pair = MagicMock(left=left, right=right)
        baseline = _pair_hash(pair, "v1")

        changed = MagicMock(
            left=left.model_copy(update={"member_hash": "new-hash"}),
            right=right,
        )

        assert _pair_hash(changed, "v1") != baseline

    def test_changes_when_prompt_version_changes(self) -> None:
        pair = MagicMock(left=_state(), right=_state())

        assert _pair_hash(pair, "v1") != _pair_hash(pair, "v2")


class TestEventSide:
    def test_includes_entities_and_location(self) -> None:
        side = _event_side(_state(), frozenset({"kyiv", "mayor"}))

        assert side.entities == ["kyiv", "mayor"]
        assert side.location == "Kyiv"
        assert side.fact is not None


class TestJudgeBudget:
    def test_stops_without_calling_llm_when_budget_is_empty(self) -> None:
        async def _test() -> None:
            judge = MagicMock()
            judge.merge_prompt_version = "merge-v1"
            judge.model_name = "test-model"
            judge.decide_merge = AsyncMock()
            ai = MagicMock()
            ai.judge = judge

            ctx, _session = _context(_settings(), budget=0, ai=ai)
            stage = ReconcileStage()
            from hermes_worker.jobs.stages.types import StageStats

            stats = StageStats()

            pair = MagicMock()
            pair.left = _state()
            pair.right = _state()
            pair.left_entities = frozenset({"kyiv"})
            pair.right_entities = frozenset({"kyiv"})
            from hermes_worker.services.pair_score import PairScore

            pair.score = PairScore(
                score=0.88,
                components={},
                auto_threshold=0.92,
                gray_threshold=0.85,
            )

            with patch(
                "hermes_worker.jobs.stages.events.reconcile.ClusterDecisionService"
            ) as cache_cls:
                cache_cls.return_value.get_many = AsyncMock(return_value={})
                decisions, cache_entries = await stage._judge_gray(ctx, [pair], stats)

            assert decisions == {}
            assert cache_entries == []
            assert stats.counters["judge_budget_spent"] == 1
            judge.decide_merge.assert_not_awaited()

        asyncio.run(_test())


class TestReconcileRun:
    def test_returns_early_with_fewer_than_two_events(self) -> None:
        async def _test() -> None:
            ctx, _session = _context(_settings())

            with patch(
                "hermes_worker.jobs.stages.events.reconcile.merge"
            ) as merge_mod:
                merge_mod.recent_states = AsyncMock(return_value=[_state()])
                merge_mod.member_pair_inputs = AsyncMock(return_value=({}, {}))

                stats = await ReconcileStage().run(ctx)

            assert stats.counters == {"events": 1}

        asyncio.run(_test())

    def test_uses_event_actors_and_decide_merge_with_merge_v1(self) -> None:
        async def _test() -> None:
            left = _state(
                article_count=1,
                country_code="GB",
                location_name="UK",
                latitude=54.7,
                longitude=-3.27,
                scope=EventScope.COUNTRY,
                category="POLITICS",
                actors=(
                    {
                        "name": "Office for National Statistics",
                        "kind": "ORGANIZATION",
                        "role": "ACTOR",
                        "country_code": "GB",
                    },
                ),
            )
            right = _state(
                article_count=2,
                country_code="GB",
                location_name="London",
                latitude=51.5,
                longitude=-0.12,
                scope=EventScope.CITY,
                category="SCIENCE",
                actors=(
                    {
                        "name": "Office for National Statistics",
                        "kind": "ORGANIZATION",
                        "role": "ACTOR",
                        "country_code": "GB",
                    },
                ),
            )

            judge = MagicMock()
            judge.merge_prompt_version = "merge-v1"
            judge.model_name = "test-model"
            judge.decide_merge = AsyncMock(
                return_value=PairJudgeResponse(
                    decisions=[
                        PairJudgment(
                            index=0,
                            decision=PairDecision.SAME,
                            confidence=0.95,
                        )
                    ]
                )
            )
            ctx, session = _context(_settings(), ai=MagicMock(judge=judge))
            aggregate = EventAggregate(
                article_count=3,
                source_count=2,
                family_count=2,
                independent_origin_count=2,
                verification_status=VerificationStatus.CORROBORATED,
                latest_published_at=NOW,
                first_published_at=NOW,
            )

            with (
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.merge"
                ) as merge_mod,
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.relationships"
                ) as rel_mod,
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.ClusterDecisionService"
                ) as cache_cls,
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.event_scoring"
                ) as scoring_mod,
            ):
                merge_mod.recent_states = AsyncMock(return_value=[left, right])
                merge_mod.member_pair_inputs = AsyncMock(return_value=({}, {}))
                rel_mod.pair_cosine_similarities = AsyncMock(
                    return_value={canonical_pair_key(left.id, right.id): 0.78}
                )
                merge_mod.apply_merges = AsyncMock(
                    return_value={right.id: aggregate}
                )
                cache_cls.return_value.get_many = AsyncMock(return_value={})
                cache_cls.return_value.save_many = AsyncMock()
                scoring_mod.rescore_events = AsyncMock(return_value=[])

                stats = await ReconcileStage().run(ctx)

            assert stats.counters["merged"] == 1
            judge.decide_merge.assert_awaited_once()
            sent_pair = judge.decide_merge.await_args.args[0][0]
            assert sent_pair.left.actors == [
                "Office for National Statistics (ORGANIZATION/ACTOR/GB)"
            ]
            assert (
                cache_cls.return_value.save_many.await_args.args[0][0]["prompt_version"]
                == "merge-v1"
            )
            merge_mod.apply_merges.assert_awaited_once_with(
                session,
                [
                    MergeRedirect(
                        loser_id=left.id,
                        survivor_id=right.id,
                        reason="llm:same",
                    )
                ],
                inherited_threads={},
                now=merge_mod.apply_merges.await_args.kwargs["now"],
            )
            scoring_mod.rescore_events.assert_awaited_once()
            assert session.commit.await_count == 1

        asyncio.run(_test())

    def test_collapses_transitive_component_and_recomputes_unique_threads(
        self,
    ) -> None:
        async def _test() -> None:
            thread_a = uuid.uuid4()
            thread_b = uuid.uuid4()
            ev_survivor = _state(article_count=5).model_copy(
                update={"thread_id": None}
            )
            ev_mid = _state(article_count=2).model_copy(
                update={"thread_id": thread_a}
            )
            ev_outer = _state(article_count=1).model_copy(
                update={"thread_id": thread_b}
            )
            states = [ev_survivor, ev_mid, ev_outer]

            judge = MagicMock()
            judge.merge_prompt_version = "merge-v1"
            judge.model_name = "test-model"
            judge.decide_merge = AsyncMock(
                return_value=PairJudgeResponse(
                    decisions=[
                        PairJudgment(
                            index=0,
                            decision=PairDecision.SAME,
                            confidence=0.92,
                        )
                    ]
                )
            )
            ctx, session = _context(_settings(), ai=MagicMock(judge=judge))
            aggregate = EventAggregate(
                article_count=8,
                source_count=4,
                family_count=4,
                independent_origin_count=4,
                verification_status=VerificationStatus.CONFIRMED,
                latest_published_at=NOW,
                first_published_at=NOW,
            )

            with (
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.merge"
                ) as merge_mod,
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.relationships"
                ) as rel_mod,
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.ClusterDecisionService"
                ) as cache_cls,
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.event_scoring"
                ) as scoring_mod,
                patch(
                    "hermes_worker.jobs.stages.events.reconcile.ThreadService"
                ) as thread_cls,
            ):
                merge_mod.recent_states = AsyncMock(return_value=states)
                merge_mod.member_pair_inputs = AsyncMock(
                    return_value=(
                        {},
                        {
                            ev_survivor.id: {"kyiv"},
                            ev_mid.id: {"kyiv"},
                            ev_outer.id: {"kyiv"},
                        },
                    )
                )
                rel_mod.pair_cosine_similarities = AsyncMock(
                    return_value={
                        canonical_pair_key(ev_survivor.id, ev_mid.id): 0.99,
                        canonical_pair_key(ev_mid.id, ev_outer.id): 0.78,
                        canonical_pair_key(ev_survivor.id, ev_outer.id): 0.10,
                    }
                )
                merge_mod.apply_merges = AsyncMock(
                    return_value={ev_survivor.id: aggregate}
                )
                cache_cls.return_value.get_many = AsyncMock(return_value={})
                cache_cls.return_value.save_many = AsyncMock()
                scoring_mod.rescore_events = AsyncMock(return_value=[])
                thread_cls.return_value.recompute_many = AsyncMock(return_value=[])

                stats = await ReconcileStage().run(ctx)

            assert stats.counters["merged"] == 2
            redirects = merge_mod.apply_merges.await_args.args[1]
            assert {(r.loser_id, r.survivor_id) for r in redirects} == {
                (ev_mid.id, ev_survivor.id),
                (ev_outer.id, ev_survivor.id),
            }
            thread_cls.return_value.recompute_many.assert_awaited_once_with(
                sorted([thread_a, thread_b]),
                now=merge_mod.apply_merges.await_args.kwargs["now"],
            )
            assert session.commit.await_count == 1

        asyncio.run(_test())
