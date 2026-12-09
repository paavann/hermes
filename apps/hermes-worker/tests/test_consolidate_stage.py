"""Tests for group-level same-occurrence consolidation."""

import asyncio
import dataclasses
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from hermes_ai import (
    OccurrenceGroupAssignment,
    OccurrenceGroupingResponse,
)
from hermes_db.enums import EventScope, EventStatus
from hermes_db.services import EventPairState
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.events.consolidate import (
    CONSOLIDATION_MIN_CONFIDENCE,
    ConsolidateStage,
    _clean_partition,
    _occurrence_groups,
    _survivor,
    _thread_hash,
)
from hermes_worker.jobs.stages.types import StageStats


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "DB_PASSWORD": "worker-secret-pass",
        "EVENT_CONSOLIDATE_THREAD_LIMIT": 10,
        "EVENT_CONSOLIDATE_THREAD_EVENT_LIMIT": 20,
        "EVENT_CONSOLIDATE_LLM_THREADS_PER_RUN": 5,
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
    headline: str = "Explosion hits market",
    article_count: int = 2,
    first_reported_at: datetime = NOW,
    country_code: str | None = "UA",
    thread_id: uuid.UUID | None = None,
    member_hash: str = "hash",
) -> EventPairState:
    return EventPairState(
        id=uuid.uuid4(),
        ai_headline=headline,
        ai_summary="An explosion struck the central market.",
        category="CONFLICT",
        event_time=NOW,
        latest_published_at=NOW,
        first_reported_at=first_reported_at,
        country_code=country_code,
        location_name="Kyiv",
        latitude=50.45,
        longitude=30.52,
        embedding=None,
        embedding_model=None,
        member_hash=member_hash,
        article_count=article_count,
        thread_id=thread_id,
        status=EventStatus.ACTIVE,
        scope=EventScope.CITY,
    )


def _assignment(
    index: int,
    occurrence: int,
    *,
    confidence: float = 0.9,
) -> OccurrenceGroupAssignment:
    return OccurrenceGroupAssignment(
        index=index,
        occurrence=occurrence,
        confidence=confidence,
    )


class TestOccurrenceGroups:
    def test_groups_confident_assignments(self) -> None:
        events = [_state(), _state(), _state()]
        assignments = {
            0: _assignment(0, 0),
            1: _assignment(1, 0),
            2: _assignment(2, 1),
        }
        state = MagicMock(stats=StageStats())

        groups = _occurrence_groups(events, assignments, state)

        assert len(groups) == 1
        assert {event.id for event in groups[0]} == {events[0].id, events[1].id}
        assert state.stats.counters["occurrence_groups"] == 1

    def test_drops_low_confidence_and_missing_assignments(self) -> None:
        events = [_state(), _state(), _state()]
        assignments = {
            0: _assignment(0, 0, confidence=CONSOLIDATION_MIN_CONFIDENCE - 0.1),
            1: _assignment(1, 0),
        }
        state = MagicMock(stats=StageStats())

        groups = _occurrence_groups(events, assignments, state)

        assert groups == []
        assert state.stats.counters["assignment_low_confidence"] == 1
        assert state.stats.counters["assignment_missing"] == 1


class TestCleanPartition:
    def test_true_when_every_event_has_distinct_occurrence(self) -> None:
        events = [_state(), _state()]

        assert _clean_partition(events, {0: _assignment(0, 0), 1: _assignment(1, 1)})

    def test_false_when_assignments_collapse_events(self) -> None:
        events = [_state(), _state()]

        assert not _clean_partition(
            events, {0: _assignment(0, 0), 1: _assignment(1, 0)}
        )

    def test_false_when_an_assignment_is_missing(self) -> None:
        events = [_state(), _state()]

        assert not _clean_partition(events, {0: _assignment(0, 0)})


class TestSurvivor:
    def test_prefers_more_members(self) -> None:
        small = _state(article_count=1)
        large = _state(article_count=5)

        assert _survivor([small, large]).id == large.id

    def test_breaks_ties_with_earliest_report(self) -> None:
        newer = _state(first_reported_at=NOW)
        older = _state(first_reported_at=NOW.replace(hour=8))

        assert _survivor([newer, older]).id == older.id


class TestThreadHash:
    def test_changes_when_member_hash_changes(self) -> None:
        thread_id = uuid.uuid4()
        events = [_state(thread_id=thread_id), _state(thread_id=thread_id)]
        changed = [events[0], dataclasses.replace(events[1], member_hash="other")]

        assert _thread_hash(thread_id, events, "v1") != _thread_hash(
            thread_id,
            changed,
            "v1",
        )

    def test_changes_when_prompt_version_changes(self) -> None:
        thread_id = uuid.uuid4()
        events = [_state(thread_id=thread_id), _state(thread_id=thread_id)]

        assert _thread_hash(thread_id, events, "v1") != _thread_hash(
            thread_id,
            events,
            "v2",
        )


