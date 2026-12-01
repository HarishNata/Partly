"""Shared scraper plumbing: the RawListing shape every scraper emits, and a polite fetcher."""
from __future__ import annotations

import logging
import time
import urllib.robotparser
from abc import ABC, abstractmethod
from datetime import date
from typing import Iterator, Optional
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field

from ..config import settings

log = logging.getLogger(__name__)


class RawLandlord(BaseModel):
    name: str
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None


class RawListing(BaseModel):
    """What a scraper produces. Units are normalized here; matching happens in the pipeline."""

    source: str
    source_id: str
    url: str
    title: str
    street: str  # street address without unit, e.g. "27 East Patterson Avenue"
    unit: Optional[str] = None
    city: str = "Columbus"
    state: str = "OH"
    zip: Optional[str] = None
    neighborhood: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    rent: Optional[int] = None  # whole-unit monthly rent; None when only per-person is known
    rent_per_person: Optional[int] = None
    beds: Optional[float] = None
    baths: Optional[float] = None
    sqft: Optional[int] = None
    property_type: Optional[str] = None
    available_date: Optional[date] = None
    is_available: Optional[bool] = None
    lease_term: Optional[str] = None
    deposit: Optional[int] = None
    description: Optional[str] = None
    amenities: list[str] = Field(default_factory=list)
    photos: list[str] = Field(default_factory=list)
    landlord: Optional[RawLandlord] = None
    extra: dict = Field(default_factory=dict)


class RobotsDisallowed(Exception):
    pass


class RobotsUnavailable(RobotsDisallowed):
    """robots.txt returned 5xx or couldn't be fetched: RFC 9309 says treat as disallow-all."""


MAX_REDIRECTS = 5  # RFC 9309 asks crawlers to follow at least five


