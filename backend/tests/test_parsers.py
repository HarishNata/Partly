from datetime import date

from tests.conftest import fixture

from partly.scrapers import krg, osu_offcampus, pella


class TestOsuOffCampus:
    def test_search_page(self):
        cards, last = osu_offcampus.parse_search_page(fixture("osu_offcampus/search_page1.html"))
        assert len(cards) == 12
        assert last == 84
        ids = {c["id"] for c in cards}
        assert {"10128", "20714"} <= ids
        card = next(c for c in cards if c["id"] == "10128")
        assert card["fields"]["Total Monthly Rent"] == "$475.00 - $1,900.00"
        assert card["image"].startswith("https://offcampus.osu.edu/")

    def test_detail(self):
        r = osu_offcampus.parse_detail(fixture("osu_offcampus/detail_10128.html"), "10128")
        assert r.street == "27 East Patterson Avenue" and r.unit is None
        assert (r.rent, r.rent_per_person) == (1900, 475)
        assert r.beds == 3 and r.baths == 1
        assert r.available_date == date(2027, 8, 1)
        assert r.deposit == 1900
        assert (r.lat, r.lng) == (40.009884, -83.00935)
        assert r.neighborhood == "University District: Northeast"
        assert len(r.photos) == 6 and all(p.startswith("https://") for p in r.photos)
        assert "Dishwasher" in r.amenities and "Pets OK" not in r.amenities
        assert r.landlord.name == "S&G Properties"
        assert r.landlord.email == "osuapartments1@yahoo.com"
        assert r.landlord.phone == "614-395-1993"
        assert r.extra["max_occupancy"] == 4

    def test_rent_interpretation(self):
        f = osu_offcampus.interpret_rent
        assert f(475, 1900, 3, False) == (1900, 475)   # per-person .. whole unit
        assert f(450, 560, 5, False) == (None, 450)    # spread of per-room prices
        assert f(380, 380, 4, True) == (None, 380)     # sublet room
        assert f(380, 380, 4, False) == (None, 380)    # cheap single price on a multi-bed
        assert f(1200, 1200, 1, False) == (1200, None)
        assert f(None, None, 2, False) == (None, None)

    def test_flags_stripped_from_address(self):
        html = fixture("osu_offcampus/detail_10128.html").replace(
            "27 East Patterson Avenue </h1>", "28 East 18th Avenue  (Sublet)</h1>")
        r = osu_offcampus.parse_detail(html, "1")
        assert r.street == "28 East 18th Avenue"
        assert r.extra["flags"] == ["sublet"]
        assert r.rent is None and r.rent_per_person == 475


    def test_flags_from_card_title(self):
        card = {"id": "1", "title": "27 East Patterson Avenue  (Sublet)", "fields": {}, "image": None}
        r = osu_offcampus.parse_detail(fixture("osu_offcampus/detail_10128.html"), "1", card)
        assert r.extra["flags"] == ["sublet"]
        assert r.rent is None and r.rent_per_person == 475


class TestPella:
    def test_search_page(self):
        cards, last = pella.parse_search_page(fixture("pella/search_page0.html"))
        assert len(cards) >= 16 and last == 5
        assert all(c["path"].startswith("/properties/") for c in cards)
        assert not any("/index.php/" in c["path"] for c in cards)
        avail = [c for c in cards if not c["not_available"]]
        assert avail and avail[0]["status"].startswith("Available")

    def test_detail(self):
        r = pella.parse_detail(fixture("pella/detail.html"), "/properties/campus-central/230-e-15th-ave-4br-unit-c")
        assert (r.street, r.unit, r.zip) == ("230 E 15th Ave", "C", "43201")
        assert r.rent == 3100 and r.beds == 4 and r.baths == 2
        assert r.is_available is False and r.available_date is None
        assert (r.lat, r.lng) == (40.000051, -83.001692)
        assert r.neighborhood == "Campus, Central"
        assert len(r.photos) >= 10
        assert r.landlord.name == "Pella Company" and r.landlord.phone == "614-291-2002"
        assert r.landlord.email == "office@pellaco.com"


