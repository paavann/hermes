"""Unit tests for the pure clustering planner and helpers."""

import uuid
from datetime import UTC, datetime, timedelta
from hermes_db.enums import (
    ArticleCategory,
    AssignmentMethod,
    ClusterDecisionKind,
    EventForm,
    EventScope,
    ImpactLevel,
)
from hermes_db.queries.events import AssignableArticle, EventCandidate
from hermes_worker.services.clustering import (
    EventMatchResult,
    GrayPair,
    article_location,
    article_side,
    cluster_unmatched,
    event_side,
    headline,
    impact_level,
    match_events,
    member_locations,
    merge_locations,
    primary_location,
    resolve_event_matches,
    virtual_candidate,
)
from hermes_worker.services.pair_judge import JudgeDecision
from hermes_worker.services.pair_score import PairScore


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _article(
    *,
    article_id: uuid.UUID | None = None,
    fact: str = "An explosion struck the central market.",
    severity: int | None = 4,
    has_embedding: bool = False,
    event_time: datetime | None = NOW,
    locations: tuple[dict[str, object], ...] = (),
    entities: tuple[dict[str, object], ...] = (),
    scope: EventScope = EventScope.CITY,
    category: ArticleCategory = ArticleCategory.CONFLICT,
) -> AssignableArticle:
    return AssignableArticle(
        id=article_id or uuid.uuid4(),
        title="Market explosion",
        published_at=event_time,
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
    candidate_id: uuid.UUID | None = None,
    locations: tuple[dict[str, object], ...] = (),
    entities: frozenset[str] = frozenset(),
    embedding_similarity: float = 0.0,
    event_time: datetime | None = NOW,
    scope: EventScope = EventScope.CITY,
    country_code: str = "UA",
) -> EventCandidate:
    return EventCandidate(
        id=candidate_id or uuid.uuid4(),
        ai_headline="Explosion hits market",
        ai_summary="An explosion struck the central market.",
        category="CONFLICT",
        scope=scope,
        event_time=event_time,
        latest_published_at=NOW,
        country_code=country_code,
        latitude=None,
        longitude=None,
        member_hash="hash",
        embedding_similarity=embedding_similarity,
        locations=locations,
        entities=entities,
        event_form=EventForm.INCIDENT,
    )


def _decision(
    kind: ClusterDecisionKind,
    confidence: float | None = 0.9,
) -> JudgeDecision:
    return JudgeDecision(
        decision=kind,
        confidence=confidence,
        cached=False,
    )


