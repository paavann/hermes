"""Tests for description synthesis helpers and primary-location geocoding."""

import asyncio
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from hermes_ai import (
    EventActor,
    EventActorKind,
    EventActorRole,
    EventDescription,
    EventDescriptionBatchResponse,
    GeocodingResult,
)
from hermes_ai.models.describe import DescribeImpact
from hermes_ai.models.labels import LabelLocation, LabelScope
from hermes_db.enums import EventScope, EventStatus, ImpactLevel
from hermes_db.queries.events import (
    EventOrder,
    EventSnapshot,
    EventWithMembers,
    LabeledMember,
)
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.events.describe import (
    DescribeStage,
    _apply_description,
    _apply_fallback,
    _build_facts,
    _describe_input,
    _EventDraft,
    _EventFacts,
    _geocode_actors,
    _geocode_event,
    _member_locations,
    _one_per_family,
)
from hermes_worker.jobs.stages.types import StageStats


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "DB_PASSWORD": "worker-secret-pass",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def _member(
    *,
    event_id: uuid.UUID | None = None,
    article_id: uuid.UUID | None = None,
    family_id: uuid.UUID | None = None,
    published_at: datetime | None = NOW,
    fact: str | None = "An explosion struck the market.",
    locations: tuple[dict[str, object], ...] = (),
    entities: tuple[dict[str, object], ...] = (),
    scale_facts: tuple[tuple[str, object], ...] = (),
) -> LabeledMember:
    return LabeledMember(
        event_id=event_id or uuid.uuid4(),
        article_id=article_id or uuid.uuid4(),
        family_id=family_id,
        source_name="Example",
        published_at=published_at,
        fact=fact,
        scale_facts=scale_facts,
        entities=entities,
        locations=locations,
    )


def _description(**overrides: object) -> EventDescription:
    data: dict[str, object] = {
        "index": 0,
        "headline": "Explosion strikes central Kyiv market",
        "summary": "An explosion struck the central market in Kyiv, injuring several people.",
        "impact_level": DescribeImpact.MAJOR,
        "scope": LabelScope.CITY,
        "locations": [
            LabelLocation(name="Kyiv, Ukraine", country_code="ua"),
            LabelLocation(name="Ukraine", country_code="UA"),
        ],
    }
    data.update(overrides)
    return EventDescription(**data)


class TestOnePerFamily:
    def test_keeps_earliest_member_per_family(self) -> None:
        family = uuid.uuid4()
        later = _member(family_id=family, published_at=NOW)
        earlier = _member(family_id=family, published_at=NOW.replace(hour=8))
        standalone = _member()

        selected = _one_per_family([later, earlier, standalone])

        assert selected == [earlier, standalone]

    def test_uses_article_id_when_family_is_missing(self) -> None:
        first = _member(article_id=uuid.UUID(int=1))
        second = _member(article_id=uuid.UUID(int=2))

        assert _one_per_family([first, second]) == [first, second]

    def test_prefers_richer_member_within_family_and_keeps_chronological_order(
        self,
    ) -> None:
        family_a = uuid.uuid4()
        family_b = uuid.uuid4()
        early_stub = _member(
            family_id=family_a,
            published_at=NOW.replace(hour=8),
            fact="Explosion reported.",
        )
        middle_other = _member(
            family_id=family_b,
            published_at=NOW.replace(hour=9),
            fact="Witnesses heard blasts.",
        )
        later_rich = _member(
            family_id=family_a,
            published_at=NOW.replace(hour=10),
            fact="Explosion struck central market, killing three.",
            locations=({"name": "Kyiv", "country_code": "UA"},),
        )

        selected = _one_per_family([early_stub, middle_other, later_rich])

        assert selected == [middle_other, later_rich]


def _draft(
    *,
    ai_headline: str = "Headline",
    location_name: str | None = None,
    country_code: str | None = None,
    locations: list[dict[str, object]] | None = None,
    actors: list[dict[str, object]] | None = None,
    location: str | None = None,
) -> _EventDraft:
    return _EventDraft(
        id=uuid.uuid4(),
        category="CONFLICT",
        ai_headline=ai_headline,
        ai_summary=None,
        impact_level=ImpactLevel.MODERATE,
        scope=EventScope.COUNTRY,
        importance_score=50.0,
        has_location=location is not None,
        location_name=location_name,
        country_code=country_code,
        locations=locations or [],
        actors=actors or [],
        location=location,
    )