class TestConsolidateRun:
    def test_merges_same_occurrence_group_and_recomputes_thread(self) -> None:
        async def _test() -> None:
            thread_id = uuid.uuid4()
            survivor = _state(article_count=4, thread_id=thread_id)
            loser = _state(article_count=1, thread_id=thread_id)

            adjudicator = MagicMock()
            adjudicator.consolidate_prompt_version = "consolidate-v1"
            adjudicator.model_name = "test-model"
            adjudicator.consolidate = AsyncMock(
                return_value=OccurrenceGroupingResponse(
                    assignments=[_assignment(0, 0), _assignment(1, 0)]
                )
            )
            ai = MagicMock()
            ai.adjudicator = adjudicator

            ctx, _session = _context(_settings(), ai=ai)

            with (
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.EventMergeService"
                ) as merge_cls,
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.ClusterDecisionService"
                ) as cache_cls,
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.EventScoringService"
                ) as scoring_cls,
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.ThreadService"
                ) as thread_cls,
            ):
                merge = merge_cls.return_value
                merge.thread_states = AsyncMock(
                    return_value={thread_id: [survivor, loser]}
                )
                merge.candidate_entities = AsyncMock(
                    return_value={survivor.id: {"kyiv"}, loser.id: {"kyiv"}}
                )
                merge.merge = AsyncMock(return_value=True)
                cache_cls.return_value.get = AsyncMock(return_value=None)
                cache_cls.return_value.save = AsyncMock()
                scoring_cls.return_value.rescore = AsyncMock()
                thread_cls.return_value.recompute = AsyncMock()

                stats = await ConsolidateStage().run(ctx)

            merge.merge.assert_awaited_once()
            kwargs = merge.merge.await_args.kwargs
            assert kwargs["survivor_id"] == survivor.id
            assert kwargs["loser_id"] == loser.id
            assert kwargs["reason"] == "llm:occurrence"
            scoring_cls.return_value.rescore.assert_awaited_once()
            thread_cls.return_value.recompute.assert_awaited_once()
            assert stats.counters["merged"] == 1
            assert stats.counters["consolidation_calls"] == 1
            cache_cls.return_value.save.assert_not_awaited()

        asyncio.run(_test())

    def test_keeps_cross_country_group_separate(self) -> None:
        async def _test() -> None:
            thread_id = uuid.uuid4()
            left = _state(country_code="SG", thread_id=thread_id)
            right = _state(country_code="US", thread_id=thread_id)

            adjudicator = MagicMock()
            adjudicator.consolidate_prompt_version = "consolidate-v1"
            adjudicator.model_name = "test-model"
            adjudicator.consolidate = AsyncMock(
                return_value=OccurrenceGroupingResponse(
                    assignments=[_assignment(0, 0), _assignment(1, 0)]
                )
            )
            ai = MagicMock()
            ai.adjudicator = adjudicator

            ctx, _session = _context(_settings(), ai=ai)

            with (
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.EventMergeService"
                ) as merge_cls,
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.ClusterDecisionService"
                ) as cache_cls,
            ):
                merge = merge_cls.return_value
                merge.thread_states = AsyncMock(return_value={thread_id: [left, right]})
                merge.candidate_entities = AsyncMock(
                    return_value={left.id: {"singapore"}, right.id: {"washington"}}
                )
                merge.merge = AsyncMock()
                cache_cls.return_value.get = AsyncMock(return_value=None)
                cache_cls.return_value.save = AsyncMock()

                stats = await ConsolidateStage().run(ctx)

            merge.merge.assert_not_awaited()
            assert stats.counters["merge_skipped_country"] == 1
            assert "merged" not in stats.counters

        asyncio.run(_test())

    def test_caches_clean_distinct_partition(self) -> None:
        async def _test() -> None:
            thread_id = uuid.uuid4()
            left = _state(thread_id=thread_id)
            right = _state(thread_id=thread_id)

            adjudicator = MagicMock()
            adjudicator.consolidate_prompt_version = "consolidate-v1"
            adjudicator.model_name = "test-model"
            adjudicator.consolidate = AsyncMock(
                return_value=OccurrenceGroupingResponse(
                    assignments=[_assignment(0, 0), _assignment(1, 1)]
                )
            )
            ai = MagicMock()
            ai.adjudicator = adjudicator

            ctx, _session = _context(_settings(), ai=ai)

            with (
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.EventMergeService"
                ) as merge_cls,
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.ClusterDecisionService"
                ) as cache_cls,
            ):
                merge = merge_cls.return_value
                merge.thread_states = AsyncMock(return_value={thread_id: [left, right]})
                merge.candidate_entities = AsyncMock(
                    return_value={left.id: {"kyiv"}, right.id: {"kyiv"}}
                )
                cache_cls.return_value.get = AsyncMock(return_value=None)
                cache_cls.return_value.save = AsyncMock()

                stats = await ConsolidateStage().run(ctx)

            cache_cls.return_value.save.assert_awaited_once()
            assert (
                cache_cls.return_value.save.await_args.kwargs["decision"] == "DIFFERENT"
            )
            assert stats.counters["consolidation_cached"] == 1

        asyncio.run(_test())

    def test_stops_when_llm_budget_is_empty(self) -> None:
        async def _test() -> None:
            thread_id = uuid.uuid4()
            left = _state(thread_id=thread_id)
            right = _state(thread_id=thread_id)

            adjudicator = MagicMock()
            adjudicator.consolidate_prompt_version = "consolidate-v1"
            adjudicator.consolidate = AsyncMock()
            ai = MagicMock()
            ai.adjudicator = adjudicator

            ctx, _session = _context(_settings(), budget=0, ai=ai)

            with (
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.EventMergeService"
                ) as merge_cls,
                patch(
                    "hermes_worker.jobs.stages.events.consolidate.ClusterDecisionService"
                ) as cache_cls,
            ):
                merge = merge_cls.return_value
                merge.thread_states = AsyncMock(return_value={thread_id: [left, right]})
                merge.candidate_entities = AsyncMock(
                    return_value={left.id: {"kyiv"}, right.id: {"kyiv"}}
                )
                cache_cls.return_value.get = AsyncMock(return_value=None)

                stats = await ConsolidateStage().run(ctx)

            adjudicator.consolidate.assert_not_awaited()
            assert stats.counters["budget_exhausted"] == 1

        asyncio.run(_test())
