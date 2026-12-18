# Delhi NCR Movie Ticket Alert Bot

Telegram bot that tells you the moment tickets go live, with a direct link to book, from
**PVR INOX, BookMyShow and District**. Pick any mix of movies and cinemas.

> **Status:** the Telegram flow, matching, dedup and all three source connectors are built and
> pass an offline test suite. The connectors have **not been run against the live sites** (they
> were written from how open-source projects document those sites). Expect to do a first-run
> shake-down - `/sources` and `python discover.py` exist to make that quick.

## 1. Try it with fake data (2 minutes)
```
pip install -r requirements.txt
cp .env.example .env        # paste your BotFather token
python bot.py
```
In Telegram: `/track`. Mock sources simulate PVR INOX, BookMyShow and District, with PVR live
first, BookMyShow ~90s later (you get a follow-up tagged 🆕) and District never.

## 2. Go live with real sites
1. **Find your cinemas:** `python discover.py --write cinemas.json`
   Asks each site which Delhi NCR venues it lists and drafts the file. **Review it.**
2. **cinemas.json** - each cinema has `match` keywords. A site's venue belongs to a cinema when
   *all* keywords appear in its name (word-prefix match), so "Gurugram Pepsi PVR Ambience",
   "PVR: Ambience Mall" and "PVR Ambience, Gurugram" all map to `["ambience"]`. Use
   `match_by_source` when one site spells a name very differently. If a venue matches two cinemas
   equally it is ignored and a warning is logged, so make the keywords more specific.
3. `.env`: `PROVIDERS=pvr,bms,district` (any subset). Start with one, then add the rest.
4. `python bot.py`, then send `/sources` to the bot: 🟢 working / 🔴 failing + the error.
   Set `ADMIN_CHAT_ID` to be messaged when a source starts failing or recovers.

## Hosting free on Render (+ free Neon Postgres)

Render's free tier has no persistent disk and puts web services to sleep after 15 minutes without
inbound traffic, so this setup needs three free pieces: Render (runs the bot), Neon (keeps the data)
and an uptime monitor (keeps Render awake).

1. **Create `cinemas.json`.** Run `python discover.py --write cinemas.json` on your own computer
   (Indian IP), edit it as described above and commit it. The bot refuses to start without it.
2. **Neon database.** Sign up at neon.com, create a project and copy the connection string
   (the "pooled" one is fine). Nothing else to set up, the bot creates its tables itself.
3. **Push this folder to a GitHub repo.** `.env` is git-ignored, never commit your token.
4. **Render.** New > Blueprint > pick the repo. It reads `render.yaml`. When asked, paste
   `TELEGRAM_BOT_TOKEN`, `DATABASE_URL` and (optionally) `ADMIN_CHAT_ID`.
5. **Keep it awake.** Copy the service URL (`https://<name>.onrender.com`) and add a free monitor at
   uptimerobot.com or cron-job.org that requests `<url>/healthz` **every 5 minutes**. Without this
   the service sleeps and stops checking for tickets. The endpoint answers 503 if the poll loop has
   stalled, so the monitor will also email you when the bot is stuck.
6. Send `/sources` to the bot to see which sites work from Render. Start with `pvr,district`;
   BookMyShow often blocks datacentre IPs. Add `bms` to `PROVIDERS` once you know it works.

Good to know:
* Render gives 750 free instance-hours per month for the whole account; one always-on service uses
  about 744. Do not run other free services next to it.
* Subscriptions and sent-alert markers are cached in memory and only *changes* go to Postgres. That
  lets Neon's compute stay suspended most of the time (its free plan allows 100 compute-hours a
  month, which an always-awake database would exceed).
* Do not run the bot on your laptop with the same token while it is deployed (Telegram allows only
  one poller per token).
* Free-tier limits change. Check render.com/pricing and neon.com/docs/introduction/plans.

## How each source works
| Source | Movie list | Showtimes | Notes |
|---|---|---|---|
| **PVR INOX** | `content/nowshowing` per NCR city | `content/csessions`: all films at one theatre for one date, ~5 days on sale; "not on sale" = HTTP 500 | Plain JSON API, blank Bearer header. Per-show deep links. Easiest of the three. |
| **BookMyShow** | `/explore/movies-…` and `/explore/upcoming-movies-…` pages (upcoming films appear **before** booking opens) | `showtimes-by-event` JSON, region `NCR`: every venue in one call; language/format versions are separate event codes | Behind Cloudflare: uses browser TLS fingerprints (curl_cffi), rotates on 403/429. **May block cloud IPs** - run from home or set `BMS_PROXY`. |
| **District** | `movies_home` discovery rails | Movie page `ScreeningEvent` data (all open dates + per-show links in one request) plus the per-date gateway JSON for fuller session lists | Per city (new-delhi, noida, gurgaon, ghaziabad, faridabad); only cities with your tracked cinemas are queried. |

Safety behaviours: a failed or blocked request is **never** treated as "tickets not open" (it
raises, nothing is marked sent, it is retried next cycle); after a 403/429 that site is left alone
for `BLOCK_COOLDOWN` seconds; calls are paced; results are cached briefly so many users tracking
the same movie cost one request, not many; one broken site never stops the others.

## Using the bot
- `/track` - pick movies (many allowed) -> areas -> cinemas (many allowed). Every movie x cinema
  combination is tracked. "⭐ Add cinemas I already track" reuses your usual halls.
- `/mytracks` - tap a movie to drop single cinemas or the whole movie.
- `/sources` - which ticket sites are currently working.
- Alert = one message per movie per check, grouped by cinema and date, each source a link, each
  showtime a link to that show where the site gives one. If a show later appears on another site
  you get a follow-up with the new source marked 🆕.

## Known limits
- Movies are matched across sites by title; language/format versions are merged under one title.
- A film only becomes trackable once at least one source lists it.
- District's page lists a subset of sessions per cinema; the gateway call fills in more, but the
  times shown can still be incomplete. The alert means "bookable", not "complete schedule".
- These are unofficial, undocumented endpoints: they can change or block you without notice, and
  the sites' terms of use may restrict automated access. Keep polling gentle (default 5 min).
- Host on a small VPS/Railway/Fly (not a laptop). If BookMyShow blocks the host, use a proxy.

## Tests
`python tests/test_offline.py` - parsers, venue matching, block cool-down (against a local
server), each provider against fixtures, and the full three-source alert flow incl. dedup and the
🆕 follow-up. Fixtures are synthetic, so passing proves internal consistency, not live behaviour.

## Credits
Approaches learned from open-source projects (code here is written fresh): `karanb192/pvr-inox-radar`
and `syedxx28-lgtm/pvr-inox-mcp` (MIT) for PVR; `Chaitanya-Keyal/bms-ticket-monitor` and
`AyushRajSinghParihar/seatfinder` (MIT) for BookMyShow; `Sj0605-DataSci/district-skills` (MIT) and
seatfinder for District.
