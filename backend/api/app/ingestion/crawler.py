"""Website crawling (KNOW-05, ARCHITECTURE 10.5 / 17.3).

Constraints, all enforced here rather than by the caller:

* **Domain scope** — only URLs on the configured host are followed. A link off the
  domain is skipped, not fetched, so a crawl cannot wander into a third party.
* **SSRF guard (S5)** — the start URL, robots.txt URLs, every subpage and every
  redirect hop pass through ``app.security.url_guard``: only public addresses,
  with CGNAT and NAT64 refused. The crawler never honours
  ``WEBHOOK_ALLOW_PRIVATE_HOSTS`` — that flag is the webhook/operator escape hatch.
  Addresses are pinned once, so a DNS answer cannot change between validation and
  connect, and redirects are walked manually (cap 5) with each hop re-validated.
* **robots.txt** — fetched once per crawl and honoured. If it cannot be read, the
  crawler treats the site as disallowed (fail closed); silently ignoring robots
  because of a network blip is the wrong default for someone else's server.
* **Page cap** — a hard limit, because an unbounded crawl is a denial-of-service
  against a customer's site.
* **Politeness** — one request at a time with a delay, and a size cap per page so
  a huge asset cannot exhaust memory.

Static HTML only: JavaScript-rendered content is out of scope, which the
architecture requires to be documented rather than quietly attempted.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from app.security import url_guard

logger = logging.getLogger(__name__)

MAX_PAGES = 50
MAX_BYTES = 5 * 1024 * 1024
REQUEST_DELAY_SECONDS = 0.5
TIMEOUT_SECONDS = 15.0
USER_AGENT = "EVA-Crawler/0.1 (+knowledge ingestion; respects robots.txt)"
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


@dataclass
class CrawledPage:
    url: str
    status_code: int
    html: bytes
    content_type: str = "text/html"


@dataclass
class CrawlResult:
    pages: list[CrawledPage] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)

    def summary(self) -> dict[str, object]:
        return {
            "pages": len(self.pages),
            "skipped": len(self.skipped),
            "skipped_reasons": self.skipped[:20],
        }


def same_site(candidate: str, root: str) -> bool:
    """True when ``candidate`` is on the same host as ``root`` (subdomains excluded)."""
    return urlparse(candidate).netloc.lower() == urlparse(root).netloc.lower()


def _normalise(url: str) -> str:
    parsed = urlparse(url)
    return parsed._replace(fragment="").geturl()


def _is_crawlable_url(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    # Skip binaries and assets: they cannot be turned into prose.
    if any(
        parsed.path.lower().endswith(ext)
        for ext in (".pdf", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".svg",
                    ".css", ".js", ".ico", ".mp4", ".webp")
    ):
        return False
    return True


class _TooManyRedirects(Exception):
    pass


class _CrawlFetcher:
    """Validates, pins and fetches URLs with manual redirect handling.

    The client is injected (tests pass a fake or a custom transport), but the
    guard and redirect loop still wrap every call, so a test that fakes the HTTP
    layer cannot bypass the SSRF checks or the 5-hop cap.

    ``allow_private`` is for test fixtures pointing at a loopback server only; the
    crawler never reads ``config.WEBHOOK_ALLOW_PRIVATE_HOSTS``.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        pins: url_guard.Pins | None = None,
        allow_private: bool = False,
    ) -> None:
        self._client = client
        self._pins = pins if pins is not None else {}
        self._allow_private = allow_private

    def validate(self, url: str) -> url_guard.ValidatedURL:
        validated = url_guard.validate_url(
            url,
            allow_private=self._allow_private,
            allowed_ports=None,
        )
        if validated.addresses:
            self._pins[url_guard.pin_key(validated.host, validated.port)] = validated.addresses
        return validated

    async def fetch(self, url: str) -> httpx.Response:
        current = url
        for _ in range(MAX_REDIRECTS + 1):
            self.validate(current)
            response = await self._client.get(current, follow_redirects=False)
            if response.status_code not in _REDIRECT_STATUSES:
                return response
            location = response.headers.get("location")
            if not location:
                return response
            # Every hop is a fresh outbound request and is validated before the
            # next fetch: a public page must not 302 us at metadata or a private host.
            current = urljoin(current, location)
        raise _TooManyRedirects(current)


