import pytest
from datetime import date, timedelta

from sqlmodel import select

from partly.models import Commute, Landlord, PriceSnapshot, SourceListing, Unit, utcnow
from partly.pipeline.commute import compute_commutes
from partly.pipeline.dedupe import deactivate_unseen, upsert_listing
from partly.scrapers.base import RawLandlord, RawListing


def raw(**kw):
    base = dict(source="osu_offcampus", source_id="1", url="https://x/1", title="27 East Patterson Avenue",
                street="27 East Patterson Avenue", rent=1900, rent_per_person=475, beds=3, baths=1,
                lat=40.009884, lng=-83.00935, is_available=True,
                landlord=RawLandlord(name="S&G Properties", phone="614-395-1993"))
    base.update(kw)
    return RawListing(**base)


def test_insert_then_update_tracks_price_changes(db):
    r1 = upsert_listing(db, raw())
    db.commit()
    assert r1.created and not r1.price_changed
    r2 = upsert_listing(db, raw())
    db.commit()
    assert not r2.created and not r2.price_changed
    r3 = upsert_listing(db, raw(rent=1850))
    db.commit()
    assert r3.price_changed
    snaps = db.exec(select(PriceSnapshot).order_by(PriceSnapshot.id)).all()
    assert [s.rent for s in snaps] == [1900, 1850]
    assert len(db.exec(select(Unit)).all()) == 1


def test_same_address_across_sources_merges(db):
    upsert_listing(db, raw())
    res = upsert_listing(db, raw(source="krg", source_id="9", street="27 E. Patterson Ave", lat=None, lng=None,
                                 landlord=RawLandlord(name="S and G Properties LLC", email="a@b.c")))
    db.commit()
    assert res.merged_into_existing_unit
    assert len(db.exec(select(Unit)).all()) == 1
    assert len(db.exec(select(SourceListing)).all()) == 2
    landlords = db.exec(select(Landlord)).all()
    assert len(landlords) == 1 and landlords[0].email == "a@b.c" and landlords[0].phone == "614-395-1993"


def test_different_units_in_same_building_stay_separate(db):
    upsert_listing(db, raw(street="2233 Neil Avenue", unit="I", source_id="a", rent=900, rent_per_person=None, beds=1))
    upsert_listing(db, raw(street="2233 Neil Avenue", unit="E", source_id="b", rent=900, rent_per_person=None, beds=1))
    db.commit()
    assert len(db.exec(select(Unit)).all()) == 2


def test_fuzzy_match_cross_source(db):
    upsert_listing(db, raw())
    # Same spot (~5 m), same beds, rent within 5%, differently-written address with no unit label.
    res = upsert_listing(db, raw(source="pella", source_id="/p/1", street="27 Patterson Ave East",
                                 lat=40.00992, lng=-83.00937, rent=1950, rent_per_person=None))
    db.commit()
    assert res.merged_into_existing_unit
    assert len(db.exec(select(Unit)).all()) == 1


def test_fuzzy_never_merges_same_source(db):
    upsert_listing(db, raw(source_id="1"))
    upsert_listing(db, raw(source_id="2", street="27 Patterson Ave East"))
    db.commit()
    assert len(db.exec(select(Unit)).all()) == 2


def test_fuzzy_rejects_different_rent(db):
    upsert_listing(db, raw())
    upsert_listing(db, raw(source="pella", source_id="x", street="27 Patterson Ave East", rent=2600,
                           rent_per_person=None))
    db.commit()
    assert len(db.exec(select(Unit)).all()) == 2


def test_deactivate_unseen(db):
    old = utcnow() - timedelta(hours=7)
    upsert_listing(db, raw(source_id="gone", street="1 Gone St"), now=old)
    upsert_listing(db, raw(source_id="kept", street="2 Kept St"), now=old)
    db.commit()
    start = utcnow()
    upsert_listing(db, raw(source_id="kept", street="2 Kept St"))
    n = deactivate_unseen(db, "osu_offcampus", start)
    db.commit()
    assert n == 1
    gone = db.exec(select(SourceListing).where(SourceListing.source_id == "gone")).one()
    assert gone.active is False
    assert db.get(Unit, gone.unit_id).active is False
    kept = db.exec(select(SourceListing).where(SourceListing.source_id == "kept")).one()
    assert kept.active and db.get(Unit, kept.unit_id).active


