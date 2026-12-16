import re
import enum
import json
import base64
import asyncio
import logging
import trafilatura
import html as html_lib
from urllib.parse import SplitResult, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
import socket
import ipaddress

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from hermes_worker.services.source_audit import detect_paywall
from hermes_worker.services.urls import GOOGLE_NEWS_HOST


logger = logging.getLogger(__name__)

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], Awaitable[Sequence[IpAddress]]]

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
ALLOWED_PORTS = frozenset({80, 443})
MAX_ROBOTS_BYTES = 512_000
MAX_ERROR_CHARS = 160
GOOGLE_NEWS_BATCHEXECUTE_URL = (
    "https://news.google.com/_/DotsSplashUi/data/batchexecute"
)
_GN_TOKEN_RE = re.compile(r"^/(?:rss/)?articles/([^/?#]+)")
_GN_URL_BYTES_RE = re.compile(rb"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+")
_GN_ATTR_ID_RE = re.compile(r'data-n-a-id=["\']([^"\']+)["\']')
_GN_ATTR_TS_RE = re.compile(r'data-n-a-ts=["\']([^"\']+)["\']')
_GN_ATTR_SG_RE = re.compile(r'data-n-a-sg=["\']([^"\']+)["\']')
_GN_RPC_STUB: list[object] = [
    [
        "X",
        "X",
        ["X", "X"],
        None,
        None,
        1,
        1,
        "US:en",
        None,
        1,
        None,
        None,
        None,
        None,
        None,
        0,
        1,
    ],
    "X",
    "X",
    1,
    [1, 1, 1],
    1,
    1,
    None,
    0,
    0,
    None,
    0,
]


def is_google_news_article_url(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return host == GOOGLE_NEWS_HOST and bool(_GN_TOKEN_RE.match(parts.path))


def _is_external_http_url(candidate: str) -> bool:
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in {"http", "https"} or not host:
        return False
    return host != GOOGLE_NEWS_HOST and not host.endswith(".google.com")


def decode_legacy_google_news_url(url: str) -> str | None:
    parts = urlsplit(url)
    if (parts.hostname or "").lower() != GOOGLE_NEWS_HOST or not (
        match := _GN_TOKEN_RE.match(parts.path)
    ):
        return None
    token = match.group(1)
    if token.startswith("AU_yqL"):
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except Exception:
        return None
    if b"AU_yqL" in raw or not (url_match := _GN_URL_BYTES_RE.search(raw)):
        return None
    candidate = url_match.group(0).decode("ascii", errors="ignore")
    return candidate if _is_external_http_url(candidate) else None


def _parse_google_news_batchexecute_response(payload: str) -> str | None:
    for line in payload.splitlines():
        stripped = line.strip()
        if not stripped.startswith("["):
            continue
        try:
            outer = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(outer, list):
            continue
        for entry in outer:
            if not (isinstance(entry, list) and len(entry) >= 3):
                continue
            if entry[0] != "wrb.fr" or entry[1] != "Fbv4je":
                continue
            inner_raw = entry[2]
            if not isinstance(inner_raw, str):
                continue
            try:
                inner = json.loads(inner_raw)
            except ValueError:
                continue
            if (
                isinstance(inner, list)
                and len(inner) >= 2
                and inner[0] == "garturlres"
                and isinstance(inner[1], str)
                and _is_external_http_url(inner[1])
            ):
                return inner[1]
    return None


class FetchStatus(enum.StrEnum):
    OK = "ok"
    SHORT = "short"
    PAYWALL = "paywall"
    HTTP_ERROR = "http_error"
    ROBOTS_DISALLOWED = "robots_disallowed"
    BLOCKED_TARGET = "blocked_target"
    INVALID_URL = "invalid_url"
    TOO_LARGE = "too_large"
    TOO_MANY_REDIRECTS = "too_many_redirects"
    UNSUPPORTED_CONTENT = "unsupported_content"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class FetchResult:
    url: str
    status: FetchStatus
    text: str | None = None
    http_status: int | None = None
    detail: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == FetchStatus.OK


class _BlockedTargetError(Exception):
    def __init__(self, status: FetchStatus, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def is_public_ip(address: IpAddress) -> bool:
    """Reject loopback, private, link-local, reserved, and multicast targets."""
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_global and not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )





async def _default_resolver(host: str, port: int) -> list[IpAddress]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(ipaddress.ip_address(info[4][0]) for info in infos))