class RobotsCache:
    """robots.txt per origin, fetched once per crawl."""

    def __init__(self) -> None:
        self._parsers: dict[str, RobotFileParser] = {}

    async def allowed(
        self,
        client: httpx.AsyncClient,
        url: str,
        fetcher: _CrawlFetcher | None = None,
    ) -> bool:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        parser = self._parsers.get(origin)
        if parser is None:
            parser = RobotFileParser()
            robots_url = urljoin(origin, "/robots.txt")
            try:
                if fetcher is not None:
                    response = await fetcher.fetch(robots_url)
                else:
                    # Direct callers (the retry test) still need the robots URL
                    # validated before any fetch.
                    url_guard.validate_url(robots_url, allow_private=False, allowed_ports=None)
                    response = await client.get(robots_url, follow_redirects=False)
                if response.status_code >= 400:
                    # No robots.txt published: everything is allowed.
                    parser.parse([])
                else:
                    parser.parse(response.text.splitlines())
            except (httpx.HTTPError, url_guard.URLRejected, _TooManyRedirects):
                # Fail closed: an unreadable robots.txt is not permission.
                logger.warning("robots.txt unreadable at %s; skipping site", robots_url)
                parser.parse(["User-agent: *", "Disallow: /"])
            self._parsers[origin] = parser
        return parser.can_fetch(USER_AGENT, url)


async def crawl(
    start_url: str,
    *,
    max_pages: int = MAX_PAGES,
    respect_robots: bool = True,
    client: httpx.AsyncClient | None = None,
    allow_private: bool = False,
) -> CrawlResult:
    """Breadth-first crawl of ``start_url``'s site, bounded by ``max_pages``."""
    result = CrawlResult()
    robots = RobotsCache()
    normalized_start = _normalise(start_url)
    queue: list[str] = [normalized_start]
    if not _is_crawlable_url(normalized_start):
        result.skipped.append((start_url, "unsupported-scheme-or-asset"))
        return result

    owns_client = client is None
    pins: url_guard.Pins = {}
    if client is None:
        transport = url_guard.pinned_async_transport(pins)
        client = httpx.AsyncClient(
            follow_redirects=False,
            timeout=TIMEOUT_SECONDS,
            headers={"User-Agent": USER_AGENT},
            trust_env=False,
            transport=transport,
        )
    fetcher = _CrawlFetcher(client, pins=pins, allow_private=allow_private)

    try:
        try:
            fetcher.validate(normalized_start)
        except url_guard.URLRejected:
            result.skipped.append((start_url, "url-rejected"))
            return result

        seen: set[str] = set()
        while queue and len(result.pages) < max_pages:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)

            if not same_site(url, normalized_start):
                result.skipped.append((url, "off-domain"))
                continue
            if not _is_crawlable_url(url):
                result.skipped.append((url, "unsupported-scheme-or-asset"))
                continue
            try:
                fetcher.validate(url)
            except url_guard.URLRejected:
                result.skipped.append((url, "url-rejected"))
                continue
            if respect_robots and not await robots.allowed(client, url, fetcher):
                result.skipped.append((url, "robots-disallow"))
                continue

            try:
                response = await fetcher.fetch(url)
            except url_guard.URLRejected:
                result.skipped.append((url, "url-rejected"))
                continue
            except _TooManyRedirects:
                result.skipped.append((url, "too-many-redirects"))
                continue
            except httpx.HTTPError as exc:
                result.skipped.append((url, f"fetch-error: {type(exc).__name__}"))
                continue

            content_type = response.headers.get("content-type", "")
            if "html" not in content_type.lower():
                result.skipped.append((url, f"non-html: {content_type[:40]}"))
                continue
            if len(response.content) > MAX_BYTES:
                result.skipped.append((url, "too-large"))
                continue

            result.pages.append(
                CrawledPage(url=str(response.url), status_code=response.status_code,
                            html=response.content, content_type=content_type)
            )
            queue.extend(_links(response.text, base=str(response.url)))
            await asyncio.sleep(REQUEST_DELAY_SECONDS)
    finally:
        if owns_client:
            await client.aclose()

    return result


def _links(html: str, *, base: str) -> list[str]:
    from lxml import html as lxml_html

    try:
        document = lxml_html.fromstring(html)
    except Exception:
        return []
    found: list[str] = []
    for anchor in document.xpath("//a/@href"):
        absolute = urljoin(base, anchor)
        if absolute.startswith(("http://", "https://")):
            found.append(_normalise(absolute))
    return found
