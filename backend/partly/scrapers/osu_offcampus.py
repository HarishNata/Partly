"""Ohio State Off-Campus & Commuter Student Services housing search.

Server-rendered ASP.NET. Search pages list ~12 cards each (``?page=N``, 0-based); each
card links to ``search-housing.aspx?property=<id>`` whose detail page has a consistent
``<li><strong>Label: </strong>value</li>`` layout, lat/lng in a Google Maps link, photos,
and the owner's contact block. robots.txt only disallows /events.aspx.
"""
from __future__ import annotations

import re
from typing import Iterator, Optional
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser

from ..pipeline.normalize import (
    clean_text, is_placeholder_name, normalize_phone, parse_baths, parse_beds, parse_date, parse_int,
    parse_money, parse_money_range, split_unit, yes,
)
from .base import BaseScraper, is_gone, RawLandlord, RawListing

BASE = "https://offcampus.osu.edu/myoffcampus/"
SEARCH_URL = BASE + "search-housing.aspx?pricefrom=0&campus=1&sort=1&alllandlords=0"
DETAIL_URL = BASE + "search-housing.aspx?property={id}"

_FLAG_RE = re.compile(r"\(([^)]*)\)")
_COORD_RE = re.compile(r"google\.com/maps/place/(-?\d+\.\d+),(-?\d+\.\d+)")


# ------------------------------------------------------------------ parsing

def parse_search_page(html: str) -> tuple[list[dict], int]:
    """Return (cards, last_page_index). Cards carry what the result grid shows."""
    tree = LexborHTMLParser(html)
    cards = []
    for card in tree.css("div.c-propertycard"):
        link = card.css_first("h2 a")
        if not link:
            continue
        m = re.search(r"property=(\d+)", link.attributes.get("href") or "")
        if not m:
            continue
        fields = {}
        for dt, dd in zip(card.css("dt"), card.css("dd")):
            fields[dt.text(strip=True).rstrip(":")] = clean_text(dd.text())
        image = None
        img_link = card.css_first("a.c-propertycard__imagelink")
        if img_link:
            im = re.search(r"url\('([^']+)'\)", img_link.attributes.get("style") or "")
            image = urljoin(BASE, im.group(1)) if im else None
        cards.append({"id": m.group(1), "title": clean_text(link.text()), "fields": fields, "image": image})
    pages = [int(p) for p in re.findall(r"search-housing\.aspx\?page=(\d+)&[^\"']*", html)]
    return cards, max(pages, default=0)


def _labelled_items(tree) -> dict[str, str]:
    out: dict[str, str] = {}
    for li in tree.css("li"):
        strong = li.css_first("strong")
        if not strong:
            continue
        label = clean_text(strong.text())
        if not label or not label.endswith(":"):
            continue
        value = clean_text(li.text()[len(strong.text()):]) if li.text().startswith(strong.text()) else None
        if value is None:
            # label may be wrapped (e.g. "Location Sector:" link); take text after the label
            full = clean_text(li.text()) or ""
            value = clean_text(full.split(label, 1)[-1]) if label in full else full
        out[label.rstrip(":").strip()] = value or ""
    return out


def _parse_contact(node) -> RawLandlord | None:
    if node is None:
        return None
    html = node.html or ""
    lines = [clean_text(LexborHTMLParser(part).text()) for part in re.split(r"<br\s*/?>", html)]
    lines = [l for l in lines if l]
    if not lines:
        return None
    email = node.css_first("a[href^='mailto:']")
    website = None
    for a in node.css("a[href]"):
        href = a.attributes.get("href") or ""
        if href.startswith("http"):
            website = href
    phone = None
    for l in lines:
        if re.search(r"\b(local|phone|office|mobile|cell)\b", l, re.I):
            phone = normalize_phone(l)
            if phone:
                break
    address = ", ".join(l for l in lines[1:] if not re.match(r"(local|phone|office|mobile|cell|fax|email|website|toll)", l, re.I)) or None
    return RawLandlord(
        name=lines[0],
        phone=phone,
        email=email.text(strip=True) if email else None,
        website=website,
        address=address,
    )


# The portal fills listings that have no owner (mostly student sublets) with its own office:
# owner "*Landlord Not Listed", manager "Brutus Buckeye" (the OSU mascot) at the Ohio Union,
# and the Off-Campus office's phone/email. None of that reaches the actual landlord.
OSU_OFFICE_PHONE = "614-292-0100"
OSU_PLACEHOLDER_MANAGERS = {"brutus buckeye"}


