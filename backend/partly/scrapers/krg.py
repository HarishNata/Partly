"""Kohr Royer Griffith (krgre.com) campus rentals.

``/campus-rentals/`` renders every unit server-side with ``data-*`` attributes
(address, beds, baths, rent, availability, main image). ``/unit-details/?unitid=N``
adds amenities and the leasing contact. robots.txt allows everything.
"""
from __future__ import annotations

import re
from typing import Iterator

from selectolax.lexbor import LexborHTMLParser

from ..pipeline.normalize import (
    clean_text, normalize_phone, parse_baths, parse_beds, parse_date, parse_money, split_unit,
)
from .base import BaseScraper, RawLandlord, RawListing

BASE = "https://krgre.com"
LIST_URL = BASE + "/campus-rentals/"
# Trailing slash matters: without it every detail fetch is a 301 plus a second request.
DETAIL_URL = BASE + "/unit-details/?unitid={id}"


def parse_list_page(html: str) -> list[dict]:
    tree = LexborHTMLParser(html)
    units = []
    for box in tree.css("div.unit-container"):
        left = box.css_first("div.col-left")
        details = box.css_first("a[href*='unit-details'][href*='unitid=']")  # with or without the slash
        if not left or not details:
            continue
        m = re.search(r"unitid=(\d+)", details.attributes.get("href") or "")
        if not m:
            continue
        a = left.attributes
        blurb = box.css_first("div.col-right > p")
        units.append({
            "id": m.group(1),
            "address": clean_text(a.get("data-address")),
            "city": clean_text(a.get("data-city")) or "Columbus",
            "state": clean_text(a.get("data-state")) or "OH",
            "beds": a.get("data-beds"),
            "baths": a.get("data-baths"),
            "rent": a.get("data-rent"),
            "pet": a.get("data-pet"),
            "available": a.get("data-available"),
            "image": a.get("data-mainimg"),
            "map_location": a.get("data-maplocation"),
            "property_id": a.get("data-propertyid"),
            "blurb": clean_text(blurb.text()) if blurb else None,
        })
    return units


def parse_detail(html: str) -> dict:
    tree = LexborHTMLParser(html)
    amenities = [clean_text(li.text()) for li in tree.css("#unitamenities li")]
    email = tree.css_first("a[href^='mailto:']:not([href*='subject'])")
    phone = tree.css_first("a[href^='tel:']")
    star = tree.css_first("div.font-larger[style*='center']")
    return {
        "amenities": [a for a in amenities if a],
        "email": email.attributes["href"].removeprefix("mailto:") if email else None,
        "phone": normalize_phone(phone.text()) if phone else None,
        "description": clean_text(star.text()) if star else None,
    }


_AMENITY_SKIP = re.compile(r"^(resident pays|sorry no pets|first floor|second floor|third floor)", re.I)


def build_listing(unit: dict, detail: dict | None) -> RawListing:
    street, apt = split_unit(unit["address"] or "")
    zm = re.search(r"\b(\d{5})\b", unit.get("map_location") or "")
    avail = (unit.get("available") or "").strip()
    detail = detail or {}
    amenities = [a for a in detail.get("amenities", []) if not _AMENITY_SKIP.match(a)]
    raw_amen = detail.get("amenities", [])
    return RawListing(
        source="krg",
        source_id=unit["id"],
        url=DETAIL_URL.format(id=unit["id"]),
        title=(unit["address"] or "").title(),
        street=street.title(),
        unit=apt,
        city=unit["city"],
        state=unit["state"],
        zip=zm.group(1) if zm else None,
        rent=parse_money(unit.get("rent")),
        beds=parse_beds(unit.get("beds")),
        baths=parse_baths(unit.get("baths")),
        available_date=parse_date(avail) if avail and avail.lower() != "now" else None,
        is_available=True,
        description=detail.get("description") or unit.get("blurb"),
        amenities=amenities,
        photos=[unit["image"]] if unit.get("image") else [],
        landlord=RawLandlord(
            name="Kohr Royer Griffith",
            phone=detail.get("phone") or "614-291-8000",
            email=detail.get("email") or "campus@krgre.com",
            website=BASE + "/campus-rentals/",
        ),
        extra={
            "available_text": avail or None,
            "available_now": avail.lower() == "now",
            "pets_allowed": not any("no pets" in a.lower() for a in raw_amen) if raw_amen else None,
            "utilities_paid_by_resident": [a.removeprefix("Resident Pays ") for a in raw_amen if a.lower().startswith("resident pays")],
        },
    )


class KrgScraper(BaseScraper):
    name = "krg"
    label = "Kohr Royer Griffith"
    base_url = BASE
    allowed_hosts = ("krgre.com",)

    def scrape(self) -> Iterator[RawListing]:
        units = parse_list_page(self.fetcher.get(LIST_URL))
        for i, unit in enumerate(units):
            if self.max_details is not None and i >= self.max_details:
                self.complete = False
                break
            detail = None
            try:
                detail = parse_detail(self.fetcher.get(DETAIL_URL.format(id=unit["id"])))
            except Exception as e:  # list data alone is still a usable listing
                self.errors.append(f"unit {unit['id']} detail: {e}")
            yield build_listing(unit, detail)
