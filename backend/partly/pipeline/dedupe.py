"""Upsert scraped listings and merge the same real-world unit across sources.

Matching, in order:
1. The source listing was seen before -> keep its unit.
2. Same normalized address + unit label (``address_key``) -> same unit.
3. Fuzzy: within 15 m, same bed count, rent within 5%, identical normalized unit label.
A unit never holds two listings from the same source: one source's separate adverts
are separate units, even when they share an address (e.g. "1BR" and "Townhouse").
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlmodel import Session, delete, select

from ..models import Commute, Landlord, PriceSnapshot, SourceListing, Unit, utcnow
from ..scrapers.base import RawLandlord, RawListing
from .commute import haversine_m
from .normalize import address_key, is_placeholder_name, name_key, normalize_unit

FUZZY_METERS = 15.0
FUZZY_RENT = 0.05
MAX_PHOTOS = 20


@dataclass
class UpsertResult:
    created: bool = False
    price_changed: bool = False
    merged_into_existing_unit: bool = False
    notes: list[str] = field(default_factory=list)


def upsert_landlord(session: Session, raw: RawLandlord | None) -> Landlord | None:
    if raw is None or is_placeholder_name(raw.name):  # e.g. "*Landlord Not Listed", "Unknown"
        return None
    key = name_key(raw.name)
    landlord = session.exec(select(Landlord).where(Landlord.name_key == key)).first()
    if landlord is None:
        landlord = Landlord(name=raw.name.strip(), name_key=key)
    for attr in ("phone", "email", "website", "address"):
        value = getattr(raw, attr)
        if value:
            setattr(landlord, attr, value)
    landlord.updated_at = utcnow()
    session.add(landlord)
    session.flush()
    return landlord


def _rent_close(a: int | None, b: int | None) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= FUZZY_RENT * max(a, b)


def _effective_rent(listing_rent, per_person, beds):
    if listing_rent is not None:
        return listing_rent
    if per_person is not None:
        return per_person * int(max(beds or 1, 1))
    return None


def find_fuzzy_unit(session: Session, raw: RawListing) -> Unit | None:
    if raw.lat is None or raw.lng is None or raw.beds is None:
        return None
    raw_rent = _effective_rent(raw.rent, raw.rent_per_person, raw.beds)
    if raw_rent is None:
        return None
    d_lat = 0.0003  # ~33 m prefilter box
    candidates = session.exec(select(Unit).where(
        Unit.lat.between(raw.lat - d_lat, raw.lat + d_lat),
        Unit.lng.between(raw.lng - d_lat * 1.3, raw.lng + d_lat * 1.3),
        Unit.beds == raw.beds,
    )).all()
    raw_unit = normalize_unit(raw.unit)
    for unit in candidates:
        if haversine_m(raw.lat, raw.lng, unit.lat, unit.lng) > FUZZY_METERS:
            continue
        if normalize_unit(unit.unit) != raw_unit:
            continue
        listings = session.exec(select(SourceListing).where(SourceListing.unit_id == unit.id)).all()
        if any(l.source == raw.source for l in listings):
            continue
        if any(_rent_close(raw_rent, _effective_rent(l.rent, l.rent_per_person, unit.beds)) for l in listings):
            return unit
    return None


def _has_source(session: Session, unit_id: int, source: str) -> bool:
    return session.exec(select(SourceListing.id).where(
        SourceListing.unit_id == unit_id, SourceListing.source == source)).first() is not None


def _has_listings(session: Session, unit_id: int) -> bool:
    return session.exec(select(SourceListing.id).where(SourceListing.unit_id == unit_id)).first() is not None


def _readdress(session: Session, unit: Unit, key: str, raw: RawListing):
    unit.address_key, unit.street, unit.unit = key, raw.street, raw.unit
    if unit.geocode_source == "nominatim":  # geocoded from the old address
        unit.lat = unit.lng = unit.geocode_source = None
        session.exec(delete(Commute).where(Commute.unit_id == unit.id))


def _apply_unit_fields(unit: Unit, raw: RawListing, landlord: Landlord | None,
                       clear_stale_landlord: bool = False):
    for attr in ("zip", "neighborhood", "beds", "baths", "sqft", "property_type"):
        value = getattr(raw, attr)
        if value is not None:
            setattr(unit, attr, value)
    if landlord is not None:
        unit.landlord_id = landlord.id
    elif clear_stale_landlord:
        unit.landlord_id = None
    if raw.lat is not None and raw.lng is not None:
        moved = unit.lat is not None and haversine_m(unit.lat, unit.lng, raw.lat, raw.lng) > 25
        if unit.lat is None or unit.geocode_source != "listing" or moved:
            unit.lat, unit.lng, unit.geocode_source = raw.lat, raw.lng, "listing"
            return moved or unit.id is not None  # signal: commutes need recompute
    return False


def upsert_listing(session: Session, raw: RawListing, now=None) -> UpsertResult:
    now = now or utcnow()
    result = UpsertResult()
    landlord = upsert_landlord(session, raw.landlord)

    listing = session.exec(select(SourceListing).where(
        SourceListing.source == raw.source, SourceListing.source_id == raw.source_id)).first()

    unit = session.get(Unit, listing.unit_id) if listing and listing.unit_id else None
    key = address_key(raw.street, raw.unit)
    old_unit = None
    if unit is not None:
        prev = listing.raw or {}
        prev_key = address_key(prev["street"], prev.get("unit")) if prev.get("street") else key
        if prev_key != key:
            # This listing's own address changed (re-written by the landlord, or a parser fix):
            # detach it and match the new address like a new listing, so it can join a unit
            # another source already has at that address instead of leaving a duplicate.
            old_unit, unit = unit, None
            listing.unit_id = None
            session.add(listing)
            session.flush()
    if unit is None:
        for candidate in session.exec(select(Unit).where(Unit.address_key == key)).all():
            if not _has_source(session, candidate.id, raw.source):
                unit = candidate
                break
        if unit is None:
            unit = find_fuzzy_unit(session, raw)
        if unit is not None and unit is not old_unit:
            result.merged_into_existing_unit = True
    if old_unit is not None:
        old_is_empty = not _has_listings(session, old_unit.id)
        if unit is None and old_is_empty:
            unit = old_unit  # nothing else at the new address: correct the old unit in place
        if unit is old_unit:
            _readdress(session, unit, key, raw)
        elif old_is_empty:
            old_unit.active = False  # its only listing moved to another unit
            session.add(old_unit)
    if unit is None:
        unit = Unit(address_key=key, street=raw.street, unit=raw.unit, city=raw.city, state=raw.state,
                    first_seen=now)
    # A listing that names no landlord only clears a stored *placeholder* one (e.g. the
    # "*Landlord Not Listed" stored before the parser dropped it). A real landlord survives a
    # crawl where the contact block happened not to parse; the next good crawl refreshes it.
    stale = None
    if landlord is None and unit.landlord_id is not None:
        stale = session.get(Landlord, unit.landlord_id)
    coords_changed = _apply_unit_fields(
        unit, raw, landlord, clear_stale_landlord=stale is not None and is_placeholder_name(stale.name))
    unit.amenities = list(dict.fromkeys((unit.amenities or []) + raw.amenities))
    unit.photos = list(dict.fromkeys((unit.photos or []) + raw.photos))[:MAX_PHOTOS]
    unit.last_seen, unit.active = now, True
    session.add(unit)
    session.flush()
    if coords_changed:
        session.exec(delete(Commute).where(Commute.unit_id == unit.id))

    if listing is None:
        listing = SourceListing(source=raw.source, source_id=raw.source_id, url=raw.url, title=raw.title,
                                first_seen=now)
        result.created = True
    old_price = (listing.rent, listing.rent_per_person)
    listing.unit_id = unit.id
    for attr in ("url", "title", "rent", "rent_per_person", "available_date", "is_available",
                 "lease_term", "deposit", "description"):
        setattr(listing, attr, getattr(raw, attr))
    listing.raw = raw.model_dump(mode="json", exclude={"landlord"})
    listing.last_seen, listing.active = now, True
    session.add(listing)
    session.flush()

    new_price = (listing.rent, listing.rent_per_person)
    if result.created or new_price != old_price:
        session.add(PriceSnapshot(source_listing_id=listing.id, rent=listing.rent,
                                  rent_per_person=listing.rent_per_person, seen_at=now))
        result.price_changed = not result.created
    return result


def delete_orphan_landlords(session: Session) -> int:
    """Delete landlords no unit points to (e.g. placeholders once units dropped them)."""
    used = select(Unit.landlord_id).where(Unit.landlord_id.is_not(None))
    orphans = session.exec(select(Landlord).where(Landlord.id.not_in(used))).all()
    for landlord in orphans:
        session.delete(landlord)
    return len(orphans)


def deactivate_unseen(session: Session, source: str, run_started) -> int:
    """Mark a source's listings that weren't seen in this run inactive; update unit.active."""
    stale = session.exec(select(SourceListing).where(
        SourceListing.source == source, SourceListing.active == True,  # noqa: E712
        SourceListing.last_seen < run_started)).all()
    for l in stale:
        l.active = False
        session.add(l)
    session.flush()
    unit_ids = {l.unit_id for l in stale if l.unit_id}
    for uid in unit_ids:
        still = session.exec(select(SourceListing).where(SourceListing.unit_id == uid,
                                                         SourceListing.active == True)).first()  # noqa: E712
        if still is None:
            unit = session.get(Unit, uid)
            unit.active = False
            session.add(unit)
    return len(stale)