def _is_portal_placeholder(contact: RawLandlord | None) -> bool:
    if contact is None or is_placeholder_name(contact.name):
        return True
    if contact.name.strip().lower() in OSU_PLACEHOLDER_MANAGERS:
        return True
    office_email = (contact.email or "").lower().endswith("@osu.edu")
    return contact.phone == OSU_OFFICE_PHONE and (office_email or contact.email is None)


def _parse_manager(tree) -> RawLandlord | None:
    """The optional "Property Manager" section (name/address/phone list)."""
    for h2 in tree.css("h2"):
        if h2.text(strip=True) != "Property Manager":
            continue
        ul = h2.next
        while ul is not None and ul.tag != "ul":
            ul = ul.next
        if ul is None:
            return None
        fields = {}
        for li in ul.css("li"):
            strong = li.css_first("strong")
            if strong:
                label = clean_text(strong.text()).rstrip(":").lower()
                value_html = (li.html or "").split("</strong>", 1)[-1]
                # Multi-line values (the address) use <br>: keep the lines separate.
                lines = [clean_text(LexborHTMLParser(part).text()) for part in re.split(r"<br\s*/?>", value_html)]
                fields[label] = ", ".join(l for l in lines if l) or None
        if not fields.get("name"):
            return None
        return RawLandlord(name=fields["name"], phone=normalize_phone(fields.get("phone")),
                           email=fields.get("email"), address=fields.get("address"))
    return None


def _parse_landlord(tree) -> RawLandlord | None:
    """Who to contact: the owner's contact block, else a real Property Manager, else nobody.
    Portal placeholders are never returned as a landlord."""
    contact = _parse_contact(tree.css_first("#contact p"))
    if not _is_portal_placeholder(contact):
        return contact
    manager = _parse_manager(tree)
    if not _is_portal_placeholder(manager):
        return manager
    owner_link = tree.css_first("a[id$='HypLandlord']")
    name = clean_text(owner_link.text()) if owner_link else None
    if name and not is_placeholder_name(name) and contact is None:
        return RawLandlord(name=name)  # a real owner name with no contact block
    return None


def interpret_rent(low: Optional[int], high: Optional[int], beds: Optional[float],
                   room_only: bool) -> tuple[Optional[int], Optional[int]]:
    """Return (whole_unit_rent, per_person_rent).

    The portal shows "Total Monthly Rent" as a range whose meaning varies by landlord:
    "$475 - $1,900" for a 3-bed is per-person..whole-unit, while "$450 - $560" for a
    5-bed is a spread of per-room prices. We only claim a whole-unit figure when the
    numbers make that reading clear.
    """
    if low is None:
        return None, None
    if room_only:
        return None, low
    multi = (beds or 0) >= 2
    if low == high:
        if multi and low <= 1000:
            return None, low  # e.g. "$380" for a 4-bed: a per-person price
        return low, (round(low / beds) if multi else None)
    if high >= 1.8 * low:
        return high, low
    return None, low


