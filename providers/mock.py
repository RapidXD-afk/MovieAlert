"""
Fake sources so you can try the whole flow without touching a real site.

Each source names the same hall differently (like the real sites do), which
exercises the venue-name matching:
  PVR INOX:   "PVR Demo Cinema Saket"
  BookMyShow: "Demo Cinema Saket: Delhi"
  District:   "Demo Cinema Saket, Delhi"

  Demo Blockbuster: live on PVR INOX at start, BookMyShow after ~90s, never on District
  Demo Thriller:    opens on all three after 45-60s, Noida + Gurugram cinemas only
  Demo Comedy:      never goes live
"""
import time
from datetime import timedelta

from models import Cinema, ShowDay, SourceMovie, today_ist

from .base import Provider

_HALLS = [  # (name, area, keywords)
    ("Demo Cinema Saket", "Delhi", ["saket"]),
    ("Demo Cinema Vasant Kunj", "Delhi", ["vasant"]),
    ("Demo Cinema Rajouri Garden", "Delhi", ["rajouri"]),
    ("Demo Cinema Sector 18", "Noida", ["sector 18"]),
    ("Demo Cinema Noida Extension", "Noida", ["extension"]),
    ("Demo Cinema Cyber Hub", "Gurugram", ["cyber"]),
    ("Demo Cinema Sector 29", "Gurugram", ["sector 29"]),
    ("Demo Cinema Indirapuram", "Ghaziabad", ["indirapuram"]),
    ("Demo Cinema Faridabad Mall", "Faridabad", ["faridabad"]),
]
MOCK_CINEMAS = [Cinema(f"mock-{i}", n, a, kw) for i, (n, a, kw) in enumerate(_HALLS, 1)]

_VENUE_FMT = {
    "pvr": "PVR {name}",
    "bms": "{name}: {area}",
    "district": "{name}, {area}",
}
_SCHEDULE = {
    "blockbuster": {"title": "Demo Blockbuster", "open": {"pvr": 0, "bms": 90, "district": None}},
    "thriller": {"title": "Demo Thriller", "open": {"pvr": 45, "bms": 45, "district": 60},
                 "areas": {"Noida", "Gurugram"}},
    "comedy": {"title": "Demo Comedy", "open": {}},
}
_TIMES = {
    "pvr": ["10:30 AM", "01:45 PM", "07:15 PM"],
    "bms": ["01:45 PM", "10:00 PM"],
    "district": ["07:15 PM"],
}


class MockProvider(Provider):
    _START = time.time()

    def __init__(self, name: str, label: str):
        self.name, self.label = name, label

    async def list_movies(self):
        return [SourceMovie(f"{self.name}:{k}", v["title"]) for k, v in _SCHEDULE.items()]

    async def get_shows(self, source_movie_id, wanted):
        key = source_movie_id.split(":", 1)[1]
        cfg = _SCHEDULE[key]
        opens_after = cfg["open"].get(self.name)
        if opens_after is None or time.time() - self._START < opens_after:
            return {}
        out = {}
        for hall in MOCK_CINEMAS:
            if "areas" in cfg and hall.area not in cfg["areas"]:
                continue
            venue = _VENUE_FMT[self.name].format(name=hall.name, area=hall.area)
            if wanted is not None and not any(w.score(venue, self.name) for w in wanted):
                continue
            out[venue] = {
                (today_ist() + timedelta(days=n)).isoformat(): ShowDay(
                    list(_TIMES[self.name]),
                    # placeholder links: real providers return real booking URLs
                    f"https://example.com/{self.name}/{key}/{hall.id}",
                    {_TIMES[self.name][0]: f"https://example.com/{self.name}/{key}/{hall.id}/first-show"},
                )
                for n in (0, 1)
            }
        return out

    async def discover_venues(self):
        return {"Mock": [_VENUE_FMT[self.name].format(name=h.name, area=h.area) for h in MOCK_CINEMAS]}


def mock_providers():
    return [MockProvider("pvr", "PVR INOX"), MockProvider("bms", "BookMyShow"),
            MockProvider("district", "District")]