class TestKrg:
    def test_list_page(self):
        units = krg.parse_list_page(fixture("krg/campus_rentals.html"))
        assert len(units) == 12
        u = next(x for x in units if x["id"] == "1790")
        assert u["address"] == "2240 NEIL AVENUE" and u["rent"] == "$4,600.00"

    def test_detail_and_build(self):
        units = krg.parse_list_page(fixture("krg/campus_rentals.html"))
        u = next(x for x in units if x["id"] == "1790")
        d = krg.parse_detail(fixture("krg/unit_1790.html"))
        assert d["email"] == "campus@krgre.com" and d["phone"] == "614-291-8000"
        r = krg.build_listing(u, d)
        assert r.url == "https://krgre.com/unit-details/?unitid=1790"  # canonical: no 301 per fetch
        assert r.street == "2240 Neil Avenue" and r.zip == "43201"
        assert r.rent == 4600 and r.beds == 5 and r.baths == 3.5
        assert "Dishwasher" in r.amenities
        assert not any(a.startswith("Resident Pays") for a in r.amenities)
        assert r.extra["pets_allowed"] is False
        assert r.extra["utilities_paid_by_resident"] == ["Water", "Gas", "Electricity"]

    def test_build_without_detail(self):
        u = krg.parse_list_page(fixture("krg/campus_rentals.html"))[0]
        r = krg.build_listing(u, None)
        assert r.landlord.name == "Kohr Royer Griffith" and r.rent


def test_osu_detail_404_is_not_an_error():
    import httpx

    from partly.scrapers.base import Fetcher

    search = fixture("osu_offcampus/search_page1.html")
    detail = fixture("osu_offcampus/detail_10128.html")

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if "property=20227" in str(req.url):
            return httpx.Response(404)  # removed after the search page listed it
        if "property=" in str(req.url):
            return httpx.Response(200, text=detail)
        return httpx.Response(200, text=search)

    f = Fetcher(user_agent="t", min_delay=0, client=httpx.Client(transport=httpx.MockTransport(handler)))
    s = osu_offcampus.OsuOffCampusScraper(f, max_pages=1)
    out = list(s.scrape())
    assert len(out) == 11 and s.gone == ["20227"] and s.errors == []


def test_krg_links_with_trailing_slash_still_parse():
    html = fixture("krg/campus_rentals.html").replace("/unit-details?unitid=", "/unit-details/?unitid=")
    assert len(krg.parse_list_page(html)) == 12


class TestOsuPlaceholderLandlord:
    """Listings with no owner (student sublets) carry the portal's own office as contact."""

    def test_placeholder_owner_and_manager_give_no_landlord(self):
        card = {"id": "22369", "title": "85 East 13 Avenue  (Sublet)", "fields": {}, "image": None}
        r = osu_offcampus.parse_detail(fixture("osu_offcampus/detail_22369_no_landlord.html"), "22369", card)
        assert r.landlord is None  # not "*Landlord Not Listed" / the OSU office / Brutus Buckeye
        assert r.street == "85 East 13 Avenue" and r.rent_per_person == 500  # the listing itself still parses

    def test_real_property_manager_is_used_when_owner_is_a_placeholder(self):
        import re

        html = fixture("osu_offcampus/detail_22369_no_landlord.html").replace("Brutus Buckeye", "Campus Rentals LLC")
        html = re.sub(r"(<strong>Phone: </strong>\s*)614-292-0100", r"\g<1>614-555-0142", html)
        r = osu_offcampus.parse_detail(html, "22369")
        assert r.landlord.name == "Campus Rentals LLC" and r.landlord.phone == "614-555-0142"
        assert r.landlord.address == "1739 N. High Street, Columbus, OH 43210"  # lines kept apart

    def test_manager_with_office_phone_is_still_a_placeholder(self):
        html = fixture("osu_offcampus/detail_22369_no_landlord.html").replace("Brutus Buckeye", "Someone Else")
        assert osu_offcampus.parse_detail(html, "22369").landlord is None  # OSU office phone

    def test_real_owner_listing_is_unchanged(self):
        r = osu_offcampus.parse_detail(fixture("osu_offcampus/detail_10128.html"), "10128")
        assert r.landlord.name == "S&G Properties" and r.landlord.email == "osuapartments1@yahoo.com"

    def test_real_owner_name_kept_when_contact_block_is_the_portal_office(self):
        html = fixture("osu_offcampus/detail_22369_no_landlord.html").replace(
            ">*Landlord Not Listed</a>", ">Real Owner LLC</a>")  # owner link only
        r = osu_offcampus.parse_detail(html, "22369")
        assert r.landlord.name == "Real Owner LLC"
        assert r.landlord.phone is None and r.landlord.email is None  # not the OSU office's
