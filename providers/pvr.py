"""
PVR INOX provider.

How it works (approach learned from the MIT-licensed open-source projects
`karanb192/pvr-inox-radar` and `syedxx28-lgtm/pvr-inox-mcp`; code written fresh):
  * PVR's website talks to a JSON API at api3.pvrcinemas.com. It needs a few
    custom headers and a *blank* Bearer token.
  * content/city      -> cities (we keep the Delhi-NCR ones)
  * content/cinemas   -> theatres in a city
  * content/nowshowing-> films + per-print variants (film id -> title)
  * content/csessions -> ALL films' sessions for ONE theatre on ONE date
  * Only ~5 days are on sale. A date that is not on sale yet answers HTTP 500
    (or a non-302 status in the body); that means "closed", not an error.
  * Each live session has an `encrypted` token that forms a direct seat-layout link.
"""
import logging
import os
from datetime import timedelta

from models import Cinema, ShowDay, SourceMovie, TTL, clean_title, slugify, today_ist
from net import Blocked, Http, UpstreamError

from .base import Provider, walk

log = logging.getLogger("pvr")

API = "https://api3.pvrcinemas.com/api/v1/booking"
SEAT_PAGE = "https://www.pvrcinemas.com/seatlayout/"
DELHI = ("28.6139", "77.2090")
# value the reference clients send for calls with no city context
NO_CITY = "Chennai"

AREA_WORDS = {"delhi": "Delhi", "ncr": "Delhi", "noida": "Noida", "gurugram": "Gurugram",
              "gurgaon": "Gurugram", "ghaziabad": "Ghaziabad", "faridabad": "Faridabad"}


def area_of(name: str):
    n = (name or "").lower()
    for word, area in AREA_WORDS.items():
        if word in n:
            return area
    return None


def _headers(city: str) -> dict:
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Authorization": "Bearer ",  # deliberately blank; the API 403s without the header
        "chain": "PVR",
        "country": "INDIA",
        "appVersion": "1.0",
        "platform": "WEBSITE",
        "flow": "PVRINOX",
        "city": city,
    }


# --------------------------------------------------------------------------- #
# Pure parsers (unit-tested offline)
# --------------------------------------------------------------------------- #
def parse_ncr_cities(payload) -> list[dict]:
    out, seen = [], set()
    for d in walk(payload):
        name = d.get("name")
        if not isinstance(name, str) or not any(k in d for k in ("lat", "latitude", "id")):
            continue
        area = area_of(name)
        if not area or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append({
            "name": name, "area": area,
            "lat": str(d.get("lat") or d.get("latitude") or DELHI[0]),
            "lng": str(d.get("lng") or d.get("longitude") or DELHI[1]),
        })
    out.sort(key=lambda c: c["name"].lower().endswith("all"))  # roll-ups ("...-All") last
    return out


def parse_theatres(payload) -> list[dict]:
    found = {}
    for d in walk(payload):
        if d.get("theatreId") and isinstance(d.get("name"), str):
            found[str(d["theatreId"])] = {
                "id": str(d["theatreId"]), "name": d["name"],
                "lat": d.get("latitude"), "lng": d.get("longitude"),
            }
    return list(found.values())


def parse_now_showing(payload) -> list[str]:
    out = (payload or {}).get("output") or {}
    return [m.get("n") or m.get("filmName") for m in out.get("mv") or []
            if m.get("n") or m.get("filmName")]


def parse_variants(payload) -> dict[str, str]:
    return {str(d["filmId"]): d["filmName"] for d in walk(payload)
            if d.get("filmId") and d.get("filmName")}


def extract_shows(output, variants: dict[str, str]) -> list[dict]:
    """Walk a csessions output; return live sessions as {film, time, url, ts}."""
    shows, seen = [], set()

    def visit(node, film):
        if isinstance(node, dict):
            if isinstance(node.get("filmName"), str):
                film = node["filmName"]
            if "sessionId" in node and "showTime" in node:
                sid = str(node["sessionId"])
                name = variants.get(str(node.get("movieId") or "")) or film or ""
                status = str(node.get("statusTxt") or "").lower()
                if node.get("encrypted") and "lapse" not in status and name and sid not in seen:
                    seen.add(sid)
                    try:
                        ts = float(node.get("showTimeStamp") or 0)
                    except (TypeError, ValueError):
                        ts = 0.0
                    shows.append({"film": name, "time": str(node["showTime"]),
                                  "url": SEAT_PAGE + str(node["encrypted"]), "ts": ts})
                return
            for v in node.values():
                visit(v, film)
        elif isinstance(node, list):
            for v in node:
                visit(v, film)

    visit(output, None)
    shows.sort(key=lambda s: s["ts"])
    return shows


