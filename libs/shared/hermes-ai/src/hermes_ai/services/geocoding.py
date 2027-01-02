import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Protocol

import httpx

from hermes_ai.exceptions import GeocodingError


logger = logging.getLogger(__name__)

NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"


@dataclass(frozen=True)
class GeocodingResult:
    latitude: float
    longitude: float
    display_name: str


class _NotFoundSentinel:
    pass


_NOT_FOUND = _NotFoundSentinel()


class GeocodeCacheEntry(Protocol):
    @property
    def latitude(self) -> float | None: ...

    @property
    def longitude(self) -> float | None: ...

    @property
    def display_name(self) -> str | None: ...


class GeocodeCacheProtocol(Protocol):
    async def get_by_location_name(
        self, location_name: str
    ) -> GeocodeCacheEntry | None: ...

    async def save_geocode_result(
        self,
        location_name: str,
        latitude: float | None,
        longitude: float | None,
        display_name: str | None,
    ) -> object: ...


def _normalize_country_code(country_code: str | None) -> str | None:
    if country_code is None:
        return None
    code = country_code.strip().upper()
    return code if len(code) == 2 and code.isalpha() else None


_GEOCODE_CACHE_VERSION = "v2"


def _cache_key(cleaned: str, country_code: str | None) -> str:
    """Key every lookup by place, country, and cache-key version.

    The version prefix deliberately invalidates legacy name-only rows, so an
    ambiguous result such as "west bank" -> Minnesota is never reused.
    """
    normalized = " ".join(cleaned.strip().lower().split())
    normalized = re.sub(r"\s*,\s*", ", ", normalized)
    return f"{_GEOCODE_CACHE_VERSION}|{normalized}|{(country_code or '').lower()}"


def clean_location_name(loc: str) -> str | None:
    if not loc or not loc.strip():
        return None

    loc = loc.strip()
    eg_match = re.search(r"\((?:e\.g\.,?\s*|including\s*)([^\),]+)", loc, re.IGNORECASE)
    loc = eg_match.group(1).strip() if eg_match else re.sub(r"\(.*?\)", "", loc).strip()

    loc = loc.strip(" ,.-")
    lower_loc = loc.lower()
    placeholder_names = frozenset(
        {
            "place",
            "a place",
            "the place",
            "location",
            "unspecified",
            "unknown location",
            "area",
            "region",
            "n/a",
            "none",
            "tbd",
        }
    )
    segments = [seg.strip() for seg in lower_loc.split(",") if seg.strip()]
    if lower_loc in placeholder_names or (
        segments and segments[0] in placeholder_names
    ):
        return None
    unlocatable_tokens = (
        "multiple",
        "various",
        "several locations",
        "nationwide",
        "unknown",
        "global",
        "worldwide",
    )
    if any(token in lower_loc for token in unlocatable_tokens):
        return None

    # Preserve trailing region codes such as "Springfield, IL" or "Paris, FR".
    # Stripping them collapses distinct places into one cache key and sends an
    # ambiguous name to Nominatim.
    if len(loc) < 2:
        return None
    return loc


class NominatimResilienceManager:
    def __init__(
        self,
        min_request_interval: float = 1.0,
        circuit_cooldown_seconds: float = 120.0,
    ) -> None:
        self.min_request_interval = min_request_interval
        self.circuit_cooldown_seconds = circuit_cooldown_seconds
        self.last_request_time: float = 0.0
        self.circuit_open_until: float = 0.0
        self._lock = asyncio.Lock()

    def is_circuit_open(self) -> tuple[bool, float]:
        now = time.monotonic()
        if now < self.circuit_open_until:
            return True, self.circuit_open_until - now
        else:
            return False, 0.0

    def trip_circuit_breaker(self) -> None:
        self.circuit_open_until = time.monotonic() + self.circuit_cooldown_seconds

    async def enforce_pacing(self) -> None:
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self.last_request_time
            if elapsed < self.min_request_interval:
                await asyncio.sleep(self.min_request_interval - elapsed)
            self.last_request_time = time.monotonic()


