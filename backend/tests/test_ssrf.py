"""The crawler must never be steered (by a redirect, a robots.txt redirect, or DNS) to
internal addresses, other schemes, plain-http downgrades, or hosts outside its allowlist."""
import httpx
import pytest

from partly.scrapers import base
from partly.scrapers.base import Fetcher, RobotsUnavailable, UnsafeTarget


def fetcher_for(routes, hits, **kw):
    def handler(req):
        hits.append(str(req.url))
        if req.url.path == "/robots.txt" and str(req.url) not in routes:
            return httpx.Response(404)
        status, location = routes.get(str(req.url), (200, None))
        return httpx.Response(status, headers={"Location": location} if location else {}, text="page")

    return Fetcher(user_agent="t", min_delay=0, client=httpx.Client(transport=httpx.MockTransport(handler)), **kw)


@pytest.mark.parametrize("target", [
    "http://169.254.169.254/latest/meta-data/",   # cloud instance metadata
    "http://127.0.0.1:8000/api/meta",             # this app
    "http://10.0.0.5/", "http://192.168.1.1/", "http://100.64.0.1/",
    "http://[::1]/", "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/",
])
def test_redirect_to_internal_address_is_refused(target):
    hits = []
    f = fetcher_for({"https://x.test/listing": (302, target)}, hits)
    with pytest.raises(UnsafeTarget):
        f.get("https://x.test/listing")
    assert not any(h.startswith(target.split("/")[0] + "//" + target.split("/")[2]) for h in hits), hits


def test_hostname_resolving_to_private_ip_is_refused(monkeypatch):
    real = base._resolve
    monkeypatch.setattr(base, "_resolve", lambda h: ["10.1.2.3"] if h == "intranet.test" else real(h))
    hits = []
    f = fetcher_for({"https://x.test/a": (301, "https://intranet.test/admin")}, hits)
    with pytest.raises(UnsafeTarget, match="non-public"):
        f.get("https://x.test/a")
    assert not any("intranet.test" in h for h in hits)


@pytest.mark.parametrize("location,match", [
    ("ftp://x.test/file", "refused ftp"),
    ("file:///etc/passwd", "refused file"),
    ("http://x.test/insecure", "downgrade"),
])
def test_scheme_and_downgrade_are_refused_with_a_clear_reason(location, match):
    f = fetcher_for({"https://x.test/a": (302, location)}, [])
    with pytest.raises(UnsafeTarget, match=match):
        f.get("https://x.test/a")


def test_allowlist_permits_subdomains_and_refuses_other_hosts():
    hits = []
    f = fetcher_for({"https://x.test/a": (301, "https://www.x.test/a"),
                     "https://x.test/b": (301, "https://other.test/b")}, hits, allowed_hosts=["x.test"])
    assert f.get("https://x.test/a") == "page"
    with pytest.raises(UnsafeTarget, match="outside this scraper's allowed hosts"):
        f.get("https://x.test/b")
    assert "https://other.test/b" not in hits


def test_robots_txt_redirect_to_metadata_is_refused():
    hits = []
    f = fetcher_for({"https://x.test/robots.txt": (301, "http://169.254.169.254/robots.txt")}, hits)
    with pytest.raises(RobotsUnavailable):  # treated as robots.txt unavailable: don't crawl
        f.get("https://x.test/page")
    assert not any("169.254" in h for h in hits)
    assert "https://x.test/page" not in hits


def test_initial_url_is_checked_too():
    with pytest.raises(UnsafeTarget):
        fetcher_for({}, []).get("http://127.0.0.1:8000/")


# ---- connect-time pinning (direct connections) -------------------------------------

def _clear_proxy_env(monkeypatch):
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)


def test_default_client_pins_connections(monkeypatch):
    """Guards the private httpx attribute the pinning relies on."""
    _clear_proxy_env(monkeypatch)
    client, mode = base._default_client("t")
    assert mode == "pinned"
    assert type(client._transport._pool._network_backend) is base._GuardedBackend


