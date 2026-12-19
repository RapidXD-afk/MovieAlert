"""
District (by Zomato) provider.

How it works (approach learned from the MIT-licensed `Sj0605-DataSci/district-skills`
and `AyushRajSinghParihar/seatfinder`; code written fresh):
  * Movie list:  POST /gw/web/pre_home (resolves the location) then
                 POST /gw/web/get_discovery_results with layout "movies_home";
                 each rail item carries MovieData {movie_id, name}.
  * Which dates are open + direct links: the movie page
        /movies/<slug>-movie-tickets-in-<city>-MV<movie_id>
    embeds schema.org ScreeningEvent JSON (cinema, start time, seat-layout URL).
    One request covers all dates, so a movie that is not on sale yet costs a
    single cheap call per city.
  * Fuller session lists: GET /gw/consumer/movies/v5/movie per (city, date)
    (HTTP 204 = no sessions that date, 400 = movie not listed).
  * District is per city, so each NCR city (new-delhi, noida, gurgaon,
    ghaziabad, faridabad) is queried only if one of your tracked cinemas is there.
"""
import json
import logging
import os
import re
import uuid
from datetime import datetime

from models import (IST, Cinema, ShowDay, SourceMovie, TTL, clean_title, merge_formats, sort_times,
                    today_ist)
from net import Blocked, Http, UpstreamError

from .base import Provider, walk

log = logging.getLogger("district")

SITE = "https://www.district.in"
CITY_KEYS = {  # area -> (district city key, lat, lng)
    "Delhi": ("new-delhi", 28.6139, 77.2090),
    "Noida": ("noida", 28.5355, 77.3910),
    "Gurugram": ("gurgaon", 28.4595, 77.0266),
    "Ghaziabad": ("ghaziabad", 28.6692, 77.4538),
    "Faridabad": ("faridabad", 28.4089, 77.3178),
}


