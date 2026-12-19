import asyncio
import html
import logging
import os
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date as _date

from dotenv import load_dotenv
from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Markup
from telegram import LinkPreviewOptions, Update
from telegram.error import BadRequest, Forbidden
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

import db
from catalog import AREAS, build_catalog
from models import ShowDay, show_is_past

load_dotenv()
logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("movie-bot")

log.info("bot.py loading...")
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "300"))
MAX_SUBS_PER_USER = int(os.getenv("MAX_SUBS_PER_USER", "100"))
# Also alert when showtimes are ADDED to a date you were already told about (set to 0 to turn off).
NEW_SHOW_ALERTS = os.getenv("ALERT_NEW_SHOWS", "1").strip() != "0"
PAGE_SIZE = 8
catalog = build_catalog()
log.info("Loaded %d cinemas; sources: %s", len(catalog.cinemas), ", ".join(catalog.providers))

SESSION_CALLBACKS = ("mt:", "mp:", "mnext", "a:", "c:", "all", "areas", "usual", "mback", "done")


# ----------------------------- helpers ------------------------------------- #
def esc(s):
    return html.escape(str(s))


def pretty_date(iso: str) -> str:
    d = _date.fromisoformat(iso)
    return f"{d.strftime('%a')}, {d.day} {d.strftime('%b')}"


def time_groups(sd) -> list[tuple[str, str]]:
    """Showtimes grouped by format -> [(format label, times as HTML)].

    The label is '' when the day is one plain list (all 2D, or the format is unknown). Each time links
    straight to that show when the source gives a deep link."""
    def one(t):
        return f'<a href="{esc(sd.time_urls[t])}">{esc(t)}</a>' if t in sd.time_urls else esc(t)

    formats = getattr(sd, "formats", None) or {}
    groups: dict[str, list[str]] = {}
    for t in sd.times:
        groups.setdefault(formats.get(t, ""), []).append(t)
    plain = ("", "2D")
    if len(groups) == 1 and next(iter(groups)).strip().upper() in plain:
        return [("", ", ".join(one(t) for t in sd.times))]
    order = {label: i for i, label in enumerate(groups)}
    return [(label or "Standard", ", ".join(one(t) for t in groups[label]))
            for label in sorted(groups, key=lambda l: (l.strip().upper() not in plain, order[l]))]


def source_lines(label: str, tag: str, sd) -> list[str]:
    """Two lines for one source on one date: its (linked) name, then the showtimes, one format per line."""
    rows = [f"<b>{esc(fmt)}</b>: {times}" if fmt else times for fmt, times in time_groups(sd)]
    return [f'▸ <a href="{esc(sd.url)}">{esc(label)}</a>{tag}', "<blockquote>" + "\n".join(rows) + "</blockquote>"]


def times_html(sd) -> str:
    """The same grouping on a single line (used where space is tight)."""
    return " · ".join(f"<b>{esc(label)}</b>: {times}" if label else times for label, times in time_groups(sd))


