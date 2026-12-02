"""Periodic crawler: python -m partly.scheduler

Crawls every source on an interval (PARTLY_CRAWL_HOURS, default 6), staggered so
sources aren't hit at the same moment, then geocodes and computes commutes.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler

from .config import settings
from .pipeline.run import crawl_source, enrich
from .scrapers.registry import SCRAPERS

log = logging.getLogger("partly.scheduler")


def _job(name: str):
    run = crawl_source(name)
    log.info("%s finished: %s seen=%d created=%d deactivated=%d", name, run.status, run.seen, run.created,
             run.deactivated)
    log.info("enrich: %s", enrich())


def build_scheduler() -> BlockingScheduler:
    # One worker: crawls run back-to-back, never concurrently (polite to sites, safe for SQLite).
    sched = BlockingScheduler(timezone="UTC", executors={"default": ThreadPoolExecutor(1)})
    start = datetime.now(timezone.utc) + timedelta(seconds=5)
    for i, name in enumerate(SCRAPERS):
        # misfire_grace_time=None: a job that waits in the single-worker queue behind a long
        # crawl (OSU takes ~40 min) must still run late, not be dropped as "missed".
        sched.add_job(_job, "interval", hours=settings.crawl_interval_hours, args=[name], id=name,
                      next_run_time=start + timedelta(minutes=10 * i), max_instances=1, coalesce=True,
                      misfire_grace_time=None)
    return sched


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sched = build_scheduler()
    log.info("scheduling %s every %sh", ", ".join(SCRAPERS), settings.crawl_interval_hours)
    sched.start()


if __name__ == "__main__":
    main()
