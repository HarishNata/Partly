"""Pella Company (pellaco.com), a campus-area manager with its own Drupal site.

``/property-search?page=N`` (0-based) lists teaser cards; each links to
``/properties/<area>/<slug>`` with rent, beds, baths, availability, lat/lon and photos.
robots.txt allows both paths.
"""
from __future__ import annotations

import re
from typing import Iterator
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser

from ..pipeline.normalize import (
    clean_text, normalize_phone, parse_baths, parse_beds, parse_date, parse_money, split_unit,
)
from .base import BaseScraper, is_gone, RawLandlord, RawListing

BASE = "https://pellaco.com"
SEARCH_URL = BASE + "/property-search"


def _canonical_path(href: str) -> str:
    return href.replace("/index.php/", "/")


def parse_search_page(html: str) -> tuple[list[dict], int]:
    tree = LexborHTMLParser(html)
    cards = []
    for a in tree.css("a.property-teaser"):
        href = a.attributes.get("href") or ""
        if "/properties/" not in href:
            continue
        status = a.css_first(".available-date") or a.css_first(".title-bar div")
        title = a.css_first(".title-bar h2")
        img = a.css_first("img")
        cards.append({
            "path": _canonical_path(href),
            "title": clean_text(title.text()) if title else None,
            "status": clean_text(status.text()) if status else None,
            "not_available": "not-available" in (a.attributes.get("class") or ""),
            "image": urljoin(BASE, img.attributes["src"]) if img and img.attributes.get("src") else None,
        })
    pages = [int(p) for p in re.findall(r'href="\?page=(\d+)"', html)]
    return cards, max(pages, default=0)


def parse_landlord(html: str) -> RawLandlord:
    """Pella's own contact details from the site footer."""
    tree = LexborHTMLParser(html)
    addr = tree.css_first("#block-pella-theme-footeraddress p")
    phones = tree.css_first("#block-pella-theme-footerphonenumbers")
    email = phones.css_first("a[href^='mailto:']") if phones else None
    phone = None
    if phones:
        m = re.search(r"Office:\s*([\d\-\s().]+)", phones.text())
        phone = normalize_phone(m.group(1)) if m else None
    address = None
    if addr:
        parts = [clean_text(LexborHTMLParser(p).text()) for p in re.split(r"<br\s*/?>", addr.html or "")]
        address = ", ".join(p for p in parts[1:] if p) or None
    return RawLandlord(
        name="Pella Company", phone=phone, website=BASE,
        email=email.text(strip=True) if email else None, address=address,
    )


def parse_detail(html: str, path: str, card: dict | None = None) -> RawListing:
    tree = LexborHTMLParser(html)
    h1 = tree.css_first("h1")
    title = clean_text(h1.text()) if h1 else (card or {}).get("title") or path

    street = zip_code = None
    map_addr = tree.css_first(".map-address")
    if map_addr:
        lines = [clean_text(LexborHTMLParser(p).text()) for p in re.split(r"<br\s*/?>", map_addr.html or "")]
        street = lines[0] if lines else None
        if len(lines) > 1 and lines[1]:
            zm = re.search(r"(\d{5})", lines[1])
            zip_code = zm.group(1) if zm else None
    _, unit = split_unit(title)
    if not street:
        street, unit = split_unit(title)

    rent = None
    details = tree.css_first(".details")
    beds = baths = None
    if details:
        price = details.css_first(".green")
        rent = parse_money(price.text()) if price else None
        for div in details.css(".field-inline div"):
            t = div.text(strip=True).lower()
            if "bed" in t or "studio" in t:
                beds = parse_beds(t)
            elif "bath" in t:
                baths = parse_baths(t)

    avail_node = tree.css_first(".available-date")
    avail_text = clean_text(avail_node.text()) if avail_node else (card or {}).get("status")
    is_available = not (avail_text and "not available" in avail_text.lower())
    available_date = parse_date(avail_text) if is_available else None

    lat = lng = None
    geo = tree.css_first("[data-lat][data-lon]")
    if geo:
        try:
            lat, lng = float(geo.attributes["data-lat"]), float(geo.attributes["data-lon"])
        except (TypeError, ValueError):
            pass

    photos = []
    for img in tree.css("#images img"):
        src = img.attributes.get("src")
        if src:
            u = urljoin(BASE, src)
            if u not in photos:
                photos.append(u)

    area = tree.css_first("a.area-link")
    neighborhood = clean_text(area.text().split("→")[-1]) if area else None
    body = tree.css_first(".property-body")

    return RawListing(
        source="pella",
        source_id=path,
        url=BASE + path,
        title=title,
        street=street or title,
        unit=unit,
        zip=zip_code,
        neighborhood=neighborhood,
        lat=lat,
        lng=lng,
        rent=rent,
        beds=beds,
        baths=baths,
        available_date=available_date,
        is_available=is_available,
        description=clean_text(body.text()) if body else None,
        photos=photos or ([card["image"]] if card and card.get("image") else []),
        landlord=parse_landlord(html),
        extra={"availability_text": avail_text},
    )


class PellaScraper(BaseScraper):
    name = "pella"
    label = "Pella Company"
    base_url = BASE
    allowed_hosts = ("pellaco.com",)

    def scrape(self) -> Iterator[RawListing]:
        cards, last = parse_search_page(self.fetcher.get(SEARCH_URL))
        n_pages = last + 1
        if self.max_pages is not None and n_pages > self.max_pages:
            n_pages, self.complete = self.max_pages, False
        seen = {c["path"]: c for c in cards}
        for page in range(1, n_pages):
            try:
                more, _ = parse_search_page(self.fetcher.get(f"{SEARCH_URL}?page={page}"))
            except Exception as e:
                self.errors.append(f"search page {page}: {e}")
                self.complete = False
                continue
            for c in more:
                seen.setdefault(c["path"], c)
        for i, (path, card) in enumerate(seen.items()):
            if self.max_details is not None and i >= self.max_details:
                self.complete = False
                break
            try:
                yield parse_detail(self.fetcher.get(BASE + path), path, card)
            except Exception as e:
                if is_gone(e):
                    self.gone.append(path)
                    continue
                self.errors.append(f"{path}: {e}")
                self.complete = False