class Fetcher:
    """httpx client that honours robots.txt, keeps a per-host delay, and retries politely.

    Redirects are followed here, not by httpx, so every hop is checked against the target's
    robots.txt and spaced like any other request (including hops to another host).
    """

    def __init__(self, user_agent: str | None = None, min_delay: float | None = None,
                 client: httpx.Client | None = None, max_retries: int = 3):
        self.user_agent = user_agent or settings.user_agent
        self.min_delay = settings.min_delay if min_delay is None else min_delay
        self.max_retries = max_retries
        self.client = client or httpx.Client(
            headers={"User-Agent": self.user_agent, "Accept-Language": "en-US"},
            timeout=30.0,
            follow_redirects=False,
        )
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last: dict[str, float] = {}
        self._unavailable: set[str] = set()
        self.redirects = 0  # redirect hops followed (pages and robots.txt); see CrawlRun.redirects

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # Politeness keys: robots.txt rules apply per origin (scheme + host + port, RFC 9309);
    # request spacing applies per host, so http:// and https:// share one delay.
    @staticmethod
    def _origin(url: str) -> str:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}"

    @staticmethod
    def _host(url: str) -> str:
        return urlsplit(url).netloc.lower()

    def _send(self, url: str) -> httpx.Response:
        # follow_redirects=False per request, so an injected client can't follow on its own.
        return self.client.get(url, follow_redirects=False)

    @staticmethod
    def _is_hop(r: httpx.Response) -> bool:
        # httpx's is_redirect doesn't require a Location; without one there is nowhere to go,
        # so the 3xx is treated as an error response by the caller.
        return r.is_redirect and "Location" in r.headers

    def _next_hop(self, r: httpx.Response) -> str:
        self.redirects += 1
        target = urljoin(str(r.url), r.headers["Location"])
        log.info("redirect %s %s -> %s", r.status_code, r.url, target)
        return target

    def _fetch_robots(self, origin: str) -> httpx.Response | None:
        """GET robots.txt, retrying transient failures (network errors, 429, 5xx) and
        following up to MAX_REDIRECTS redirects, each hop spaced like a page request.

        Returns the final response, or None if it couldn't be fetched (every attempt hit a
        network error, a redirect loop, or a non-transient request error).
        """
        backoff = max(self.min_delay, 1.0) * 2
        r = None
        for attempt in range(self.max_retries + 1):
            url = origin + "/robots.txt"
            try:
                for _ in range(MAX_REDIRECTS + 1):
                    # min_delay: the Crawl-delay isn't known yet. Also spaces retries the server
                    # says to make immediately (Retry-After: 0).
                    self._space(self._host(url), self.min_delay)
                    r = self._send(url)
                    if not self._is_hop(r):
                        break
                    url = self._next_hop(r)
                else:
                    log.info("robots.txt for %s: more than %d redirects", origin, MAX_REDIRECTS)
                    return None
            except httpx.TransportError as e:
                log.info("robots.txt fetch for %s failed (%s), attempt %d", origin, e, attempt + 1)
                r = None
            except httpx.RequestError as e:  # e.g. DecodingError: retrying won't help
                log.info("robots.txt fetch for %s failed (%s); not retrying", origin, e)
                return None
            else:
                if r.status_code != 429 and r.status_code < 500:
                    return r
                log.info("robots.txt for %s returned %s, attempt %d", origin, r.status_code, attempt + 1)
            if attempt < self.max_retries:
                time.sleep(self._retry_after(r, backoff))
                backoff *= 2
        return r

    @staticmethod
    def _retry_after(r: httpx.Response | None, default: float, cap: float = 300) -> float:
        """Seconds to wait before retrying: the server's Retry-After if given, else `default`."""
        value = r.headers.get("Retry-After", "") if r is not None else ""
        return min(float(value), cap) if value.isdigit() else default

    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser | None:
        origin = self._origin(url)
        if origin not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            r = self._fetch_robots(origin)
            # RFC 9309: 4xx means there are no rules. A server error, a network failure, or
            # 429 (being told to slow down) means: don't crawl this host this run.
            if r is None or r.status_code == 429 or r.status_code >= 500:
                why = "unreachable" if r is None else f"HTTP {r.status_code}"
                log.warning("robots.txt for %s %s after retries; not crawling it this run", origin, why)
                self._unavailable.add(origin)
                rp.parse(["User-agent: *", "Disallow: /"])
            elif r.status_code >= 300:
                rp = None  # 4xx, or a 3xx we couldn't follow: RFC 9309 "unavailable", no rules
            else:
                rp.parse(r.text.splitlines())
            self._robots[origin] = rp
        return self._robots[origin]

    def allowed(self, url: str) -> bool:
        rp = self._robots_for(url)
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    def _check_allowed(self, url: str):
        if not self.allowed(url):
            if self._origin(url) in self._unavailable:
                raise RobotsUnavailable(url)
            raise RobotsDisallowed(url)

    def _delay_for(self, url: str) -> float:
        rp = self._robots_for(url)
        crawl_delay = rp.crawl_delay(self.user_agent) if rp else None
        return max(self.min_delay, float(crawl_delay or 0))

    def _space(self, host: str, delay: float):
        """Sleep until `delay` seconds have passed since the last request to `host`, then record this one."""
        wait = self._last.get(host, 0) + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def _wait(self, url: str):
        # Resolve the delay first: that may fetch robots.txt, which records its own request
        # time, so the first page request is spaced after it too.
        delay = self._delay_for(url)
        self._space(self._host(url), delay)

    def _request(self, url: str) -> httpx.Response:
        """One URL, no redirects followed: retry network errors, 429 and 5xx; return any
        other response (2xx, 3xx, 4xx) for the caller to handle."""
        backoff = max(self.min_delay, 1.0) * 2
        for attempt in range(self.max_retries + 1):
            self._wait(url)
            r = None
            try:
                r = self._send(url)
            except httpx.TransportError as e:
                if attempt == self.max_retries:
                    raise
                log.info("transport error %s on %s, retrying", e, url)
            else:
                if r.status_code != 429 and r.status_code < 500:
                    return r
                if attempt == self.max_retries:
                    r.raise_for_status()
                log.info("HTTP %s on %s, retrying", r.status_code, url)
            time.sleep(self._retry_after(r, backoff))
            backoff *= 2
        raise RuntimeError("unreachable")

    def get(self, url: str) -> str:
        for _ in range(MAX_REDIRECTS + 1):
            self._check_allowed(url)  # every hop, against the target's own robots.txt
            r = self._request(url)
            if not self._is_hop(r):
                r.raise_for_status()  # also raises for a 3xx without a Location header
                return r.text
            url = self._next_hop(r)
        raise httpx.TooManyRedirects(f"more than {MAX_REDIRECTS} redirects", request=r.request)


def is_gone(exc: Exception) -> bool:
    """A detail page that 404s/410s was removed between the search crawl and the fetch."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (404, 410)


class BaseScraper(ABC):
    name: str = ""
    base_url: str = ""
    # Human-readable label shown in the UI
    label: str = ""

    def __init__(self, fetcher: Fetcher, max_pages: int | None = None, max_details: int | None = None):
        self.fetcher = fetcher
        self.max_pages = max_pages
        self.max_details = max_details
        self.errors: list[str] = []
        self.gone: list[str] = []  # listings removed mid-crawl (not an error)
        self.complete = True  # False when limits or errors stopped us short of the full set

    @abstractmethod
    def scrape(self) -> Iterator[RawListing]:
        """Yield every current listing from the source."""
