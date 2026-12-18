"""
BookMyShow provider.

How it works (approach learned from open-source projects `Chaitanya-Keyal/bms-ticket-monitor`
and the MIT-licensed `AyushRajSinghParihar/seatfinder`; code written fresh):
  * Movie lists: the web pages /explore/movies-<city> and
    /explore/upcoming-movies-<city> embed JSON (and links containing the
    event code, e.g. ET00123456). Upcoming films appear here BEFORE bookings open.
  * Language / format versions of one film have different event codes; they are
    read from the movie page's embedded state.
  * Showtimes: GET /api/movies-data/v4/showtimes-by-event/primary-dynamic with
    eventCode + dateCode + regionCode (NCR) and headers x-app-code=WEB,
    x-region-code=NCR. One call returns EVERY venue in the region for that date,
    plus the list of bookable dates.
  * BookMyShow sits behind Cloudflare, so requests use a real-browser TLS
    fingerprint (curl_cffi) and rotate it on 403/429. Datacentre IPs may still be
    blocked: run this from a home connection or set BMS_PROXY.
"""
import json
import logging
import os
import re

from models import Cinema, ShowDay, SourceMovie, TTL, clean_title, slugify, today_ist
from net import Blocked, Http, UpstreamError

from .base import Provider, walk

log = logging.getLogger("bms")

BASE = "https://in.bookmyshow.com"
SHOWTIMES_API = f"{BASE}/api/movies-data/v4/showtimes-by-event/primary-dynamic"

_ET = r"ET\d{6,}"
_URL_PATTERNS = [
    re.compile(rf"/movies/(?:(?!buytickets)[a-z0-9-]+/)?(?!buytickets)([a-z0-9-]+)/({_ET})", re.I),
    re.compile(rf"/[a-z0-9-]+/movies/(?!buytickets)([a-z0-9-]+)/({_ET})", re.I),
]


# --------------------------------------------------------------------------- #
# Pure parsers (unit-tested offline)
# --------------------------------------------------------------------------- #
def script_blobs(html: str):
    """Yield JSON objects embedded in <script> tags / window.__INITIAL_STATE__."""
    for m in re.finditer(r"<script[^>]*>(.*?)</script>", html or "", re.S):
        body = m.group(1).strip()
        if body and body[0] in "{[":
            try:
                yield json.loads(body)
            except ValueError:
                pass
    m = re.search(r"__INITIAL_STATE__\s*=\s*", html or "")
    if m:
        try:
            obj, _ = json.JSONDecoder().raw_decode(html[m.end():])
            yield obj
        except ValueError:
            pass


def parse_explore(html: str) -> list[tuple[str, str, str]]:
    """-> [(event_code, url_slug, title)] from an explore page."""
    found: dict[str, tuple[str, str]] = {}
    for blob in script_blobs(html):
        for d in walk(blob):
            name, url = d.get("name"), d.get("url")
            if isinstance(name, str) and isinstance(url, str):
                for pat in _URL_PATTERNS:
                    m = pat.search(url)
                    if m:
                        found.setdefault(m.group(2).upper(), (m.group(1), name))
                        break
    for pat in _URL_PATTERNS:  # fallback: any movie link in the HTML
        for m in pat.finditer(html or ""):
            slug, code = m.group(1), m.group(2).upper()
            found.setdefault(code, (slug, slug.replace("-", " ").title()))
    return [(code, slug, title) for code, (slug, title) in found.items()]


def find_variant_codes(html: str, base_code: str, slug: str) -> list[str]:
    """Event codes of the same film in other languages/formats, from the movie page state."""
    want = slugify(slug.replace("-", " "))
    codes = [base_code]
    for blob in script_blobs(html):
        for d in walk(blob):
            code = d.get("eventCode")
            if not (isinstance(code, str) and re.fullmatch(_ET, code, re.I)):
                continue
            if not any(k in d for k in ("language", "dimension", "eventLanguage", "eventDimension")):
                continue
            name = next((d[k] for k in ("eventName", "name", "title") if isinstance(d.get(k), str)), None)
            if name and slugify(name) != want:
                continue  # a different film (e.g. a recommendation)
            if code.upper() not in codes:
                codes.append(code.upper())
    return codes


def _iso(code) -> str | None:
    s = str(code or "")
    return f"{s[:4]}-{s[4:6]}-{s[6:]}" if re.fullmatch(r"\d{8}", s) else None


def parse_showtimes(payload) -> tuple[list[str], dict[str, list[tuple[str | None, str]]]]:
    """
    -> (bookable_dates_iso, {venue_name: [(iso_date_or_None, "07:15 PM"), ...]})
    Looks for dicts by key rather than fixed paths because the JSON is deeply nested.
    """
    dates: list[str] = []
    venues: dict[str, list[tuple[str | None, str]]] = {}
    for d in walk(payload):
        ad = d.get("additionalData") if isinstance(d.get("additionalData"), dict) else {}
        disabled = "disabled" in str(d.get("styleId") or "").lower()
        sel = _iso(ad.get("dateCode") or d.get("dateCode"))
        if not sel and "styleId" in d:
            sel = _iso(d.get("id"))
        if sel and not disabled and sel not in dates:
            dates.append(sel)
        if isinstance(d.get("showtimes"), list):
            name = ad.get("venueName") or d.get("title")
            if not isinstance(name, str):
                continue
            for st in d["showtimes"]:
                if not isinstance(st, dict) or not isinstance(st.get("title"), str):
                    continue
                sad = st.get("additionalData") if isinstance(st.get("additionalData"), dict) else {}
                venues.setdefault(name, []).append((_iso(sad.get("showDateCode")), st["title"].strip()))
    return sorted(dates), venues