class TestApplyDescription:
    def test_sets_headline_summary_impact_scope_and_locations(self) -> None:
        event = _draft()

        _apply_description(event, _description(), (), _settings())

        assert event.ai_headline == "Explosion strikes central Kyiv market"
        assert event.ai_summary is not None
        assert event.ai_summary.startswith("An explosion struck")
        assert event.impact_level == ImpactLevel.MAJOR
        assert event.scope == EventScope.CITY
        assert event.location_name == "Kyiv, Ukraine"
        assert event.country_code == "UA"
        assert event.locations[0] == {
            "name": "Kyiv, Ukraine",
            "country_code": "UA",
        }

    def test_truncates_overlong_text(self) -> None:
        settings = _settings(
            EVENT_DESCRIBE_MAX_HEADLINE_CHARS=40,
            EVENT_DESCRIBE_MAX_SUMMARY_CHARS=60,
        )
        event = _draft()
        description = _description(
            headline="H" * 120,
            summary="S" * 900,
        )

        _apply_description(event, description, (), settings)

        assert len(event.ai_headline) == 40
        assert event.ai_summary is not None
        assert len(event.ai_summary) == 60

    def test_keeps_previous_location_when_description_has_none(self) -> None:
        event = _draft(
            location_name="Kyiv",
            country_code="UA",
            locations=[{"name": "Kyiv", "country_code": "UA"}],
        )

        _apply_description(event, _description(locations=[]), (), _settings())

        assert event.location_name == "Kyiv"
        assert event.locations == []


class TestApplyFallback:
    def test_uses_member_facts_and_locations(self) -> None:
        event = _draft(ai_headline="Old headline")
        item = _EventFacts(
            event=event,
            members=(
                _member(
                    fact="An explosion struck the market.",
                    locations=({"name": "Kyiv", "country_code": "ua"},),
                ),
            ),
            hash="hash",
        )

        _apply_fallback(event, item, _settings())

        assert event.ai_headline == "An explosion struck the market."
        assert event.ai_summary == "An explosion struck the market."
        assert event.location_name == "Kyiv"
        assert event.country_code == "UA"

    def test_keeps_existing_headline_without_facts(self) -> None:
        event = _draft(ai_headline="Existing headline")
        item = _EventFacts(event=event, members=(), hash="hash")

        _apply_fallback(event, item, _settings())

        assert event.ai_headline == "Existing headline"


class TestMemberLocations:
    def test_deduplicates_and_caps_at_three(self) -> None:
        members = (
            _member(
                locations=(
                    {"name": "Kyiv", "country_code": "ua"},
                    {"name": " kyiv ", "country_code": "UA"},
                    {"name": "Lviv", "country_code": "ua"},
                    {"name": "Odesa", "country_code": "ua"},
                    {"name": "Kharkiv", "country_code": "ua"},
                )
            ),
        )

        locations = _member_locations(members, max_locations=3)

        assert [location["name"] for location in locations] == [
            "Kyiv",
            "Lviv",
            "Odesa",
        ]

    def test_skips_blank_names(self) -> None:
        members = (_member(locations=({"name": "  "}, {"name": "Kyiv"})),)

        assert _member_locations(members, max_locations=3) == [
            {"name": "Kyiv", "country_code": None}
        ]


def _context(geocoder: object) -> JobContext:
    return JobContext(
        settings=Settings(_env_file=None, DB_PASSWORD="worker-secret-pass"),
        engine=MagicMock(),
        session_factory=MagicMock(),
        identity=WorkerId(hostname="host", pid=1),
        budget=LlmBudget(max_llm_calls=1),
        geocoder=geocoder,  # type: ignore[arg-type]
    )


