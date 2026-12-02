"""Commute minutes from each unit to the market's destinations.

Uses the OpenRouteService matrix API when ORS_API_KEY is set (walk, bike, drive).
Without a key we fall back to a labelled straight-line estimate so the app still works;
those rows have method="estimate" and are recomputed once a key is configured.
"""
from __future__ import annotations

import logging
import math
from typing import Iterable

import httpx
from sqlmodel import Session, select

from ..config import Destination, settings
from ..models import Commute, Unit, utcnow

log = logging.getLogger(__name__)

PROFILES = {"walk": "foot-walking", "bike": "cycling-regular", "drive": "driving-car"}
# Straight-line fallback: km/h and a detour factor for street grids.
ESTIMATE = {"walk": (4.8, 1.3), "bike": (14.0, 1.3), "drive": (24.0, 1.4)}
BATCH = 50


def haversine_m(lat1, lng1, lat2, lng2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def estimate(unit: Unit, dest: Destination, mode: str) -> tuple[float, float]:
    speed_kmh, detour = ESTIMATE[mode]
    meters = haversine_m(unit.lat, unit.lng, dest.lat, dest.lng) * detour
    return meters / 1000 / speed_kmh * 60, meters


def _ors_matrix(client: httpx.Client, mode: str, dest: Destination, units: list[Unit]):
    body = {
        "locations": [[dest.lng, dest.lat]] + [[u.lng, u.lat] for u in units],
        "sources": [0],
        "destinations": list(range(1, len(units) + 1)),
        "metrics": ["duration", "distance"],
    }
    r = client.post(f"{settings.ors_url}/{PROFILES[mode]}", json=body,
                    headers={"Authorization": settings.ors_api_key or ""})
    r.raise_for_status()
    data = r.json()
    return data["durations"][0], data["distances"][0]


def _upsert(session: Session, unit_id: int, dest: str, mode: str, minutes: float, meters, method: str):
    row = session.exec(select(Commute).where(Commute.unit_id == unit_id, Commute.destination == dest,
                                             Commute.mode == mode)).first()
    if row is None:
        row = Commute(unit_id=unit_id, destination=dest, mode=mode, minutes=0)
    row.minutes, row.meters, row.method, row.computed_at = round(minutes, 1), meters, method, utcnow()
    session.add(row)


def compute_commutes(session: Session, units: Iterable[Unit], destinations: Iterable[Destination] | None = None,
                     client: httpx.Client | None = None) -> int:
    """Fill Commute rows for units that have coordinates. Returns rows written."""
    units = [u for u in units if u.lat is not None and u.lng is not None and u.id is not None]
    destinations = list(destinations or settings.market.destinations)
    written = 0
    use_ors = bool(settings.ors_api_key)
    own = client is None and use_ors
    if own:
        client = httpx.Client(timeout=60, headers={"User-Agent": settings.user_agent})
    try:
        for dest in destinations:
            for mode in PROFILES:
                for i in range(0, len(units), BATCH):
                    chunk = units[i:i + BATCH]
                    results = None
                    if use_ors:
                        try:
                            results = _ors_matrix(client, mode, dest, chunk)
                        except (httpx.HTTPError, KeyError, ValueError) as e:
                            log.warning("ORS %s failed (%s); using estimates for this batch", mode, e)
                    for j, u in enumerate(chunk):
                        if results and results[0][j] is not None:
                            _upsert(session, u.id, dest.key, mode, results[0][j] / 60, results[1][j], "ors")
                        else:
                            minutes, meters = estimate(u, dest, mode)
                            _upsert(session, u.id, dest.key, mode, minutes, meters, "estimate")
                        written += 1
        session.commit()
    finally:
        if own:
            client.close()
    return written


def units_needing_commutes(session: Session) -> list[Unit]:
    """Units with coordinates but no routed commute yet (or only estimates while ORS is available)."""
    units = session.exec(select(Unit).where(Unit.lat.is_not(None), Unit.active == True)).all()  # noqa: E712
    have = {}
    for c in session.exec(select(Commute)).all():
        have.setdefault(c.unit_id, set()).add(c.method)
    out = []
    for u in units:
        methods = have.get(u.id)
        if not methods or (settings.ors_api_key and "estimate" in methods):
            out.append(u)
    return out
