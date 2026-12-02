"""Crawl orchestration: scrape -> upsert/dedupe -> price history -> inactivation -> enrich."""
from __future__ import annotations

import logging

from sqlmodel import Session, select

from ..db import get_engine, init_db
from ..models import CrawlRun, Unit, utcnow
from ..scrapers.base import Fetcher
from ..scrapers.registry import SCRAPERS
from .commute import compute_commutes, units_needing_commutes
from .dedupe import deactivate_unseen, delete_orphan_landlords, upsert_listing
from .geocode import geocode

log = logging.getLogger(__name__)

REDIRECT_WARN_SHARE = 0.10  # warn when at least this share of a crawl's requests were redirects


def crawl_source(name: str, fetcher: Fetcher | None = None, max_pages: int | None = None,
                 max_details: int | None = None) -> CrawlRun:
    init_db()
    engine = get_engine()
    own = fetcher is None
    cls = SCRAPERS[name]
    fetcher = fetcher or Fetcher(allowed_hosts=cls.hosts())
    scraper = cls(fetcher, max_pages=max_pages, max_details=max_details)
    with Session(engine) as session:
        run = CrawlRun(source=name)
        session.add(run)
        session.commit()
        session.refresh(run)
        started = run.started_at
        counts = {"seen": 0, "created": 0, "updated": 0, "price_changes": 0}
        redirects_before = getattr(fetcher, "redirects", 0)
        requests_before = getattr(fetcher, "requests", 0)
        try:
            for raw in scraper.scrape():
                try:
                    res = upsert_listing(session, raw)
                    session.commit()
                except Exception as e:  # one bad listing shouldn't sink the run
                    session.rollback()
                    scraper.errors.append(f"{raw.source_id}: upsert {e}")
                    # It wasn't marked seen, so deactivating now would hide a live listing.
                    scraper.complete = False
                    continue
                # Counted locally, not on `run`: a later rollback would discard pending changes
                # to the run row along with the failed listing.
                counts["seen"] += 1
                counts["created"] += res.created
                counts["updated"] += not res.created
                counts["price_changes"] += res.price_changed
                if counts["seen"] % 25 == 0:
                    log.info("%s: %d listings", name, counts["seen"])
            if scraper.complete and counts["seen"] > 0:
                counts["deactivated"] = deactivate_unseen(session, name, started)
            removed = delete_orphan_landlords(session)
            if removed:
                log.info("%s: removed %d landlord(s) no longer referenced", name, removed)
            else:
                log.warning("%s: partial crawl, skipping inactivation", name)
            run.status = "ok" if scraper.complete and not scraper.errors else "partial"
        except Exception as e:
            session.rollback()
            counts.pop("deactivated", None)  # rolled back with everything else uncommitted
            log.exception("%s crawl failed", name)
            run.status = "failed"
            scraper.errors.append(f"fatal: {e}")
        finally:
            if own:
                fetcher.close()
        run.errors = scraper.errors[:200]
        counts["redirects"] = getattr(fetcher, "redirects", 0) - redirects_before
        requests = getattr(fetcher, "requests", 0) - requests_before
        if counts["redirects"]:
            # A few redirects are normal; a high share means the scraper's URLs drifted from the
            # site's canonical ones and every fetch now costs an extra request.
            share = counts["redirects"] / max(requests, 1)
            level = logging.WARNING if share >= REDIRECT_WARN_SHARE else logging.INFO
            log.log(level, "%s: %d of %d requests were redirects (%.0f%%)%s", name, counts["redirects"],
                    requests, 100 * share,
                    "; update the scraper's URLs to the canonical ones" if level == logging.WARNING else "")
        for field, value in counts.items():
            setattr(run, field, value)
        run.connection_mode = getattr(fetcher, "connection_mode", None)
        run.finished_at = utcnow()
        session.add(run)
        session.commit()
        session.refresh(run)
        return run


def enrich() -> dict:
    """Geocode units without coordinates, then fill commute times."""
    init_db()
    with Session(get_engine()) as session:
        missing = session.exec(select(Unit).where(Unit.lat.is_(None), Unit.active == True)).all()  # noqa: E712
        geocoded = 0
        for unit in missing:
            hit = geocode(session, unit.street, unit.city, unit.state, unit.zip)
            if hit:
                unit.lat, unit.lng, unit.geocode_source = hit[0], hit[1], "nominatim"
                session.add(unit)
                session.commit()
                geocoded += 1
        commutes = compute_commutes(session, units_needing_commutes(session))
        return {"geocoded": geocoded, "geocode_misses": len(missing) - geocoded, "commute_rows": commutes}


def crawl_all(sources: list[str] | None = None, **limits) -> list[CrawlRun]:
    runs = []
    for name in sources or list(SCRAPERS):
        runs.append(crawl_source(name, **limits))
    enrich()
    return runs
