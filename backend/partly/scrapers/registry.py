from __future__ import annotations

from .base import BaseScraper
from .krg import KrgScraper
from .osu_offcampus import OsuOffCampusScraper
from .pella import PellaScraper

SCRAPERS: dict[str, type[BaseScraper]] = {
    cls.name: cls for cls in (OsuOffCampusScraper, PellaScraper, KrgScraper)
}

# Considered and intentionally NOT scraped (their listing terms forbid automated access):
#   Buckeye Real Estate, Northsteppe, OSU Properties -> AppFolio-hosted listings
#   (https://www.appfolio.com/terms/listings, section 2(ix)). Use a data partnership instead.
