"""Tests for RelationshipStage candidate recall, caching, classification, and budgets."""

from __future__ import annotations
import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from hermes_ai import (
    RelationshipBatchResponse,
    RelationshipDecision,
    RelationshipDirection,
    RelationshipKind,
)
from hermes_db.enums import (
    ClusterDecisionKind,
    EventRelationshipType,
    EventStatus,
    ImpactLevel,
    SelectionTier,
    VerificationStatus,
)
from hermes_db.queries.events import (
    EventAggregate,
    MergeRedirect,
    RelationshipAnchorEvent,
    RelationshipMergeEvent,
    RelationshipWrite,
    canonical_pair_key,
)
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.events.relationship import (
    RelationshipStage,
    _build_candidate_pair,
)
from hermes_worker.services.event_views import relationship_event_side


NOW = datetime(2026, 11, 25, 12, 0, 0, tzinfo=UTC)


def _settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "DB_PASSWORD": "worker-secret-pass",
        "RELATIONSHIP_EVENT_LIMIT": 100,
        "RELATIONSHIP_WINDOW_DAYS": 10,
        "RELATIONSHIP_NEIGHBORS_PER_EVENT": 8,
        "RELATIONSHIP_MIN_EMBEDDING_SIM": 0.62,
        "RELATIONSHIP_MIN_CONFIDENCE": 0.70,
        "RELATIONSHIP_BATCH_SIZE": 8,
        "RELATIONSHIP_LLM_PAIRS_PER_RUN": 30,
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


def _anchor(
    *,
    event_id: uuid.UUID | None = None,
    headline: str = "Pakistani astronaut boards China space station",
    country_code: str | None = "CN",
    location_name: str | None = "China",
    category: str = "SCIENCE",
    entities: frozenset[str] = frozenset({"zeeshan ali", "tiangong"}),
    actors: tuple[dict[str, object], ...] = (),
    actor_keys: frozenset[str] | None = None,
    embedding_model: str | None = "test-embed",
    member_hash: str | None = "hash-a",
    version: int = 1,
    hours_offset: int = 0,
) -> RelationshipAnchorEvent:
    occurred = NOW + timedelta(hours=hours_offset)
    resolved_keys = (
        actor_keys
        if actor_keys is not None
        else frozenset(
            str(actor.get("name")).strip().casefold()
            for actor in actors
            if isinstance(actor.get("name"), str) and str(actor.get("name")).strip()
        )
    )
    return RelationshipAnchorEvent(
        id=event_id or uuid.uuid4(),
        ai_headline=headline,
        ai_summary=f"{headline} summary.",
        category=category,
        event_time=occurred,
        latest_published_at=occurred,
        first_reported_at=occurred,
        country_code=country_code,
        location_name=location_name,
        embedding_model=embedding_model,
        member_hash=member_hash,
        version=version,
        entities=entities,
        actors=actors,
        actor_keys=resolved_keys,
    )


def _ai_mock(classify_result: RelationshipBatchResponse | None = None) -> MagicMock:
    classifier = MagicMock()
    classifier.prompt_version = "relation-v1"
    classifier.model_name = "test-model"
    classifier.classify = AsyncMock(return_value=classify_result)
    return MagicMock(relationships=classifier)


class TestPairHashAndEventSide:
    def test_pair_hash_is_symmetric_and_versioned(self) -> None:
        left = _anchor(member_hash="hash-1", version=1)
        right = _anchor(member_hash="hash-2", version=1)

        ab = _build_candidate_pair(left, right, 0.72, 1, "relation-v1")
        ba = _build_candidate_pair(right, left, 0.72, 1, "relation-v1")
        assert ab.pair_hash == ba.pair_hash
        assert ab.key == canonical_pair_key(left.id, right.id)

        updated_right = _anchor(event_id=right.id, member_hash="hash-3", version=2)
        changed_member = _build_candidate_pair(
            left, updated_right, 0.72, 1, "relation-v1"
        )
        changed_prompt = _build_candidate_pair(left, right, 0.72, 1, "relation-v2")
        assert changed_member.pair_hash != ab.pair_hash
        assert changed_prompt.pair_hash != ab.pair_hash

        no_hash_v1 = _build_candidate_pair(
            _anchor(event_id=left.id, member_hash=None, version=1),
            right,
            0.72,
            1,
            "relation-v1",
        )
        no_hash_v2 = _build_candidate_pair(
            _anchor(event_id=left.id, member_hash=None, version=2),
            right,
            0.72,
            1,
            "relation-v1",
        )
        assert no_hash_v1.pair_hash != no_hash_v2.pair_hash

    def test_event_side_carries_entities_location_and_country(self) -> None:
        anchor = _anchor(
            country_code="PK",
            location_name="Islamabad, Pakistan",
            entities=frozenset({"suparco", "zeeshan ali"}),
        )
        side = relationship_event_side(anchor)

        assert side.country_code == "PK"
        assert side.location == "Islamabad, Pakistan"
        assert side.entities == ["suparco", "zeeshan ali"]


