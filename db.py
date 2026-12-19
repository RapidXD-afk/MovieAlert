"""
Storage: who tracks which movie at which cinema, and which alerts were already sent.

Two backends, picked at init_db() time:
  * DATABASE_URL set  -> Postgres (e.g. a free Neon database). Use this on Render's free tier,
                         where the local disk is wiped on every restart/redeploy.
  * otherwise         -> SQLite file at DB_PATH (local runs, tests, a VPS with a disk).

Everything is held in memory as well. Reads are served from memory and only *changes* go to
the database. That keeps the bot snappy and, importantly for Neon's free plan, lets the
database compute stay suspended while nothing is changing (it would otherwise be woken every
poll and burn through the monthly compute allowance).
"""
import logging
import os
import sqlite3
import threading
from contextlib import closing

log = logging.getLogger("db")

DB_PATH = os.getenv("DB_PATH", "alerts.db")

_lock = threading.RLock()
_store = None
_subs = {}        # id -> dict(id, user_id, movie_id, movie_title, cinema_id, cinema_name)
_notified = {}    # (user_id, movie_id, cinema_id, show_date, source) -> set of show times already
                  # alerted, or None for rows saved by an older version (times unknown)

_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    movie_id TEXT NOT NULL,
    movie_title TEXT NOT NULL,
    cinema_id TEXT NOT NULL,
    cinema_name TEXT NOT NULL,
    UNIQUE (user_id, movie_id, cinema_id)
);
CREATE TABLE IF NOT EXISTS notified (
    user_id BIGINT NOT NULL,
    movie_id TEXT NOT NULL,
    cinema_id TEXT NOT NULL,
    show_date TEXT NOT NULL,
    source TEXT NOT NULL,
    times TEXT,
    PRIMARY KEY (user_id, movie_id, cinema_id, show_date, source)
);
"""

_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    movie_id TEXT NOT NULL,
    movie_title TEXT NOT NULL,
    cinema_id TEXT NOT NULL,
    cinema_name TEXT NOT NULL,
    UNIQUE (user_id, movie_id, cinema_id)
);
CREATE TABLE IF NOT EXISTS notified (
    user_id INTEGER NOT NULL,
    movie_id TEXT NOT NULL,
    cinema_id TEXT NOT NULL,
    show_date TEXT NOT NULL,
    source TEXT NOT NULL,
    times TEXT,
    PRIMARY KEY (user_id, movie_id, cinema_id, show_date, source)
);
"""

_SUB_COLS = ("id", "user_id", "movie_id", "movie_title", "cinema_id", "cinema_name")


def _pack(times):
    return None if times is None else "|".join(sorted(times))


def _unpack(text):
    if text is None:
        return None
    return set(text.split("|")) if text else set()


