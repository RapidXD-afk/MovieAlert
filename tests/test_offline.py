"""
Offline tests. Run:  python tests/test_offline.py     (or: pytest tests)

IMPORTANT: the fixtures below are synthetic, shaped like the responses the
open-source reference projects document. They prove this code is internally
consistent; they cannot prove the live sites still respond this way.
"""
import asyncio
import json
import os
import sys
import tempfile
import threading
import types
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "x")

import db  # noqa: E402
from catalog import Catalog  # noqa: E402
from models import Cinema, clean_title, slugify, today_ist  # noqa: E402
from net import Blocked, Http, Resp  # noqa: E402
from providers.bms import BookMyShowProvider, find_variant_codes, parse_explore  # noqa: E402
from providers.district import DistrictProvider  # noqa: E402
from providers.pvr import PvrInoxProvider  # noqa: E402


def D(n=0):
    return (today_ist() + timedelta(days=n)).isoformat()


def DC(n=0):
    return D(n).replace("-", "")


class FakeHttp:
    """Stands in for net.Http; routes by (METHOD, url fragment) -> handler(url, params, json)."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    async def request(self, method, url, *, params=None, headers=None, json=None, ok=(), **kw):
        self.calls.append((method, url, params, json))
        for (m, frag), fn in self.routes:
            if m == method and frag in url:
                return fn(url, params, json)
        raise AssertionError(f"unrouted {method} {url}")

    async def get(self, url, **kw):
        return await self.request("GET", url, **kw)

    async def post(self, url, **kw):
        return await self.request("POST", url, **kw)


def J(obj, status=200):
    return Resp(status, json.dumps(obj))


# --------------------------------------------------------------------------- #
# models
# --------------------------------------------------------------------------- #
def test_models():
    assert clean_title("AVENGERS: DOOMSDAY (HINDI) 3D") == "AVENGERS: DOOMSDAY"
    assert slugify("Avengers: Doomsday [IMAX]") == slugify("AVENGERS DOOMSDAY (English)") == "avengers-doomsday"
    amb = Cinema("a", "Ambience", "Gurugram", ["ambience"])
    assert amb.score("Gurugram Pepsi PVR Ambience") > 0
    assert amb.score("PVR: Ambience Mall, Gurugram") > 0
    assert amb.score("INOX Ardee Mall") == 0
    assert Cinema("s", "S", "Delhi", ["sector 18"]).score("Demo Cinema Sector 18 Noida") > 0
    assert Cinema("s", "S", "Delhi", ["sector 18"]).score("Demo Cinema Sector 180") > 0  # word-prefix, by design
    over = Cinema("o", "O", "Delhi", ["x"], {"bms": ["citywalk"]})
    assert over.score("PVR Citywalk", "bms") > 0 and over.score("PVR Citywalk", "pvr") == 0


# --------------------------------------------------------------------------- #
# net.Http against a local server: block detection + cool-down
# --------------------------------------------------------------------------- #
def test_http_block_cooldown():
    hits = {"n": 0}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            hits["n"] += 1
            code = {"/ok": 200, "/closed": 500, "/block": 403}[self.path]
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b'{"a": 1}')

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    async def go():
        h = Http("t", profiles=("chrome", "safari"), min_interval=0.01, cooldown=60)
        assert (await h.get(base + "/ok")).json() == {"a": 1}
        assert (await h.get(base + "/closed", ok=(500,), retries=0)).status == 500
        try:
            await h.get(base + "/block", retries=1, backoff=0.01)
            raise AssertionError("expected Blocked")
        except Blocked:
            pass
        before = hits["n"]
        try:
            await h.get(base + "/ok")  # inside cool-down: must not even hit the network
            raise AssertionError("expected Blocked during cool-down")
        except Blocked:
            pass
        assert hits["n"] == before
        await h.close()

    asyncio.run(go())
    srv.shutdown()


# --------------------------------------------------------------------------- #
# PVR
# --------------------------------------------------------------------------- #
def pvr_http():
    cities = {"output": {"cities": [
        {"id": 1, "name": "Gurugram", "lat": "28.45", "lng": "77.02"},
        {"id": 2, "name": "Noida", "lat": "28.53", "lng": "77.39"},
        {"id": 3, "name": "Mumbai", "lat": "19.07", "lng": "72.87"},
        {"id": 4, "name": "Delhi-NCR", "lat": "28.61", "lng": "77.20"}]}}
    theatres = {
        "Gurugram": [{"theatreId": "G1", "name": "Gurugram Pepsi PVR Ambience", "latitude": "28.5", "longitude": "77.09"}],
        "Noida": [{"theatreId": "N1", "name": "PVR Logix City Centre, Noida"}],
        "Delhi-NCR": [{"theatreId": "D1", "name": "PVR Select Citywalk, Saket"}],
    }
    now = {"output": {
        "mv": [{"n": "AVENGERS: DOOMSDAY (HINDI)"}, {"n": "Quiet Comedy"}],
        "films": [{"filmId": "F1", "filmName": "AVENGERS: DOOMSDAY (HINDI)"},
                  {"filmId": "F2", "filmName": "AVENGERS: DOOMSDAY (ENGLISH)"}]}}

    def sessions(url, params, body):
        cid, date = body["cid"], body["dated"]
        if cid == "N1" or date == D(2) or (cid == "G1" and date != D(0)):
            return Resp(500, "") if date != D(2) else J({"status": 200, "output": {}})
        return J({"status": 302, "output": {"movieRe": [
            {"filmName": "AVENGERS: DOOMSDAY (HINDI)", "sessions": [
                {"sessionId": f"{cid}{date}1", "movieId": "F1", "showTime": "10:30 AM", "showTimeStamp": 1, "encrypted": f"ENC-{cid}-1"},
                {"sessionId": f"{cid}{date}2", "movieId": "F2", "showTime": "07:15 PM", "showTimeStamp": 2, "encrypted": f"ENC-{cid}-2"},
                {"sessionId": f"{cid}{date}4", "movieId": "F1", "showTime": "09:00 AM", "showTimeStamp": 0, "encrypted": "X", "statusTxt": "Lapsed"}]},
            {"filmName": "Quiet Comedy", "sessions": [
                {"sessionId": f"{cid}{date}3", "movieId": "F9", "showTime": "09:00 PM", "showTimeStamp": 3, "encrypted": "ENC3"}]}]}})

    return FakeHttp([
        (("POST", "content/city"), lambda u, p, b: J(cities)),
        (("POST", "content/cinemas"), lambda u, p, b: J({"output": {"cinemas": theatres.get(b["city"], [])}})),
        (("POST", "content/nowshowing"), lambda u, p, b: J(now)),
        (("POST", "content/csessions"), sessions),
    ])


def test_pvr():
    http = pvr_http()
    p = PvrInoxProvider(http=http)
    movies = asyncio.run(p.list_movies())
    assert {m.id for m in movies} == {"avengers-doomsday", "quiet-comedy"}
    wanted = [Cinema("amb", "Ambience", "Gurugram", ["ambience"]), Cinema("cw", "Citywalk", "Delhi", ["citywalk"])]
    out = asyncio.run(p.get_shows("avengers-doomsday", wanted))
    assert set(out) == {"Gurugram Pepsi PVR Ambience", "PVR Select Citywalk, Saket"}, out.keys()
    amb = out["Gurugram Pepsi PVR Ambience"]
    assert list(amb) == [D(0)]  # G1 closed from tomorrow
    assert amb[D(0)].times == ["10:30 AM", "07:15 PM"]  # lapsed show excluded, two print variants merged
    assert amb[D(0)].time_urls["10:30 AM"].endswith("ENC-G1-1")
    assert list(out["PVR Select Citywalk, Saket"]) == [D(0), D(1)]
    assert not any(c[3] and c[3].get("cid") == "N1" for c in http.calls), "unwanted theatre was queried"
    assert asyncio.run(p.get_shows("quiet-comedy", wanted)) != {}
    assert asyncio.run(p.get_shows("not-a-movie", wanted)) == {}


# --------------------------------------------------------------------------- #
# BookMyShow
# --------------------------------------------------------------------------- #
EXPLORE = f"""<html><script type="application/ld+json">{json.dumps({"itemListElement": [
    {"name": "Avengers: Doomsday",
     "url": "https://in.bookmyshow.com/movies/national-capital-region-ncr/avengers-doomsday/ET00111111"}]})}</script>
