"""Tests for hermes_db.services.geocode — GeocodeCacheService.

All tests use a mocked AsyncSession so no database is involved.
"""

from conftest import make_async_session, run

from hermes_db.services.geocode import GeocodeCacheEntry, GeocodeCacheService


# ---------------------------------------------------------------------------
# get_by_location_name
# ---------------------------------------------------------------------------


class TestGetByLocationName:
    def test_returns_cache_entry_when_found(self):
        entry = GeocodeCacheEntry(
            location_name="london",
            latitude=51.5074,
            longitude=-0.1278,
            display_name="London, UK",
        )
        session = make_async_session(execute_scalar_one_or_none=entry)
        svc = GeocodeCacheService(session)

        result = run(svc.get_by_location_name("  London  "))

        assert result == GeocodeCacheEntry(
            location_name="london",
            latitude=51.5074,
            longitude=-0.1278,
            display_name="London, UK",
        )
        session.execute.assert_awaited_once()

    def test_normalizes_location_name(self):
        session = make_async_session(execute_scalar_one_or_none=None)
        svc = GeocodeCacheService(session)

        result = run(svc.get_by_location_name("  New York  "))
        assert result is None
        session.execute.assert_awaited_once()

    def test_returns_none_when_not_found(self):
        session = make_async_session(execute_scalar_one_or_none=None)
        svc = GeocodeCacheService(session)

        result = run(svc.get_by_location_name("Unknown"))
        assert result is None
        session.execute.assert_awaited_once()


# ---------------------------------------------------------------------------
# save_geocode_result
# ---------------------------------------------------------------------------


class TestSaveGeocodeResult:
    def test_returns_entry_from_saved_values(self):
        session = make_async_session()
        svc = GeocodeCacheService(session)

        result = run(
            svc.save_geocode_result(
                location_name=" Paris ",
                latitude=48.8566,
                longitude=2.3522,
                display_name="Paris, France",
            )
        )

        assert result == GeocodeCacheEntry(
            location_name="paris",
            latitude=48.8566,
            longitude=2.3522,
            display_name="Paris, France",
        )
        session.execute.assert_awaited_once()
        session.commit.assert_awaited_once()

    def test_does_not_call_session_add(self):
        """Upsert path must not use session.add()."""
        session = make_async_session()
        svc = GeocodeCacheService(session)

        run(
            svc.save_geocode_result(
                location_name="Tokyo",
                latitude=35.6762,
                longitude=139.6503,
                display_name="Tokyo, Japan",
            )
        )

        session.add.assert_not_called()
