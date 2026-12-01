"""Shared scraper plumbing: the RawListing shape every scraper emits, and a polite fetcher."""
from __future__ import annotations

import logging
import time
import urllib.robotparser
from abc import ABC, abstractmethod
from datetime import date
from typing import Iterator, Optional
from urllib.parse import urlsplit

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


class Fetcher:
    """httpx client that honours robots.txt, keeps a per-host delay, and retries politely."""

    def __init__(self, user_agent: str | None = None, min_delay: float | None = None,
                 client: httpx.Client | None = None, max_retries: int = 3):
        self.user_agent = user_agent or settings.user_agent
        self.min_delay = settings.min_delay if min_delay is None else min_delay
        self.max_retries = max_retries
        self.client = client or httpx.Client(
            headers={"User-Agent": self.user_agent, "Accept-Language": "en-US"},
            timeout=30.0,
            follow_redirects=True,
        )
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last: dict[str, float] = {}
        self._unavailable: set[str] = set()

    def close(self):
        self.client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser | None:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self.client.get(origin + "/robots.txt")
            except httpx.HTTPError as e:
                log.warning("robots.txt fetch failed for %s: %s; not crawling it this run", origin, e)
                self._unavailable.add(origin)
                rp.parse(["User-agent: *", "Disallow: /"])
            else:
                if r.status_code >= 500:
                    log.warning("robots.txt for %s returned %s; not crawling it this run", origin, r.status_code)
                    self._unavailable.add(origin)
                    rp.parse(["User-agent: *", "Disallow: /"])
                elif r.status_code >= 400:
                    rp = None  # no robots.txt (4xx): everything allowed
                else:
                    rp.parse(r.text.splitlines())
            self._robots[origin] = rp
        return self._robots[origin]

    def allowed(self, url: str) -> bool:
        rp = self._robots_for(url)
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    def _delay_for(self, url: str) -> float:
        rp = self._robots_for(url)
        crawl_delay = rp.crawl_delay(self.user_agent) if rp else None
        return max(self.min_delay, float(crawl_delay or 0))

    def _wait(self, url: str):
        host = urlsplit(url).netloc
        wait = self._last.get(host, 0) + self._delay_for(url) - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def get(self, url: str) -> str:
        if not self.allowed(url):
            parts = urlsplit(url)
            if f"{parts.scheme}://{parts.netloc}" in self._unavailable:
                raise RobotsUnavailable(url)
            raise RobotsDisallowed(url)
        backoff = max(self.min_delay, 1.0) * 2
        for attempt in range(self.max_retries + 1):
            self._wait(url)
            try:
                r = self.client.get(url)
            except httpx.TransportError as e:
                if attempt == self.max_retries:
                    raise
                log.info("transport error %s on %s, retrying", e, url)
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    if attempt == self.max_retries:
                        r.raise_for_status()
                    retry_after = r.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        time.sleep(min(int(retry_after), 300))
                    log.info("HTTP %s on %s, retrying", r.status_code, url)
                else:
                    r.raise_for_status()
                    return r.text
            time.sleep(backoff)
            backoff *= 2
        raise RuntimeError("unreachable")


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
