"""Runtime configuration. Everything is overridable with environment variables."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent


@dataclass(frozen=True)
class Destination:
    key: str
    name: str
    lat: float
    lng: float


@dataclass(frozen=True)
class Market:
    key: str
    name: str
    city: str
    state: str
    destinations: tuple[Destination, ...]
    sources: tuple[str, ...]


COLUMBUS = Market(
    key="columbus",
    name="Ohio State / Columbus",
    city="Columbus",
    state="OH",
    destinations=(
        Destination("osu_union", "Ohio Union, 1739 N High St", 39.99786, -83.00869),
    ),
    sources=("osu_offcampus", "pella", "krg"),
)


@dataclass
class Settings:
    db_url: str = field(
        default_factory=lambda: os.environ.get(
            "PARTLY_DB_URL", f"sqlite:///{BACKEND_DIR / 'data' / 'partly.db'}"
        )
    )
    # Identify ourselves honestly. Set PARTLY_USER_AGENT to add a contact URL/email.
    user_agent: str = field(
        default_factory=lambda: os.environ.get("PARTLY_USER_AGENT", "PartlyBot/0.1")
    )
    # Minimum seconds between requests to the same host (robots.txt Crawl-delay wins if larger).
    min_delay: float = field(default_factory=lambda: float(os.environ.get("PARTLY_MIN_DELAY", "2.0")))
    ors_api_key: str | None = field(default_factory=lambda: os.environ.get("ORS_API_KEY") or None)
    nominatim_url: str = "https://nominatim.openstreetmap.org/search"
    ors_url: str = "https://api.openrouteservice.org/v2/matrix"
    crawl_interval_hours: float = field(
        default_factory=lambda: float(os.environ.get("PARTLY_CRAWL_HOURS", "6"))
    )
    market: Market = COLUMBUS


settings = Settings()