# --------------------------------------------------------------------------- #
# Pure parsers (unit-tested offline)
# --------------------------------------------------------------------------- #
def _dt(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


def _t12(dt) -> str:
    return dt.strftime("%I:%M %p")


def url_slug(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-") or "movie"


def parse_discovery(payload) -> list[tuple[str, str]]:
    seen, out = set(), []
    for rail in ((payload or {}).get("EDSResponse") or {}).get("rails") or []:
        for item in rail.get("items") or []:
            m = (item.get("ItemDetails") or {}).get("MovieData")
            if m and m.get("movie_id") and m.get("name") and m["movie_id"] not in seen:
                seen.add(m["movie_id"])
                out.append((str(m["movie_id"]), m["name"]))
    return out


def parse_screening_events(html: str) -> dict[str, dict[str, list[tuple[str, str]]]]:
    """-> {cinema: {iso_date: [(time, seat_layout_url), ...]}} from the movie page."""
    out: dict = {}
    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', html or "", re.S):
        try:
            blob = json.loads(m.group(1))
        except ValueError:
            continue
        for d in walk(blob):
            if d.get("@type") != "ScreeningEvent":
                continue
            dt = _dt(d.get("startDate"))
            loc = d.get("location") if isinstance(d.get("location"), dict) else {}
            name = loc.get("name")
            if not dt or not isinstance(name, str):
                continue
            offer = d.get("offers") if isinstance(d.get("offers"), dict) else {}
            out.setdefault(name, {}).setdefault(dt.date().isoformat(), []).append(
                (_t12(dt), str(offer.get("url") or "")))
    return out


FORMAT_WORDS = re.compile(
    r"\b(IMAX|ICE|2D|3D|4DX|MX4D|SCREEN ?X|DOLBY|ATMOS|LASER|ONYX|LUXE|GOLD|DIAMOND|EPIQ|INFINITY|"
    r"DOME|PLAYHOUSE|RECLINER|P\[?XL\]?)\b", re.I)
_FORMAT_KEYS = ("screenFormat", "screen_format", "format", "formatLabel", "experience", "experienceLabel",
                "subtitle", "premiumLabel", "premium_label", "screenType", "attribute")
_SKIP_KEY = re.compile(r"url|link|image|poster|id$|code$", re.I)


def session_format(session) -> str:
    """Best-effort format label of one District session (e.g. 'MS INFINITY VISION ICE-3D', '3D', 'IMAX 2D').

    District's field names are not documented, so this looks at the likely ones first and then at any
    short text value that mentions a known format word. Returns '' when nothing looks like a format."""
    if not isinstance(session, dict):
        return ""

    def texts(d):
        for k in _FORMAT_KEYS:
            v = d.get(k)
            if isinstance(v, str):
                yield v
        for k, v in d.items():
            if _SKIP_KEY.search(k):
                continue
            if isinstance(v, str):
                yield v
            elif isinstance(v, dict):
                for k2, v2 in v.items():
                    if isinstance(v2, str) and not _SKIP_KEY.search(k2):
                        yield v2

    for v in texts(session):
        v = " ".join(v.split())
        if 0 < len(v) <= 40 and FORMAT_WORDS.search(v):
            return v.upper()
    return ""


def parse_v5(payload, date: str):
    """-> ({cinema_label: [times]}, show_dates, {cinema_label: {time: format}}) from /gw/consumer/movies/v5/movie."""
    page = (payload or {}).get("pageData")
    if not isinstance(page, dict):
        raise UpstreamError("District showtime response has no pageData")
    cinemas = list(page.get("nearbyCinemas") or []) + list(page.get("farCinemas") or [])
    out: dict[str, list[str]] = {}
    fmts: dict[str, dict[str, str]] = {}
    for c in cinemas:
        info = c.get("cinemaInfo") or {}
        name = info.get("label") or info.get("name")
        if not name:
            continue
        for s in list(c.get("sessions") or []) + list(c.get("extraSessions") or []):
            dt = _dt(s.get("showTime"))
            if dt and dt.date().isoformat() == date:
                t = _t12(dt)
                out.setdefault(name, []).append(t)
                f = session_format(s)
                if f:
                    merge_formats(fmts.setdefault(name, {}), {t: f})
    dates = sorted({str(d)[:10] for d in ((payload.get("meta") or {}).get("showDates") or [])
                    if re.match(r"\d{4}-\d{2}-\d{2}", str(d))})
    return out, dates, fmts


# --------------------------------------------------------------------------- #
class DistrictProvider(Provider):
    name = "district"
    label = "District"

    def __init__(self, http=None):
        profiles = [p.strip() for p in os.getenv("DISTRICT_TLS_PROFILES", "chrome,safari").split(",")
                    if p.strip()]
        self.http = http or Http(
            "district", profiles=profiles,
            min_interval=float(os.getenv("DISTRICT_MIN_INTERVAL", "0.8")),
            cooldown=float(os.getenv("BLOCK_COOLDOWN", "600")),
            proxy=os.getenv("DISTRICT_PROXY"),
        )
        self.device_id = str(uuid.uuid4())
        self.max_dates = int(os.getenv("DISTRICT_MAX_DATES", "7"))
        self._seen_dates = {}
        self._movies = TTL(600)
        self._loc = TTL(3600)
        self._pages = TTL(float(os.getenv("DISTRICT_CACHE_SECONDS", "60")))
        self._days = TTL(float(os.getenv("DISTRICT_CACHE_SECONDS", "60")))

    def _headers(self, loc=None) -> dict:
        h = {
            "Content-Type": "application/json", "x-client-id": "district-web",
            "x-device-id": self.device_id, "x-app-type": "ed_web", "x-app-version": "11.11.1",
            "x-is-events-supported": "true", "x-is-movies-supported": "true",
            "x-is-dining-supported": "true", "x-is-granular-loc": "false",
            "x-gps-permission-given": "0",
            "x-guest-token": "1212",  # constant the site sends for logged-out users
            "api_source": "district",
        }
        if loc:
            h.update({
                "x-city-id": str(loc.get("city_id", "")), "x-pcity-id": str(loc.get("p_city_id", "")),
                "x-pcity-key": str(loc.get("p_city_key", "")), "x-pstate-key": str(loc.get("p_state_key", "")),
                "x-country-id": str(loc.get("country_id", "1")),
                "x-user-lat": str(loc["user_lat"]), "x-user-lng": str(loc["user_lng"]),
                "x-gps-lat": str(loc["gps_lat"]), "x-gps-lng": str(loc["gps_lng"]),
            })
        return h

    async def _location(self, lat, lng) -> dict:
        key = (lat, lng)
        hit = self._loc.get(key)
        if hit is not None:
            return hit
        resp = await self.http.post(
            f"{SITE}/gw/web/pre_home",
            json={"gps_lat": lat, "gps_lng": lng, "user_lat": lat, "user_lng": lng},
            headers=self._headers())
        loc = (resp.json() or {}).get("location_data") or {}
        for k, v in (("user_lat", lat), ("user_lng", lng), ("gps_lat", lat), ("gps_lng", lng)):
            loc.setdefault(k, v)
        return self._loc.set(key, loc)

    async def list_movies(self) -> list[SourceMovie]:
        hit = self._movies.get("m")
        if hit is not None:
            return hit
        _, lat, lng = CITY_KEYS["Delhi"]
        loc = await self._location(lat, lng)
        resp = await self.http.post(
            f"{SITE}/gw/web/get_discovery_results",
            json={"layout_type": "movies_home", "request_type": "tab_switch",
                  # 57 is the fallback the reference client uses when the id is missing
                  "location": {"city_id": int(loc.get("city_id") or 0) or 57, "user_lat": lat,
                               "user_lng": lng, "gps_lat": lat, "gps_lng": lng}},
            headers=self._headers(loc))
        movies = [SourceMovie(f"{mid}|{url_slug(name)}", clean_title(name))
                  for mid, name in parse_discovery(resp.json())]
        return self._movies.set("m", movies)

    # -- showtimes ---------------------------------------------------------
    def booking_url(self, key, slug, mid, iso):
        return f"{SITE}/movies/{slug}-movie-tickets-in-{key}-MV{mid}?fromdate={iso}"

    async def _page_days(self, key, slug, mid):
        ck = (key, mid)
        hit = self._pages.get(ck)
        if hit is not None:
            return hit
        resp = await self.http.get(
            f"{SITE}/movies/{slug}-movie-tickets-in-{key}-MV{mid}", ok=(404,),
            headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        return self._pages.set(ck, {} if resp.status == 404 else parse_screening_events(resp.text))

    async def _v5_raw(self, key, lat, lng, mid, iso):
        """The gateway's JSON for one (city, movie, date), or None when District has no sessions."""
        resp = await self.http.get(
            f"{SITE}/gw/consumer/movies/v5/movie",
            params={"version": "3", "site_id": "1", "channel": "mweb", "child_site_id": "1",
                    "platform": "district", "movieCode": "", "city_key": key, "content_id": mid,
                    "date": iso, "latitude": lat, "longitude": lng, "cinemaOrderLogic": "3"},
            headers={**self._headers(), "x-app-type": "ed_mweb", "x-request-id": str(uuid.uuid4()),
                     "Referer": f"{SITE}/movies/", "x-user-lat": str(lat), "x-user-lng": str(lng),
                     "x-gps-lat": str(lat), "x-gps-lng": str(lng)},
            ok=(204, 400))
        if resp.status in (204, 400) or not resp.text.strip():
            return None
        return resp.json()

    async def _v5_full(self, key, lat, lng, mid, iso):
        """-> ({cinema: [times]} for that date, [all dates District says are open], {cinema: {time: format}})."""
        ck = (key, mid, iso)
        hit = self._days.get(ck)
        if hit is not None:
            return hit
        payload = await self._v5_raw(key, lat, lng, mid, iso)
        return self._days.set(ck, ({}, [], {}) if payload is None else parse_v5(payload, iso))

    async def debug_sample(self, source_movie_id, area="Delhi") -> str:
        """Owner-only helper behind /rawsession: shows one raw session so field names can be checked."""
        mid = source_movie_id.partition("|")[0]
        key, lat, lng = CITY_KEYS.get(area, CITY_KEYS["Delhi"])
        payload = await self._v5_raw(key, lat, lng, mid, today_ist().isoformat())
        if payload is None:
            return "District has no sessions for this movie today."
        page = payload.get("pageData") or {}
        sessions = [(c, s) for c in list(page.get("nearbyCinemas") or []) + list(page.get("farCinemas") or [])
                    for s in list(c.get("sessions") or []) + list(c.get("extraSessions") or [])]
        if not sessions:
            return "District returned the movie but no sessions."
        keys = sorted({k for _, s in sessions for k in s})
        c, s = next(((c, s) for c, s in sessions if session_format(s)), sessions[0])
        return json.dumps({"session_keys": keys, "cinema": (c.get("cinemaInfo") or {}).get("label"),
                           "detected_format": session_format(s), "session": s}, ensure_ascii=False, indent=1)

    async def get_shows(self, source_movie_id, wanted: list[Cinema] | None):
        mid, _, slug = source_movie_id.partition("|")
        slug = slug or "movie"
        areas = list(CITY_KEYS) if wanted is None else sorted({c.area for c in wanted if c.area in CITY_KEYS})
        out: dict[str, dict[str, ShowDay]] = {}
        errors, ok = [], 0
        for area in areas:
            key, lat, lng = CITY_KEYS[area]
            try:
                page_days = await self._page_days(key, slug, mid)
                today = today_ist().isoformat()
                page_dates = {d for days in page_days.values() for d in days if d >= today}
                # The movie page only embeds some sessions (often just today), so also ask the
                # showtimes API which dates are open: that is how tomorrow / next week is noticed.
                api_dates: list[str] = []
                try:
                    _, api_dates, _ = await self._v5_full(key, lat, lng, mid, min(page_dates, default=today))
                except Blocked:
                    raise
                except UpstreamError:
                    pass  # fall back to the dates the page itself lists
                open_dates = sorted({d for d in (page_dates | set(api_dates)) if d >= today})[: self.max_dates]
                if self._seen_dates.get((key, mid)) != open_dates:
                    self._seen_dates[(key, mid)] = open_dates
                    log.info("District %s in %s: open dates %s", slug, key, ", ".join(open_dates) or "none")
                full: dict[str, tuple] = {}
                for iso in open_dates:
                    try:
                        venues, _, fmts = await self._v5_full(key, lat, lng, mid, iso)
                        full[iso] = (venues, fmts)
                    except Blocked:
                        raise
                    except UpstreamError:
                        full[iso] = ({}, {})  # fall back to the page's own session list
            except Blocked:
                raise
            except UpstreamError as e:
                errors.append(e)
                continue
            ok += 1

            def add(venue, iso, times, links, formats=None, key=key):
                if wanted is not None and not any(w.score(venue, self.name) for w in wanted):
                    return
                slot = out.setdefault(venue, {})
                prev = slot.get(iso)
                merged_formats = dict(prev.formats) if prev else {}
                merge_formats(merged_formats, formats or {})
                slot[iso] = ShowDay(
                    sort_times(list(times) + (prev.times if prev else [])),
                    self.booking_url(key, slug, mid, iso),
                    {**(prev.time_urls if prev else {}), **links},
                    merged_formats)

            # The page and the gateway API may name a cinema differently; each is emitted
            # under its own name and the catalog's matcher merges them into one cinema.
            for cinema, days in page_days.items():
                for iso, shows in days.items():
                    if iso in open_dates:
                        add(cinema, iso, [t for t, _ in shows], {t: u for t, u in shows if u})
            for iso, (venues, fmts) in full.items():
                for label, times in venues.items():
                    add(label, iso, times, {}, fmts.get(label))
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
        return {"District (all NCR cities)": sorted(names)}
