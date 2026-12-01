import httpx
import pytest

from partly.scrapers import base
from partly.scrapers.base import Fetcher, RobotsDisallowed


def make(handler, **kw):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return Fetcher(user_agent="PartlyBot/0.1", min_delay=0, client=client, **kw)


def test_respects_robots():
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text="ok")

    f = make(handler)
    assert f.get("https://x.test/public") == "ok"
    with pytest.raises(RobotsDisallowed):
        f.get("https://x.test/private/page")


def test_crawl_delay_used(monkeypatch):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nCrawl-delay: 7\n")
        return httpx.Response(200, text="ok")

    f = make(handler)
    assert f._delay_for("https://x.test/a") == 7


def test_missing_robots_allows_everything():
    f = make(lambda req: httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(200, text="ok"))
    assert f.get("https://x.test/anything") == "ok"


def test_retries_on_503(monkeypatch):
    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        calls["n"] += 1
        return httpx.Response(503) if calls["n"] < 3 else httpx.Response(200, text="finally")

    assert make(handler).get("https://x.test/p") == "finally"
    assert calls["n"] == 3


def test_gives_up_after_retries(monkeypatch):
    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    f = make(lambda req: httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(500), max_retries=1)
    with pytest.raises(httpx.HTTPStatusError):
        f.get("https://x.test/p")


def test_robots_5xx_means_do_not_crawl(monkeypatch):
    from partly.scrapers.base import RobotsUnavailable

    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path == "/robots.txt":
            return httpx.Response(503)
        return httpx.Response(200, text="ok")

    f = make(handler)
    with pytest.raises(RobotsUnavailable):
        f.get("https://x.test/page")
    assert set(calls) == {"/robots.txt"} and len(calls) == 4  # retried; the page was never requested


def test_robots_network_error_means_do_not_crawl(monkeypatch):
    from partly.scrapers.base import RobotsUnavailable

    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    def handler(req):
        if req.url.path == "/robots.txt":
            raise httpx.ConnectError("boom")
        return httpx.Response(200, text="ok")

    with pytest.raises(RobotsUnavailable):
        make(handler).get("https://x.test/page")


def test_robots_4xx_still_means_no_rules():
    f = make(lambda req: httpx.Response(403) if req.url.path == "/robots.txt" else httpx.Response(200, text="ok"))
    assert f.get("https://x.test/page") == "ok"


def test_robots_transient_failure_recovers(monkeypatch):
    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    attempts = {"n": 0}

    def handler(req):
        if req.url.path == "/robots.txt":
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise httpx.ConnectError("blip")
            if attempts["n"] == 2:
                return httpx.Response(503)
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text="ok")

    f = make(handler)
    assert f.get("https://x.test/page") == "ok"  # one blip doesn't cost the whole run
    with pytest.raises(RobotsDisallowed):
        f.get("https://x.test/private/x")  # and the real rules apply


def test_robots_429_means_do_not_crawl(monkeypatch):
    from partly.scrapers.base import RobotsUnavailable

    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    f = make(lambda req: httpx.Response(429) if req.url.path == "/robots.txt" else httpx.Response(200, text="ok"))
    with pytest.raises(RobotsUnavailable):
        f.get("https://x.test/page")


def test_robots_redirect_loop_is_handled(monkeypatch):
    from partly.scrapers.base import RobotsUnavailable

    monkeypatch.setattr(base.time, "sleep", lambda s: None)
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path == "/robots.txt":
            return httpx.Response(301, headers={"Location": "https://x.test/robots.txt"})
        return httpx.Response(200, text="ok")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    f = Fetcher(user_agent="t", min_delay=0, client=client)
    with pytest.raises(RobotsUnavailable):  # handled, not a TooManyRedirects crash
        f.get("https://x.test/page")
    assert "/page" not in calls


def test_retry_after_is_honoured(monkeypatch):
    slept = []
    monkeypatch.setattr(base.time, "sleep", slept.append)
    state = {"robots": 0, "page": 0}

    def handler(req):
        if req.url.path == "/robots.txt":
            state["robots"] += 1
            if state["robots"] == 1:
                return httpx.Response(429, headers={"Retry-After": "7"})
            return httpx.Response(404)
        state["page"] += 1
        if state["page"] == 1:
            return httpx.Response(429, headers={"Retry-After": "11"})
        return httpx.Response(200, text="ok")

    assert make(handler).get("https://x.test/p") == "ok"
    assert 7 in slept and 11 in slept  # the server's wait, not our default backoff


def test_http_and_https_share_one_delay(monkeypatch):
    clock = {"t": 1000.0}
    slept = []
    monkeypatch.setattr(base.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(base.time, "sleep", lambda s: (slept.append(s), clock.update(t=clock["t"] + s)))

    def handler(req):
        return httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(200, text="ok")

    f = Fetcher(user_agent="t", min_delay=2, client=httpx.Client(transport=httpx.MockTransport(handler)))
    f.get("https://x.test/a")
    f.get("http://x.test/b")  # same host over the other scheme must still wait
    assert slept and abs(slept[-1] - 2) < 1e-6


def _fake_clock(monkeypatch):
    """Deterministic clock: sleep() advances time; returns (log of (time, path) requests, sleeps)."""
    clock = {"t": 1000.0}
    slept = []
    monkeypatch.setattr(base.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(base.time, "sleep", lambda s: (slept.append(s), clock.update(t=clock["t"] + s)))
    return clock, slept


def test_robots_retries_are_spaced_even_with_retry_after_zero(monkeypatch):
    clock, _ = _fake_clock(monkeypatch)
    hits = []

    def handler(req):
        hits.append((clock["t"], req.url.path))
        if req.url.path == "/robots.txt" and len(hits) < 3:
            return httpx.Response(503, headers={"Retry-After": "0"})  # "retry immediately"
        return httpx.Response(404) if req.url.path == "/robots.txt" else httpx.Response(200, text="ok")

    f = Fetcher(user_agent="t", min_delay=2, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert f.get("https://x.test/page") == "ok"
    times = [t for t, _ in hits]
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert [p for _, p in hits] == ["/robots.txt"] * 3 + ["/page"]
    assert all(g >= 2 - 1e-9 for g in gaps), gaps  # never faster than min_delay


def test_first_page_waits_after_robots(monkeypatch):
    clock, _ = _fake_clock(monkeypatch)
    hits = []

    def handler(req):
        hits.append((clock["t"], req.url.path))
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nCrawl-delay: 5\n")
        return httpx.Response(200, text="ok")

    f = Fetcher(user_agent="t", min_delay=2, client=httpx.Client(transport=httpx.MockTransport(handler)))
    f.get("https://x.test/a")
    f.get("https://x.test/b")
    (t_robots, _), (t_a, _), (t_b, _) = hits
    assert t_a - t_robots >= 5 - 1e-9  # robots.txt counts as a request; its Crawl-delay applies
    assert t_b - t_a >= 5 - 1e-9