class GeocodingService:
    def __init__(
        self,
        cache_service: GeocodeCacheProtocol | None = None,
        user_agent: str = "hermes-geocoder/1.0",
        min_interval: float = 1.0,
        circuit_cooldown: float = 120.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cache = cache_service
        self._user_agent = user_agent
        self._resilience = NominatimResilienceManager(
            min_request_interval=min_interval,
            circuit_cooldown_seconds=circuit_cooldown,
        )
        self._client = client
        self._resolved: dict[str, GeocodingResult | None] = {}
        self._in_flight: dict[str, asyncio.Future[GeocodingResult | None]] = {}

    async def geocode(
        self,
        location_name: str,
        country_code: str | None = None,
    ) -> GeocodingResult | None:
        cleaned = clean_location_name(location_name)
        if not cleaned:
            return None

        expected = _normalize_country_code(country_code)
        norm_key = _cache_key(cleaned, expected)
        if norm_key in self._resolved:
            return self._resolved[norm_key]
        if norm_key in self._in_flight:
            return await self._in_flight[norm_key]

        if self._cache is not None:
            cached = await self._cache.get_by_location_name(norm_key)
            if cached is not None:
                result = (
                    None
                    if cached.latitude is None or cached.longitude is None
                    else GeocodingResult(
                        latitude=cached.latitude,
                        longitude=cached.longitude,
                        display_name=cached.display_name or cleaned,
                    )
                )
                self._resolved[norm_key] = result
                return result

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._in_flight[norm_key] = future
        try:
            res = await self._call_nominatim(cleaned, expected)
            result: GeocodingResult | None
            if isinstance(res, GeocodingResult):
                result = res
                if self._cache is not None:
                    await self._cache.save_geocode_result(
                        location_name=norm_key,
                        latitude=res.latitude,
                        longitude=res.longitude,
                        display_name=res.display_name,
                    )
            elif res is _NOT_FOUND:
                result = None
                if self._cache is not None:
                    await self._cache.save_geocode_result(
                        location_name=norm_key,
                        latitude=None,
                        longitude=None,
                        display_name=None,
                    )
            else:
                result = None
            if res is not None:
                self._resolved[norm_key] = result
            future.set_result(result)
            return result
        except Exception as exc:
            future.set_exception(exc)
            raise
        finally:
            self._in_flight.pop(norm_key, None)

    async def _call_nominatim(
        self,
        location_name: str,
        country_code: str | None = None,
        max_retries: int = 3,
    ) -> GeocodingResult | _NotFoundSentinel | None:
        circuit_open, remaining = self._resilience.is_circuit_open()
        if circuit_open:
            logger.warning(
                "nominatim circuit breaker active (%.0fs remaining). skipping geocoding for '%s'.",
                remaining,
                location_name,
            )
            return None

        last_was_429 = False
        params: dict[str, str | int] = {
            "q": location_name,
            "format": "jsonv2",
            "limit": 1,
            "addressdetails": 1,
        }
        if country_code is not None:
            params["countrycodes"] = country_code.lower()
        headers = {"User-Agent": self._user_agent}

        for attempt in range(max_retries):
            await self._resilience.enforce_pacing()
            try:
                if self._client is not None:
                    res = await self._client.get(
                        NOMINATIM_SEARCH_URL,
                        params=params,
                        headers=headers,
                        timeout=10.0,
                    )
                else:
                    async with httpx.AsyncClient() as client:
                        res = await client.get(
                            NOMINATIM_SEARCH_URL,
                            params=params,
                            headers=headers,
                            timeout=10.0,
                        )

                if res.status_code == 429:
                    last_was_429 = True
                    retry_after_str = res.headers.get("Retry-After")
                    raw_retry = (
                        float(retry_after_str)
                        if retry_after_str and retry_after_str.isdigit()
                        else 0.0
                    )
                    backoff = max(raw_retry, 5.0 * (2**attempt))
                    logger.warning(
                        "nominatim 429 too many requests for '%s'. backing off for %.1fs (attempt %d/%d).",
                        location_name,
                        backoff,
                        attempt + 1,
                        max_retries,
                    )
                    await asyncio.sleep(backoff)
                    continue

                res.raise_for_status()

                results = res.json()
                if not results:
                    logger.warning(
                        "no geocoding results found for '%s'.", location_name
                    )
                    return _NOT_FOUND

                first = results[0]
                address = first.get("address")
                returned_country = (
                    str(address.get("country_code", "")).lower()
                    if isinstance(address, dict)
                    else ""
                )
                if (
                    country_code is not None
                    and returned_country
                    and returned_country != country_code.lower()
                ):
                    logger.warning(
                        "geocoder returned '%s' in %s for '%s' but expected %s; rejecting.",
                        first.get("display_name", location_name),
                        returned_country,
                        location_name,
                        country_code,
                    )
                    return _NOT_FOUND
                result = GeocodingResult(
                    latitude=float(first["lat"]),
                    longitude=float(first["lon"]),
                    display_name=first.get("display_name", location_name),
                )
                logger.info(
                    "geocoded '%s' -> (%s, %s).",
                    location_name,
                    result.latitude,
                    result.longitude,
                )
                return result
            except httpx.HTTPStatusError as exc:
                logger.warning(
                    "nominatim http status error %s for '%s' (attempt %d/%d).",
                    exc.response.status_code,
                    location_name,
                    attempt + 1,
                    max_retries,
                )
                if attempt < max_retries - 1:
                    await asyncio.sleep(2.0 * (attempt + 1))
                else:
                    return None
            except httpx.HTTPError as exc:
                logger.warning(
                    "nominatim network/connection error for '%s' (attempt %d/%d): %s.",
                    location_name,
                    attempt + 1,
                    max_retries,
                    exc,
                )
                if attempt < max_retries - 1:
                    await asyncio.sleep(2.0 * (attempt + 1))
                else:
                    return None
            except (KeyError, ValueError, IndexError) as exc:
                logger.exception(
                    "failed to parse nominatim response for '%s'.",
                    location_name,
                )
                raise GeocodingError(
                    f"failed to parse nominatim response for '{location_name}': {exc}.",
                    location_name=location_name,
                ) from exc

        if last_was_429:
            self._resilience.trip_circuit_breaker()
            logger.error(
                "nominatim 429 persistent for '%s' after %d attempts. tripping circuit breaker for %ds.",
                location_name,
                max_retries,
                int(self._resilience.circuit_cooldown_seconds),
            )
        else:
            logger.error(
                "failed to geocode '%s' after %d attempts.",
                location_name,
                max_retries,
            )

        return None
