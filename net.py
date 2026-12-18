"""
HTTP client shared by all providers.

Ideas taken from what working open-source projects do for these sites:
  * curl_cffi with a real browser TLS fingerprint (BookMyShow's Cloudflare
    scores TLS fingerprints, so plain requests/httpx get blocked),
  * rotate fingerprint + back off on 403/429,
  * a minimum gap between calls, and a cool-down after being blocked so we
    never keep hammering a site that has blocked us.
"""
import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass

log = logging.getLogger("net")


class UpstreamError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class Blocked(UpstreamError):
    """403/429 even after retries, or still inside the cool-down window."""


@dataclass
class Resp:
    status: int
    text: str
    url: str = ""

    def json(self):
        try:
            return json.loads(self.text)
        except ValueError as e:
            raise UpstreamError(f"invalid JSON from {self.url}", self.status) from e


class Http:
    def __init__(self, name, *, profiles=("chrome",), min_interval=0.6, cooldown=600.0,
                 proxy=None, timeout=25.0, headers=None):
        self.name = name
        self.profiles = [p for p in profiles] or [""]
        self.min_interval = min_interval
        self.cooldown = cooldown
        self.proxy = proxy or None
        self.timeout = timeout
        self.headers = dict(headers or {})
        self._pi = 0
        self._session = None
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._blocked_until = 0.0

    # -- session / fingerprint ------------------------------------------------
    def _new_session(self):
        from curl_cffi.requests import AsyncSession  # imported lazily so tests can fake Http

        kw = {}
        profile = self.profiles[self._pi % len(self.profiles)]
        if profile:
            kw["impersonate"] = profile
        if self.proxy:
            kw["proxies"] = {"http": self.proxy, "https": self.proxy}
        return AsyncSession(**kw)

    async def _rotate(self):
        if self._session is not None:
            try:
                await self._session.close()
            except Exception:  # noqa: BLE001
                pass
        self._session = None
        self._pi += 1

    async def _pace(self):
        async with self._lock:
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait + random.uniform(0, 0.25))
            self._last = time.monotonic()

    # -- requests -----------------------------------------------------------
    async def request(self, method, url, *, params=None, headers=None, json=None,
                      retries=2, ok=(), backoff=2.0) -> Resp:
        """Return a Resp for any 2xx or any status listed in `ok`. Raise otherwise."""
        remaining = self._blocked_until - time.time()
        if remaining > 0:
            raise Blocked(f"{self.name}: cooling down after a block ({int(remaining)}s left)", 403)

        last_err = None
        for attempt in range(retries + 1):
            await self._pace()
            try:
                if self._session is None:
                    self._session = self._new_session()
                r = await self._session.request(
                    method, url, params=params, json=json, timeout=self.timeout,
                    headers={**self.headers, **(headers or {})},
                )
                resp = Resp(r.status_code, r.text, str(r.url))
            except Exception as e:  # noqa: BLE001 - transport errors vary by backend
                last_err = e
                await asyncio.sleep(backoff * (attempt + 1))
                continue

            if 200 <= resp.status < 300 or resp.status in ok:
                return resp
            if resp.status in (403, 429):
                await self._rotate()
                if attempt < retries:
                    await asyncio.sleep(backoff * (attempt + 1))
                    continue
                self._blocked_until = time.time() + self.cooldown
                raise Blocked(f"{self.name}: blocked (HTTP {resp.status}) at {url}", resp.status)
            if resp.status >= 500 and attempt < retries:
                await asyncio.sleep(backoff * (attempt + 1))
                continue
            raise UpstreamError(f"{self.name}: HTTP {resp.status} at {url}", resp.status)
        raise UpstreamError(f"{self.name}: request failed: {last_err!r}")

    async def get(self, url, **kw) -> Resp:
        return await self.request("GET", url, **kw)

    async def post(self, url, **kw) -> Resp:
        return await self.request("POST", url, **kw)

    async def close(self):
        if self._session is not None:
            await self._session.close()