def test_deactivation_keeps_unit_listed_elsewhere(db):
    old = utcnow() - timedelta(hours=7)
    upsert_listing(db, raw(), now=old)
    upsert_listing(db, raw(source="krg", source_id="9"))
    db.commit()
    deactivate_unseen(db, "osu_offcampus", utcnow() - timedelta(minutes=1))
    db.commit()
    unit = db.exec(select(Unit)).one()
    assert unit.active  # still listed by KRG


def test_commute_estimates_without_key(db):
    upsert_listing(db, raw())
    db.commit()
    units = db.exec(select(Unit)).all()
    assert compute_commutes(db, units) == 3
    rows = {c.mode: c for c in db.exec(select(Commute)).all()}
    assert set(rows) == {"walk", "bike", "drive"}
    assert all(c.method == "estimate" for c in rows.values())
    # ~1.35 km from the Ohio Union: a ~20 minute walk, much less by bike.
    assert 12 < rows["walk"].minutes < 30
    assert rows["bike"].minutes < rows["walk"].minutes


def test_moved_coordinates_reset_commutes(db):
    upsert_listing(db, raw())
    db.commit()
    compute_commutes(db, db.exec(select(Unit)).all())
    upsert_listing(db, raw(lat=40.02, lng=-83.01))
    db.commit()
    assert db.exec(select(Commute)).all() == []


def test_geocode_retries_throttle_and_caches(db, monkeypatch):
    import httpx

    from partly.models import GeocodeCache
    from partly.pipeline import geocode as g

    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    calls = {"n": 0}

    def handler(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(629)
        return httpx.Response(200, json=[{"lat": "40.0", "lon": "-83.0"}])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert g.geocode(db, "1 Main St", "Columbus", "OH", client=client) == (40.0, -83.0)
    assert calls["n"] == 2
    assert g.geocode(db, "1 Main St", "Columbus", "OH", client=client) == (40.0, -83.0)
    assert calls["n"] == 2  # served from cache
    assert db.get(GeocodeCache, "1 main st, columbus, oh").found


def test_geocode_miss_is_cached(db, monkeypatch):
    import httpx

    from partly.pipeline import geocode as g

    monkeypatch.setattr(g.time, "sleep", lambda s: None)
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=[])))
    assert g.geocode(db, "nowhere", "Columbus", "OH", client=client) is None
    assert g.geocode(db, "nowhere", "Columbus", "OH", client=httpx.Client(
        transport=httpx.MockTransport(lambda req: 1 / 0))) is None  # cache hit, no request


def test_same_source_same_address_stays_separate(db):
    # Pella lists "198 E 16th Ave 1BR" and "198 E 16th Ave - Townhouse" with no unit labels.
    upsert_listing(db, raw(source="pella", source_id="a", street="198 E 16th Ave", rent=800, beds=1))
    upsert_listing(db, raw(source="pella", source_id="b", street="198 E 16th Ave", rent=1550, beds=3))
    res = upsert_listing(db, raw(source="krg", source_id="k", street="198 East 16th Avenue", rent=800, beds=1))
    db.commit()
    assert res.merged_into_existing_unit
    assert len(db.exec(select(Unit)).all()) == 2


def test_fuzzy_requires_matching_unit_labels(db):
    upsert_listing(db, raw(source="pella", source_id="a6", street="198 E 16th Ave", unit="A6", rent=1450, beds=2))
    # Same building and price but labelled C2 (or unlabelled): must not merge into A6.
    upsert_listing(db, raw(source="osu_offcampus", source_id="c2", street="198 East 16th Ave Rear", unit="C2",
                           rent=1450, beds=2))
    upsert_listing(db, raw(source="krg", source_id="x", street="198 East 16th Ave Rear", rent=1450, beds=2))
    db.commit()
    assert len(db.exec(select(Unit)).all()) == 3


