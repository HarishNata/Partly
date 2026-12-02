"""Parsing and normalization helpers shared by scrapers and the dedupe step."""
from __future__ import annotations

import re
from datetime import date, datetime
from typing import Optional

from dateutil import parser as dateparser

_MONEY = re.compile(r"\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?")


def parse_money(text: str | None) -> Optional[int]:
    """'$1,900.00' -> 1900. Returns None when there is no number."""
    if not text:
        return None
    m = _MONEY.search(text)
    if not m:
        return None
    value = float(m.group(1).replace(",", "") + "." + (m.group(2) or "0"))
    return round(value)


def parse_money_range(text: str | None) -> tuple[Optional[int], Optional[int]]:
    """'$475.00 - $1,900.00' -> (475, 1900); '$2,800' -> (2800, 2800)."""
    if not text:
        return None, None
    values = [parse_money(m.group(0)) for m in _MONEY.finditer(text)]
    values = [v for v in values if v]
    if not values:
        return None, None
    return min(values), max(values)


def parse_beds(text: str | None) -> Optional[float]:
    if not text:
        return None
    t = text.lower()
    if "studio" in t or "efficiency" in t:
        return 0.0
    m = re.search(r"(\d+(?:\.\d+)?)", t)
    return float(m.group(1)) if m else None


def parse_baths(text: str | None) -> Optional[float]:
    """'1 full, 1 half baths' -> 1.5; '2 Baths' -> 2.0; '3.5' -> 3.5."""
    if not text:
        return None
    t = text.lower()
    full = re.search(r"(\d+)\s*full", t)
    half = re.search(r"(\d+)\s*half", t)
    if full or half:
        return (int(full.group(1)) if full else 0) + 0.5 * (int(half.group(1)) if half else 0)
    m = re.search(r"(\d+(?:\.\d+)?)", t)
    return float(m.group(1)) if m else None


def parse_int(text: str | None) -> Optional[int]:
    if not text:
        return None
    m = re.search(r"(\d[\d,]*)", text)
    return int(m.group(1).replace(",", "")) if m else None


def parse_date(text: str | None) -> Optional[date]:
    if not text:
        return None
    t = text.strip()
    if not t or t.lower() in {"n/a", "now", "immediately", "available now", "not available"}:
        return None
    t = re.sub(r"(?i)^\s*available\s*(on|from)?\s*", "", t)
    try:
        # Month-only values ("August 2027") resolve to the 1st, not today's day-of-month.
        return dateparser.parse(t, fuzzy=True, default=datetime(date.today().year, 1, 1)).date()
    except (ValueError, OverflowError):
        return None


def clean_text(text: str | None) -> Optional[str]:
    if text is None:
        return None
    t = re.sub(r"\s+", " ", text).strip()
    return t or None


def yes(text: str | None) -> bool:
    return (text or "").strip().lower() in {"yes", "y", "true"}


# ---------------------------------------------------------------- addresses

_DIRECTIONS = {
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}
_SUFFIXES = {
    "avenue": "ave", "av": "ave", "street": "st", "road": "rd", "drive": "dr", "boulevard": "blvd",
    "court": "ct", "place": "pl", "lane": "ln", "terrace": "ter", "parkway": "pkwy",
    "circle": "cir", "highway": "hwy", "square": "sq", "alley": "aly", "way": "way",
}
_UNIT_RE = re.compile(
    r"(?:\b(?:apt|apartment|unit|suite|ste|rm|room)\b\.?\s*|#\s*)([a-z0-9][a-z0-9-]*)\b", re.I
)


_SUFFIX_WORDS = "|".join(sorted(set(_SUFFIXES) | set(_SUFFIXES.values()), key=len, reverse=True))
# A bare label right after the street suffix: "198 East 16th Avenue C2", "12 W 9th Ave B10".
_TRAILING_UNIT_RE = re.compile(
    rf"^(?P<street>.*?\b(?:{_SUFFIX_WORDS})\.?)\s*,?\s+(?P<unit>[a-z]?\d{{1,4}}[a-z]?|[a-z])$", re.I
)


def split_unit(address: str) -> tuple[str, Optional[str]]:
    """'130 E Woodruff Ave Apt 1C' -> ('130 E Woodruff Ave', '1C');
    '198 East 16th Avenue C2' -> ('198 East 16th Avenue', 'C2')."""
    m = _UNIT_RE.search(address)
    if m:
        return address[: m.start()].strip(" ,-~"), m.group(1).upper()
    cleaned = address.strip(" ,-~")
    t = _TRAILING_UNIT_RE.match(cleaned)
    # A lone N/S/E/W after the suffix is a direction ("... Avenue N"), not a unit.
    if t and t.group("unit").lower() not in {"n", "s", "e", "w"}:
        return t.group("street").strip(" ,"), t.group("unit").upper()
    return cleaned, None


def normalize_street(street: str) -> str:
    t = street.lower()
    t = re.sub(r"[.,#]", " ", t)
    words = []
    for w in t.split():
        w = _DIRECTIONS.get(w, w)
        w = _SUFFIXES.get(w, w)
        words.append(w)
    return " ".join(words)


def normalize_unit(unit: str | None) -> str:
    if not unit:
        return ""
    return re.sub(r"[^a-z0-9]", "", unit.lower())


def address_key(street: str, unit: str | None) -> str:
    return f"{normalize_street(street)}|{normalize_unit(unit)}"


_PLACEHOLDER_NAMES = re.compile(
    r"^\W*(?:(?:landlord|owner|manager|property manager)\s+)?not\s+(?:listed|provided|available)\W*$"
    r"|^\W*(?:unknown|n/?a|none|tbd|-+)\W*$",
    re.I,
)


def is_placeholder_name(name: str | None) -> bool:
    """True for names that stand in for "no landlord given": "*Landlord Not Listed",
    "Unknown", "N/A", and the like. Leading "*" marks portal-generated placeholders."""
    if not name or not name.strip():
        return True
    t = name.strip()
    return t.startswith("*") or bool(_PLACEHOLDER_NAMES.match(t))


def name_key(name: str) -> str:
    t = name.lower().replace("&", " and ")
    t = re.sub(r"\b(llc|inc|ltd|co|company|corp|corporation)\b", " ", t)
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def normalize_phone(text: str | None) -> Optional[str]:
    if not text:
        return None
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
