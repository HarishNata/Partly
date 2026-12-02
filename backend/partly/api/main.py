"""HTTP API for the Partly frontend. Also serves ../frontend as static files at /."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from typing import Literal, Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlmodel import Session, select

from ..config import REPO_DIR, settings
from ..db import get_engine, init_db
from ..pipeline.normalize import is_placeholder_name
from ..models import Commute, CrawlRun, Landlord, PriceSnapshot, SourceListing, Unit, utcnow
from ..scrapers.registry import SCRAPERS

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Partly API", version="0.1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"])


def get_session():
    with Session(get_engine()) as session:
        yield session


Mode = Literal["walk", "bike", "drive"]
LABELS = {name: cls.label for name, cls in SCRAPERS.items()}


def _effective_rent(l: SourceListing, beds) -> Optional[int]:
    if l.rent is not None:
        return l.rent
    if l.rent_per_person is not None:
        return l.rent_per_person * int(max(beds or 1, 1))
    return None


def _load(session: Session, unit_ids: list[int] | None = None, include_inactive=False):
    q = select(Unit)
    if unit_ids is not None:
        q = q.where(Unit.id.in_(unit_ids))
    elif not include_inactive:
        q = q.where(Unit.active == True)  # noqa: E712
    units = session.exec(q).all()
    ids = [u.id for u in units]
    listings: dict[int, list[SourceListing]] = {}
    for l in session.exec(select(SourceListing).where(SourceListing.unit_id.in_(ids))).all():
        listings.setdefault(l.unit_id, []).append(l)
    commutes: dict[int, dict] = {}
    dest = settings.market.destinations[0].key
    for c in session.exec(select(Commute).where(Commute.unit_id.in_(ids), Commute.destination == dest)).all():
        commutes.setdefault(c.unit_id, {})[c.mode] = c
    landlord_ids = {u.landlord_id for u in units if u.landlord_id}
    landlords = {l.id: l for l in session.exec(select(Landlord).where(Landlord.id.in_(landlord_ids))).all()}
    return units, listings, commutes, landlords


def _serialize(unit: Unit, listings: list[SourceListing], commutes: dict, landlord: Landlord | None,
               history: dict[int, list[PriceSnapshot]] | None = None) -> dict:
    active = [l for l in listings if l.active] or listings
    primary = min(active, key=lambda l: (_effective_rent(l, unit.beds) is None, _effective_rent(l, unit.beds) or 0))
    title = primary.title
    addr = unit.street + (f", Unit {unit.unit}" if unit.unit else "")
    now = utcnow()
    out = {
        "id": unit.id,
        "title": title,
        "address": addr,
        "street": unit.street,
        "unit": unit.unit,
        "city": unit.city,
        "state": unit.state,
        "zip": unit.zip,
        "neighborhood": unit.neighborhood,
        "lat": unit.lat,
        "lng": unit.lng,
        "beds": unit.beds,
        "baths": unit.baths,
        "sqft": unit.sqft,
        "property_type": unit.property_type,
        "rent": primary.rent,
        "rent_per_person": primary.rent_per_person,
        "effective_rent": _effective_rent(primary, unit.beds),
        "available_date": primary.available_date.isoformat() if primary.available_date else None,
        "is_available": primary.is_available,
        "lease_term": primary.lease_term,
        "description": primary.description,
        "amenities": unit.amenities or [],
        "photos": unit.photos or [],
        "url": primary.url,
        "source": primary.source,
        "source_label": LABELS.get(primary.source, primary.source),
        "sources": [{
            "source": l.source, "label": LABELS.get(l.source, l.source), "url": l.url, "rent": l.rent,
            "rent_per_person": l.rent_per_person, "active": l.active,
            "first_seen": l.first_seen.isoformat(), "last_seen": l.last_seen.isoformat(),
        } for l in listings],
        # Placeholder names stored before the parser learned to drop them are hidden here too.
        "landlord": None if landlord is None or is_placeholder_name(landlord.name) else {
            "name": landlord.name, "phone": landlord.phone, "email": landlord.email,
            "website": landlord.website, "address": landlord.address,
        },
        "commute": {m: round(c.minutes) for m, c in commutes.items()},
        "commute_method": next(iter({c.method for c in commutes.values()}), None),
        "first_seen": unit.first_seen.isoformat(),
        "days_listed": (now - unit.first_seen).days,
        "active": unit.active,
    }
    if history is not None:
        out["price_history"] = {
            l.source: [{"rent": s.rent, "rent_per_person": s.rent_per_person, "seen_at": s.seen_at.isoformat()}
                       for s in history.get(l.id, [])]
            for l in listings
        }
    return out


@app.get("/api/listings")
def list_listings(
    session: Session = Depends(get_session),
    max_rent: Optional[int] = Query(None, description="Max whole-unit monthly rent"),
    max_rent_pp: Optional[int] = Query(None, description="Max per-person monthly rent"),
    beds_min: Optional[float] = None,
    beds_max: Optional[float] = None,
    max_commute: Optional[int] = Query(None, description="Minutes, for `mode`"),
    mode: Mode = "walk",
    available_by: Optional[date] = Query(None, description="Must be available on or before this date"),
    include_unavailable: bool = False,
    source: Optional[str] = None,
    q: Optional[str] = Query(None, description="Text search in address/title/neighborhood"),
    sort: Literal["rent", "commute", "newest", "rent_pp"] = "rent",
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    units, listings, commutes, landlords = _load(session)
    rows = []
    for u in units:
        ls = listings.get(u.id, [])
        if not ls:
            continue
        item = _serialize(u, ls, commutes.get(u.id, {}), landlords.get(u.landlord_id))
        if not include_unavailable and item["is_available"] is False:
            continue
        if source and not any(s["source"] == source and s["active"] for s in item["sources"]):
            continue
        rent = item["effective_rent"]
        if max_rent is not None and (rent is None or rent > max_rent):
            continue
        pp = item["rent_per_person"] or (round(rent / max(u.beds or 1, 1)) if rent else None)
        if max_rent_pp is not None and (pp is None or pp > max_rent_pp):
            continue
        if beds_min is not None and (u.beds is None or u.beds < beds_min):
            continue
        if beds_max is not None and (u.beds is None or u.beds > beds_max):
            continue
        minutes = item["commute"].get(mode)
        if max_commute is not None and (minutes is None or minutes > max_commute):
            continue
        if available_by is not None and item["available_date"] and date.fromisoformat(item["available_date"]) > available_by:
            continue
        if q and q.lower() not in " ".join(filter(None, [item["title"], item["address"], item["neighborhood"]])).lower():
            continue
        item["rent_per_person_est"] = pp
        rows.append(item)

    big = 10 ** 9
    keys = {
        "rent": lambda r: (r["effective_rent"] or big),
        "rent_pp": lambda r: (r["rent_per_person_est"] or big),
        "commute": lambda r: (r["commute"].get(mode, big)),
        "newest": lambda r: r["first_seen"],
    }
    rows.sort(key=keys[sort], reverse=(sort == "newest"))
    return {"total": len(rows), "offset": offset, "limit": limit, "results": rows[offset:offset + limit]}


@app.get("/api/listings/{unit_id}")
def get_listing(unit_id: int, session: Session = Depends(get_session)):
    units, listings, commutes, landlords = _load(session, unit_ids=[unit_id])
    if not units:
        raise HTTPException(404, "listing not found")
    u = units[0]
    ls = listings.get(u.id, [])
    if not ls:
        raise HTTPException(404, "listing not found")
    history: dict[int, list] = {}
    for s in session.exec(select(PriceSnapshot).where(PriceSnapshot.source_listing_id.in_([l.id for l in ls]))
                          .order_by(PriceSnapshot.seen_at)).all():
        history.setdefault(s.source_listing_id, []).append(s)
    return _serialize(u, ls, commutes.get(u.id, {}), landlords.get(u.landlord_id), history)


@app.get("/api/meta")
def meta(session: Session = Depends(get_session)):
    runs = {}
    for name in SCRAPERS:
        r = session.exec(select(CrawlRun).where(CrawlRun.source == name).order_by(CrawlRun.id.desc())).first()
        runs[name] = None if r is None else {
            "label": LABELS[name], "status": r.status, "started_at": r.started_at.isoformat(),
            "finished_at": r.finished_at.isoformat() if r.finished_at else None, "seen": r.seen,
            "created": r.created, "price_changes": r.price_changes, "deactivated": r.deactivated,
            "redirects": r.redirects, "connection_mode": r.connection_mode,
            "errors": len(r.errors or []),
        }
    units = session.exec(select(Unit).where(Unit.active == True)).all()  # noqa: E712
    m = settings.market
    return {
        "market": {"key": m.key, "name": m.name,
                   "destinations": [{"key": d.key, "name": d.name, "lat": d.lat, "lng": d.lng} for d in m.destinations]},
        "active_units": len(units),
        "sources": runs,
        "commute_provider": "openrouteservice" if settings.ors_api_key else "estimate",
    }


_frontend = REPO_DIR / "frontend"
if _frontend.is_dir():
    app.mount("/", StaticFiles(directory=_frontend, html=True), name="frontend")
