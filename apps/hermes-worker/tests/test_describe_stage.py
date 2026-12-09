"""Tests for description synthesis helpers and primary-location geocoding."""

import asyncio
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock
from hermes_ai import (
    EventActor,
    EventActorKind,
    EventActorRole,
    EventDescription,
    GeocodingResult,
)
from hermes_ai.models.describe import DescribeImpact
from hermes_ai.models.labels import LabelLocation, LabelScope
from hermes_db.enums import EventScope, ImpactLevel
from hermes_db.services import MemberRecord
from hermes_worker.core.config import Settings
from hermes_worker.jobs.context import JobContext, LlmBudget, WorkerId
from hermes_worker.jobs.stages.events.describe import (
    MAX_HEADLINE_CHARS,
    MAX_SUMMARY_CHARS,
    _apply_description,
    _apply_fallback,
    _EventFacts,
    _geocode_actors,
    _geocode_event,
    _member_locations,
    _one_per_family,
)
from hermes_worker.jobs.stages.types import StageStats


NOW = datetime(2026, 11, 20, 12, 0, 0, tzinfo=UTC)


def _member(
    *,
    article_id: uuid.UUID | None = None,
    family_id: uuid.UUID | None = None,
    published_at: datetime | None = NOW,
    fact: str | None = "An explosion struck the market.",
    locations: tuple[dict[str, object], ...] = (),
) -> MemberRecord:
    return MemberRecord(
        event_id=uuid.uuid4(),
        article_id=article_id or uuid.uuid4(),
        family_id=family_id,
        source_id=uuid.uuid4(),
        source_name="Example",
        source_origin_group="example",
        source_slug="example",
        source_credibility=None,
        published_at=published_at,
        embedding=None,
        embedding_model=None,
        input_quality=None,
        article_type=None,
        fact=fact,
        certainty=None,
        consequence=None,
        specificity=None,
        scale_facts=(),
        entities=(),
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


class TestApplyDescription:
    def test_sets_headline_summary_impact_scope_and_locations(self) -> None:
        event = MagicMock()
        event.locations = []
        event.country_code = None

        _apply_description(event, _description(), ())

        assert event.ai_headline == "Explosion strikes central Kyiv market"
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
        event = MagicMock()
        event.locations = []
        description = _description(
            headline="H" * MAX_HEADLINE_CHARS,
            summary="S" * MAX_SUMMARY_CHARS,
        )

        _apply_description(event, description, ())

        assert len(event.ai_headline) <= MAX_HEADLINE_CHARS
        assert len(event.ai_summary) <= MAX_SUMMARY_CHARS

    def test_keeps_previous_location_when_description_has_none(self) -> None:
        event = MagicMock()
        event.location_name = "Kyiv"
        event.country_code = "UA"
        event.locations = [{"name": "Kyiv", "country_code": "UA"}]

        _apply_description(event, _description(locations=[]), ())

        assert event.location_name == "Kyiv"
        assert event.locations == []


class TestApplyFallback:
    def test_uses_member_facts_and_locations(self) -> None:
        event = MagicMock()
        event.ai_headline = "Old headline"
        event.locations = []
        event.country_code = None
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

        _apply_fallback(event, item)

        assert event.ai_headline == "An explosion struck the market."
        assert event.ai_summary == "An explosion struck the market."
        assert event.location_name == "Kyiv"
        assert event.country_code == "UA"

    def test_keeps_existing_headline_without_facts(self) -> None:
        event = MagicMock()
        event.ai_headline = "Existing headline"
        event.locations = []
        item = _EventFacts(event=event, members=(), hash="hash")

        _apply_fallback(event, item)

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

        locations = _member_locations(members)

        assert [location["name"] for location in locations] == [
            "Kyiv",
            "Lviv",
            "Odesa",
        ]

    def test_skips_blank_names(self) -> None:
        members = (_member(locations=({"name": "  "}, {"name": "Kyiv"})),)

        assert _member_locations(members) == [{"name": "Kyiv", "country_code": None}]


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
            event = MagicMock()
            event.location_name = "Kyiv, Ukraine"
            event.country_code = "UA"
            event.locations = [{"name": "Kyiv, Ukraine", "country_code": "UA"}]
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
            event = MagicMock()
            event.location_name = "Benghazi naval base"
            event.country_code = "LY"
            event.locations = [
                {"name": "Benghazi naval base", "country_code": "LY"},
                {"name": "Benghazi", "country_code": "LY"},
            ]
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
            event = MagicMock()
            event.location_name = "Nowhere"
            event.country_code = None
            event.locations = [{"name": "Nowhere", "country_code": None}]
            event.location = "SRID=4326;POINT(1 1)"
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
            event = MagicMock()
            event.location_name = None
            event.country_code = None
            event.locations = []
            stats = StageStats()

            geocoded = await _geocode_event(ctx, event, stats)

            assert geocoded is False
            geocoder.geocode.assert_not_awaited()
            assert stats.counters == {}

        asyncio.run(_test())


class TestActorsSeparationAndGeocoding:
    def test_apply_description_retains_actors_and_geocodes_only_external_origin(self) -> None:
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
            event = MagicMock()
            event.locations = []
            event.location_name = None
            event.country_code = None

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
            _apply_description(event, desc, ())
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
