"""Address -> lat/lng via Nominatim (OpenStreetMap). 1 request/second, results cached.

Most listings already carry coordinates from the source page; this only fills gaps.
Nominatim usage policy: https://operations.osmfoundation.org/policies/nominatim/
"""
from __future__ import annotations

import logging
import time
from typing import Optional

import httpx
from sqlmodel import Session

from ..config import settings
from ..models import GeocodeCache, utcnow

log = logging.getLogger(__name__)
_last_call = 0.0


def _query(street: str, city: str, state: str, zip_code: Optional[str]) -> str:
    return ", ".join(p for p in (street, city, state, zip_code) if p).lower()


def geocode(session: Session, street: str, city: str, state: str, zip_code: Optional[str] = None,
            client: httpx.Client | None = None) -> Optional[tuple[float, float]]:
    global _last_call
    key = _query(street, city, state, zip_code)
    cached = session.get(GeocodeCache, key)
    if cached is not None:
        return (cached.lat, cached.lng) if cached.found else None

    params = {"street": street, "city": city, "state": state, "country": "us",
              "format": "jsonv2", "limit": 1}
    if zip_code:
        params["postalcode"] = zip_code
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": settings.user_agent}, timeout=20)
    results = None
    try:
        for attempt in range(4):
            wait = _last_call + 1.1 - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                r = client.get(settings.nominatim_url, params=params)
                _last_call = time.monotonic()
                # Nominatim throttles with 429 (or 629 behind some proxies); back off and retry.
                if r.status_code in (429, 629) or r.status_code >= 500:
                    time.sleep(5 * 2 ** attempt)
                    continue
                r.raise_for_status()
                results = r.json()
                break
            except (httpx.HTTPError, ValueError) as e:
                log.warning("geocode failed for %r: %s", key, e)
                return None  # don't cache transient failures
        else:
            log.warning("geocode throttled for %r; will retry next run", key)
            return None
    finally:
        if own:
            client.close()
    hit = results[0] if results else None
    entry = GeocodeCache(query=key, found=bool(hit), fetched_at=utcnow(),
                         lat=float(hit["lat"]) if hit else None, lng=float(hit["lon"]) if hit else None)
    session.merge(entry)
    session.commit()
    return (entry.lat, entry.lng) if hit else None