def test_dns_rebinding_is_blocked_at_connect_time(monkeypatch):
    """The check sees a public IP, then DNS answers 127.0.0.1 for the actual connection."""
    _clear_proxy_env(monkeypatch)
    answers = iter([["93.184.216.34"], ["127.0.0.1"], ["127.0.0.1"]])
    real = base._resolve
    monkeypatch.setattr(base, "_resolve", lambda h: next(answers) if h == "rebind.test" else real(h))
    f = Fetcher(user_agent="t", min_delay=0)  # real default client, guarded transport
    f._check_target("http://rebind.test:9/")  # first answer: passes the up-front check
    with pytest.raises(UnsafeTarget, match="non-public"):
        f.client.get("http://rebind.test:9/")  # connection re-resolves -> refused, nothing sent


def test_proxied_client_skips_pinning_but_keeps_checks(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
    client, mode = base._default_client("t")
    assert mode == "proxied"
    assert type(client._transport._pool._network_backend) is not base._GuardedBackend
    with pytest.raises(UnsafeTarget):  # the up-front check still applies behind a proxy
        Fetcher(user_agent="t", min_delay=0, client=client).get("http://169.254.169.254/")


def test_crawl_sets_the_scrapers_allowlist(db, monkeypatch):  # db: never touch a real database
    from partly.pipeline import run as runmod
    from partly.scrapers.registry import SCRAPERS

    seen = {}

    class Spy(base.Fetcher):
        def __init__(self, **kw):
            seen.update(kw)
            raise RuntimeError("stop")  # only the construction matters

    monkeypatch.setattr(runmod, "Fetcher", Spy)
    for name, cls in SCRAPERS.items():
        with pytest.raises(RuntimeError):
            runmod.crawl_source(name)
        assert seen["allowed_hosts"] == cls.allowed_hosts and cls.allowed_hosts



# ---- IPv6 addresses that carry an IPv4 address ---------------------------------------

@pytest.mark.parametrize("ip,public", [
    ("64:ff9b::a9fe:a9fe", False),     # NAT64 -> 169.254.169.254 (cloud metadata)
    ("64:ff9b::7f00:1", False),        # NAT64 -> 127.0.0.1
    ("64:ff9b::a00:1", False),         # NAT64 -> 10.0.0.1
    ("64:ff9b::808:808", True),        # NAT64 -> 8.8.8.8: legitimate on IPv6-only networks
    ("::a9fe:a9fe", False),            # deprecated IPv4-compatible -> 169.254.169.254
    ("::ffff:a9fe:a9fe", False),       # IPv4-mapped
    ("64:ff9b:1::a9fe:a9fe", False),   # local-use NAT64 prefix
    ("2002:a9fe:a9fe::", False),       # 6to4
    ("2606:4700:4700::1111", True),    # ordinary public IPv6
])
def test_embedded_ipv4_is_judged_by_the_ipv4_address(ip, public):
    assert base._is_public(ip) is public


# ---- pinned connections try every checked address ---------------------------------

def test_pinned_connect_falls_back_to_the_next_address(monkeypatch):
    import httpcore

    monkeypatch.setattr(base, "_resolve", lambda h: ["93.184.216.34", "93.184.216.35"])
    tried = []

    class FakeInner:
        def connect_tcp(self, ip, port, **kw):
            tried.append(ip)
            if ip.endswith(".34"):
                raise httpcore.ConnectError("unreachable")
            return "stream"

    backend = base._GuardedBackend()
    backend._inner = FakeInner()
    assert backend.connect_tcp("multi.test", 443) == "stream"
    assert tried == ["93.184.216.34", "93.184.216.35"]


def test_pinned_connect_raises_last_error_when_all_fail(monkeypatch):
    import httpcore

    monkeypatch.setattr(base, "_resolve", lambda h: ["93.184.216.34", "93.184.216.35"])

    class Down:
        def connect_tcp(self, ip, port, **kw):
            raise httpcore.ConnectError(f"{ip} down")

    backend = base._GuardedBackend()
    backend._inner = Down()
    with pytest.raises(httpcore.ConnectError, match="35 down"):
        backend.connect_tcp("multi.test", 443)


# ---- up-front check caching: only when connections are pinned ---------------------

@pytest.mark.parametrize("mode,lookups", [("pinned", 1), ("proxied", 3), ("custom", 3)])
def test_up_front_check_is_cached_only_when_pinned(monkeypatch, mode, lookups):
    calls = []
    monkeypatch.setattr(base, "_resolve", lambda h: calls.append(h) or ["93.184.216.34"])
    f = fetcher_for({}, [])
    f.connection_mode = mode
    for _ in range(3):
        f._check_target("https://x.test/page")
    assert len(calls) == lookups


@pytest.mark.parametrize("n_ips,timeout,expected", [
    (1, 30.0, [30.0]),                 # a single address keeps the whole timeout
    (3, 30.0, [10.0, 10.0, 10.0]),     # split evenly
    (20, 30.0, [3.0] * 10),            # floor of 3 s, but the total budget stops it at 30 s
    (4, 2.0, [2.0]),                   # a short timeout is the budget for everything
    (3, 7.0, [3.0, 3.0, 1.0]),         # the last attempt gets only what's left
    (3, None, [None, None, None]),     # no timeout stays no timeout
])
def test_connect_timeout_is_shared_across_addresses(monkeypatch, n_ips, timeout, expected):
    import httpcore

    clock = {"t": 0.0}
    monkeypatch.setattr(base.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(base, "_resolve", lambda h: [f"93.184.216.{i + 1}" for i in range(n_ips)])
    timeouts = []

    class Slow:
        def connect_tcp(self, ip, port, timeout=None, **kw):
            timeouts.append(timeout)
            clock["t"] += timeout or 0  # each attempt uses its whole timeout before failing
            raise httpcore.ConnectTimeout("slow")

    backend = base._GuardedBackend()
    backend._inner = Slow()
    with pytest.raises(httpcore.ConnectTimeout):
        backend.connect_tcp("multi.test", 443, timeout=timeout)
    if timeout is None:
        assert timeouts == expected
    else:
        assert timeouts == pytest.approx(expected)
        assert sum(timeouts) <= timeout + 1e-9  # the caller's timeout bounds the whole sequence


def test_connect_with_no_time_left_raises_timeout(monkeypatch):
    import httpcore

    monkeypatch.setattr(base, "_resolve", lambda h: ["93.184.216.1"])
    backend = base._GuardedBackend()
    with pytest.raises(httpcore.ConnectTimeout):
        backend.connect_tcp("multi.test", 443, timeout=0)



# ---- DNS lookups are bounded ------------------------------------------------------

def _stalling_resolver(monkeypatch, seconds):
    import time as real_time

    def resolve(host):
        real_time.sleep(seconds)  # a resolver that hangs (real time: runs in the DNS pool)
        return ["93.184.216.34"]

    monkeypatch.setattr(base, "_resolve", resolve)


def test_stalled_dns_at_connect_is_a_retryable_timeout(monkeypatch):
    import time as real_time

    import httpcore

    _stalling_resolver(monkeypatch, 2.0)
    started = real_time.monotonic()
    with pytest.raises(httpcore.ConnectTimeout, match="took longer than"):
        base._GuardedBackend().connect_tcp("slow-dns.test", 443, timeout=0.2)
    assert real_time.monotonic() - started < 1.0  # bounded by the timeout, not the resolver


def test_stalled_dns_in_up_front_check_refuses_the_host(monkeypatch):
    _stalling_resolver(monkeypatch, 2.0)
    monkeypatch.setattr(base, "DNS_TIMEOUT", 0.2)
    f = fetcher_for({}, [])
    with pytest.raises(UnsafeTarget, match="took longer than") as info:
        f._check_target("https://slow-dns.test/page")
    assert isinstance(info.value.__cause__, base.DNSTimeout)


def test_dns_time_counts_against_the_connect_deadline(monkeypatch):
    import httpcore

    clock = {"t": 0.0}
    monkeypatch.setattr(base.time, "monotonic", lambda: clock["t"])

    def slow_lookup(host):
        clock["t"] += 12.0  # the lookup uses 12 s of a 30 s budget
        return ["93.184.216.1", "93.184.216.2", "93.184.216.3"]

    monkeypatch.setattr(base, "_resolve", slow_lookup)
    timeouts = []

    class Slow:
        def connect_tcp(self, ip, port, timeout=None, **kw):
            timeouts.append(timeout)
            clock["t"] += timeout
            raise httpcore.ConnectTimeout("slow")

    backend = base._GuardedBackend()
    backend._inner = Slow()
    with pytest.raises(httpcore.ConnectTimeout):
        backend.connect_tcp("multi.test", 443, timeout=30.0)
    assert timeouts == pytest.approx([6.0, 6.0, 6.0])  # the 18 s left, shared three ways
    assert 12.0 + sum(timeouts) <= 30.0 + 1e-9


def test_skipped_addresses_are_logged(monkeypatch, caplog):
    import logging

    import httpcore

    clock = {"t": 0.0}
    monkeypatch.setattr(base.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(base, "_resolve", lambda h: [f"93.184.216.{i + 1}" for i in range(20)])

    class Slow:
        def connect_tcp(self, ip, port, timeout=None, **kw):
            clock["t"] += timeout
            raise httpcore.ConnectTimeout("slow")

    backend = base._GuardedBackend()
    backend._inner = Slow()
    with caplog.at_level(logging.DEBUG, logger="partly.scrapers.base"), pytest.raises(httpcore.ConnectTimeout):
        backend.connect_tcp("many.test", 443, timeout=30.0)
    assert any("deadline reached after 10 of 20 addresses" in r.getMessage() for r in caplog.records)


# ---- DNS threads, slots and failure memory ---------------------------------------

def test_stalled_lookup_does_not_delay_process_exit(tmp_path):
    """Regression: pool workers weren't daemon threads, so exit waited for the resolver."""
    import subprocess
    import sys
    import time as real_time
    from pathlib import Path

    script = tmp_path / "probe.py"
    script.write_text(
        "import sys, time\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        "from partly.scrapers import base\n"
        "base._resolve = lambda h: (time.sleep(5), ['93.184.216.34'])[1]\n"
        "try:\n"
        "    base.safe_addresses('stall.test', timeout=0.2)\n"
        "except base.UnsafeTarget:\n"
        "    print('gave up')\n")
    started = real_time.monotonic()
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=30)
    assert out.stdout.strip() == "gave up"
    assert real_time.monotonic() - started < 3.0  # not the resolver's 5 s


def test_busy_slots_give_a_clear_error_and_free_up(monkeypatch):
    import threading

    release = threading.Event()
    real = base._resolve
    monkeypatch.setattr(base, "_resolve",
                        lambda h: (release.wait(10), ["93.184.216.34"])[1] if h.startswith("stall") else real(h))
    try:
        for i in range(base.DNS_MAX_CONCURRENT):  # occupy every slot with a stalled lookup
            with pytest.raises(UnsafeTarget):
                base.safe_addresses(f"stall{i}.test", timeout=0.05)
        with pytest.raises(UnsafeTarget, match="slots are busy"):
            base.safe_addresses("healthy.test", timeout=0.2)
    finally:
        release.set()
    deadline = __import__("time").monotonic() + 5
    while __import__("time").monotonic() < deadline:  # slots come back once the resolver returns
        try:
            assert base.safe_addresses("healthy.test", timeout=1.0) == ["93.184.216.34"]
            break
        except UnsafeTarget:
            pass
    else:
        pytest.fail("DNS slots were not released")


def test_connect_without_timeout_still_bounds_the_lookup(monkeypatch):
    import time as real_time

    import httpcore

    _stalling_resolver(monkeypatch, 3.0)
    monkeypatch.setattr(base, "DNS_TIMEOUT", 0.2)
    started = real_time.monotonic()
    with pytest.raises(httpcore.ConnectTimeout):
        base._GuardedBackend().connect_tcp("slow-dns.test", 443, timeout=None)
    assert real_time.monotonic() - started < 1.5


def test_failed_host_is_remembered_for_the_run(monkeypatch):
    calls = []

    def resolve(host):
        calls.append(host)
        raise OSError("SERVFAIL")

    monkeypatch.setattr(base, "_resolve", resolve)
    f = fetcher_for({}, [])
    for _ in range(3):
        with pytest.raises(UnsafeTarget):
            f._check_target("https://down.test/page")
    assert calls == ["down.test"]  # one lookup, not one per page
    with pytest.raises(UnsafeTarget, match="refused earlier this run"):
        f._check_target("https://down.test/other")
    g = fetcher_for({}, [])  # a new run (new Fetcher) tries again
    with pytest.raises(UnsafeTarget):
        g._check_target("https://down.test/page")
    assert calls == ["down.test", "down.test"]