class TestGeocodeEvent:
    def test_sets_point_on_success(self) -> None:
        async def _test() -> None:
            geocoder = MagicMock()
            geocoder.geocode = AsyncMock(
                return_value=GeocodingResult(
                    latitude=50.45,
                    longitude=30.52,
                    display_name="Kyiv, Ukraine",
                )
            )
            ctx = _context(geocoder)
            event = _draft(
                location_name="Kyiv, Ukraine",
                country_code="UA",
                locations=[{"name": "Kyiv, Ukraine", "country_code": "UA"}],
            )
            stats = StageStats()

            geocoded = await _geocode_event(ctx, event, stats)

            assert geocoded is True
            assert event.location == "SRID=4326;POINT(30.52 50.45)"
            assert stats.counters == {"geocoded": 1}
            geocoder.geocode.assert_awaited_once_with(
                "Kyiv, Ukraine", country_code="UA"
            )

        asyncio.run(_test())

    def test_tries_next_location_on_miss(self) -> None:
        async def _test() -> None:
            geocoder = MagicMock()
            geocoder.geocode = AsyncMock(
                side_effect=[
                    None,
                    GeocodingResult(
                        latitude=32.08,
                        longitude=20.06,
                        display_name="Benghazi, Libya",
                    ),
                ]
            )
            ctx = _context(geocoder)
            event = _draft(
                location_name="Benghazi naval base",
                country_code="LY",
                locations=[
                    {"name": "Benghazi naval base", "country_code": "LY"},
                    {"name": "Benghazi", "country_code": "LY"},
                ],
            )
            stats = StageStats()

            geocoded = await _geocode_event(ctx, event, stats)

            assert geocoded is True
            assert event.location_name == "Benghazi"
            assert event.location == "SRID=4326;POINT(20.06 32.08)"
            assert stats.counters == {"geocode_miss": 1, "geocoded": 1}

        asyncio.run(_test())

    def test_reports_miss_without_clearing_point(self) -> None:
        async def _test() -> None:
            geocoder = MagicMock()
            geocoder.geocode = AsyncMock(return_value=None)
            ctx = _context(geocoder)
            event = _draft(
                location_name="Nowhere",
                locations=[{"name": "Nowhere", "country_code": None}],
                location="SRID=4326;POINT(1 1)",
            )
            stats = StageStats()

            geocoded = await _geocode_event(ctx, event, stats)

            assert geocoded is False
            assert event.location == "SRID=4326;POINT(1 1)"
            assert stats.counters == {"geocode_miss": 1}

        asyncio.run(_test())

    def test_skips_geocoding_without_a_name(self) -> None:
        async def _test() -> None:
            geocoder = MagicMock()
            geocoder.geocode = AsyncMock()
            ctx = _context(geocoder)
            event = _draft()
            stats = StageStats()

            geocoded = await _geocode_event(ctx, event, stats)

            assert geocoded is False
            geocoder.geocode.assert_not_awaited()
            assert stats.counters == {}

        asyncio.run(_test())


class TestActorsSeparationAndGeocoding:
    def test_apply_description_retains_actors_and_geocodes_only_external_origin(
        self,
    ) -> None:
        async def _test() -> None:
            geocoder = MagicMock()
            geocoder.geocode = AsyncMock(
                return_value=GeocodingResult(
                    latitude=31.0461,
                    longitude=34.8516,
                    display_name="Israel",
                )
            )
            ctx = _context(geocoder)
            event = _draft()

            desc = _description(
                headline="Israeli air strikes kill eight in Gaza Strip",
                summary="Israeli forces struck Gaza Strip, killing eight people including Khaled Abu Nada.",
                locations=[LabelLocation(name="Gaza Strip", country_code="PS")],
                actors=[
                    EventActor(
                        name="Israel",
                        kind=EventActorKind.STATE,
                        role=EventActorRole.ACTOR,
                        location_name="Israel",
                        country_code="IL",
                    ),
                    EventActor(
                        name="Khaled Abu Nada",
                        kind=EventActorKind.PERSON,
                        role=EventActorRole.TARGET,
                        location_name="Gaza Strip",
                        country_code="PS",
                    ),
                ],
            )
            _apply_description(event, desc, (), _settings())
            assert event.location_name == "Gaza Strip"
            assert event.country_code == "PS"
            assert len(event.actors) == 2

            stats = StageStats()
            await _geocode_actors(ctx, event, stats)

            geocoder.geocode.assert_awaited_once_with("Israel", country_code="IL")
            assert event.actors[0]["latitude"] == 31.0461
            assert event.actors[0]["longitude"] == 34.8516
            assert event.actors[1]["latitude"] is None
            assert event.actors[1]["longitude"] is None
            assert stats.counters == {"actor_geocoded": 1}

        asyncio.run(_test())