# --------------------------------------------------------------------------- #
class BookMyShowProvider(Provider):
    name = "bms"
    label = "BookMyShow"

    def __init__(self, http=None):
        profiles = [p.strip() for p in os.getenv("BMS_TLS_PROFILES", "chrome,safari,firefox,edge").split(",")
                    if p.strip()]
        self.http = http or Http(
            "bms", profiles=profiles,
            min_interval=float(os.getenv("BMS_MIN_INTERVAL", "1.0")),
            cooldown=float(os.getenv("BLOCK_COOLDOWN", "600")),
            proxy=os.getenv("BMS_PROXY"),
            headers={"Accept-Language": "en-IN,en;q=0.9"},
        )
        self.region = os.getenv("BMS_REGION_CODE", "NCR")
        self.city_slug = os.getenv("BMS_CITY_SLUG", "national-capital-region-ncr")
        self.max_dates = int(os.getenv("BMS_MAX_DATES", "3"))
        self._movies = TTL(600)
        self._codes = TTL(1800)
        self._days = TTL(float(os.getenv("BMS_CACHE_SECONDS", "60")))

    # -- pages -------------------------------------------------------------
    async def _page(self, url) -> str:
        resp = await self.http.get(url, ok=(404,), headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Upgrade-Insecure-Requests": "1"})
        return "" if resp.status == 404 else resp.text

    async def list_movies(self) -> list[SourceMovie]:
        hit = self._movies.get("m")
        if hit is not None:
            return hit
        found, errors, ok = {}, [], 0
        for path in (f"explore/movies-{self.city_slug}", f"explore/upcoming-movies-{self.city_slug}"):
            try:
                html = await self._page(f"{BASE}/{path}")
            except Blocked:
                raise
            except UpstreamError as e:
                errors.append(e)
                continue
            ok += 1
            for code, slug, title in parse_explore(html):
                found.setdefault(code, SourceMovie(f"{code}|{slug}", clean_title(title)))
        if not ok and errors:
            raise errors[0]
        return self._movies.set("m", list(found.values()))

    # -- showtimes ---------------------------------------------------------
    def booking_url(self, code, slug, iso):
        return f"{BASE}/movies/{self.city_slug}/{slug}/buytickets/{code}/{iso.replace('-', '')}"

    async def _variant_codes(self, code, slug) -> list[str]:
        hit = self._codes.get(code)
        if hit is not None:
            return hit
        try:
            html = await self._page(f"{BASE}/movies/{self.city_slug}/{slug}/{code}")
            codes = find_variant_codes(html, code, slug)
        except Blocked:
            raise
        except UpstreamError:
            codes = [code]
        return self._codes.set(code, codes)

    async def _showtimes(self, code, slug, date_code):
        key = (code, date_code)
        hit = self._days.get(key)
        if hit is not None:
            return hit
        resp = await self.http.get(
            SHOWTIMES_API,
            params={"eventCode": code, "dateCode": date_code, "isDesktop": "true",
                    "regionCode": self.region, "xLocationShared": "false",
                    "memberId": "", "lsId": "", "subCode": ""},
            headers={"x-app-code": "WEB", "x-region-code": self.region, "Accept": "application/json",
                     "Origin": BASE,
                     "Referer": f"{BASE}/movies/{self.city_slug}/{slug}/buytickets/{code}/{date_code}"},
            ok=(404,))
        return self._days.set(key, {} if resp.status == 404 else resp.json())

    async def _live_days(self, code, slug) -> dict[str, dict[str, list[str]]]:
        """{iso_date: {venue: [times]}} for the next few bookable dates."""
        by_day: dict[str, dict[str, list[str]]] = {}

        def absorb(venues, default_date):
            for venue, items in venues.items():
                for d, t in items:
                    bucket = by_day.setdefault(d or default_date, {}).setdefault(venue, [])
                    if t not in bucket:
                        bucket.append(t)

        dates, venues = parse_showtimes(await self._showtimes(code, slug, ""))
        default_date = dates[0] if dates else today_ist().isoformat()
        absorb(venues, default_date)
        fetched = set(by_day) | {default_date}
        for iso in dates[: self.max_dates]:
            if iso in fetched:
                continue
            _, v = parse_showtimes(await self._showtimes(code, slug, iso.replace("-", "")))
            absorb(v, iso)
            fetched.add(iso)
        return by_day

    async def get_shows(self, source_movie_id, wanted: list[Cinema] | None):
        code, _, slug = source_movie_id.partition("|")
        out: dict[str, dict[str, ShowDay]] = {}
        errors, ok = [], 0
        for c in await self._variant_codes(code, slug):
            try:
                days = await self._live_days(c, slug)
            except Blocked:
                raise
            except UpstreamError as e:
                errors.append(e)
                continue
            ok += 1
            for iso, venues in days.items():
                for venue, times in venues.items():
                    if wanted is not None and not any(w.score(venue, self.name) for w in wanted):
                        continue
                    slot = out.setdefault(venue, {})
                    if iso in slot:
                        slot[iso].times += [t for t in times if t not in slot[iso].times]
                    else:
                        slot[iso] = ShowDay(list(times), self.booking_url(c, slug, iso))
        if not ok and errors:
            raise errors[0]
        return out

    async def discover_venues(self):
        names: set[str] = set()
        for m in (await self.list_movies())[:6]:
            try:
                names |= set(await self.get_shows(m.id, None))
            except UpstreamError:
                continue
        return {"NCR (all areas)": sorted(names)}