def test_upsert_failure_blocks_deactivation(db, monkeypatch):
    from partly.pipeline import run as runmod
    from partly.scrapers.base import BaseScraper

    old = utcnow() - timedelta(hours=7)
    upsert_listing(db, raw(source="krg", source_id="ok", street="1 Ok St"), now=old)
    upsert_listing(db, raw(source="krg", source_id="flaky", street="2 Flaky St"), now=old)
    db.commit()

    class Fake(BaseScraper):
        name = "krg"

        def scrape(self):
            yield raw(source="krg", source_id="ok", street="1 Ok St")
            yield raw(source="krg", source_id="flaky", street="2 Flaky St")

    real = runmod.upsert_listing

    def flaky_upsert(session, r, now=None):
        if r.source_id == "flaky":
            raise RuntimeError("database is locked")
        return real(session, r, now)

    monkeypatch.setitem(runmod.SCRAPERS, "krg", Fake)
    monkeypatch.setattr(runmod, "upsert_listing", flaky_upsert)
    run = runmod.crawl_source("krg", fetcher=object())
    assert run.status == "partial" and run.deactivated == 0
    db.expire_all()
    flaky = db.exec(select(SourceListing).where(SourceListing.source_id == "flaky")).one()
    assert flaky.active  # still on the site; must not be hidden


def test_parser_fix_corrects_stored_unit_address(db):
    # Stored before the regex fix: street "55 E", unit "WART", geocoded from that bad address.
    upsert_listing(db, raw(source_id="s", street="55 E", unit="WART", lat=None, lng=None))
    db.commit()
    unit = db.exec(select(Unit)).one()
    unit.lat, unit.lng, unit.geocode_source = 40.1, -83.1, "nominatim"
    db.add(Commute(unit_id=unit.id, destination="osu_union", mode="walk", minutes=50))
    db.commit()

    upsert_listing(db, raw(source_id="s", street="55 E Stewart Ave", unit=None, lat=None, lng=None))
    db.commit()
    db.expire_all()
    units = db.exec(select(Unit)).all()
    assert len(units) == 1
    assert (units[0].street, units[0].unit) == ("55 E Stewart Ave", None)
    assert units[0].lat is None  # re-geocoded on the next enrich
    assert db.exec(select(Commute)).all() == []


def test_changed_address_leaves_shared_unit(db):
    upsert_listing(db, raw(source_id="s"))
    upsert_listing(db, raw(source="krg", source_id="k"))
    db.commit()
    assert len(db.exec(select(Unit)).all()) == 1
    # The OSU listing now reports a different address; KRG's listing keeps the original unit.
    upsert_listing(db, raw(source_id="s", street="99 Other St", lat=40.05, lng=-83.05))
    db.commit()
    db.expire_all()
    units = db.exec(select(Unit)).all()
    assert len(units) == 2
    osu = db.exec(select(SourceListing).where(SourceListing.source_id == "s")).one()
    assert db.get(Unit, osu.unit_id).street == "99 Other St"


def test_run_counters_survive_a_failed_upsert(db, monkeypatch):
    from partly.pipeline import run as runmod
    from partly.scrapers.base import BaseScraper

    class Fake(BaseScraper):
        name = "krg"

        def scrape(self):
            yield raw(source="krg", source_id="a", street="1 A St")
            yield raw(source="krg", source_id="bad", street="2 B St")
            yield raw(source="krg", source_id="c", street="3 C St")

    real = runmod.upsert_listing

    def flaky(session, r, now=None):
        res = real(session, r, now)  # writes are flushed before the failure, as in real life
        if r.source_id == "bad":
            raise RuntimeError("database is locked")
        return res

    monkeypatch.setitem(runmod.SCRAPERS, "krg", Fake)
    monkeypatch.setattr(runmod, "upsert_listing", flaky)
    run = runmod.crawl_source("krg", fetcher=object())
    assert (run.seen, run.created, run.status) == (2, 2, "partial")
    db.expire_all()
    assert {l.source_id for l in db.exec(select(SourceListing)).all()} == {"a", "c"}