def parse_detail(html: str, property_id: str, card: dict | None = None) -> RawListing:
    tree = LexborHTMLParser(html)
    h1 = tree.css_first("h1")
    title = clean_text(h1.text()) if h1 else (card or {}).get("title") or f"Property {property_id}"
    # Flags like "(Sublet)" / "(Single Room)" often appear only on the search card title.
    card_title = (card or {}).get("title") or ""
    flags = list(dict.fromkeys(f.strip().lower() for f in _FLAG_RE.findall(f"{title} {card_title}")))
    address = clean_text(_FLAG_RE.sub("", title)) or title
    street, unit = split_unit(address)

    info = _labelled_items(tree)
    beds = parse_beds(info.get("Bedrooms"))
    low, high = parse_money_range(info.get("Monthly Rent") or (card or {}).get("fields", {}).get("Total Monthly Rent"))
    room_only = "sublet" in flags or "single room" in flags
    rent, per_person = interpret_rent(low, high, beds, room_only)

    lat = lng = None
    m = _COORD_RE.search(html)
    if m:
        lat, lng = float(m.group(1)), float(m.group(2))

    photos = []
    for img in tree.css("img[id*='RptrBigImages']"):
        src = img.attributes.get("src")
        if src and urljoin(BASE, src) not in photos:
            photos.append(urljoin(BASE, src))

    comments = None
    for h2 in tree.css("h2"):
        if h2.text(strip=True) == "Comments":
            sib = h2.next
            while sib is not None and sib.tag != "p":
                sib = sib.next
            comments = clean_text(sib.text()) if sib is not None else None
    if comments and comments.lower().strip(" .") in {"n/a", "na", "none", "no comments"}:
        comments = None

    amenities = []
    if info.get("Air Conditioning") and info["Air Conditioning"].lower() not in {"no", "none", "n/a"}:
        amenities.append(info["Air Conditioning"])
    for label, name in [
        ("Furnished", "Furnished"), ("Dishwasher", "Dishwasher"), ("Backyard", "Backyard"),
        ("Deck Or Porch", "Deck or porch"), ("Fireplace", "Fireplace"), ("Basement", "Basement"),
        ("Parking", "Parking"), ("Off-street Parking", "Off-street parking"),
        ("Garage Parking", "Garage"), ("Pets Allowed", "Pets OK"), ("Wheel Chair Access", "Wheelchair accessible"),
        ("Water Included", "Water included"), ("Electric Included", "Electric included"),
        ("Gas Included", "Gas included"), ("Security System", "Security system"),
    ]:
        if yes(info.get(label)):
            amenities.append(name)
    laundry = info.get("Laundry")
    if laundry and laundry.lower() not in {"no", "none", "n/a"}:
        amenities.append(laundry)

    city_state = info.get("City", "Columbus, OH")
    city, _, state = city_state.partition(",")

    landlord = _parse_landlord(tree)

    move_in = parse_date(info.get("Move In Date"))
    return RawListing(
        source="osu_offcampus",
        source_id=property_id,
        url=DETAIL_URL.format(id=property_id),
        title=title,
        street=street,
        unit=unit,
        city=city.strip() or "Columbus",
        state=state.strip() or "OH",
        neighborhood=info.get("Location Sector"),
        lat=lat,
        lng=lng,
        rent=rent,
        rent_per_person=per_person,
        beds=beds,
        baths=parse_baths(info.get("Bathrooms")),
        property_type=info.get("Property Type"),
        available_date=move_in,
        is_available=True,
        lease_term=info.get("Lease Term"),
        deposit=parse_money(info.get("Security Deposit")),
        description=comments,
        amenities=amenities,
        photos=photos or ([card["image"]] if card and card.get("image") else []),
        landlord=landlord,
        extra={
            "listing_code": info.get("ID"),
            "rent_text": info.get("Monthly Rent"),
            "move_out": info.get("Move Out Date"),
            "max_occupancy": parse_int(info.get("Max Occupancy")),
            "sublease_permitted": yes(info.get("Sublease Permitted")),
            "flags": flags,
            "pets_allowed": yes(info.get("Pets Allowed")),
            "dogs_allowed": yes(info.get("Dogs Allowed")),
            "cats_allowed": yes(info.get("Cats Allowed")),
        },
    )


# ------------------------------------------------------------------ crawling

class OsuOffCampusScraper(BaseScraper):
    name = "osu_offcampus"
    label = "OSU Off-Campus"
    base_url = BASE
    allowed_hosts = ("osu.edu",)

    def scrape(self) -> Iterator[RawListing]:
        first_html = self.fetcher.get(SEARCH_URL)
        cards, last_page = parse_search_page(first_html)
        n_pages = last_page + 1
        if self.max_pages is not None and n_pages > self.max_pages:
            n_pages = self.max_pages
            self.complete = False
        seen: dict[str, dict] = {c["id"]: c for c in cards}
        for page in range(1, n_pages):
            try:
                page_cards, _ = parse_search_page(self.fetcher.get(f"{BASE}search-housing.aspx?page={page}&pricefrom=0&campus=1&sort=1&alllandlords=0"))
            except Exception as e:  # keep going; record the gap
                self.errors.append(f"search page {page}: {e}")
                self.complete = False
                continue
            for c in page_cards:
                seen.setdefault(c["id"], c)

        for i, (pid, card) in enumerate(seen.items()):
            if self.max_details is not None and i >= self.max_details:
                self.complete = False
                break
            try:
                yield parse_detail(self.fetcher.get(DETAIL_URL.format(id=pid)), pid, card)
            except Exception as e:
                if is_gone(e):
                    self.gone.append(pid)
                    continue
                self.errors.append(f"property {pid}: {e}")
                self.complete = False