class ArticleScraper:
    def __init__(
        self,
        *,
        user_agent: str,
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        max_bytes: int = 2_000_000,
        max_redirects: int = 5,
        per_host_concurrency: int = 2,
        min_body_chars: int = 300,
        client: httpx.AsyncClient | None = None,
        resolver: Resolver | None = None,
    ) -> None:
        self._user_agent = user_agent
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects
        self._per_host_concurrency = per_host_concurrency
        self._min_body_chars = min_body_chars
        self._resolver = resolver or _default_resolver
        self._robots_cache: dict[str, RobotFileParser | None] = {}
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}
        self._owned_client = client is None
        self._client = client or httpx.AsyncClient(
            headers={
                "User-Agent": user_agent,
                "Accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
                ),
                "Accept-Language": "en;q=0.8,*;q=0.5",
            },
            timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
            follow_redirects=False,
        )

    async def __aenter__(self) -> ArticleScraper:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owned_client:
            await self._client.aclose()

    async def fetch(self, url: str) -> FetchResult:
        current = url
        for _ in range(self._max_redirects + 1):
            try:
                parts = await self._validate_target(current)
            except _BlockedTargetError as exc:
                return FetchResult(
                    url=current,
                    status=exc.status,
                    detail=exc.detail[:MAX_ERROR_CHARS],
                )

            legacy_target = decode_legacy_google_news_url(current)
            if legacy_target is not None:
                current = legacy_target
                continue

            host = (parts.hostname or "").lower()
            async with self._host_semaphore(host):
                if not await self._robots_allowed(current, parts):
                    return FetchResult(
                        url=current,
                        status=FetchStatus.ROBOTS_DISALLOWED,
                        detail="robots.txt",
                    )
                try:
                    hop = await self._request_once(current)
                except Exception as exc:
                    return FetchResult(
                        url=current,
                        status=FetchStatus.ERROR,
                        detail=f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS],
                    )

            if isinstance(hop, str):
                current = urljoin(current, hop)
                continue
            return hop

        return FetchResult(
            url=current,
            status=FetchStatus.TOO_MANY_REDIRECTS,
            detail=f"more than {self._max_redirects} redirects",
        )

    def _host_semaphore(self, host: str) -> asyncio.Semaphore:
        semaphore = self._host_semaphores.get(host)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self._per_host_concurrency)
            self._host_semaphores[host] = semaphore
        return semaphore

    async def _validate_target(self, url: str) -> SplitResult:
        try:
            parts = urlsplit(url)
            port = parts.port
            ascii_host = (parts.hostname or "").encode("idna").decode("ascii")
        except (ValueError, UnicodeError) as exc:
            raise _BlockedTargetError(FetchStatus.INVALID_URL, str(exc)) from exc

        if (
            parts.scheme not in {"http", "https"}
            or not ascii_host
            or parts.username is not None
            or parts.password is not None
            or (port is not None and port not in ALLOWED_PORTS)
        ):
            raise _BlockedTargetError(FetchStatus.INVALID_URL, "invalid-target")

        resolved_port = port or (443 if parts.scheme == "https" else 80)
        try:
            addresses = await self._resolver(ascii_host, resolved_port)
        except OSError as exc:
            raise _BlockedTargetError(
                FetchStatus.BLOCKED_TARGET, f"unresolvable: {exc}"
            ) from exc

        if not addresses or not all(is_public_ip(address) for address in addresses):
            raise _BlockedTargetError(
                FetchStatus.BLOCKED_TARGET,
                "unresolvable" if not addresses else "non-public-ip",
            )
        return parts

    async def _robots_allowed(self, url: str, parts: SplitResult) -> bool:
        if not parts.scheme or not parts.hostname:
            return False
        origin = f"{parts.scheme}://{parts.hostname.lower()}"
        if parts.port is not None:
            origin = f"{origin}:{parts.port}"

        if origin not in self._robots_cache:
            text = await self._load_robots(origin)
            if text is None:
                self._robots_cache[origin] = None
            else:
                parser = RobotFileParser()
                parser.parse(text.splitlines())
                self._robots_cache[origin] = parser

        parser = self._robots_cache[origin]
        return parser is None or parser.can_fetch(self._user_agent, url)

    async def _load_robots(self, origin: str) -> str | None:
        robots_url = f"{origin}/robots.txt"
        try:
            await self._validate_target(robots_url)
        except _BlockedTargetError:
            return None

        try:
            async with self._client.stream(
                "GET",
                robots_url,
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    return None
                body, _ = await self._read_limited(response, MAX_ROBOTS_BYTES)
                return body.decode("utf-8", errors="replace")
        except Exception as exc:
            logger.debug("robots fetch failed for %s: %s.", origin, exc)
            return None

    async def _resolve_google_news_url(
        self, page_url: str, page_html: str
    ) -> str | None:
        id_match = _GN_ATTR_ID_RE.search(page_html)
        ts_match = _GN_ATTR_TS_RE.search(page_html)
        sg_match = _GN_ATTR_SG_RE.search(page_html)
        path_match = _GN_TOKEN_RE.match(urlsplit(page_url).path)
        article_id = (
            html_lib.unescape(id_match.group(1))
            if id_match
            else (path_match.group(1) if path_match else None)
        )
        if not (article_id and ts_match and sg_match):
            return None

        ts_raw = html_lib.unescape(ts_match.group(1))
        sg = html_lib.unescape(sg_match.group(1))
        ts_val: int | str = int(ts_raw) if ts_raw.isdigit() else ts_raw

        try:
            await self._validate_target(GOOGLE_NEWS_BATCHEXECUTE_URL)
            rpc_inner = json.dumps(
                ["garturlreq", _GN_RPC_STUB, article_id, ts_val, sg],
                separators=(",", ":"),
            )
            f_req = json.dumps(
                [[["Fbv4je", rpc_inner, None, "generic"]]],
                separators=(",", ":"),
            )
            response = await self._client.post(
                GOOGLE_NEWS_BATCHEXECUTE_URL,
                data={"f.req": f_req},
                headers={
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                    "Origin": "https://news.google.com",
                    "Referer": "https://news.google.com/",
                },
                follow_redirects=False,
            )
        except _BlockedTargetError:
            return None
        except Exception as exc:
            logger.debug("google news resolve failed for %s: %s.", page_url, exc)
            return None

        if response.status_code != 200 or len(response.content) > self._max_bytes:
            return None
        return _parse_google_news_batchexecute_response(response.text)

    async def _request_once(self, url: str) -> FetchResult | str:
        def res(
            status: FetchStatus,
            *,
            text: str | None = None,
            detail: str | None = None,
        ) -> FetchResult:
            return FetchResult(
                url=url,
                status=status,
                text=text,
                http_status=http_status,
                detail=detail,
            )

        async with self._client.stream("GET", url) as response:
            http_status = response.status_code
            if http_status in REDIRECT_STATUSES:
                return response.headers.get("location") or res(
                    FetchStatus.HTTP_ERROR, detail="redirect-without-location"
                )
            if http_status != 200:
                return res(FetchStatus.HTTP_ERROR, detail=f"http-{http_status}")

            content_type = (response.headers.get("content-type") or "").lower()
            if (
                content_type
                and "html" not in content_type
                and "text/" not in content_type
            ):
                return res(
                    FetchStatus.UNSUPPORTED_CONTENT,
                    detail=content_type[:MAX_ERROR_CHARS],
                )

            body, exceeded = await self._read_limited(response, self._max_bytes)
            if exceeded:
                return res(FetchStatus.TOO_LARGE, detail=f"max {self._max_bytes} bytes")
            html = body.decode(response.encoding or "utf-8", errors="replace")

        if is_google_news_article_url(url) and (
            resolved_url := await self._resolve_google_news_url(url, html)
        ):
            return resolved_url
        if detect_paywall(html) is not None:
            return res(FetchStatus.PAYWALL, detail="paywall-marker")

        extracted = trafilatura.extract(
            html,
            include_comments=False,
            include_tables=False,
            include_links=False,
            favor_precision=True,
        )
        text = " ".join(extracted.split()) if extracted else ""
        if len(text) < self._min_body_chars:
            return res(FetchStatus.SHORT, detail=f"{len(text)} chars")
        return res(FetchStatus.OK, text=text)

    @staticmethod
    async def _read_limited(
        response: httpx.Response,
        max_bytes: int,
    ) -> tuple[bytes, bool]:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            remaining = max_bytes - total
            if len(chunk) > remaining:
                chunks.append(chunk[:remaining])
                return b"".join(chunks), True
            chunks.append(chunk)
            total += len(chunk)
        return b"".join(chunks), False