def test_corrected_address_joins_other_sources_unit(db):
    # OSU stored "55 E" / unit "WART" (old parser); KRG has the real "55 E Stewart Ave".
    upsert_listing(db, raw(source_id="s", street="55 E", unit="WART", lat=None, lng=None))
    upsert_listing(db, raw(source="krg", source_id="k", street="55 E Stewart Ave", lat=None, lng=None))
    db.commit()
    assert len(db.exec(select(Unit)).all()) == 2

    res = upsert_listing(db, raw(source_id="s", street="55 E Stewart Ave", unit=None, lat=None, lng=None))
    db.commit()
    db.expire_all()
    assert res.merged_into_existing_unit
    active = db.exec(select(Unit).where(Unit.active == True)).all()  # noqa: E712
    assert len(active) == 1 and active[0].street == "55 E Stewart Ave"
    assert {l.source for l in db.exec(select(SourceListing).where(SourceListing.unit_id == active[0].id))} \
        == {"osu_offcampus", "krg"}
    stale = db.exec(select(Unit).where(Unit.active == False)).one()  # noqa: E712
    assert stale.street == "55 E"  # old unit left empty and hidden, not shown as a duplicate


def test_failed_deactivation_is_not_reported(db, monkeypatch):
    from partly.pipeline import run as runmod
    from partly.scrapers.base import BaseScraper

    old = utcnow() - timedelta(hours=7)
    upsert_listing(db, raw(source="krg", source_id="gone", street="1 Gone St"), now=old)
    db.commit()

    class Fake(BaseScraper):
        name = "krg"

        def scrape(self):
            yield raw(source="krg", source_id="kept", street="2 Kept St")

    def boom(session, source, started):
        deactivate_unseen(session, source, started)  # flushes the deactivation...
        raise RuntimeError("disk I/O error")  # ...then the run dies before committing

    monkeypatch.setitem(runmod.SCRAPERS, "krg", Fake)
    monkeypatch.setattr(runmod, "deactivate_unseen", boom)
    run = runmod.crawl_source("krg", fetcher=object())
    assert run.status == "failed" and run.deactivated == 0
    db.expire_all()
    gone = db.exec(select(SourceListing).where(SourceListing.source_id == "gone")).one()
    assert gone.active  # rolled back, and the run row agrees


def test_crawl_run_records_redirects(db, monkeypatch):
    import httpx

    from partly.pipeline import run as runmod
    from partly.scrapers.base import BaseScraper, Fetcher

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/unit":  # the scraper's URL drifted; the site redirects every fetch
            return httpx.Response(301, headers={"Location": "/unit/"})
        return httpx.Response(200, text="ok")

    class Fake(BaseScraper):
        name = "krg"

        def scrape(self):
            for i in range(3):
                self.fetcher.get("https://x.test/unit")
                yield raw(source="krg", source_id=str(i), street=f"{i} Some St")

    fetcher = Fetcher(user_agent="t", min_delay=0, client=httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setitem(runmod.SCRAPERS, "krg", Fake)
    run = runmod.crawl_source("krg", fetcher=fetcher)
    assert run.redirects == 3 and run.seen == 3


@pytest.mark.parametrize("redirecting,total,level", [(3, 3, "WARNING"), (1, 20, "INFO")])
def test_redirect_log_level_depends_on_share(db, monkeypatch, caplog, redirecting, total, level):
    import logging

    import httpx

    from partly.pipeline import run as runmod
    from partly.scrapers.base import BaseScraper, Fetcher

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path.startswith("/r"):
            return httpx.Response(301, headers={"Location": "/ok" + req.url.path})
        return httpx.Response(200, text="ok")

    class Fake(BaseScraper):
        name = "krg"

        def scrape(self):
            for i in range(total - redirecting):
                self.fetcher.get(f"https://x.test/p{i}")
            for i in range(redirecting):
                self.fetcher.get(f"https://x.test/r{i}")
            yield raw(source="krg", source_id="1", street="1 A St")

    fetcher = Fetcher(user_agent="t", min_delay=0, client=httpx.Client(transport=httpx.MockTransport(handler)))
    monkeypatch.setitem(runmod.SCRAPERS, "krg", Fake)
    with caplog.at_level(logging.INFO, logger="partly.pipeline.run"):
        runmod.crawl_source("krg", fetcher=fetcher)
    msgs = [r for r in caplog.records if "were redirects" in r.getMessage()]
    assert len(msgs) == 1 and msgs[0].levelname == level



def test_crawl_run_records_connection_mode(db, monkeypatch):
    import httpx

    from partly.pipeline import run as runmod
    from partly.scrapers.base import BaseScraper, Fetcher

    class Fake(BaseScraper):
        name = "krg"

        def scrape(self):
            yield raw(source="krg", source_id="1", street="1 A St")

    monkeypatch.setitem(runmod.SCRAPERS, "krg", Fake)
    custom = Fetcher(user_agent="t", min_delay=0, client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(404))))
    assert runmod.crawl_source("krg", fetcher=custom).connection_mode == "custom"


