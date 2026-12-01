"""Database tables.

A *Unit* is one rentable place in the real world. A *SourceListing* is one source's
advert for it; several sources can point at the same Unit (dedupe).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Landlord(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True)
    name_key: str = Field(index=True, unique=True)  # normalized name for matching
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    address: Optional[str] = None
    updated_at: datetime = Field(default_factory=utcnow)


class Unit(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    address_key: str = Field(index=True)  # normalized "street|unit"
    street: str
    unit: Optional[str] = None
    city: str = "Columbus"
    state: str = "OH"
    zip: Optional[str] = None
    neighborhood: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    geocode_source: Optional[str] = None  # "listing" | "nominatim"
    beds: Optional[float] = None
    baths: Optional[float] = None
    sqft: Optional[int] = None
    property_type: Optional[str] = None
    amenities: list = Field(default_factory=list, sa_column=Column(JSON))
    photos: list = Field(default_factory=list, sa_column=Column(JSON))
    landlord_id: Optional[int] = Field(default=None, foreign_key="landlord.id")
    first_seen: datetime = Field(default_factory=utcnow)
    last_seen: datetime = Field(default_factory=utcnow)
    active: bool = True


class SourceListing(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("source", "source_id"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    unit_id: Optional[int] = Field(default=None, foreign_key="unit.id", index=True)
    source: str = Field(index=True)
    source_id: str
    url: str
    title: str
    rent: Optional[int] = None  # whole-unit monthly rent, USD (None when only per-person pricing is known)
    rent_per_person: Optional[int] = None  # lowest per-person/per-room price when the source gives one
    available_date: Optional[date] = None
    is_available: Optional[bool] = None  # False when the source says "leased / not available"
    lease_term: Optional[str] = None
    deposit: Optional[int] = None
    description: Optional[str] = None
    raw: dict = Field(default_factory=dict, sa_column=Column(JSON))
    first_seen: datetime = Field(default_factory=utcnow)
    last_seen: datetime = Field(default_factory=utcnow)
    active: bool = True


class PriceSnapshot(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    source_listing_id: int = Field(foreign_key="sourcelisting.id", index=True)
    rent: Optional[int] = None
    rent_per_person: Optional[int] = None
    seen_at: datetime = Field(default_factory=utcnow)


class Commute(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("unit_id", "destination", "mode"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    unit_id: int = Field(foreign_key="unit.id", index=True)
    destination: str
    mode: str  # walk | bike | drive
    minutes: float
    meters: Optional[float] = None
    method: str = "ors"  # "ors" (routed) or "estimate" (straight-line x detour factor)
    computed_at: datetime = Field(default_factory=utcnow)


class GeocodeCache(SQLModel, table=True):
    query: str = Field(primary_key=True)
    lat: Optional[float] = None
    lng: Optional[float] = None
    found: bool = False
    fetched_at: datetime = Field(default_factory=utcnow)


class CrawlRun(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    source: str = Field(index=True)
    started_at: datetime = Field(default_factory=utcnow)
    finished_at: Optional[datetime] = None
    status: str = "running"  # running | ok | partial | failed
    seen: int = 0
    created: int = 0
    updated: int = 0
    price_changes: int = 0
    deactivated: int = 0
    # Redirect hops followed. Above 0 usually means a scraper's URLs drifted from the site's
    # canonical ones (each costs an extra request): update the scraper.
    redirects: int = 0
    # How target addresses were protected this run: pinned | proxied | custom (see Fetcher).
    connection_mode: Optional[str] = None
    errors: list = Field(default_factory=list, sa_column=Column(JSON))
