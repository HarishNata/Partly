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
    client = base._default_client("t")
    transport = client._transport
    assert isinstance(transport._pool._network_backend, base._GuardedBackend)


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
    client = base._default_client("t")
    assert not isinstance(getattr(client._transport, "_pool", None) and client._transport._pool._network_backend,
                          base._GuardedBackend)
    with pytest.raises(UnsafeTarget):  # the up-front check still applies behind a proxy
        Fetcher(user_agent="t", min_delay=0, client=client).get("http://169.254.169.254/")


def test_crawl_sets_the_scrapers_allowlist(monkeypatch):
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
