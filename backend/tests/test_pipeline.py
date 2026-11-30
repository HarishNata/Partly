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
