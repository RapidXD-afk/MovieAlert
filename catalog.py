"""Merges all providers into one list of movies/cinemas and queries them together."""
import asyncio
import json
import logging
import os
import time

from models import AREAS, Cinema, Movie, ShowDay, merge_formats, slugify, sort_times
from providers.base import Provider

log = logging.getLogger("catalog")

__all__ = ["AREAS", "Catalog", "load_cinemas", "build_catalog"]


class Catalog:
    def __init__(self, providers: list[Provider], cinemas: list[Cinema], ttl: int = 600):
        self.providers = {p.name: p for p in providers}
        self.cinemas = {c.id: c for c in cinemas}
        self.movies: dict[str, Movie] = {}
        self.ttl = ttl
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()
        self._warned: set = set()
        # per-source health, shown by /sources and used for admin alerts
        self.health = {p.name: {"ok": None, "fails": 0, "error": "", "since": time.time(),
                                "alerted": False} for p in providers}

    # -- health -------------------------------------------------------------
    def _record(self, pname: str, error: Exception | None = None):
        h = self.health[pname]
        if error is None:
            if h["ok"] is False:
                h["since"] = time.time()
            h.update(ok=True, fails=0, error="")
        else:
            if h["ok"] is not False:
                h["since"] = time.time()
            h.update(ok=False, fails=h["fails"] + 1, error=str(error)[:200])

    # -- venue -> cinema ----------------------------------------------------
    def resolve(self, venue_name: str, source: str) -> str | None:
        """Most specific configured cinema whose keywords match this venue name."""
        best, best_score, tie = None, 0, False
        for c in self.cinemas.values():
            s = c.score(venue_name, source)
            if s > best_score:
                best, best_score, tie = c.id, s, False
            elif s and s == best_score:
                tie = True
        if tie:
            if (source, venue_name) not in self._warned:
                self._warned.add((source, venue_name))
                log.warning("venue %r (%s) matches several cinemas equally; ignoring it. "
                            "Make the 'match' keywords in cinemas.json more specific.", venue_name, source)
            return None
        return best

    # -- movies -------------------------------------------------------------
    async def refresh(self, force: bool = False):
        async with self._lock:
            if not force and self.movies and time.time() - self._loaded_at < self.ttl:
                return
            plist = list(self.providers.values())
            results = await asyncio.gather(*(p.list_movies() for p in plist), return_exceptions=True)
            merged: dict[str, Movie] = {}
            for p, res in zip(plist, results):
                if isinstance(res, Exception):
                    log.warning("%s.list_movies failed: %r", p.name, res)
                    self._record(p.name, res)
                    continue
                self._record(p.name)
                for m in res:
                    slug = slugify(m.title)
                    movie = merged.setdefault(slug, Movie(slug, m.title))
                    if movie.title.isupper() and not m.title.isupper():
                        movie.title = m.title  # PVR shouts in capitals; prefer a nicely cased title
                    ids = movie.source_ids.setdefault(p.name, [])
                    if m.id not in ids:
                        ids.append(m.id)
            if merged:
                self.movies = merged
                self._loaded_at = time.time()
            elif not self.movies:
                raise RuntimeError("No source returned a movie list")

    # -- live shows ---------------------------------------------------------
    async def _provider_live(self, pname: str, ids: list[str], wanted: list[Cinema]):
        provider = self.providers[pname]
        merged: dict[str, dict[str, ShowDay]] = {}
        for sid in ids:
            for venue, days in (await provider.get_shows(sid, wanted)).items():
                slot = merged.setdefault(venue, {})
                for d, sd in days.items():
                    if d in slot:
                        slot[d].times = sort_times(slot[d].times + sd.times)
                        for t, u in sd.time_urls.items():
                            slot[d].time_urls.setdefault(t, u)
                        merge_formats(slot[d].formats, sd.formats)
                    else:
                        slot[d] = sd
        return merged

    async def get_live(self, movie_id: str, cinema_ids: list[str]):
        """-> {cinema_id: {date: {provider_name: ShowDay}}} for everything bookable now."""
        movie = self.movies.get(movie_id)
        if not movie:
            return {}
        wanted = [self.cinemas[c] for c in cinema_ids if c in self.cinemas]
        wanted_ids = {c.id for c in wanted}
        names = list(movie.source_ids)
        results = await asyncio.gather(
            *(self._provider_live(n, movie.source_ids[n], wanted) for n in names),
            return_exceptions=True)

        out: dict = {}
        for pname, res in zip(names, results):
            if isinstance(res, Exception):
                # one broken site must not stop alerts from the others, and a failure is
                # never treated as "tickets not open"
                log.warning("%s get_shows failed for %s: %r", pname, movie_id, res)
                self._record(pname, res)
                continue
            self._record(pname)
            for venue, days in res.items():
                cid = self.resolve(venue, pname)
                if cid not in wanted_ids:
                    continue
                for d, sd in days.items():
                    if not sd.times:
                        continue
                    slot = out.setdefault(cid, {}).setdefault(d, {})
                    if pname in slot:
                        slot[pname].times = sort_times(slot[pname].times + sd.times)
                        for t, u in sd.time_urls.items():
                            slot[pname].time_urls.setdefault(t, u)
                        merge_formats(slot[pname].formats, sd.formats)
                    else:
                        slot[pname] = ShowDay(list(sd.times), sd.url, dict(sd.time_urls), dict(sd.formats))
        return out

    def status_lines(self) -> list[str]:
        lines = []
        for name, p in self.providers.items():
            h = self.health[name]
            if h["ok"] is None:
                lines.append(f"⚪ {p.label}: not checked yet")
            elif h["ok"]:
                lines.append(f"🟢 {p.label}: working")
            else:
                lines.append(f"🔴 {p.label}: failing ({h['fails']}x) - {h['error']}")
        return lines


def load_cinemas(path: str) -> list[Cinema]:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    cinemas = []
    for r in raw:
        if r["area"] not in AREAS:
            raise ValueError(f"{r['id']}: area must be one of {AREAS}")
        if not r.get("match"):
            raise ValueError(f"{r['id']}: needs a non-empty 'match' list of keywords")
        cinemas.append(Cinema(r["id"], r["name"], r["area"], r["match"], r.get("match_by_source", {})))
    return cinemas


def build_catalog() -> Catalog:
    from providers import REGISTRY

    names = [n.strip() for n in os.getenv("PROVIDERS", "mock").split(",") if n.strip()]
    if names == ["mock"]:
        from providers.mock import MOCK_CINEMAS, mock_providers
        return Catalog(mock_providers(), MOCK_CINEMAS)
    unknown = [n for n in names if n not in REGISTRY]
    if unknown:
        raise SystemExit(f"Unknown PROVIDERS {unknown}; choose from {list(REGISTRY)} or 'mock'")
    path = os.getenv("CINEMAS_FILE", "cinemas.json")
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found. Run `python discover.py --write {path}` to draft one, "
                         "then edit it (see README).")
    return Catalog([REGISTRY[n]() for n in names], load_cinemas(path))