<a href="/movies/national-capital-region-ncr/quiet-comedy/ET00222222">x</a>
<a href="/movies/national-capital-region-ncr/quiet-comedy/buytickets/ET00222222/20260101">y</a></html>"""
UPCOMING = '<a href="/national-capital-region-ncr/movies/future-film/ET00333333">z</a>'
MOVIE_PAGE = """<script>window.__INITIAL_STATE__ = {"a": {"formats": [
 {"eventCode": "ET00111111", "language": "Hindi", "dimension": "2D", "eventName": "Avengers: Doomsday"},
 {"eventCode": "ET00111112", "language": "English", "dimension": "3D", "eventName": "Avengers: Doomsday"},
 {"eventCode": "ET00999999", "language": "Hindi", "dimension": "2D", "eventName": "Some Other Film"}]}};</script>"""


def bms_showtimes(venue, times_by_date, dates):
    return {
        "topStickyWidgets": [{"type": "horizontal-block-list", "data": [
            {"id": DC(i), "styleId": "date-disabled" if dis else "date-default"} for i, dis in dates]}],
        "showtimeWidgets": [{"groupList": [{"data": [{
            "type": "venue-card", "additionalData": {"venueCode": "PVFS", "venueName": venue},
            "showtimes": [{"title": t, "additionalData": {"showDateCode": DC(i), "sessionId": f"{i}{t}"}}
                          for i, ts in times_by_date.items() for t in ts]}]}]}],
    }


def bms_http(open_=True):
    def showtimes(url, params, body):
        code, dc = params["eventCode"], params["dateCode"]
        if not open_ or code == "ET00222222":
            return J({"metadata": {"error": {"code": "1a.1b.2001"}}})
        dates = [(0, False), (1, False), (2, True)]  # third date is disabled
        if code == "ET00111111":
            per = {0: ["01:45 PM"], 1: ["10:00 PM"]}
        else:
            per = {0: ["06:00 PM"]}
        if dc:
            idx = next(i for i in range(3) if DC(i) == dc)
            per = {idx: per.get(idx, [])}
        return J(bms_showtimes("PVR: Select Citywalk, Saket", per, dates))

    return FakeHttp([
        (("GET", "upcoming-movies"), lambda u, p, b: Resp(200, UPCOMING)),
        (("GET", "explore/movies-"), lambda u, p, b: Resp(200, EXPLORE)),
        (("GET", "showtimes-by-event"), showtimes),
        (("GET", "/movies/national-capital-region-ncr/"),
         lambda u, p, b: Resp(200, MOVIE_PAGE if "avengers-doomsday" in u else "<html></html>")),
    ])


def test_bms_parsers():
    found = {c: (s, t) for c, s, t in parse_explore(EXPLORE)}
    assert found["ET00111111"] == ("avengers-doomsday", "Avengers: Doomsday")
    assert found["ET00222222"][0] == "quiet-comedy"  # via link fallback, buytickets URL not mistaken for a slug
    assert find_variant_codes(MOCK := MOVIE_PAGE, "ET00111111", "avengers-doomsday") == ["ET00111111", "ET00111112"]


def test_bms():
    p = BookMyShowProvider(http=bms_http())
    movies = {m.title: m.id for m in asyncio.run(p.list_movies())}
    assert movies["Avengers: Doomsday"] == "ET00111111|avengers-doomsday"
    assert "Future Film" in movies  # upcoming page is included
    out = asyncio.run(p.get_shows("ET00111111|avengers-doomsday", [Cinema("cw", "C", "Delhi", ["citywalk"])]))
    day = out["PVR: Select Citywalk, Saket"]
    assert sorted(day) == [D(0), D(1)], day  # disabled third date skipped
    assert day[D(0)].times == ["01:45 PM", "06:00 PM"]  # both language variants merged, sorted
    assert day[D(0)].url.endswith(f"/buytickets/ET00111111/{DC(0)}")
    assert asyncio.run(p.get_shows("ET00222222|quiet-comedy", None)) == {}
    assert asyncio.run(BookMyShowProvider(http=bms_http()).get_shows(
        "ET00111111|avengers-doomsday", [Cinema("x", "X", "Delhi", ["nomatch"])])) == {}


# --------------------------------------------------------------------------- #
# District
# --------------------------------------------------------------------------- #
def district_page(venue):
    ev = [{"@type": "ScreeningEvent", "startDate": f"{D(i)}T19:15:00+05:30",
           "location": {"name": venue}, "offers": {"url": f"https://www.district.in/seat/{i}", "availability": "InStock"}}
          for i in (0, 1)]
    return f'<script type="application/ld+json">{json.dumps({"@graph": ev})}</script>'


def district_http():
    def page(url, params, body):
        if "gurgaon-MV4242" in url:
            return Resp(200, district_page("PVR Ambience, Gurugram"))
        if "-MV" in url:
            return Resp(404, "")
        raise AssertionError(url)

    def v5(url, params, body):
        assert params["city_key"] == "gurgaon", "only cities with tracked cinemas should be queried"
        d = params["date"]
        return J({"pageData": {"nearbyCinemas": [{"cinemaInfo": {"label": "PVR: Ambience Mall Gurugram"}, "sessions": [
            {"sid": "1", "showTime": f"{d}T19:15:00"}, {"sid": "2", "showTime": f"{d}T22:00:00"}]}], "farCinemas": []},
            "meta": {"showDates": [D(0), D(1)]}})

    return FakeHttp([
        (("POST", "pre_home"), lambda u, p, b: J({"location_data": {"city_id": 57, "p_city_key": "new-delhi"}})),
        (("POST", "get_discovery_results"), lambda u, p, b: J({"EDSResponse": {"rails": [{"items": [
            {"ItemDetails": {"MovieData": {"movie_id": 4242, "name": "Avengers: Doomsday"}}},
            {"ItemDetails": {"MovieData": {"movie_id": 777, "name": "Quiet Comedy"}}}]}]}})),
        (("GET", "movies/v5/movie"), v5),  # must precede the page route: its URL contains "/movies/" too
        (("GET", "district.in/movies/"), page),
    ])


def test_district():
    p = DistrictProvider(http=district_http())
    movies = {m.title: m.id for m in asyncio.run(p.list_movies())}
    assert movies["Avengers: Doomsday"] == "4242|avengers-doomsday"
    amb = Cinema("amb", "Ambience", "Gurugram", ["ambience"])
    out = asyncio.run(p.get_shows("4242|avengers-doomsday", [amb]))
    # page and gateway name the cinema differently; both are emitted and merged later by the catalog
    assert set(out) == {"PVR Ambience, Gurugram", "PVR: Ambience Mall Gurugram"}
    assert out["PVR Ambience, Gurugram"][D(0)].time_urls["07:15 PM"].endswith("/seat/0")
    assert out["PVR: Ambience Mall Gurugram"][D(1)].times == ["07:15 PM", "10:00 PM"]
    assert asyncio.run(p.get_shows("777|quiet-comedy", [amb])) == {}


# --------------------------------------------------------------------------- #
# End to end: three real providers (fake HTTP) -> catalog -> bot.poll -> messages
# --------------------------------------------------------------------------- #
def test_end_to_end():
    db.DB_PATH = os.path.join(tempfile.mkdtemp(), "t.db")
    db.init_db()
    import bot

    bms = bms_http(open_=False)  # BookMyShow not open yet
    cinemas = [Cinema("amb", "PVR Ambience, Gurugram", "Gurugram", ["ambience"]),
               Cinema("cw", "PVR Select Citywalk, Saket", "Delhi", ["citywalk"])]
    bot.catalog = Catalog([PvrInoxProvider(http=pvr_http()), BookMyShowProvider(http=bms),
                           DistrictProvider(http=district_http())], cinemas)

    sent = []

    class FakeBot:
        async def send_message(self, uid, text, **kw):
            sent.append(text)

    ctx = types.SimpleNamespace(bot=FakeBot())

    async def go():
        await bot.catalog.refresh(force=True)
        assert "avengers-doomsday" in bot.catalog.movies
        assert set(bot.catalog.movies["avengers-doomsday"].source_ids) == {"pvr", "bms", "district"}
        db.add_subscriptions(1, [("avengers-doomsday", "Avengers: Doomsday", c.id, c.name) for c in cinemas])

        await bot.poll(ctx)
        assert len(sent) == 1, sent
        first = sent[0]
        for needle in ("Tickets are LIVE", "Avengers: Doomsday", "PVR Ambience, Gurugram", "PVR Select Citywalk, Saket",
                       ">PVR INOX</a>", ">District</a>", 'href="https://www.district.in/seat/0"',
                       ">10:30 AM</a>", "ENC-G1-1"):
            assert needle in first, f"missing {needle!r} in:\n{first}"
        assert "BookMyShow" not in first  # not open yet
        assert "🆕" not in first

        await bot.poll(ctx)
        assert len(sent) == 1, "dedup failed: same alert sent twice"

        # BookMyShow opens -> follow-up alert, new source tagged, nothing repeated for old ones
        bms.routes[:] = bms_http(open_=True).routes
        bot.catalog.providers["bms"]._days._d.clear()
        await bot.poll(ctx)
        assert len(sent) == 2, sent
        second = sent[1]
        assert ">BookMyShow</a> 🆕" in second and "PVR Select Citywalk, Saket" in second, second
        assert "PVR Ambience, Gurugram" not in second  # BMS has no Ambience show in the fixture

        await bot.poll(ctx)
        assert len(sent) == 2
        print("\n--- sample alert 1 ---\n" + first + "\n\n--- sample alert 2 ---\n" + second)

    asyncio.run(go())


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)