class TestHelpers:
    def test_headline_truncates_long_fact(self) -> None:
        assert headline(_article(fact="Short fact.")) == "Short fact."
        truncated = headline(_article(fact="x" * 200))
        assert len(truncated) == 120
        assert truncated.endswith("...")

    def test_impact_level_maps_severity(self) -> None:
        assert impact_level(5) is ImpactLevel.CRITICAL
        assert impact_level(4) is ImpactLevel.MAJOR
        assert impact_level(3) is ImpactLevel.MODERATE
        assert impact_level(2) is ImpactLevel.MINOR
        assert impact_level(None) is ImpactLevel.MODERATE

    def test_primary_location_normalizes_country_code(self) -> None:
        article = _article(
            locations=(
                {"name": "  ", "country_code": "UA"},
                {"name": " Kyiv ", "country_code": "ua"},
            )
        )
        assert primary_location(article) == ("Kyiv", "UA")
        assert primary_location(_article()) == (None, None)
        location = article_location(article)
        assert location is not None
        assert location.name == "Kyiv"
        assert location.country_code == "UA"

    def test_merge_locations_deduplicates_and_caps(self) -> None:
        merged = merge_locations(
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

    def test_member_locations_merges_and_falls_back_to_entities(self) -> None:
        first = _article(locations=({"name": "Kyiv", "country_code": "UA"},))
        second = _article(locations=({"name": "Lviv", "country_code": "UA"},))
        assert member_locations([first, second]) == [
            {"name": "Kyiv", "country_code": "UA"},
            {"name": "Lviv", "country_code": "UA"},
        ]
        entity_only = _article(
            entities=({"name": "Odesa", "kind": "LOCATION"},),
        )
        assert member_locations([entity_only]) == [
            {"name": "Odesa", "country_code": None}
        ]

    def test_prompt_sides(self) -> None:
        article = _article(
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"}, {"name": "  "}, {"name": "Army"}),
        )
        side = article_side(article)
        assert side.headline == "Market explosion"
        assert side.summary is None
        assert side.location == "Kyiv"
        assert side.entities == ["Mayor", "Army"]
        assert side.category == "CONFLICT"

        candidate = _candidate(
            locations=({"name": "Kyiv"}, {"name": "Lviv"}),
            entities=frozenset({"mayor", "army"}),
        )
        event = event_side(candidate)
        assert event.location == "Kyiv"
        assert event.entities == ["army", "mayor"]

    def test_virtual_candidate_uses_seed_fields_without_coordinates(self) -> None:
        article = _article(
            locations=({"name": "Kyiv", "country_code": "ua"},),
            entities=({"name": "Mayor"},),
        )
        candidate = virtual_candidate(article, embedding_similarity=0.7)
        assert candidate.id == article.id
        assert candidate.ai_headline == headline(article)
        assert candidate.ai_summary == article.fact
        assert candidate.scope is EventScope.CITY
        assert candidate.country_code == "UA"
        assert candidate.embedding_similarity == 0.7
        assert candidate.entities == frozenset({"mayor"})
        assert candidate.locations == ({"name": "Kyiv", "country_code": "UA"},)
        assert candidate.latitude is None
        assert candidate.longitude is None
        assert candidate.member_hash is None


class TestMatchEvents:
    def test_auto_attaches_best_candidate(self) -> None:
        article = _article(
            has_embedding=True,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        weaker = _candidate(
            embedding_similarity=0.9,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=frozenset({"mayor"}),
        )
        stronger = _candidate(
            embedding_similarity=1.0,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=frozenset({"mayor"}),
        )

        result = match_events([article], {article.id: [weaker, stronger]})

        assert len(result.matches) == 1
        match = result.matches[0]
        assert match.candidate.id == stronger.id
        assert match.method is AssignmentMethod.AUTO
        assert match.confidence == match.score.score
        assert result.gray_pairs == ()
        assert result.unmatched == ()

    def test_collects_gray_pairs_capped_at_five(self) -> None:
        article = _article(
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        candidates = [
            _candidate(
                locations=({"name": "Kyiv", "country_code": "UA"},),
                entities=frozenset({"mayor"}),
            )
            for _ in range(7)
        ]

        result = match_events([article], {article.id: candidates})

        assert result.matches == ()
        assert result.unmatched == ()
        assert len(result.gray_pairs) == 5
        assert all(pair.article.id == article.id for pair in result.gray_pairs)
        assert all(0.60 <= pair.score.score < 0.80 for pair in result.gray_pairs)

    def test_no_candidate_is_unmatched(self) -> None:
        article = _article()

        result = match_events([article], {article.id: []})

        assert result.matches == ()
        assert result.gray_pairs == ()
        assert result.unmatched == (article,)

    def test_time_veto_excludes_candidate(self) -> None:
        article = _article(
            has_embedding=True,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        old = _candidate(
            embedding_similarity=1.0,
            event_time=NOW - timedelta(days=8),
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=frozenset({"mayor"}),
        )

        result = match_events([article], {article.id: [old]})

        assert result.matches == ()
        assert result.gray_pairs == ()
        assert result.unmatched == (article,)

    def test_location_veto_excludes_candidate(self) -> None:
        article = _article(
            has_embedding=True,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        far = _candidate(
            embedding_similarity=1.0,
            country_code="FR",
            locations=({"name": "Paris", "country_code": "FR"},),
            entities=frozenset({"mayor"}),
        )

        result = match_events([article], {article.id: [far]})

        assert result.matches == ()
        assert result.unmatched == (article,)

    def test_entity_veto_excludes_candidate(self) -> None:
        article = _article(
            has_embedding=True,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        disjoint = _candidate(
            embedding_similarity=0.2,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=frozenset({"army"}),
        )

        result = match_events([article], {article.id: [disjoint]})

        assert result.matches == ()
        assert result.unmatched == (article,)


class TestResolveEventMatches:
    def test_same_attaches_with_llm_confidence(self) -> None:
        article = _article()
        candidate = _candidate()
        pair = GrayPair(
            article=article,
            candidate=candidate,
            score=_gray_score(),
        )
        matched = EventMatchResult(
            matches=(),
            gray_pairs=(pair,),
            unmatched=(),
        )

        resolved = resolve_event_matches(
            matched,
            {pair.key: _decision(ClusterDecisionKind.SAME, 0.92)},
        )

        assert len(resolved.matches) == 1
        match = resolved.matches[0]
        assert match.method is AssignmentMethod.LLM
        assert match.confidence == 0.92
        assert resolved.unmatched == ()
        assert resolved.deferred == ()

    def test_different_is_unmatched(self) -> None:
        article = _article()
        pair = GrayPair(
            article=article,
            candidate=_candidate(),
            score=_gray_score(),
        )
        matched = EventMatchResult(
            matches=(),
            gray_pairs=(pair,),
            unmatched=(),
        )

        resolved = resolve_event_matches(
            matched,
            {pair.key: _decision(ClusterDecisionKind.DIFFERENT)},
        )

        assert resolved.matches == ()
        assert resolved.unmatched == (article,)
        assert resolved.deferred == ()

    def test_undecided_without_deferral_is_unmatched(self) -> None:
        article = _article()
        pair = GrayPair(
            article=article,
            candidate=_candidate(),
            score=_gray_score(),
        )
        matched = EventMatchResult(
            matches=(),
            gray_pairs=(pair,),
            unmatched=(),
        )

        resolved = resolve_event_matches(matched, {})

        assert resolved.matches == ()
        assert resolved.unmatched == (article,)
        assert resolved.deferred == ()

    def test_deferred_pair_defers_article(self) -> None:
        article = _article()
        pair = GrayPair(
            article=article,
            candidate=_candidate(),
            score=_gray_score(),
        )
        matched = EventMatchResult(
            matches=(),
            gray_pairs=(pair,),
            unmatched=(),
        )

        resolved = resolve_event_matches(matched, {}, frozenset({pair.key}))

        assert resolved.matches == ()
        assert resolved.unmatched == ()
        assert resolved.deferred == (article,)

    def test_same_beats_different_and_deferred(self) -> None:
        article = _article()
        first = GrayPair(
            article=article,
            candidate=_candidate(),
            score=_gray_score(0.61),
        )
        second = GrayPair(
            article=article,
            candidate=_candidate(),
            score=_gray_score(0.75),
        )
        matched = EventMatchResult(
            matches=(),
            gray_pairs=(first, second),
            unmatched=(),
        )

        resolved = resolve_event_matches(
            matched,
            {
                first.key: _decision(ClusterDecisionKind.DIFFERENT),
                second.key: _decision(ClusterDecisionKind.SAME, 0.88),
            },
            frozenset({first.key}),
        )

        assert len(resolved.matches) == 1
        assert resolved.matches[0].candidate.id == second.candidate.id
        assert resolved.deferred == ()
        assert resolved.unmatched == ()


class TestClusterUnmatched:
    def test_same_run_auto_join(self) -> None:
        first = _article(
            article_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            has_embedding=True,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        second = _article(
            article_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
            has_embedding=True,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        similarities = {frozenset({first.id, second.id}): 1.0}

        result = cluster_unmatched(
            [first, second],
            similarities,
            {},
            collect_gray=False,
        )

        assert len(result.clusters) == 1
        cluster = result.clusters[0]
        assert cluster.seed.id == first.id
        assert [member.article.id for member in cluster.members] == [second.id]
        assert cluster.members[0].method is AssignmentMethod.AUTO
        assert result.gray_pairs == ()

    def test_gray_pair_collected_in_first_pass_then_joins_on_same(self) -> None:
        first = _article(
            article_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        second = _article(
            article_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )

        first_pass = cluster_unmatched(
            [first, second],
            {},
            {},
            collect_gray=True,
        )

        assert len(first_pass.clusters) == 1
        assert first_pass.clusters[0].seed.id == first.id
        assert first_pass.clusters[0].members == ()
        assert len(first_pass.gray_pairs) == 1
        assert first_pass.gray_pairs[0].article.id == second.id
        assert first_pass.gray_pairs[0].candidate.id == first.id

        second_pass = cluster_unmatched(
            [first, second],
            {},
            {
                frozenset({first.id, second.id}): _decision(
                    ClusterDecisionKind.SAME, 0.9
                )
            },
            collect_gray=False,
        )

        assert len(second_pass.clusters) == 1
        assert [m.article.id for m in second_pass.clusters[0].members] == [second.id]
        assert second_pass.clusters[0].members[0].method is AssignmentMethod.LLM
        assert second_pass.clusters[0].members[0].confidence == 0.9
        assert second_pass.gray_pairs == ()

    def test_gray_pair_different_starts_new_cluster(self) -> None:
        first = _article(
            article_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )
        second = _article(
            article_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=({"name": "Mayor"},),
        )

        result = cluster_unmatched(
            [first, second],
            {},
            {},
            collect_gray=False,
        )

        assert len(result.clusters) == 2
        assert [cluster.seed.id for cluster in result.clusters] == [
            first.id,
            second.id,
        ]

    def test_effective_time_ordering_picks_earliest_seed(self) -> None:
        later = _article(
            article_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
            event_time=NOW + timedelta(hours=1),
        )
        earlier = _article(
            article_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            event_time=NOW,
        )

        result = cluster_unmatched(
            [later, earlier],
            {},
            {},
            collect_gray=False,
        )

        assert [cluster.seed.id for cluster in result.clusters] == [
            earlier.id,
            later.id,
        ]

    def test_same_time_ordering_is_deterministic(self) -> None:
        first = _article(article_id=uuid.UUID("00000000-0000-0000-0000-000000000001"))
        second = _article(article_id=uuid.UUID("00000000-0000-0000-0000-000000000002"))

        forward = cluster_unmatched([first, second], {}, {}, collect_gray=False)
        reverse = cluster_unmatched([second, first], {}, {}, collect_gray=False)

        assert [c.seed.id for c in forward.clusters] == [first.id, second.id]
        assert [c.seed.id for c in reverse.clusters] == [first.id, second.id]

    def test_gray_pairs_capped_at_five_per_article(self) -> None:
        names = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta", "eta")
        seeds = [
            _article(
                event_time=NOW - timedelta(minutes=10),
                has_embedding=True,
                locations=({"name": "Kyiv", "country_code": "UA"},),
                entities=({"name": name},),
            )
            for name in names
        ]
        target = _article(
            event_time=NOW,
            has_embedding=True,
            locations=({"name": "Kyiv", "country_code": "UA"},),
            entities=tuple({"name": name} for name in names),
        )
        similarities = {frozenset({target.id, seed.id}): 0.8 for seed in seeds}

        result = cluster_unmatched(
            [*seeds, target],
            similarities,
            {},
            collect_gray=True,
        )

        assert len(result.gray_pairs) == 5
        assert all(pair.article.id == target.id for pair in result.gray_pairs)


def _gray_score(score: float = 0.72) -> PairScore:
    return PairScore(score=score, components={"embedding": 0.5})
