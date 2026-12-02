"""Command line: python -m partly.cli {crawl,enrich,serve,stats}"""
from __future__ import annotations

import argparse
import json
import logging

from .scrapers.registry import SCRAPERS


def main(argv=None):
    p = argparse.ArgumentParser(prog="partly")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("crawl", help="scrape sources into the database, then enrich")
    c.add_argument("--source", choices=list(SCRAPERS), action="append",
                   help="source to crawl (repeatable); default all")
    c.add_argument("--max-pages", type=int, help="stop after N search pages (partial run: no inactivation)")
    c.add_argument("--max-details", type=int, help="stop after N listings (partial run: no inactivation)")
    c.add_argument("--no-enrich", action="store_true", help="skip geocoding/commutes")
    sub.add_parser("enrich", help="geocode missing coordinates and compute commutes")
    s = sub.add_parser("serve", help="run the API + frontend")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument("--reload", action="store_true")
    sub.add_parser("stats", help="print listing counts and the latest crawl per source")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "crawl":
        from .pipeline.run import crawl_source, enrich
        for name in args.source or list(SCRAPERS):
            run = crawl_source(name, max_pages=args.max_pages, max_details=args.max_details)
            print(f"{name}: status={run.status} seen={run.seen} created={run.created} "
                  f"price_changes={run.price_changes} deactivated={run.deactivated} "
                  f"redirects={run.redirects} errors={len(run.errors)}")
            for e in run.errors[:5]:
                print("   ", e)
        if not args.no_enrich:
            print("enrich:", enrich())
    elif args.cmd == "enrich":
        from .pipeline.run import enrich
        print(enrich())
    elif args.cmd == "serve":
        import uvicorn
        uvicorn.run("partly.api.main:app", host=args.host, port=args.port, reload=args.reload)
    elif args.cmd == "stats":
        from sqlmodel import Session
        from .api.main import meta
        from .db import get_engine, init_db
        init_db()
        with Session(get_engine()) as session:
            print(json.dumps(meta(session), indent=2))


if __name__ == "__main__":
    main()