async def safe_edit(query, text, markup=None):
    try:
        await query.edit_message_text(text, reply_markup=markup, parse_mode="HTML")
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# ----------------------------- commands ------------------------------------ #
async def rawsession(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner-only: show one raw District session, to check which field carries the show format."""
    admin = os.getenv("ADMIN_CHAT_ID", "").strip()
    if not admin or str(update.effective_user.id) != admin:
        return
    provider = catalog.providers.get("district")
    subs = db.user_subscriptions(update.effective_user.id)
    movie = catalog.movies.get(subs[0]["movie_id"]) if subs else None
    ids = movie.source_ids.get("district") if movie else None
    if not provider or not ids:
        await update.message.reply_text("Track a movie that District lists first (/track), "
                                        "and make sure 'district' is in PROVIDERS.")
        return
    cinema = catalog.cinemas.get(subs[0]["cinema_id"])
    try:
        text = await provider.debug_sample(ids[0], cinema.area if cinema else "Delhi")
    except Exception as e:  # noqa: BLE001
        text = f"Failed: {e!r}"
    await update.message.reply_text(f"<pre>{esc(text[:3500])}</pre>", parse_mode="HTML")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🎬 <b>Movie Ticket Alerts - Delhi NCR</b>\n\n"
        "I'll message you the moment tickets go live, with a direct link to book.\n\n"
        "Pick <b>one or many movies</b> and <b>one or many cinemas</b> in a single go - "
        "I'll track every combination.\n\n"
        "/track - add movies + cinemas to track\n"
        "/mytracks - view, edit or remove your alerts\n"
        "/sources - check which ticket sites are working\n"
        "/help - show this again",
        parse_mode="HTML",
    )


async def sources(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("<b>Ticket sources</b>\n" + "\n".join(esc(l) for l in catalog.status_lines()),
                                    parse_mode="HTML")


async def track(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        await catalog.refresh()
    except Exception:
        log.exception("catalog refresh failed")
        await update.message.reply_text("Couldn't fetch the movie list right now. Try again in a bit.")
        return
    context.user_data.clear()
    context.user_data.update(movies_sel=set(), cinemas_sel=set(), page=0)
    text, markup = movies_view(context)
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")


async def mytracks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = mytracks_view(update.effective_user.id)
    await update.message.reply_text(text, reply_markup=markup, parse_mode="HTML")


# ----------------------------- views --------------------------------------- #
def movies_view(context):
    ud = context.user_data
    movies = sorted(catalog.movies.values(), key=lambda m: m.title.lower())
    pages = max(1, -(-len(movies) // PAGE_SIZE))
    page = min(ud.get("page", 0), pages - 1)
    sel = ud["movies_sel"]
    rows = [
        [Btn(("✅ " if m.id in sel else "⬜ ") + m.title[:50], callback_data=f"mt:{m.id}")]
        for m in movies[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    ]
    nav = []
    if page > 0:
        nav.append(Btn("⬅ Prev", callback_data=f"mp:{page - 1}"))
    if page < pages - 1:
        nav.append(Btn("Next ➡", callback_data=f"mp:{page + 1}"))
    if nav:
        rows.append(nav)
    if sel:
        n = len(sel)
        rows.append([Btn(f"Continue → pick cinemas ({n} movie{'s' if n != 1 else ''})", callback_data="mnext")])
    text = "🎬 <b>Which movies?</b>\nTap to select one or more."
    if pages > 1:
        text += f"  (page {page + 1}/{pages})"
    return text, Markup(rows)


def areas_view(context, user_id):
    ud = context.user_data
    titles = [catalog.movies[m].title for m in ud["movies_sel"] if m in catalog.movies]
    cin_sel = ud["cinemas_sel"]
    rows = []
    for area in AREAS:
        total = sum(1 for c in catalog.cinemas.values() if c.area == area)
        if not total:
            continue
        n = sum(1 for cid in cin_sel if catalog.cinemas[cid].area == area)
        rows.append([Btn(f"{area} ({n} selected)" if n else area, callback_data=f"a:{area}")])
    usual = (db.user_cinema_ids(user_id) & set(catalog.cinemas)) - cin_sel
    if usual:
        rows.append([Btn(f"⭐ Add cinemas I already track ({len(usual)})", callback_data="usual")])
    rows.append([Btn("⬅ Change movies", callback_data="mback")])
    if cin_sel:
        m, c = len(titles), len(cin_sel)
        rows.append([Btn(f"✅ Done - {m} movie(s) × {c} cinema(s)", callback_data="done")])
    text = (
        "🎬 <b>Tracking:</b> " + ", ".join(esc(t) for t in titles)
        + "\n\n📍 Now pick cinemas - choose an area, tap cinemas to toggle. You can mix areas."
    )
    return text, Markup(rows)


def cinemas_view(context):
    area, sel = context.user_data["area"], context.user_data["cinemas_sel"]
    in_area = [c for c in catalog.cinemas.values() if c.area == area]
    rows = [
        [Btn(("✅ " if c.id in sel else "⬜ ") + c.name[:50], callback_data=f"c:{c.id}")]
        for c in in_area
    ]
    rows.append([Btn(f"Select / clear all in {area}", callback_data="all")])
    rows.append([Btn("⬅ Back to areas", callback_data="areas")])
    return f"📍 <b>{esc(area)}</b> - tap cinemas to toggle", Markup(rows)


def mytracks_view(user_id):
    subs = db.user_subscriptions(user_id)
    if not subs:
        return "You're not tracking anything yet. Use /track to start.", None
    grouped = {}
    for s in subs:
        grouped.setdefault(s["movie_id"], (s["movie_title"], []))[1].append(s)
    lines = ["<b>Your alerts</b>\n"]
    rows = []
    for movie_id, (title, items) in grouped.items():
        n = len(items)
        lines.append(f"🎬 {esc(title)} - {n} cinema{'s' if n != 1 else ''}")
        rows.append([Btn(f"🎬 {title[:40]} ({n})", callback_data=f"tm:{movie_id}")])
    lines.append("\nTap a movie to edit its cinemas.")
    return "\n".join(lines), Markup(rows)


def movie_detail_view(user_id, movie_id):
    items = [s for s in db.user_subscriptions(user_id) if s["movie_id"] == movie_id]
    if not items:
        return mytracks_view(user_id)
    rows = [
        [Btn(f"❌ {s['cinema_name'][:45]}", callback_data=f"rm:{s['id']}:{movie_id}")]
        for s in items
    ]
    rows.append([Btn("🗑 Stop tracking this movie", callback_data=f"rmm:{movie_id}")])
    rows.append([Btn("⬅ Back", callback_data="mine")])
    return (
        f"🎬 <b>{esc(items[0]['movie_title'])}</b>\nTap a cinema to stop tracking it there:",
        Markup(rows),
    )


# ----------------------------- callbacks ----------------------------------- #
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data, ud, uid = query.data, context.user_data, update.effective_user.id

    if data.startswith(SESSION_CALLBACKS) and ("movies_sel" not in ud or not catalog.movies):
        return await safe_edit(query, "Session expired - send /track to start again.")

    # ---- track flow ----
    if data.startswith("mt:"):
        ud["movies_sel"] ^= {data[3:]}
        await safe_edit(query, *movies_view(context))
    elif data.startswith("mp:"):
        ud["page"] = int(data[3:])
        await safe_edit(query, *movies_view(context))
    elif data == "mnext":
        await safe_edit(query, *areas_view(context, uid))
    elif data == "mback":
        await safe_edit(query, *movies_view(context))
    elif data.startswith("a:"):
        ud["area"] = data[2:]
        await safe_edit(query, *cinemas_view(context))
    elif data.startswith("c:"):
        if "area" not in ud:
            return await safe_edit(query, *areas_view(context, uid))
        ud["cinemas_sel"] ^= {data[2:]}
        await safe_edit(query, *cinemas_view(context))
    elif data == "all":
        ids = {c.id for c in catalog.cinemas.values() if c.area == ud.get("area")}
        if ids <= ud["cinemas_sel"]:
            ud["cinemas_sel"] -= ids  # everything already selected -> clear the area
        else:
            ud["cinemas_sel"] |= ids
        await safe_edit(query, *cinemas_view(context))
    elif data == "areas":
        await safe_edit(query, *areas_view(context, uid))
    elif data == "usual":
        ud["cinemas_sel"] |= db.user_cinema_ids(uid) & set(catalog.cinemas)
        await safe_edit(query, *areas_view(context, uid))
    elif data == "done":
        movies = [catalog.movies[m] for m in ud["movies_sel"] if m in catalog.movies]
        cinemas = [catalog.cinemas[c] for c in ud["cinemas_sel"] if c in catalog.cinemas]
        if not movies or not cinemas:
            return await safe_edit(query, "Pick at least one movie and one cinema. Send /track to retry.")
        combos = [(m.id, m.title, c.id, c.name) for m in movies for c in cinemas]
        if db.count_subscriptions(uid) + len(combos) > MAX_SUBS_PER_USER:
            return await safe_edit(
                query,
                f"That would go over the limit of {MAX_SUBS_PER_USER} alerts per person. "
                "Remove some in /mytracks or pick fewer.",
            )
        added = db.add_subscriptions(uid, combos)
        text = (
            f"✅ <b>Tracking {len(movies)} movie(s) × {len(cinemas)} cinema(s)</b>\n\n"
            "🎬 " + "\n🎬 ".join(esc(m.title) for m in movies)
            + "\n\n📍 " + "\n📍 ".join(esc(c.name) for c in sorted(cinemas, key=lambda c: c.name))
            + f"\n\n{added} new alert(s) added"
            + (f" ({len(combos) - added} already existed)" if added < len(combos) else "")
            + ".\nI'll message you when tickets go live. /mytracks to manage."
        )
        await safe_edit(query, text)
        ud.clear()

    # ---- manage flow ----
    elif data == "mine":
        await safe_edit(query, *mytracks_view(uid))
    elif data.startswith("tm:"):
        await safe_edit(query, *movie_detail_view(uid, data[3:]))
    elif data.startswith("rm:"):
        _, sub_id, movie_id = data.split(":", 2)
        db.remove_subscription(int(sub_id), uid)
        await safe_edit(query, *movie_detail_view(uid, movie_id))
    elif data.startswith("rmm:"):
        db.remove_movie(uid, data[4:])
        await safe_edit(query, *mytracks_view(uid))


# ----------------------------- alerts -------------------------------------- #
DIVIDER = "━" * 14


async def send_blocks(context, uid, movie, blocks, added=False):
    """blocks: [(html_text, [(cinema_id, date, source, times), ...])]; splits to fit Telegram's 4096 limit.
    added=True is the "new showtimes on a date you were already alerted for" variant."""
    title = "🆕 <b>New shows added!</b>" if added else "🎟 <b>Tickets are LIVE!</b>"
    header = f"{title}\n🎬 <b>{esc(movie.title)}</b>\n\n"
    chunks, cur, size = [], [], len(header)
    for text, keys in blocks:
        if cur and size + len(text) + 2 > 3800:
            chunks.append(cur)
            cur, size = [], len(header)
        cur.append((text, keys))
        size += len(text) + 2
    if cur:
        chunks.append(cur)

    for chunk in chunks:
        msg = header + "\n\n".join(t for t, _ in chunk)
        try:
            await context.bot.send_message(
                uid, msg, parse_mode="HTML",
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
        except Forbidden:  # user blocked the bot
            db.remove_user(uid)
            return
        except Exception:
            log.exception("send failed to %s", uid)
            return  # not marked as notified -> retried next cycle
        for _, keys in chunk:
            for cid, d, src, times in keys:
                db.mark_notified(uid, movie.id, cid, d, src, times)


async def poll(context: ContextTypes.DEFAULT_TYPE):
    global last_poll
    last_poll = time.time()
    try:
        await catalog.refresh(force=True)
    except Exception:
        log.exception("catalog refresh failed (using cached list)")

    by_movie = defaultdict(list)
    for s in db.all_subscriptions():
        by_movie[s["movie_id"]].append(s)

    for movie_id, subs in by_movie.items():
        movie = catalog.movies.get(movie_id)
        if not movie:
            continue  # not listed by any source (yet)
        cinema_ids = sorted({s["cinema_id"] for s in subs})
        try:
            live = await catalog.get_live(movie_id, cinema_ids)
        except Exception:
            log.exception("get_live failed for %s", movie_id)
            continue

        cinemas_by_user = defaultdict(list)
        for s in subs:
            cinemas_by_user[s["user_id"]].append(s["cinema_id"])

        for uid, cids in cinemas_by_user.items():
            live_blocks, added_blocks = [], []
            for cid in cids:
                cinema = catalog.cinemas.get(cid)
                if not cinema:
                    continue
                head = f"{DIVIDER}\n📍 <b>{esc(cinema.name.upper())}</b>\n{DIVIDER}\n"
                live_lines, live_keys, add_lines, add_keys = [], [], [], []
                for d, by_src in sorted(live.get(cid, {}).items()):
                    fresh = [src for src in by_src if not db.was_notified(uid, movie_id, cid, d, src)]
                    if fresh:
                        # a date (or a whole source) opens for the first time: full listing
                        partial = len(fresh) < len(by_src)  # some sources were already alerted
                        if live_lines:
                            live_lines.append("")
                        live_lines.append(f"📅 <b>{pretty_date(d)}</b>")
                        for src, sd in by_src.items():
                            tag = " 🆕" if partial and src in fresh else ""
                            live_lines += source_lines(catalog.providers[src].label, tag, sd)
                            live_keys.append((cid, d, src, list(sd.times)))
                        continue
                    if not NEW_SHOW_ALERTS:
                        continue
                    # date already alerted: only tell about showtimes added since
                    day_lines = []
                    for src, sd in by_src.items():
                        seen = db.seen_times(uid, movie_id, cid, d, src)
                        if seen is None:  # saved by an older version: adopt what is listed now, silently
                            db.mark_notified(uid, movie_id, cid, d, src, sd.times)
                            continue
                        new = [t for t in sd.times if t not in seen]
                        upcoming = [t for t in new if not show_is_past(d, t)]
                        if new and not upcoming:  # only shows that already started: just remember them
                            db.mark_notified(uid, movie_id, cid, d, src, new)
                        if not upcoming:
                            continue
                        only_new = ShowDay(upcoming, sd.url,
                                           {t: u for t, u in sd.time_urls.items() if t in upcoming},
                                           {t: f for t, f in sd.formats.items() if t in upcoming})
                        day_lines += source_lines(catalog.providers[src].label, "", only_new)
                        add_keys.append((cid, d, src, new))
                    if day_lines:
                        if add_lines:
                            add_lines.append("")
                        add_lines.append(f"📅 <b>{pretty_date(d)}</b>")
                        add_lines += day_lines
                if live_lines:
                    live_blocks.append((head + "\n".join(live_lines), live_keys))
                if add_lines:
                    added_blocks.append((head + "\n".join(add_lines), add_keys))
            if live_blocks:
                await send_blocks(context, uid, movie, live_blocks)
            if added_blocks:
                await send_blocks(context, uid, movie, added_blocks, added=True)
        await asyncio.sleep(1)  # be gentle between upstream requests
    await notify_admin(context)


async def notify_admin(context: ContextTypes.DEFAULT_TYPE):
    """Tell the bot owner when a source starts failing / recovers (set ADMIN_CHAT_ID)."""
    admin = os.getenv("ADMIN_CHAT_ID")
    if not admin:
        return
    for name, h in catalog.health.items():
        label = catalog.providers[name].label
        msg = None
        if h["ok"] is False and h["fails"] >= 3 and not h["alerted"]:
            h["alerted"], msg = True, f"⚠️ {label} has failed {h['fails']} checks in a row:\n{h['error']}"
        elif h["ok"] and h["alerted"]:
            h["alerted"], msg = False, f"✅ {label} is working again"
        if msg:
            try:
                await context.bot.send_message(int(admin), msg)
            except Exception:  # noqa: BLE001
                log.exception("admin notify failed")


# ------------------------- health endpoint (Render) ------------------------- #
# Render's free *web service* must listen on $PORT and goes to sleep after 15 min without
# inbound HTTP traffic. Point a free uptime monitor (UptimeRobot / cron-job.org) at /healthz
# every ~5 minutes: that keeps the bot awake, and it will email you if the poll loop stalls
# (the endpoint answers 503 when no poll has started for a long time).
last_poll = time.time()
STALE_AFTER = max(900, POLL_SECONDS * 4)


class Health(BaseHTTPRequestHandler):
    def _reply(self, head_only=False):
        age = int(time.time() - last_poll)
        ok = age < STALE_AFTER
        body = (f"ok, last poll {age}s ago" if ok else f"STALE, last poll {age}s ago").encode()
        self.send_response(200 if ok else 503)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def do_GET(self):
        self._reply()

    def do_HEAD(self):
        self._reply(head_only=True)

    def log_message(self, *args):  # keep the logs clean
        pass


def start_health_server():
    port = os.getenv("PORT")
    if not port:
        return
    server = ThreadingHTTPServer(("0.0.0.0", int(port)), Health)
    threading.Thread(target=server.serve_forever, daemon=True, name="health").start()
    log.info("Health endpoint listening on :%s (/healthz)", port)


async def self_ping(context: ContextTypes.DEFAULT_TYPE):
    """Extra keep-alive while awake. It cannot wake a sleeping service, so you still need the
    external monitor; this only covers gaps between the monitor's pings."""
    import httpx  # already installed as a python-telegram-bot dependency

    try:
        async with httpx.AsyncClient(timeout=20) as client:
            await client.get(os.environ["RENDER_EXTERNAL_URL"] + "/healthz")
    except Exception:  # noqa: BLE001
        log.warning("self-ping failed", exc_info=True)


# ----------------------------- main ---------------------------------------- #
def main():
    log.info("Starting up")
    start_health_server()  # first, so Render sees an open port even if a later step is slow
    log.info("Connecting to the database...")
    try:
        db.init_db()
    except Exception:
        log.exception("Could not use the database. Check DATABASE_URL in Render > Environment "
                      "(it must be the full string copied with Neon's Copy button).")
        raise SystemExit(1)
    app = Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).build()
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("track", track))
    app.add_handler(CommandHandler("mytracks", mytracks))
    app.add_handler(CommandHandler("sources", sources))
    app.add_handler(CommandHandler("rawsession", rawsession))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.job_queue.run_repeating(poll, interval=POLL_SECONDS, first=10)
    if os.getenv("RENDER_EXTERNAL_URL"):
        app.job_queue.run_repeating(self_ping, interval=600, first=120)
    log.info("Bot running, polling every %ss", POLL_SECONDS)
    app.run_polling()


if __name__ == "__main__":
    main()