def test_placeholder_landlord_is_never_stored(db):
    from partly.models import Landlord
    from partly.pipeline.dedupe import upsert_landlord

    assert upsert_landlord(db, RawLandlord(name="*Landlord Not Listed", phone="614-292-0100")) is None
    assert upsert_landlord(db, RawLandlord(name="Unknown")) is None
    assert db.exec(select(Landlord)).all() == []


def test_stale_placeholder_landlord_is_cleared_on_next_crawl(db):
    from partly.models import Landlord

    # Stored before the fix: the unit points at the placeholder "landlord".
    upsert_listing(db, raw(source_id="22369"))
    db.commit()
    unit = db.exec(select(Unit)).one()
    stale = Landlord(name="*Landlord Not Listed", name_key="landlord not listed", phone="614-292-0100")
    db.add(stale)
    db.commit()
    unit.landlord_id = stale.id
    db.add(unit)
    db.commit()

    upsert_listing(db, raw(source_id="22369", landlord=None))  # the fixed parser reports none
    db.commit()
    db.expire_all()
    assert db.get(Unit, unit.id).landlord_id is None


def test_missing_landlord_keeps_another_sources_landlord(db):
    upsert_listing(db, raw(source="krg", source_id="k", landlord=RawLandlord(name="Kohr Royer Griffith")))
    upsert_listing(db, raw(source_id="s", landlord=None))  # same unit via OSU, no landlord
    db.commit()
    unit = db.exec(select(Unit)).one()
    from partly.models import Landlord
    assert db.get(Landlord, unit.landlord_id).name == "Kohr Royer Griffith"


def test_real_landlord_survives_a_crawl_with_no_landlord(db):
    from partly.models import Landlord

    upsert_listing(db, raw(source_id="s", landlord=RawLandlord(name="S&G Properties", phone="614-395-1993")))
    db.commit()
    upsert_listing(db, raw(source_id="s", landlord=None))  # e.g. the contact block failed to parse once
    db.commit()
    unit = db.exec(select(Unit)).one()
    assert db.get(Landlord, unit.landlord_id).name == "S&G Properties"


def test_orphan_landlords_are_removed_after_a_crawl(db, monkeypatch):
    from partly.models import Landlord
    from partly.pipeline import run as runmod
    from partly.scrapers.base import BaseScraper

    db.add(Landlord(name="*Landlord Not Listed", name_key="landlord not listed"))  # left over, unused
    db.commit()

    class Fake(BaseScraper):
        name = "krg"

        def scrape(self):
            yield raw(source="krg", source_id="1", street="1 A St", landlord=RawLandlord(name="Kohr Royer Griffith"))

    monkeypatch.setitem(runmod.SCRAPERS, "krg", Fake)
    runmod.crawl_source("krg", fetcher=object())
    db.expire_all()
    assert [l.name for l in db.exec(select(Landlord)).all()] == ["Kohr Royer Griffith"]  # in use: kept