class TestRelationshipRecall:
    def test_recalls_cross_country_vector_and_multi_entity_pairs(self) -> None:
        async def _test() -> None:
            china = _anchor(
                headline="Muhammad Zeeshan Ali boards Tiangong",
                country_code="CN",
                location_name="China",
                entities=frozenset({"muhammad zeeshan ali", "tiangong"}),
            )
            pakistan = _anchor(
                headline="SUPARCO crowd watches Zeeshan Ali board Tiangong",
                country_code="PK",
                location_name="Islamabad",
                entities=frozenset({"zeeshan ali", "tiangong", "suparco"}),
            )
            seoul = _anchor(
                headline="Air raid warning issued across Seoul",
                country_code="KR",
                location_name="Seoul",
                entities=frozenset({"south korea"}),
            )
            pyongyang = _anchor(
                headline="North Korea orders Swiss embassy closed",
                country_code="KP",
                location_name="Pyongyang",
                entities=frozenset({"north korea"}),
            )

            ctx, session = _context(_settings())

            with patch(
                "hermes_worker.jobs.stages.events.relationship.relationships"
            ) as rel_mod:
                rel_mod.batch_neighbor_candidates = AsyncMock(
                    return_value=([(china.id, seoul.id, 0.90)], {})
                )
                rel_mod.pair_cosine_similarities = AsyncMock(
                    return_value={canonical_pair_key(china.id, pakistan.id): 0.0}
                )
                recalled = await RelationshipStage()._recall_pairs(
                    ctx,
                    session,
                    [china, pakistan, seoul, pyongyang],
                    since=NOW - timedelta(days=10),
                )

            assert canonical_pair_key(china.id, seoul.id) in recalled
            assert canonical_pair_key(china.id, pakistan.id) in recalled
            assert canonical_pair_key(china.id, pyongyang.id) not in recalled

        asyncio.run(_test())

    def test_single_weak_entity_requires_min_cosine(self) -> None:
        async def _test() -> None:
            left = _anchor(entities=frozenset({"zeeshan ali"}))
            low_cos = _anchor(entities=frozenset({"zeeshan ali"}))
            mid_cos = _anchor(entities=frozenset({"zeeshan ali"}))

            ctx, session = _context(_settings())

            with patch(
                "hermes_worker.jobs.stages.events.relationship.relationships"
            ) as rel_mod:
                rel_mod.batch_neighbor_candidates = AsyncMock(return_value=([], {}))
                rel_mod.pair_cosine_similarities = AsyncMock(
                    return_value={
                        canonical_pair_key(left.id, low_cos.id): 0.30,
                        canonical_pair_key(left.id, mid_cos.id): 0.75,
                    }
                )
                recalled = await RelationshipStage()._recall_pairs(
                    ctx,
                    session,
                    [left, low_cos, mid_cos],
                    since=NOW - timedelta(days=10),
                )

            assert canonical_pair_key(left.id, low_cos.id) not in recalled
            assert canonical_pair_key(left.id, mid_cos.id) in recalled

        asyncio.run(_test())

    def test_shared_primary_actor_recalls_cross_border_pair_below_entity_cosine(
        self,
    ) -> None:
        async def _test() -> None:
            gaza = _anchor(
                headline="Israeli attacks on Gaza kill eight",
                country_code="PS",
                location_name="Gaza Strip",
                category="CONFLICT",
                entities=frozenset(),
                actors=(
                    {
                        "name": "Israel",
                        "kind": "STATE",
                        "role": "ACTOR",
                        "location_name": "Israel",
                        "country_code": "IL",
                    },
                ),
            )
            israel = _anchor(
                headline="Israel institutionalises torture of Palestinian prisoners",
                country_code="IL",
                location_name="Israel",
                category="POLITICS",
                entities=frozenset(),
                actors=(
                    {
                        "name": "Israel",
                        "kind": "STATE",
                        "role": "ACTOR",
                        "location_name": "Israel",
                        "country_code": "IL",
                    },
                ),
            )

            ctx, session = _context(_settings())

            with patch(
                "hermes_worker.jobs.stages.events.relationship.relationships"
            ) as rel_mod:
                rel_mod.batch_neighbor_candidates = AsyncMock(return_value=([], {}))
                rel_mod.pair_cosine_similarities = AsyncMock(
                    return_value={canonical_pair_key(gaza.id, israel.id): 0.25}
                )
                recalled = await RelationshipStage()._recall_pairs(
                    ctx,
                    session,
                    [gaza, israel],
                    since=NOW - timedelta(days=10),
                )

            assert canonical_pair_key(gaza.id, israel.id) in recalled
            assert relationship_event_side(gaza).actors == ["Israel (STATE/ACTOR/IL)"]

        asyncio.run(_test())