# --------------------------------------------------------------------------- #
# Backends: dumb persistence only. All the logic lives in the module functions.
# --------------------------------------------------------------------------- #
class SqliteStore:
    name = "sqlite"

    def _conn(self):
        c = sqlite3.connect(DB_PATH)
        c.row_factory = sqlite3.Row
        return c

    def init(self):
        os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
        with closing(self._conn()) as c, c:
            c.executescript(_SQLITE_SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(notified)")}
            if "times" not in cols:  # database created by an older version
                c.execute("ALTER TABLE notified ADD COLUMN times TEXT")

    def load(self):
        with closing(self._conn()) as c:
            subs = [dict(r) for r in c.execute("SELECT * FROM subscriptions")]
            notified = [tuple(r) for r in c.execute(
                "SELECT user_id, movie_id, cinema_id, show_date, source, times FROM notified")]
        return subs, notified

    def insert_sub(self, user_id, movie_id, movie_title, cinema_id, cinema_name):
        """Returns the new row id, or None if it already existed."""
        with closing(self._conn()) as c, c:
            cur = c.execute(
                "INSERT OR IGNORE INTO subscriptions "
                "(user_id, movie_id, movie_title, cinema_id, cinema_name) VALUES (?,?,?,?,?)",
                (user_id, movie_id, movie_title, cinema_id, cinema_name),
            )
            return cur.lastrowid if cur.rowcount else None

    def delete_sub(self, sub_id, user_id):
        with closing(self._conn()) as c, c:
            c.execute("DELETE FROM subscriptions WHERE id=? AND user_id=?", (sub_id, user_id))

    def delete_movie(self, user_id, movie_id):
        with closing(self._conn()) as c, c:
            c.execute("DELETE FROM subscriptions WHERE user_id=? AND movie_id=?", (user_id, movie_id))

    def delete_user(self, user_id):
        with closing(self._conn()) as c, c:
            c.execute("DELETE FROM subscriptions WHERE user_id=?", (user_id,))
            c.execute("DELETE FROM notified WHERE user_id=?", (user_id,))

    def insert_notified(self, key, times):
        with closing(self._conn()) as c, c:
            c.execute(
                "INSERT INTO notified (user_id, movie_id, cinema_id, show_date, source, times) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT (user_id, movie_id, cinema_id, show_date, source) "
                "DO UPDATE SET times = COALESCE(excluded.times, notified.times)", (*key, _pack(times)))


class PostgresStore:
    """One long-lived connection, re-opened on demand (Neon drops idle connections when it suspends)."""

    name = "postgres"

    def __init__(self, url):
        self.url = url
        self._conn = None

    def _connect(self):
        import psycopg
        from urllib.parse import urlsplit

        log.info("Connecting to Postgres at %s ...", urlsplit(self.url).hostname)

        # prepare_threshold=None: no server-side prepared statements, so this also works through
        # Neon's pooled (PgBouncer) endpoint.
        conn = psycopg.connect(self.url, autocommit=True, connect_timeout=10, prepare_threshold=None,
                               client_encoding="utf8")
        log.info("Connected to Postgres")
        return conn

    def _run(self, sql, params=(), fetch=False):
        import psycopg

        last = None
        for attempt in range(2):  # second attempt = fresh connection (stale/suspended one)
            try:
                if self._conn is None or self._conn.closed:
                    self._conn = self._connect()
                with self._conn.cursor() as cur:
                    cur.execute(sql, params)
                    return cur.fetchall() if fetch else cur.rowcount
            except psycopg.OperationalError as e:
                last = e
                try:
                    if self._conn is not None:
                        self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
        raise last

    def init(self):
        for stmt in _PG_SCHEMA.split(";"):
            if stmt.strip():
                self._run(stmt)
        # database created by an older version
        self._run("ALTER TABLE notified ADD COLUMN IF NOT EXISTS times TEXT")

    def load(self):
        rows = self._run("SELECT " + ", ".join(_SUB_COLS) + " FROM subscriptions", fetch=True)
        subs = [dict(zip(_SUB_COLS, r)) for r in rows]
        notified = [tuple(r) for r in self._run(
            "SELECT user_id, movie_id, cinema_id, show_date, source, times FROM notified", fetch=True)]
        return subs, notified

    def insert_sub(self, user_id, movie_id, movie_title, cinema_id, cinema_name):
        rows = self._run(
            "INSERT INTO subscriptions (user_id, movie_id, movie_title, cinema_id, cinema_name) "
            "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id",
            (user_id, movie_id, movie_title, cinema_id, cinema_name), fetch=True,
        )
        return rows[0][0] if rows else None

    def delete_sub(self, sub_id, user_id):
        self._run("DELETE FROM subscriptions WHERE id=%s AND user_id=%s", (sub_id, user_id))

    def delete_movie(self, user_id, movie_id):
        self._run("DELETE FROM subscriptions WHERE user_id=%s AND movie_id=%s", (user_id, movie_id))

    def delete_user(self, user_id):
        self._run("DELETE FROM subscriptions WHERE user_id=%s", (user_id,))
        self._run("DELETE FROM notified WHERE user_id=%s", (user_id,))

    def insert_notified(self, key, times):
        self._run(
            "INSERT INTO notified (user_id, movie_id, cinema_id, show_date, source, times) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (user_id, movie_id, cinema_id, show_date, source) "
            "DO UPDATE SET times = COALESCE(EXCLUDED.times, notified.times)", (*key, _pack(times)),
        )


# --------------------------------------------------------------------------- #
# Public API (unchanged signatures)
# --------------------------------------------------------------------------- #
def init_db():
    """Pick the backend, create tables, and load everything into memory."""
    global _store
    url = os.getenv("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):  # some providers still hand out the old scheme
        url = "postgresql://" + url[len("postgres://"):]
    _store = PostgresStore(url) if url else SqliteStore()
    _store.init()
    subs, notified = _store.load()
    with _lock:
        _subs.clear()
        _notified.clear()
        for s in subs:
            _subs[s["id"]] = dict(s)
        for n in notified:
            _notified[tuple(n[:5])] = _unpack(n[5])
    log.info("Storage: %s (%d subscriptions, %d sent alerts loaded)", _store.name, len(_subs), len(_notified))


def add_subscriptions(user_id, rows):
    """rows: iterable of (movie_id, movie_title, cinema_id, cinema_name). Returns count newly added."""
    added = 0
    for movie_id, movie_title, cinema_id, cinema_name in rows:
        with _lock:
            sub_id = _store.insert_sub(user_id, movie_id, movie_title, cinema_id, cinema_name)
            if sub_id is not None:
                _subs[sub_id] = dict(id=sub_id, user_id=user_id, movie_id=movie_id,
                                     movie_title=movie_title, cinema_id=cinema_id,
                                     cinema_name=cinema_name)
                added += 1
    return added


def count_subscriptions(user_id):
    with _lock:
        return sum(1 for s in _subs.values() if s["user_id"] == user_id)


def user_subscriptions(user_id):
    with _lock:
        rows = [dict(s) for s in _subs.values() if s["user_id"] == user_id]
    return sorted(rows, key=lambda s: (s["movie_title"], s["cinema_name"]))


def user_cinema_ids(user_id):
    with _lock:
        return {s["cinema_id"] for s in _subs.values() if s["user_id"] == user_id}


def remove_subscription(sub_id, user_id):
    with _lock:
        _store.delete_sub(sub_id, user_id)
        s = _subs.get(sub_id)
        if s and s["user_id"] == user_id:
            del _subs[sub_id]


def remove_movie(user_id, movie_id):
    with _lock:
        _store.delete_movie(user_id, movie_id)
        for sid in [i for i, s in _subs.items() if s["user_id"] == user_id and s["movie_id"] == movie_id]:
            del _subs[sid]


def remove_user(user_id):
    """Called when a user blocks the bot."""
    with _lock:
        _store.delete_user(user_id)
        for sid in [i for i, s in _subs.items() if s["user_id"] == user_id]:
            del _subs[sid]
        for k in [k for k in _notified if k[0] == user_id]:
            del _notified[k]


def all_subscriptions():
    with _lock:
        return [dict(s) for s in _subs.values()]


def was_notified(user_id, movie_id, cinema_id, show_date, source):
    with _lock:
        return (user_id, movie_id, cinema_id, show_date, source) in _notified


def seen_times(user_id, movie_id, cinema_id, show_date, source):
    """Show times already included in an alert for this key; None if unknown (row from an older version)."""
    with _lock:
        t = _notified.get((user_id, movie_id, cinema_id, show_date, source))
        return None if t is None else set(t)


def mark_notified(user_id, movie_id, cinema_id, show_date, source, times=None):
    """Record that an alert (or a silent baseline) covered these show times. times=None keeps what is known."""
    key = (user_id, movie_id, cinema_id, show_date, source)
    with _lock:
        known = _notified.get(key)
        merged = known if times is None else (known or set()) | set(times)
        _notified[key] = merged  # in memory first: never re-send within this run, even if the DB is down
    try:
        _store.insert_notified(key, merged)
    except Exception:  # noqa: BLE001
        log.exception("could not save sent-alert marker %s (may re-alert after a restart)", key)