class TestDescribeStageFlow:
    def test_idle_run_uses_get_events_with_members_without_counting_pending(
        self,
    ) -> None:
        async def _test() -> None:
            session = AsyncMock()
            session_cm = AsyncMock()
            session_cm.__aenter__ = AsyncMock(return_value=session)
            session_cm.__aexit__ = AsyncMock(return_value=False)
            ctx = JobContext(
                settings=_settings(),
                engine=MagicMock(),
                session_factory=MagicMock(return_value=session_cm),
                identity=WorkerId(hostname="host", pid=1),
                budget=LlmBudget(max_llm_calls=5),
            )

            with (
                patch(
                    "hermes_worker.jobs.stages.events.describe.read.get_events_with_members",
                    new=AsyncMock(return_value=[]),
                ) as load_batch,
                patch(
                    "hermes_worker.jobs.stages.events.describe.read.count_events",
                    new=AsyncMock(),
                ) as count_events,
            ):
                stats = await DescribeStage().run(ctx)

            load_batch.assert_awaited_once_with(
                session,
                statuses=(EventStatus.ACTIVE, EventStatus.STALE),
                unhashed_only=True,
                exclude=set(),
                order_by=EventOrder.RECENT,
                limit=25,
            )
            count_events.assert_not_awaited()
            assert stats.counters == {"candidates": 0, "pending_remaining": 0}

        asyncio.run(_test())

    def test_runs_synthesis_and_saves_updates_after_geocoding(self) -> None:
        async def _test() -> None:
            event_id = uuid.uuid4()
            event = EventSnapshot(
                id=event_id,
                category="CONFLICT",
                ai_headline="Initial",
                ai_summary=None,
                impact_level=ImpactLevel.MODERATE,
                scope=EventScope.COUNTRY,
                importance_score=55.0,
                has_location=False,
                location_name=None,
                country_code=None,
                locations=(),
                actors=(),
            )
            members = tuple(
                _member(
                    event_id=event_id,
                    family_id=uuid.uuid4(),
                    fact=f"Fact {idx}",
                    published_at=NOW.replace(hour=idx + 1),
                )
                for idx in range(3)
            )

            describer = MagicMock()
            describer.describe = AsyncMock(
                return_value=EventDescriptionBatchResponse(
                    descriptions=[
                        _description(
                            locations=[
                                LabelLocation(name="Kyiv, Ukraine", country_code="UA")
                            ]
                        )
                    ]
                )
            )
            ai = MagicMock()
            ai.describer = describer
            geocoder = MagicMock()
            geocoder.geocode = AsyncMock(
                return_value=GeocodingResult(
                    latitude=50.45,
                    longitude=30.52,
                    display_name="Kyiv, Ukraine",
                )
            )

            sessions: list[AsyncMock] = []

            def make_session() -> AsyncMock:
                session = AsyncMock()
                sessions.append(session)
                cm = AsyncMock()
                cm.__aenter__ = AsyncMock(return_value=session)
                cm.__aexit__ = AsyncMock(return_value=False)
                return cm

            ctx = JobContext(
                settings=_settings(EVENT_DESCRIBE_MAX_FAMILIES=2),
                engine=MagicMock(),
                session_factory=make_session,  # type: ignore[arg-type]
                identity=WorkerId(hostname="host", pid=1),
                budget=LlmBudget(max_llm_calls=5),
                ai=ai,  # type: ignore[arg-type]
                geocoder=geocoder,  # type: ignore[arg-type]
            )

            with (
                patch(
                    "hermes_worker.jobs.stages.events.describe.read.get_events_with_members",
                    new=AsyncMock(
                        return_value=[EventWithMembers(event=event, members=members)]
                    ),
                ) as load_batch,
                patch(
                    "hermes_worker.jobs.stages.events.describe.write.update_events",
                    new=AsyncMock(),
                ) as save_updates,
            ):
                stats = await DescribeStage().run(ctx)

            load_batch.assert_awaited_once()
            describer.describe.assert_awaited_once()
            sent_inputs = describer.describe.await_args.args[0]
            assert len(sent_inputs[0].facts) == 2

            save_updates.assert_awaited_once()
            updates = save_updates.await_args.args[1]
            assert len(updates) == 1
            assert updates[0].event_id == event_id
            assert updates[0].values["location"] == "SRID=4326;POINT(30.52 50.45)"
            assert updates[0].bump_version is True
            assert len(sessions) == 2
            assert sessions[-1].commit.await_count == 1
            assert stats.counters["described_llm"] == 1
            assert stats.counters["geocoded"] == 1
            assert stats.counters["pending_remaining"] == 0

        asyncio.run(_test())

    def test_build_facts_orders_by_importance_descending(self) -> None:
        low_id = uuid.uuid4()
        high_id = uuid.uuid4()
        low = EventWithMembers(
            event=EventSnapshot(
                id=low_id,
                category="CONFLICT",
                ai_headline="Low",
                ai_summary=None,
                impact_level=ImpactLevel.MINOR,
                scope=EventScope.LOCAL,
                importance_score=10.0,
                has_location=False,
                location_name=None,
                country_code=None,
            ),
            members=(_member(event_id=low_id, fact="Low fact"),),
        )
        high = EventWithMembers(
            event=EventSnapshot(
                id=high_id,
                category="CONFLICT",
                ai_headline="High",
                ai_summary=None,
                impact_level=ImpactLevel.MAJOR,
                scope=EventScope.COUNTRY,
                importance_score=80.0,
                has_location=False,
                location_name=None,
                country_code=None,
            ),
            members=(_member(event_id=high_id, fact="High fact"),),
        )

        facts = _build_facts([low, high])

        assert [item.event.id for item in facts] == [high_id, low_id]

    def test_describe_input_uses_configured_max_families(self) -> None:
        event = _EventDraft.from_snapshot(
            EventSnapshot(
                id=uuid.uuid4(),
                category="CONFLICT",
                ai_headline="Initial",
                ai_summary=None,
                impact_level=ImpactLevel.MODERATE,
                scope=EventScope.COUNTRY,
                importance_score=50.0,
                has_location=False,
                location_name=None,
                country_code=None,
            )
        )
        item = _EventFacts(
            event=event,
            members=tuple(_member(fact=f"Fact {idx}") for idx in range(5)),
            hash="h",
        )
        payload = _describe_input(
            0,
            item,
            _settings(EVENT_DESCRIBE_MAX_FAMILIES=2),
        )
        assert len(payload.facts) == 2

    def test_build_facts_skips_blank_facts_before_family_dedup(self) -> None:
        event_id = uuid.uuid4()
        family = uuid.uuid4()
        early_blank = _member(
            event_id=event_id,
            family_id=family,
            published_at=NOW.replace(hour=8),
            fact="   ",
        )
        later_valid = _member(
            event_id=event_id,
            family_id=family,
            published_at=NOW.replace(hour=10),
            fact="Explosion struck the port.",
        )
        item = EventWithMembers(
            event=EventSnapshot(
                id=event_id,
                category="CONFLICT",
                ai_headline="Initial",
                ai_summary=None,
                impact_level=ImpactLevel.MODERATE,
                scope=EventScope.COUNTRY,
                importance_score=50.0,
                has_location=False,
                location_name=None,
                country_code=None,
            ),
            members=(early_blank, later_valid),
        )

        facts = _build_facts([item])

        assert len(facts) == 1
        assert facts[0].members == (later_valid,)

    def test_build_facts_ranks_unscored_events_by_impact_and_family_count(self) -> None:
        low_scored_id = uuid.uuid4()
        new_critical_id = uuid.uuid4()
        new_minor_id = uuid.uuid4()

        def _snapshot(
            event_id: uuid.UUID,
            *,
            score: float,
            impact: ImpactLevel,
        ) -> EventSnapshot:
            return EventSnapshot(
                id=event_id,
                category="CONFLICT",
                ai_headline="Headline",
                ai_summary=None,
                impact_level=impact,
                scope=EventScope.COUNTRY,
                importance_score=score,
                has_location=False,
                location_name=None,
                country_code=None,
            )

        items = [
            EventWithMembers(
                event=_snapshot(new_minor_id, score=0.0, impact=ImpactLevel.MINOR),
                members=(_member(event_id=new_minor_id, fact="Minor"),),
            ),
            EventWithMembers(
                event=_snapshot(low_scored_id, score=10.0, impact=ImpactLevel.MINOR),
                members=(_member(event_id=low_scored_id, fact="Scored minor"),),
            ),
            EventWithMembers(
                event=_snapshot(
                    new_critical_id,
                    score=0.0,
                    impact=ImpactLevel.CRITICAL,
                ),
                members=(
                    _member(event_id=new_critical_id, fact="Critical 1"),
                    _member(event_id=new_critical_id, fact="Critical 2"),
                ),
            ),
        ]

        facts = _build_facts(items)

        assert [item.event.id for item in facts] == [
            new_critical_id,
            new_minor_id,
            low_scored_id,
        ]

    def test_describe_input_keeps_earliest_and_most_recent_families(self) -> None:
        event = _EventDraft.from_snapshot(
            EventSnapshot(
                id=uuid.uuid4(),
                category="CONFLICT",
                ai_headline="Initial",
                ai_summary=None,
                impact_level=ImpactLevel.MODERATE,
                scope=EventScope.COUNTRY,
                importance_score=50.0,
                has_location=False,
                location_name=None,
                country_code=None,
            )
        )
        item = _EventFacts(
            event=event,
            members=tuple(
                _member(
                    fact=f"Fact {idx}",
                    published_at=NOW.replace(hour=idx + 1),
                )
                for idx in range(5)
            ),
            hash="h",
        )

        payload = _describe_input(
            0,
            item,
            _settings(EVENT_DESCRIBE_MAX_FAMILIES=3),
        )

        assert [entry.fact for entry in payload.facts] == [
            "Fact 0",
            "Fact 3",
            "Fact 4",
        ]

    def test_reuses_geocode_cache_across_batches_without_concurrent_geocoding(
        self,
    ) -> None:
        async def _test() -> None:
            events = [
                EventWithMembers(
                    event=EventSnapshot(
                        id=uuid.uuid4(),
                        category="CONFLICT",
                        ai_headline="Initial",
                        ai_summary=None,
                        impact_level=ImpactLevel.MODERATE,
                        scope=EventScope.COUNTRY,
                        importance_score=50.0 - idx,
                        has_location=False,
                        location_name=None,
                        country_code=None,
                    ),
                    members=(_member(fact=f"Fact {idx}"),),
                )
                for idx in range(2)
            ]

            describer = MagicMock()
            describer.describe = AsyncMock(
                return_value=EventDescriptionBatchResponse(
                    descriptions=[
                        _description(
                            locations=[
                                LabelLocation(name="Kyiv, Ukraine", country_code="UA")
                            ],
                            actors=[
                                EventActor(
                                    name="Israel",
                                    kind=EventActorKind.STATE,
                                    role=EventActorRole.ACTOR,
                                    location_name="Israel",
                                    country_code="IL",
                                )
                            ],
                        )
                    ]
                )
            )
            ai = MagicMock()
            ai.describer = describer

            active_geocodes = 0
            max_concurrent_geocodes = 0
            geocode_calls: list[tuple[str, str | None]] = []

            async def _fake_geocode(
                name: str,
                *,
                country_code: str | None = None,
            ) -> GeocodingResult:
                nonlocal active_geocodes, max_concurrent_geocodes
                active_geocodes += 1
                max_concurrent_geocodes = max(max_concurrent_geocodes, active_geocodes)
                await asyncio.sleep(0)
                geocode_calls.append((name, country_code))
                active_geocodes -= 1
                return GeocodingResult(
                    latitude=50.45,
                    longitude=30.52,
                    display_name=name,
                )

            geocoder = MagicMock()
            geocoder.geocode = AsyncMock(side_effect=_fake_geocode)

            def make_session() -> AsyncMock:
                session = AsyncMock()
                cm = AsyncMock()
                cm.__aenter__ = AsyncMock(return_value=session)
                cm.__aexit__ = AsyncMock(return_value=False)
                return cm

            ctx = JobContext(
                settings=_settings(
                    EVENT_DESCRIBE_BATCH_SIZE=1,
                    EVENT_DESCRIBE_CONCURRENCY=2,
                ),
                engine=MagicMock(),
                session_factory=make_session,  # type: ignore[arg-type]
                identity=WorkerId(hostname="host", pid=1),
                budget=LlmBudget(max_llm_calls=5),
                ai=ai,  # type: ignore[arg-type]
                geocoder=geocoder,  # type: ignore[arg-type]
            )

            with (
                patch(
                    "hermes_worker.jobs.stages.events.describe.read.get_events_with_members",
                    new=AsyncMock(return_value=events),
                ),
                patch(
                    "hermes_worker.jobs.stages.events.describe.write.update_events",
                    new=AsyncMock(),
                ),
            ):
                stats = await DescribeStage().run(ctx)

            assert max_concurrent_geocodes == 1
            assert geocode_calls == [
                ("Kyiv, Ukraine", "UA"),
                ("Israel", "IL"),
            ]
            assert stats.counters["geocoded"] == 2
            assert stats.counters["actor_geocoded"] == 2

        asyncio.run(_test())

    def test_fallback_leaves_member_hash_unset_and_counts_pending(self) -> None:
        async def _test() -> None:
            event_id = uuid.uuid4()
            event = EventWithMembers(
                event=EventSnapshot(
                    id=event_id,
                    category="CONFLICT",
                    ai_headline="Initial",
                    ai_summary=None,
                    impact_level=ImpactLevel.MODERATE,
                    scope=EventScope.COUNTRY,
                    importance_score=50.0,
                    has_location=False,
                    location_name=None,
                    country_code=None,
                ),
                members=(_member(event_id=event_id, fact="Explosion struck port."),),
            )
            describer = MagicMock()
            describer.describe = AsyncMock(
                return_value=EventDescriptionBatchResponse(descriptions=[])
            )
            ai = MagicMock()
            ai.describer = describer

            def make_session() -> AsyncMock:
                session = AsyncMock()
                cm = AsyncMock()
                cm.__aenter__ = AsyncMock(return_value=session)
                cm.__aexit__ = AsyncMock(return_value=False)
                return cm

            ctx = JobContext(
                settings=_settings(),
                engine=MagicMock(),
                session_factory=make_session,  # type: ignore[arg-type]
                identity=WorkerId(hostname="host", pid=1),
                budget=LlmBudget(max_llm_calls=5),
                ai=ai,  # type: ignore[arg-type]
                geocoder=MagicMock(),  # type: ignore[arg-type]
            )

            with (
                patch(
                    "hermes_worker.jobs.stages.events.describe.read.get_events_with_members",
                    new=AsyncMock(return_value=[event]),
                ),
                patch(
                    "hermes_worker.jobs.stages.events.describe.read.count_events",
                    new=AsyncMock(return_value=1),
                ) as count_events,
                patch(
                    "hermes_worker.jobs.stages.events.describe.write.update_events",
                    new=AsyncMock(),
                ) as save_updates,
            ):
                stats = await DescribeStage().run(ctx)

            updates = save_updates.await_args.args[1]
            assert "member_hash" not in updates[0].values
            assert updates[0].values["ai_headline"] == "Explosion struck port."
            count_events.assert_awaited_once()
            assert stats.counters["described_fallback"] == 1
            assert stats.counters["pending_remaining"] == 1

        asyncio.run(_test())

    def test_empty_facts_with_short_batch_exits_without_extra_query(self) -> None:
        async def _test() -> None:
            event_id = uuid.uuid4()
            event = EventWithMembers(
                event=EventSnapshot(
                    id=event_id,
                    category="CONFLICT",
                    ai_headline="Initial",
                    ai_summary=None,
                    impact_level=ImpactLevel.MODERATE,
                    scope=EventScope.COUNTRY,
                    importance_score=50.0,
                    has_location=False,
                    location_name=None,
                    country_code=None,
                ),
                members=(_member(event_id=event_id, fact="   "),),
            )

            def make_session() -> AsyncMock:
                session = AsyncMock()
                cm = AsyncMock()
                cm.__aenter__ = AsyncMock(return_value=session)
                cm.__aexit__ = AsyncMock(return_value=False)
                return cm

            ctx = JobContext(
                settings=_settings(),
                engine=MagicMock(),
                session_factory=make_session,  # type: ignore[arg-type]
                identity=WorkerId(hostname="host", pid=1),
                budget=LlmBudget(max_llm_calls=5),
            )

            with (
                patch(
                    "hermes_worker.jobs.stages.events.describe.read.get_events_with_members",
                    new=AsyncMock(return_value=[event]),
                ) as load_batch,
                patch(
                    "hermes_worker.jobs.stages.events.describe.read.count_events",
                    new=AsyncMock(),
                ) as count_events,
            ):
                stats = await DescribeStage().run(ctx)

            load_batch.assert_awaited_once()
            count_events.assert_not_awaited()
            assert stats.counters == {
                "candidates": 1,
                "loaded": 0,
                "pending_remaining": 0,
            }

        asyncio.run(_test())
