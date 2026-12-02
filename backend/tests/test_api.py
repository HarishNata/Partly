from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from partly.models import Unit
from partly.pipeline.commute import compute_commutes
from partly.pipeline.dedupe import upsert_listing
from partly.scrapers.base import RawLandlord, RawListing


def raw(**kw):
    base = dict(source="osu_offcampus", source_id="1", url="https://x/1", title="27 East Patterson Avenue",
                street="27 East Patterson Avenue", rent=1900, rent_per_person=475, beds=3, baths=1,
                lat=40.009884, lng=-83.00935, is_available=True, available_date=date(2027, 8, 1),
                landlord=RawLandlord(name="S&G Properties", phone="614-395-1993"))
    base.update(kw)
    return RawListing(**base)


@pytest.fixture
def client(db):
    upsert_listing(db, raw())
    # far away (~8 km), cheaper, 1 bed
    upsert_listing(db, raw(source="krg", source_id="k1", url="https://k/1", title="Far Place", street="9 Far Rd",
                           rent=900, rent_per_person=None, beds=1, lat=40.07, lng=-83.05,
                           available_date=date(2027, 6, 1), landlord=RawLandlord(name="Kohr Royer Griffith")))
    # leased
    upsert_listing(db, raw(source="pella", source_id="p1", url="https://p/1", title="Leased", street="5 Leased Ave",
                           rent=1500, rent_per_person=None, beds=2, is_available=False, lat=40.0, lng=-83.0))
    # per-person only (5 beds x $500)
    upsert_listing(db, raw(source_id="2", title="Rooms", street="399 E 13th Ave", rent=None, rent_per_person=500,
                           beds=5, lat=40.0, lng=-83.001))
    db.commit()
    upsert_listing(db, raw(rent=1850))  # price drop on the first one
    db.commit()
    compute_commutes(db, db.exec(select(Unit)).all())
    from partly.api.main import app
    with TestClient(app) as c:
        yield c


def test_list_defaults_hide_unavailable(client):
    body = client.get("/api/listings").json()
    titles = [r["title"] for r in body["results"]]
    assert body["total"] == 3 and "Leased" not in titles
    assert titles[0] == "Far Place"  # sorted by effective rent ascending
    assert client.get("/api/listings", params={"include_unavailable": True}).json()["total"] == 4


def test_filters(client):
    get = lambda **p: [r["title"] for r in client.get("/api/listings", params=p).json()["results"]]
    assert get(max_rent=1000) == ["Far Place"]
    assert set(get(max_rent_pp=600)) == {"27 East Patterson Avenue", "Rooms"}  # per-person 475 and 500
    assert get(beds_min=4) == ["Rooms"]
    assert "Far Place" not in get(max_commute=30, mode="walk")
    assert "Far Place" in get(max_commute=45, mode="drive")
    assert get(available_by="2027-07-01") == ["Far Place"]
    assert get(source="krg") == ["Far Place"]
    assert get(q="patterson") == ["27 East Patterson Avenue"]


def test_effective_rent_for_per_person_listing(client):
    rooms = next(r for r in client.get("/api/listings").json()["results"] if r["title"] == "Rooms")
    assert rooms["rent"] is None and rooms["rent_per_person"] == 500 and rooms["effective_rent"] == 2500


def test_serialized_shape(client):
    r = next(r for r in client.get("/api/listings").json()["results"] if r["title"] == "27 East Patterson Avenue")
    assert r["rent"] == 1850 and r["landlord"]["phone"] == "614-395-1993"
    assert set(r["commute"]) == {"walk", "bike", "drive"} and r["commute_method"] == "estimate"
    assert r["source_label"] == "OSU Off-Campus" and r["days_listed"] == 0


def test_detail_includes_price_history(client):
    item = next(r for r in client.get("/api/listings").json()["results"] if r["title"] == "27 East Patterson Avenue")
    d = client.get(f"/api/listings/{item['id']}").json()
    assert [p["rent"] for p in d["price_history"]["osu_offcampus"]] == [1900, 1850]
    assert client.get("/api/listings/99999").status_code == 404


def test_meta(client):
    m = client.get("/api/meta").json()
    assert m["market"]["key"] == "columbus" and m["active_units"] == 4
    assert set(m["sources"]) == {"osu_offcampus", "pella", "krg"}
    assert m["commute_provider"] == "estimate"


def test_meta_reports_redirects(client, db):
    from partly.models import CrawlRun

    db.add(CrawlRun(source="krg", status="ok", seen=12, redirects=12, connection_mode="pinned"))
    db.commit()
    krg = client.get("/api/meta").json()["sources"]["krg"]
    assert krg["redirects"] == 12 and krg["connection_mode"] == "pinned"


def test_frontend_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "<title>Partly</title>" in r.text


def test_api_hides_stored_placeholder_landlord(client, db):
    from partly.models import Landlord

    unit = db.exec(select(Unit)).first()
    stale = Landlord(name="*Landlord Not Listed", name_key="landlord not listed", phone="614-292-0100",
                     email="offcampus@osu.edu")
    db.add(stale)
    db.commit()
    unit.landlord_id = stale.id
    db.add(unit)
    db.commit()
    assert client.get(f"/api/listings/{unit.id}").json()["landlord"] is None