class TestRelationshipStageRun:
    def test_returns_early_with_fewer_than_two_events(self) -> None:
        async def _test() -> None:
            ctx, _session = _context(_settings())

            with patch(
                "hermes_worker.jobs.stages.events.relationship.relationships"
            ) as rel_mod:
                rel_mod.recent_anchor_events = AsyncMock(return_value=[_anchor()])
                stats = await RelationshipStage().run(ctx)

            assert stats.counters == {"events": 1}

        asyncio.run(_test())

    def test_skips_existing_cached_and_respects_pair_cap(self) -> None:
        async def _test() -> None:
            low_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
            mid_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
            high_id = uuid.UUID("00000000-0000-0000-0000-000000000003")
            fourth_id = uuid.UUID("00000000-0000-0000-0000-000000000004")

            e1 = _anchor(event_id=low_id)
            e2 = _anchor(event_id=mid_id)
            e3 = _anchor(event_id=high_id)
            e4 = _anchor(event_id=fourth_id)

            existing_pair = _build_candidate_pair(e1, e2, 0.8, 2, "relation-v1")
            cached_pair = _build_candidate_pair(e1, e4, 0.7, 2, "relation-v1")

            ai = _ai_mock(RelationshipBatchResponse(decisions=[]))
            ctx, _session = _context(
                _settings(RELATIONSHIP_LLM_PAIRS_PER_RUN=1),
                ai=ai,
            )

            with (
                patch(
                    "hermes_worker.jobs.stages.events.relationship.relationships"
                ) as rel_mod,
                patch(
                    "hermes_worker.jobs.stages.events.relationship.ClusterDecisionService"
                ) as cache_cls,
            ):
                rel_mod.recent_anchor_events = AsyncMock(return_value=[e1, e2, e3, e4])
                rel_mod.batch_neighbor_candidates = AsyncMock(
                    return_value=(
                        [
                            (e1.id, e2.id, 0.80),
                            (e1.id, e3.id, 0.95),
                            (e1.id, e4.id, 0.70),
                        ],
                        {},
                    )
                )
                rel_mod.pair_cosine_similarities = AsyncMock(return_value={})
                rel_mod.existing_pair_hashes = AsyncMock(
                    return_value={existing_pair.key: existing_pair.pair_hash}
                )
                cache_cls.return_value.get_many = AsyncMock(
                    return_value={
                        cached_pair.pair_hash: SimpleNamespace(
                            decision=ClusterDecisionKind.DIFFERENT
                        )
                    }
                )

                stats = await RelationshipStage().run(ctx)

            assert stats.counters["skipped_existing"] == 1
            assert stats.counters["skipped_cached"] == 1
            ai.relationships.classify.assert_awaited_once()
            sent_inputs = ai.relationships.classify.await_args.args[0]
            assert len(sent_inputs) == 1

        asyncio.run(_test())

    def test_persists_direction_caches_same_incident_and_rejections(self) -> None:
        async def _test() -> None:
            a_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
            b_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
            c_id = uuid.UUID("00000000-0000-0000-0000-000000000003")
            d_id = uuid.UUID("00000000-0000-0000-0000-000000000004")

            e_a = _anchor(event_id=a_id, entities=frozenset())
            e_b = _anchor(
                event_id=b_id,
                country_code="PK",
                location_name="Islamabad",
                entities=frozenset(),
            )
            e_c = _anchor(event_id=c_id, entities=frozenset())
            e_d = _anchor(event_id=d_id, entities=frozenset())

            ai = _ai_mock(
                RelationshipBatchResponse(
                    decisions=[
                        RelationshipDecision(
                            index=0,
                            relationship=RelationshipKind.REACTION,
                            direction=RelationshipDirection.RIGHT_TO_LEFT,
                            confidence=0.91,
                            rationale="Islamabad crowd gathered after the launch.",
                        ),
                        RelationshipDecision(
                            index=1,
                            relationship=RelationshipKind.SAME_INCIDENT,
                            direction=RelationshipDirection.BIDIRECTIONAL,
                            confidence=0.88,
                            rationale="Both cover the identical boarding incident.",
                        ),
                        RelationshipDecision(
                            index=2,
                            relationship=RelationshipKind.NONE,
                            direction=RelationshipDirection.BIDIRECTIONAL,
                            confidence=0.80,
                            rationale="Unrelated regional stories.",
                        ),
                    ]
                )
            )
            ctx, session = _context(_settings(), ai=ai)

            with (
                patch(
                    "hermes_worker.jobs.stages.events.relationship.relationships"
                ) as rel_mod,
                patch(
                    "hermes_worker.jobs.stages.events.relationship.ClusterDecisionService"
                ) as cache_cls,
            ):
                rel_mod.recent_anchor_events = AsyncMock(
                    return_value=[e_a, e_b, e_c, e_d]
                )
                rel_mod.batch_neighbor_candidates = AsyncMock(
                    return_value=(
                        [
                            (e_a.id, e_b.id, 0.95),
                            (e_a.id, e_c.id, 0.85),
                            (e_a.id, e_d.id, 0.75),
                        ],
                        {},
                    )
                )
                rel_mod.pair_cosine_similarities = AsyncMock(return_value={})
                rel_mod.existing_pair_hashes = AsyncMock(return_value={})
                rel_mod.upsert_relationships = AsyncMock()
                rel_mod.live_merge_events = AsyncMock(return_value={})

                cache = cache_cls.return_value
                cache.get_many = AsyncMock(return_value={})
                cache.save_many = AsyncMock()

                stats = await RelationshipStage().run(ctx)

            assert stats.counters["relationships_saved"] == 1
            assert stats.counters["rejected_same_incident"] == 1
            assert stats.counters["rejected_unrelated"] == 1

            rel_mod.upsert_relationships.assert_awaited_once()
            written_edges = rel_mod.upsert_relationships.await_args.args[1]
            assert len(written_edges) == 1
            assert isinstance(written_edges[0], RelationshipWrite)
            assert written_edges[0].source_event_id == b_id
            assert written_edges[0].target_event_id == a_id
            assert written_edges[0].relationship_type == EventRelationshipType.REACTION
            assert written_edges[0].confidence == 0.91

            saved_decisions = [
                entry["decision"] for entry in cache.save_many.await_args.args[0]
            ]
            assert saved_decisions == [
                ClusterDecisionKind.SAME,
                ClusterDecisionKind.DIFFERENT,
            ]
            assert session.commit.await_count == 1

        asyncio.run(_test())

    def test_stops_cleanly_when_budget_is_exhausted(self) -> None:
        async def _test() -> None:
            e_a = _anchor(event_id=uuid.uuid4())
            e_b = _anchor(event_id=uuid.uuid4())
            ai = _ai_mock()
            ctx, _session = _context(_settings(), budget=0, ai=ai)

            with (
                patch(
                    "hermes_worker.jobs.stages.events.relationship.relationships"
                ) as rel_mod,
                patch(
                    "hermes_worker.jobs.stages.events.relationship.ClusterDecisionService"
                ) as cache_cls,
            ):
                rel_mod.recent_anchor_events = AsyncMock(return_value=[e_a, e_b])
                rel_mod.batch_neighbor_candidates = AsyncMock(
                    return_value=([(e_a.id, e_b.id, 0.90)], {})
                )
                rel_mod.pair_cosine_similarities = AsyncMock(return_value={})
                rel_mod.existing_pair_hashes = AsyncMock(return_value={})
                cache_cls.return_value.get_many = AsyncMock(return_value={})

                stats = await RelationshipStage().run(ctx)

            assert stats.counters["budget_exhausted"] == 1
            ai.relationships.classify.assert_not_awaited()

        asyncio.run(_test())

    def test_auto_merges_safe_same_incident_and_skips_thread_conflict(self) -> None:
        async def _test() -> None:
            a_id = uuid.UUID("00000000-0000-0000-0000-000000000011")
            b_id = uuid.UUID("00000000-0000-0000-0000-000000000012")
            c_id = uuid.UUID("00000000-0000-0000-0000-000000000013")
            d_id = uuid.UUID("00000000-0000-0000-0000-000000000014")

            e_a = _anchor(event_id=a_id, entities=frozenset())
            e_b = _anchor(event_id=b_id, entities=frozenset())
            e_c = _anchor(event_id=c_id, entities=frozenset())
            e_d = _anchor(event_id=d_id, entities=frozenset())

            def _live_event(
                event_id: uuid.UUID,
                *,
                article_count: int,
                importance_score: float,
                thread_id: uuid.UUID | None,
                hours_offset: int = 0,
            ) -> RelationshipMergeEvent:
                return RelationshipMergeEvent(
                    id=event_id,
                    status=EventStatus.ACTIVE,
                    merged_into_id=None,
                    selection_tier=SelectionTier.PRIMARY,
                    thread_id=thread_id,
                    article_count=article_count,
                    importance_score=importance_score,
                    first_reported_at=NOW + timedelta(hours=hours_offset),
                    impact_level=ImpactLevel.MAJOR,
                    event_time=NOW + timedelta(hours=hours_offset),
                )

            ev_a = _live_event(
                a_id, article_count=2, importance_score=50.0, thread_id=None
            )
            ev_b = _live_event(
                b_id,
                article_count=1,
                importance_score=30.0,
                thread_id=None,
                hours_offset=1,
            )
            ev_c = _live_event(
                c_id, article_count=2, importance_score=50.0, thread_id=uuid.uuid4()
            )
            ev_d = _live_event(
                d_id, article_count=3, importance_score=60.0, thread_id=uuid.uuid4()
            )

            ai = _ai_mock(
                RelationshipBatchResponse(
                    decisions=[
                        RelationshipDecision(
                            index=0,
                            relationship=RelationshipKind.SAME_INCIDENT,
                            direction=RelationshipDirection.BIDIRECTIONAL,
                            confidence=0.92,
                            rationale="Same ONS 77,000 report.",
                        ),
                        RelationshipDecision(
                            index=1,
                            relationship=RelationshipKind.SAME_INCIDENT,
                            direction=RelationshipDirection.BIDIRECTIONAL,
                            confidence=0.88,
                            rationale="Conflicting thread safeguard test.",
                        ),
                    ]
                )
            )
            ctx, session = _context(_settings(), ai=ai)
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
                    "hermes_worker.jobs.stages.events.relationship.relationships"
                ) as rel_mod,
                patch(
                    "hermes_worker.jobs.stages.events.relationship.ClusterDecisionService"
                ) as cache_cls,
                patch(
                    "hermes_worker.jobs.stages.events.relationship.merge"
                ) as merge_mod,
                patch(
                    "hermes_worker.jobs.stages.events.relationship.event_scoring"
                ) as scoring_mod,
            ):
                rel_mod.recent_anchor_events = AsyncMock(
                    return_value=[e_a, e_b, e_c, e_d]
                )
                rel_mod.batch_neighbor_candidates = AsyncMock(
                    return_value=([(a_id, b_id, 0.95), (c_id, d_id, 0.90)], {})
                )
                rel_mod.pair_cosine_similarities = AsyncMock(return_value={})
                rel_mod.existing_pair_hashes = AsyncMock(return_value={})
                rel_mod.upsert_relationships = AsyncMock()
                rel_mod.live_merge_events = AsyncMock(
                    return_value={
                        a_id: ev_a,
                        b_id: ev_b,
                        c_id: ev_c,
                        d_id: ev_d,
                    }
                )
                cache_cls.return_value.get_many = AsyncMock(return_value={})
                cache_cls.return_value.save_many = AsyncMock()
                merge_mod.apply_merges = AsyncMock(return_value={a_id: aggregate})
                scoring_mod.rescore_events = AsyncMock(return_value=[])

                stats = await RelationshipStage().run(ctx)

            assert stats.counters["merged_same_incident"] == 1
            assert stats.counters["rejected_same_incident"] == 1
            merge_mod.apply_merges.assert_awaited_once_with(
                session,
                [
                    MergeRedirect(
                        loser_id=b_id,
                        survivor_id=a_id,
                        reason="rel:same_incident",
                    )
                ],
                inherited_threads={},
                now=merge_mod.apply_merges.await_args.kwargs["now"],
            )
            scoring_mod.rescore_events.assert_awaited_once()
            rel_mod.upsert_relationships.assert_not_awaited()
            assert session.commit.await_count == 1

        asyncio.run(_test())
