"""Shared scraper plumbing: the RawListing shape every scraper emits, and a polite fetcher."""
from __future__ import annotations

import ipaddress
import logging
import os
import queue
import socket
import threading
import time
import urllib.robotparser
from abc import ABC, abstractmethod
from datetime import date
from typing import Iterable, Iterator, Optional
from urllib.parse import urljoin, urlsplit

import httpcore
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


class UnsafeTarget(Exception):
    """A request or redirect would reach somewhere a crawler must not go: a non-HTTP scheme,
    an https->http downgrade, a host outside the scraper's allowlist, or a non-public IP
    (loopback, private, link-local such as cloud metadata 169.254.169.254, reserved, ...)."""


def _resolve(host: str) -> list[str]:
    """All addresses `host` resolves to (module-level so tests can substitute it)."""
    try:
        return [ipaddress.ip_address(host).compressed]  # already an IP literal
    except ValueError:
        pass
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return list(dict.fromkeys(info[4][0] for info in infos))


_NAT64 = ipaddress.ip_network("64:ff9b::/96")      # RFC 6052 well-known NAT64 prefix
_V4_COMPAT = ipaddress.ip_network("::/96")          # deprecated IPv4-compatible addresses


def _embedded_v4(addr: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    """The IPv4 address an IPv6 address stands for, where the network will route it there.

    Python's is_global judges these by the IPv6 range alone, so e.g. 64:ff9b::a9fe:a9fe
    ("global") reaches 169.254.169.254 on a NAT64 network. Other embeddings (6to4, Teredo,
    64:ff9b:1::/48) are already reported non-global and stay refused.
    """
    if addr.ipv4_mapped:
        return addr.ipv4_mapped
    if addr in _NAT64 or addr in _V4_COMPAT:
        return ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
    return None


def _is_public(ip: str) -> bool:
    addr = ipaddress.ip_address(ip.split("%", 1)[0])
    if addr.version == 6:
        addr = _embedded_v4(addr) or addr
    return addr.is_global and not addr.is_multicast


DNS_TIMEOUT = 10.0  # seconds; the default limit for any lookup (connections may use less)
DNS_MAX_CONCURRENT = 4
# getaddrinfo() has no timeout, so each lookup runs on its own *daemon* thread and is waited on
# with one. Daemon threads never delay process exit; a lookup that stalls just keeps its thread
# (and one of these slots) until the system resolver gives up, so stalls can't pile up.
_dns_slots = threading.BoundedSemaphore(DNS_MAX_CONCURRENT)


class DNSTimeout(OSError):
    pass


def _resolve_within(host: str, timeout: float) -> list[str]:
    if timeout <= 0:
        raise DNSTimeout(f"no time left to resolve {host}")
    started = time.monotonic()
    if not _dns_slots.acquire(timeout=timeout):
        raise DNSTimeout(f"could not resolve {host}: all {DNS_MAX_CONCURRENT} DNS lookup slots are busy "
                         "with stalled lookups")
    result: queue.Queue = queue.Queue(maxsize=1)

    def work():
        try:
            result.put((True, _resolve(host)))
        except BaseException as e:  # handed to the waiting caller
            result.put((False, e))
        finally:
            _dns_slots.release()

    threading.Thread(target=work, name=f"partly-dns-{host}", daemon=True).start()
    try:
        ok, value = result.get(timeout=max(timeout - (time.monotonic() - started), 0.0))
    except queue.Empty:
        raise DNSTimeout(f"resolving {host} took longer than {timeout:.1f}s") from None
    if ok:
        return value
    raise value


class _Unset:
    """Marker for "use the current DNS_TIMEOUT"."""


_UNSET = _Unset()


def safe_addresses(host: str, timeout: float | _Unset = _UNSET) -> list[str]:
    """Resolve `host` within `timeout` seconds (default: DNS_TIMEOUT, read at call time); raise
    UnsafeTarget unless every address is public. A lookup that fails or times out raises
    UnsafeTarget too (DNSTimeout is the cause)."""
    if isinstance(timeout, _Unset):
        timeout = DNS_TIMEOUT
    try:
        ips = _resolve_within(host, timeout)
    except OSError as e:
        raise UnsafeTarget(f"{host}: cannot resolve ({e})") from e
    bad = [ip for ip in ips if not _is_public(ip)]
    if not ips or bad:
        raise UnsafeTarget(f"{host} resolves to non-public address(es) {bad or ips}")
    return ips


class _GuardedBackend(httpcore.NetworkBackend):
    """Resolves and validates the host at connect time and connects to that exact IP, so a
    DNS answer can't change between the safety check and the connection (DNS rebinding).
    TLS still verifies the certificate against the hostname, not the IP."""

    def __init__(self):
        self._inner = httpcore.SyncBackend()

    # With several addresses, each attempt gets an equal share of the connect timeout, but at
    # least this long: about one SYN retransmission on a slow link, so a reachable address
    # isn't cut off just because the host lists many. The whole sequence stays within the
    # caller's timeout (a deadline), so later addresses may get less or be skipped.
    MIN_ATTEMPT_TIMEOUT = 3.0

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        # The deadline covers the DNS lookup too, so a stalled resolver can't exceed `timeout`.
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            # No connect timeout from the caller still means a bounded lookup.
            ips = safe_addresses(host, timeout=DNS_TIMEOUT if timeout is None else timeout)
        except UnsafeTarget as e:
            if isinstance(e.__cause__, DNSTimeout):  # a timeout, not a refusal: let callers retry
                raise httpcore.ConnectTimeout(str(e.__cause__)) from e
            raise
        if deadline is not None:
            timeout = max(deadline - time.monotonic(), 0.0)  # what the lookup left over
        share = None if timeout is None else max(timeout / len(ips), min(self.MIN_ATTEMPT_TIMEOUT, timeout))
        last_error = None
        for tried, ip in enumerate(ips):
            attempt_timeout = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.debug("connect to %s: deadline reached after %d of %d addresses", host, tried, len(ips))
                    break
                attempt_timeout = min(share, remaining)
            try:
                return self._inner.connect_tcp(ip, port, timeout=attempt_timeout, local_address=local_address,
                                               socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last_error = e
        if last_error is None:  # deadline passed before any attempt (timeout <= 0)
            raise httpcore.ConnectTimeout(f"connect to {host} timed out")
        raise last_error

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise UnsafeTarget("unix sockets are not allowed")

    def sleep(self, seconds):
        self._inner.sleep(seconds)


def _env_proxy() -> bool:
    return any(os.environ.get(k) for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                                           "ALL_PROXY", "all_proxy"))


def _default_client(user_agent: str) -> tuple[httpx.Client, str]:
    """Build the crawler's client; also returns the connection mode ("pinned" or "proxied")."""
    common = dict(headers={"User-Agent": user_agent, "Accept-Language": "en-US"}, timeout=30.0,
                  follow_redirects=False)
    if _env_proxy():
        # Behind a proxy the proxy opens the connections, so connect-time pinning can't apply;
        # every hop is still checked up front (Fetcher._check_target), and the proxy/egress
        # firewall should block private and metadata ranges.
        log.info("HTTP proxy configured: target IPs are checked before each request, not pinned")
        return httpx.Client(**common), "proxied"
    transport = httpx.HTTPTransport()
    # httpx has no public hook for the network backend; this attribute is covered by
    # tests/test_ssrf.py::test_default_client_pins_connections (fails if httpx changes it).
    transport._pool._network_backend = _GuardedBackend()
    return httpx.Client(transport=transport, **common), "pinned"


class Fetcher:
    """httpx client that honours robots.txt, keeps a per-host delay, and retries politely.

    Redirects are followed here, not by httpx, so every hop is checked against the target's
    robots.txt and spaced like any other request (including hops to another host).
    """

    def __init__(self, user_agent: str | None = None, min_delay: float | None = None,
                 client: httpx.Client | None = None, max_retries: int = 3,
                 allowed_hosts: Iterable[str] | None = None):
        self.user_agent = user_agent or settings.user_agent
        self.min_delay = settings.min_delay if min_delay is None else min_delay
        self.max_retries = max_retries
        # How target addresses are protected: "pinned" (re-checked at connect time), "proxied"
        # (checked up front; the proxy connects), or "custom" (caller's client: up front only).
        if client is not None:
            self.client, self.connection_mode = client, "custom"
        else:
            self.client, self.connection_mode = _default_client(self.user_agent)
        # Domains requests may go to (a host matches its domain and any subdomain). None = any
        # public host. crawl_source() sets it from the scraper's `allowed_hosts`.
        self.allowed_hosts: set[str] | None = {h.lower() for h in allowed_hosts} if allowed_hosts else None
        self.requests = 0  # HTTP requests sent (pages and robots.txt)
        self._checked_hosts: set[str] = set()  # hosts that passed the up-front address check
        # Hosts that failed it (unsafe, unresolvable, or DNS timed out): refused for the rest of
        # the run, so a DNS outage mid-crawl costs one timeout per host, not one per page.
        self._refused_hosts: dict[str, str] = {}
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
        self.requests += 1
        return self.client.get(url, follow_redirects=False)

    def _host_allowed(self, host: str) -> bool:
        return self.allowed_hosts is None or any(
            host == d or host.endswith("." + d) for d in self.allowed_hosts)

    def _check_target(self, url: str, came_from: str | None = None):
        """Raise UnsafeTarget unless `url` is somewhere this crawler may go."""
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise UnsafeTarget(f"refused {parts.scheme or 'scheme-less'} URL {url}")
        if came_from and urlsplit(came_from).scheme == "https" and parts.scheme == "http":
            raise UnsafeTarget(f"refused https -> http downgrade to {url}")
        host = (parts.hostname or "").lower()
        if not host:
            raise UnsafeTarget(f"no host in {url}")
        if not self._host_allowed(host):
            raise UnsafeTarget(f"{host} is outside this scraper's allowed hosts {sorted(self.allowed_hosts)}")
        # The scheme, downgrade and allowlist checks above run every time. Only the DNS lookup
        # below is cached, and only when pinned: the connection re-resolves and re-checks anyway.
        # Otherwise this lookup is the only protection, so it runs every time (a cache would
        # widen the DNS-rebinding window).
        if host in self._refused_hosts:  # don't wait on a failing resolver again this run
            raise UnsafeTarget(f"{host}: refused earlier this run ({self._refused_hosts[host]})")
        if host not in self._checked_hosts:
            try:
                safe_addresses(host)
            except UnsafeTarget as e:
                self._refused_hosts[host] = str(e)
                raise
            if self.connection_mode == "pinned":
                self._checked_hosts.add(host)

    @staticmethod
    def _is_hop(r: httpx.Response) -> bool:
        # httpx's is_redirect doesn't require a Location; without one there is nowhere to go,
        # so the 3xx is treated as an error response by the caller.
        return r.is_redirect and "Location" in r.headers

    def _next_hop(self, r: httpx.Response) -> str:
        self.redirects += 1
        target = urljoin(str(r.url), r.headers["Location"])
        log.info("redirect %s %s -> %s", r.status_code, r.url, target)
        self._check_target(target, came_from=str(r.url))  # before anything is sent there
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
            except (httpx.RequestError, UnsafeTarget) as e:  # e.g. DecodingError, refused redirect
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
        self._check_target(url)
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
    # Domains this scraper may fetch from (each includes its subdomains). Requests and
    # redirects anywhere else are refused. Defaults to base_url's host.
    allowed_hosts: tuple[str, ...] = ()
    # Human-readable label shown in the UI
    label: str = ""

    def __init__(self, fetcher: Fetcher, max_pages: int | None = None, max_details: int | None = None):
        self.fetcher = fetcher
        self.max_pages = max_pages
        self.max_details = max_details
        self.errors: list[str] = []
        self.gone: list[str] = []  # listings removed mid-crawl (not an error)
        self.complete = True  # False when limits or errors stopped us short of the full set

    @classmethod
    def hosts(cls) -> tuple[str, ...]:
        return cls.allowed_hosts or ((urlsplit(cls.base_url).hostname,) if cls.base_url else ())

    @abstractmethod
    def scrape(self) -> Iterator[RawListing]:
        """Yield every current listing from the source."""
