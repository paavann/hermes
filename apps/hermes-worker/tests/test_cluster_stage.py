"""Tests for clustering helpers: impact mapping, locations, and prompt sides."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from hermes_ai import (
    PairAdjudication,
    PairAdjudicationResponse,
    PairDecision,
)
from hermes_db.enums import (
    ArticleCategory,
    AssignmentMethod,
    ClusterDecisionKind,
    EventForm,
    EventScope,
    EventStatus,
    ImpactLevel,
    IngestStatus,
)
from hermes_db.queries.events import AssignableArticle, EventCandidate
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.events.cluster import (
    ClusterStage,
    _article_location,
    _article_side,
    _event_side,
    _headline,
    _impact_level,
    _merge_locations,
    _pair_hash,
    _PendingArticle,
    _primary_location,
    _RunState,
)
from hermes_worker.services.pair_score import PairScore


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _article(
    *,
    fact: str = "An explosion struck the central market.",
    severity: int | None = 4,
    locations: tuple[dict[str, object], ...] = (),
    entities: tuple[dict[str, object], ...] = (),
) -> AssignableArticle:
    return AssignableArticle(
        id=uuid.uuid4(),
        title="Market explosion",
        feed_summary=None,
        published_at=NOW,
        embedding_model=None,
        fact=fact,
        event_time=NOW,
        category=ArticleCategory.CONFLICT,
        event_form=EventForm.INCIDENT,
        severity=severity,
        scope=EventScope.CITY,
        entities=entities,
        locations=locations,
    )


def _candidate(
    *,
    locations: tuple[dict[str, object], ...] = (),
    entities: frozenset[str] = frozenset(),
) -> EventCandidate:
    return EventCandidate(
        id=uuid.uuid4(),
        ai_headline="Explosion hits market",
        ai_summary="An explosion struck the central market.",
        category="CONFLICT",
        scope=EventScope.CITY,
        event_time=NOW,
        latest_published_at=NOW,
        country_code="UA",
        latitude=50.45,
        longitude=30.52,
        member_hash="hash",
        embedding_similarity=0.0,
        locations=locations,
        entities=entities,
        event_form=EventForm.INCIDENT,
    )


class TestHeadline:
    def test_keeps_short_fact_intact(self) -> None:
        assert _headline(_article(fact="Short fact.")) == "Short fact."

    def test_truncates_long_fact_with_ellipsis(self) -> None:
        headline = _headline(_article(fact="x" * 200))

        assert len(headline) == 120
        assert headline.endswith("...")


class TestImpactLevel:
    def test_maps_severity_to_impact(self) -> None:
        assert _impact_level(5) == ImpactLevel.CRITICAL
        assert _impact_level(4) == ImpactLevel.MAJOR
        assert _impact_level(3) == ImpactLevel.MODERATE
        assert _impact_level(2) == ImpactLevel.MINOR

    def test_defaults_to_moderate(self) -> None:
        assert _impact_level(None) == ImpactLevel.MODERATE


class TestLocations:
    def test_primary_location_normalizes_country_code(self) -> None:
        article = _article(
            locations=(
                {"name": "  ", "country_code": "UA"},
                {"name": " Kyiv ", "country_code": "ua"},
            )
        )

        assert _primary_location(article) == ("Kyiv", "UA")

    def test_primary_location_returns_none_without_locations(self) -> None:
        assert _primary_location(_article()) == (None, None)

    def test_article_location_returns_geo_location(self) -> None:
        article = _article(locations=({"name": "Kyiv", "country_code": "ua"},))

        location = _article_location(article)

        assert location is not None
        assert location.name == "Kyiv"
        assert location.country_code == "UA"

    def test_merge_locations_deduplicates_and_caps(self) -> None:
        merged = _merge_locations(
            [{"name": "Kyiv", "country_code": "ua"}],
            [
                {"name": " kyiv ", "country_code": "UA"},
                {"name": "Lviv", "country_code": "ua"},
                {"name": "Odesa", "country_code": "ua"},
                {"name": "Kharkiv", "country_code": "ua"},
            ],
        )

        assert [location["name"] for location in merged] == [
            "Kyiv",
            "Lviv",
            "Odesa",
        ]


class TestPromptSides:
    def test_article_side_uses_primary_location_and_entities(self) -> None:
        article = _article(
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"}, {"name": "  "}, {"name": "Army"}),
        )

        side = _article_side(article)

        assert side.location == "Kyiv"
        assert side.entities == ["Mayor", "Army"]
        assert side.category == "CONFLICT"

    def test_event_side_uses_first_location_and_sorted_entities(self) -> None:
        candidate = _candidate(
            locations=({"name": "Kyiv"}, {"name": "Lviv"}),
            entities=frozenset({"mayor", "army"}),
        )

        side = _event_side(candidate)

        assert side.location == "Kyiv"
        assert side.entities == ["army", "mayor"]


class TestPairHash:
    def test_changes_when_member_hash_changes(self) -> None:
        article = _article()
        candidate = _candidate()
        baseline = _pair_hash(article.id, candidate, "v1")

        changed = candidate.model_copy(update={"member_hash": "new-hash"})

        assert _pair_hash(article.id, changed, "v1") != baseline

    def test_changes_when_prompt_version_changes(self) -> None:
        article = _article()
        candidate = _candidate()

        assert _pair_hash(article.id, candidate, "v1") != _pair_hash(
            article.id, candidate, "v2"
        )


class TestResolvePending:
    def test_batches_cache_lookup_and_saves_only_newly_adjudicated(self) -> None:
        cached_article = _article()
        cached_candidate = _candidate()
        new_article = _article()
        new_candidate = _candidate()

        cached_hash = _pair_hash(cached_article.id, cached_candidate, "v1")
        new_hash = _pair_hash(new_article.id, new_candidate, "v1")

        adjudicator = MagicMock()
        adjudicator.prompt_version = "v1"
        adjudicator.model_name = "test-model"
        adjudicator.decide = AsyncMock(
            return_value=PairAdjudicationResponse(
                decisions=[
                    PairAdjudication(
                        index=0,
                        decision=PairDecision.SAME,
                        confidence=0.92,
                    )
                ]
            )
        )
        ai = MagicMock()
        ai.adjudicator = adjudicator

        session = AsyncMock()
        session_cm = AsyncMock()
        session_cm.__aenter__ = AsyncMock(return_value=session)
        session_cm.__aexit__ = AsyncMock(return_value=False)

        ctx = JobContext(
            settings=Settings(_env_file=None, DB_PASSWORD="pass"),
            engine=MagicMock(),
            session_factory=MagicMock(return_value=session_cm),
            identity=WorkerId(hostname="host", pid=1),
            budget=LlmBudget(max_llm_calls=10),
            ai=ai,
        )
        stage = ClusterStage()
        stage._attach = AsyncMock()  # type: ignore[method-assign]
        stage._create = AsyncMock(return_value=uuid.uuid4())  # type: ignore[method-assign]

        pending = [
            _PendingArticle(
                article=cached_article,
                candidates=((cached_candidate, PairScore(score=0.72, components={})),),
            ),
            _PendingArticle(
                article=new_article,
                candidates=((new_candidate, PairScore(score=0.71, components={})),),
            ),
        ]
        state = _RunState(since=NOW, now=NOW)
        created_event_ids: list[uuid.UUID] = []

        cache_service = MagicMock()
        cache_service.get_many = AsyncMock(
            return_value={
                cached_hash: SimpleNamespace(
                    decision=ClusterDecisionKind.DIFFERENT,
                    confidence=0.8,
                )
            }
        )
        cache_service.save_many = AsyncMock()

        with patch(
            "hermes_worker.jobs.stages.events.cluster.ClusterDecisionService",
            return_value=cache_service,
        ):
            asyncio.run(
                stage._resolve_pending(ctx, pending, created_event_ids, state)
            )

        cache_service.get_many.assert_awaited_once_with([cached_hash, new_hash])
        cache_service.save_many.assert_awaited_once()
        saved = cache_service.save_many.await_args.args[0]
        assert len(saved) == 1
        assert saved[0]["pair_hash"] == new_hash
        assert saved[0]["decision"] is ClusterDecisionKind.SAME
        assert len(created_event_ids) == 1
        stage._create.assert_awaited_once()
        stage._attach.assert_awaited_once()


class TestWaveCreatedMatching:
    def test_classify_article_matches_event_created_earlier_in_wave(self) -> None:
        article = _article(
            entities=({"name": "Kyiv"},),
            locations=({"name": "Kyiv", "country_code": "UA"},),
        ).model_copy(update={"embedding_model": "test-embed"})
        created_id = uuid.uuid4()
        wave_candidate = _candidate(
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=frozenset({"kyiv"}),
        ).model_copy(update={"id": created_id, "embedding_similarity": 1.0})

        stage = ClusterStage()
        stage._attach = AsyncMock()  # type: ignore[method-assign]
        stage._create = AsyncMock()  # type: ignore[method-assign]

        ctx = JobContext(
            settings=Settings(_env_file=None, DB_PASSWORD="pass"),
            engine=MagicMock(),
            session_factory=MagicMock(),
            identity=WorkerId(hostname="host", pid=1),
            budget=LlmBudget(max_llm_calls=10),
        )
        session = AsyncMock()
        created_event_ids = [created_id]
        state = _RunState(since=NOW, now=NOW)
        pending: list[_PendingArticle] = []

        with patch(
            "hermes_worker.jobs.stages.events.cluster.assignment.get_event_candidates_by_ids",
            new=AsyncMock(return_value=[wave_candidate]),
        ) as lookup:
            asyncio.run(
                stage._classify_article(
                    ctx,
                    session,
                    article,
                    (),
                    created_event_ids,
                    state,
                    pending,
                )
            )

        lookup.assert_awaited_once_with(session, article, [created_id])
        stage._attach.assert_awaited_once()
        stage._create.assert_not_awaited()

    def test_attach_reactivates_stale_event_and_finalizes_in_add_member(self) -> None:
        article = _article()
        candidate = _candidate()
        event = SimpleNamespace(
            id=candidate.id,
            status=EventStatus.STALE,
            latest_published_at=NOW,
            last_updated_at=NOW,
            first_reported_at=NOW,
            locations=[],
            country_code="UA",
            location_name="Kyiv",
            location="POINT(30.52 50.45)",
            member_hash="old",
        )
        session = AsyncMock()
        session.get = AsyncMock(return_value=event)
        ctx = JobContext(
            settings=Settings(_env_file=None, DB_PASSWORD="pass"),
            engine=MagicMock(),
            session_factory=MagicMock(),
            identity=WorkerId(hostname="host", pid=1),
            budget=LlmBudget(max_llm_calls=10),
        )
        stage = ClusterStage()
        state = _RunState(since=NOW, now=NOW)

        with (
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.add_member",
                new=AsyncMock(),
            ) as add_mock,
            patch(
                "hermes_worker.jobs.stages.events.cluster.membership.recompute",
                new=AsyncMock(return_value=SimpleNamespace(latest_published_at=NOW)),
            ),
        ):
            asyncio.run(
                stage._attach(
                    ctx,
                    session,
                    article,
                    candidate,
                    PairScore(score=0.9, components={"embedding": 1.0}),
                    method=AssignmentMethod.AUTO,
                    state=state,
                )
            )

        assert event.status is EventStatus.ACTIVE
        assert event.member_hash is None
        assert add_mock.await_args.kwargs["ingest_status"] is IngestStatus.CLUSTERED