# --------------------------------------------------------------------------- #
class PvrInoxProvider(Provider):
    name = "pvr"
    label = "PVR INOX"

    def __init__(self, http=None):
        self.http = http or Http(
            "pvr",
            profiles=(os.getenv("PVR_TLS_PROFILE", "chrome"),),
            min_interval=float(os.getenv("PVR_MIN_INTERVAL", "0.7")),
            cooldown=float(os.getenv("BLOCK_COOLDOWN", "900")),
            proxy=os.getenv("PVR_PROXY"),
        )
        self.max_days = int(os.getenv("PVR_DAYS", "5"))
        self._cities = TTL(24 * 3600)
        self._theatres = TTL(6 * 3600)
        self._now = TTL(600)
        self._sessions = TTL(float(os.getenv("PVR_CACHE_SECONDS", "90")))
        self._variants: dict[str, str] = {}

    async def _post(self, path, body, city, allow_500=False):
        resp = await self.http.post(f"{API}/{path}", json=body, headers=_headers(city),
                                    ok=(500,) if allow_500 else ())
        return None if resp.status == 500 else resp.json()

    # -- catalogue ----------------------------------------------------------
    async def _ncr_cities(self) -> list[dict]:
        hit = self._cities.get("c")
        if hit is not None:
            return hit
        payload = await self._post("content/city", {"lat": DELHI[0], "lng": DELHI[1]}, NO_CITY)
        cities = parse_ncr_cities((payload or {}).get("output") or {})
        if not cities:  # unexpected shape: fall back to plain names
            cities = [{"name": n, "area": area_of(n), "lat": DELHI[0], "lng": DELHI[1]}
                      for n in ("Delhi-NCR", "Noida", "Gurugram", "Ghaziabad", "Faridabad")]
            log.warning("no NCR cities found in content/city; using fallback names")
        return self._cities.set("c", cities)

    async def _theatre_list(self) -> list[dict]:
        hit = self._theatres.get("t")
        if hit is not None:
            return hit
        found, errors, ok = {}, [], 0
        for city in await self._ncr_cities():
            try:
                payload = await self._post(
                    "content/cinemas",
                    {"city": city["name"], "lat": city["lat"], "lng": city["lng"], "text": ""},
                    city["name"])
            except Blocked:
                raise
            except UpstreamError as e:
                errors.append(e)
                continue
            ok += 1
            for t in parse_theatres((payload or {}).get("output") or {}):
                found.setdefault(t["id"], {**t, "city": city["name"], "area": city["area"]})
        if not ok and errors:
            raise errors[0]
        return self._theatres.set("t", list(found.values()))

    async def _now_showing(self, city: dict):
        hit = self._now.get(city["name"])
        if hit is not None:
            return hit
        payload = await self._post(
            "content/nowshowing",
            {"city": city["name"], "lat": city["lat"], "lng": city["lng"]}, city["name"])
        self._variants.update(parse_variants((payload or {}).get("output") or {}))
        return self._now.set(city["name"], parse_now_showing(payload))

    async def list_movies(self) -> list[SourceMovie]:
        titles, errors, ok = {}, [], 0
        for city in await self._ncr_cities():
            try:
                names = await self._now_showing(city)
            except Blocked:
                raise
            except UpstreamError as e:
                errors.append(e)
                continue
            ok += 1
            for n in names:
                titles.setdefault(slugify(n), clean_title(n))
        if not ok and errors:
            raise errors[0]
        return [SourceMovie(slug, title) for slug, title in titles.items()]

    # -- showtimes ----------------------------------------------------------
    async def _day(self, theatre: dict, date: str):
        """Shows for one theatre/date. None = date not on sale yet."""
        key = (theatre["id"], date)
        hit = self._sessions.get(key)
        if hit is not None:
            return hit if hit != "closed" else None
        city = next((c for c in await self._ncr_cities() if c["name"] == theatre["city"]), None)
        lat = str(theatre.get("lat") or (city or {}).get("lat") or DELHI[0])
        lng = str(theatre.get("lng") or (city or {}).get("lng") or DELHI[1])
        payload = await self._post(
            "content/csessions",
            {"city": theatre["city"], "cid": theatre["id"], "lat": lat, "lng": lng,
             "dated": date, "qr": "NO", "cineType": "", "cineTypeQR": ""},
            theatre["city"], allow_500=True)
        if not payload or payload.get("status") != 302 or not payload.get("output"):
            self._sessions.set(key, "closed")
            return None
        return self._sessions.set(key, extract_shows(payload["output"], self._variants))

    async def get_shows(self, source_movie_id, wanted: list[Cinema] | None):
        theatres = [t for t in await self._theatre_list()
                    if wanted is None or any(c.score(t["name"], self.name) for c in wanted)]
        if not self._variants:  # film-id -> title map comes from nowshowing
            for city in await self._ncr_cities():
                await self._now_showing(city)

        out, errors, ok = {}, [], 0
        today = today_ist()
        for t in theatres:
            try:
                for n in range(self.max_days):
                    date = (today + timedelta(days=n)).isoformat()
                    shows = await self._day(t, date)
                    if shows is None:
                        break  # later dates cannot be on sale if this one is not
                    mine = [s for s in shows if slugify(s["film"]) == source_movie_id]
                    if mine:
                        times, links = [], {}
                        for s in mine:
                            if s["time"] not in links:
                                times.append(s["time"])
                                links[s["time"]] = s["url"]
                        out.setdefault(t["name"], {})[date] = ShowDay(times, mine[0]["url"], links)
                ok += 1
            except Blocked:
                raise
            except UpstreamError as e:
                errors.append(e)
        if not ok and errors:
            raise errors[0]
        return out

    async def discover_venues(self):
        result: dict[str, list[str]] = {}
        for t in await self._theatre_list():
            result.setdefault(t.get("area") or "Delhi", []).append(t["name"])
        return result
