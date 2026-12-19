"""Shared data models and text helpers."""
import hashlib
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

AREAS = ["Delhi", "Noida", "Gurugram", "Ghaziabad", "Faridabad"]
IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST)


def today_ist():
    return now_ist().date()


# --------------------------------------------------------------------------- #
# Text helpers
# --------------------------------------------------------------------------- #
def norm(s: str) -> str:
    """lowercase, alphanumeric words separated by single spaces"""
    return " ".join(re.findall(r"[a-z0-9]+", (s or "").lower()))


_FORMAT_WORDS = re.compile(r"\b(?:2d|3d|imax|4dx|screenx|mx4d|4k|dolby|atmos)\b", re.I)


def clean_title(title: str) -> str:
    """'AVENGERS: DOOMSDAY (HINDI) 3D' -> 'AVENGERS: DOOMSDAY'"""
    t = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title or "")
    t = _FORMAT_WORDS.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip(" -:")


def slugify(title: str) -> str:
    """Same movie on different sites -> same slug (ignores language/format text)."""
    s = re.sub(r"[^a-z0-9]+", "-", clean_title(title).lower()).strip("-")[:30].strip("-")
    return s or hashlib.md5((title or "").encode()).hexdigest()[:10]


def show_is_past(date_iso: str, time_str: str) -> bool:
    """True if a show ('2026-12-19', '10:30 AM') has already started (IST). Unparseable -> False."""
    try:
        day = datetime.fromisoformat(date_iso)
        t = datetime.strptime(time_str, "%I:%M %p")
    except ValueError:
        return False
    start = day.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0, tzinfo=IST)
    return start <= now_ist()


def merge_formats(into: dict, more: dict) -> None:
    """Merge {time: format} maps; two shows at the same time with different formats are both kept."""
    for t, f in (more or {}).items():
        if t not in into:
            into[t] = f
        elif f and f not in into[t].split(" / "):
            into[t] = f"{into[t]} / {f}" if into[t] else f


def sort_times(times):
    """Sort '10:30 AM'-style strings chronologically, dropping duplicates."""
    def key(t):
        try:
            return datetime.strptime(t, "%I:%M %p")
        except ValueError:
            return datetime.max
    return sorted(set(times), key=key)


class TTL:
    """Tiny time-based cache. get() returns None on miss/expiry."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._d: dict = {}

    def get(self, key):
        item = self._d.get(key)
        if item and time.time() - item[0] < self.seconds:
            return item[1]
        return None

    def set(self, key, value):
        self._d[key] = (time.time(), value)
        return value


# --------------------------------------------------------------------------- #
# Models
# --------------------------------------------------------------------------- #
@dataclass
class SourceMovie:
    """What a provider returns from list_movies(): its own id + title."""
    id: str
    title: str


@dataclass
class Movie:
    id: str                                   # canonical slug
    title: str
    source_ids: dict[str, list[str]] = field(default_factory=dict)  # provider -> its ids


@dataclass
class ShowDay:
    times: list[str]                          # ["10:30 AM", ...]
    url: str                                  # link to the booking page
    time_urls: dict[str, str] = field(default_factory=dict)  # optional per-show deep links
    formats: dict[str, str] = field(default_factory=dict)    # optional {"10:30 AM": "IMAX 3D"}


@dataclass
class Cinema:
    """
    A cinema as the *user* sees it. Sites name the same hall differently, so
    each site's venue is matched by keywords (all must appear as word-prefixes
    in the venue name). `match_by_source` can override per site.
    """
    id: str
    name: str
    area: str
    match: list[str]
    match_by_source: dict[str, list[str]] = field(default_factory=dict)

    def score(self, venue_name: str, source: str | None = None) -> int:
        """0 = no match; higher = more specific match (total keyword length)."""
        tokens = self.match_by_source.get(source or "") or self.match
        toks = [norm(t) for t in tokens if norm(t)]
        if not toks:
            return 0
        hay = " " + norm(venue_name)
        return sum(len(t) for t in toks) if all(" " + t in hay for t in toks) else 0
