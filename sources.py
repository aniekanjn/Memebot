"""Network clients: PumpPortal (graduations), DexScreener (prices), RugCheck (safety)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import AsyncIterator

from net import WebSocket, WebSocketClosed, get_json

log = logging.getLogger("sources")

PUMPPORTAL_WS = "wss://pumpportal.fun/api/data"
DEXSCREENER = "https://api.dexscreener.com/tokens/v1/solana/"
RUGCHECK = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"

# Live connection status, shown in the app.
FEED = {"connected": False, "since": None, "last_event": None, "reconnects": 0}


class RateLimiter:
    def __init__(self, per_minute: int):
        self.min_gap = 60.0 / per_minute
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self):
        async with self._lock:
            gap = self._last + self.min_gap - time.monotonic()
            if gap > 0:
                await asyncio.sleep(gap)
            self._last = time.monotonic()


async def graduations(url: str = PUMPPORTAL_WS, idle_timeout: float = 60, ping_every: float = 15,
                      on_create=None) -> AsyncIterator[dict]:
    """Yield {'mint': ..., 'raw': ...} every time a Pump.fun token migrates to a DEX pool.
    Reconnects automatically."""
    backoff = 1
    while True:
        try:
            ws = await WebSocket.connect(url)
            await ws.send(json.dumps({"method": "subscribeMigration"}))
            if on_create is not None:   # new launches arrive on the same connection (one connection only)
                await ws.send(json.dumps({"method": "subscribeNewToken"}))
            log.info("Connected to PumpPortal, listening for graduations")
            FEED.update(connected=True, since=time.time())
            backoff = 1
            async for message in ws.messages(idle_timeout, ping_every):
                try:
                    data = json.loads(message)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                tx = str(data.get("txType") or "").lower()
                if tx == "create":
                    if on_create is not None:
                        try:
                            on_create(data)
                        except Exception as e:  # a bad launch message must never stop graduations
                            log.warning("launch handler error: %s", e)
                    continue
                if tx in ("buy", "sell"):
                    continue
                mint = data.get("mint")
                if mint:
                    FEED["last_event"] = time.time()
                    yield {"mint": mint, "raw": data}
        except (OSError, WebSocketClosed, asyncio.TimeoutError) as e:
            FEED.update(connected=False)
            FEED["reconnects"] += 1
            log.warning("PumpPortal disconnected (%s); retrying in %ss", str(e) or type(e).__name__, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


class DexScreener:
    def __init__(self, *_):
        self.limiter = RateLimiter(240)  # documented limit is 300/min

    async def pairs(self, mints: list[str]) -> dict[str, list[dict]]:
        """Return {mint: [pairs...]} (batched 30 mints per call)."""
        out: dict[str, list[dict]] = {m: [] for m in mints}
        for i in range(0, len(mints), 30):
            chunk = mints[i:i + 30]
            await self.limiter.wait()
            status, data = await get_json(DEXSCREENER + ",".join(chunk))
            if status == 429:
                log.warning("DexScreener rate limit hit; backing off")
                await asyncio.sleep(5)
                continue
            if status != 200 or not isinstance(data, list):
                log.warning("DexScreener error (status %s)", status)
                continue
            for pair in data:
                mint = (pair.get("baseToken") or {}).get("address")
                if mint in out:
                    out[mint].append(pair)
        return out


class RugCheck:
    def __init__(self, *_):
        self.limiter = RateLimiter(30)
        self.cache: dict[str, tuple[float, dict]] = {}

    async def report(self, mint: str, max_age_sec: int = 300) -> dict:
        cached = self.cache.get(mint)
        if cached and time.time() - cached[0] < max_age_sec:
            return cached[1]
        await self.limiter.wait()
        status, data = await get_json(RUGCHECK.format(mint=mint), timeout=15)
        if status != 200 or not isinstance(data, dict):
            log.warning("RugCheck status %s for %s", status, mint)
            return {}
        self.cache[mint] = (time.time(), data)
        return data


GECKO_OHLCV = "https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute?aggregate=1&limit=100"


class GeckoCandles:
    """1-minute candles for a pool from GeckoTerminal (free, about 30 requests a minute)."""

    def __init__(self):
        self.limiter = RateLimiter(25)
        self.cache: dict[str, tuple[float, list]] = {}

    async def candles(self, pool: str) -> list | None:
        import patterns
        hit = self.cache.get(pool)
        if hit and time.time() - hit[0] < 55:
            return hit[1]
        await self.limiter.wait()
        status, data = await get_json(GECKO_OHLCV.format(pool=pool), timeout=15)
        try:
            rows = data["data"]["attributes"]["ohlcv_list"]
        except (TypeError, KeyError):
            log.warning("GeckoTerminal candles unavailable (status %s)", status)
            return None
        rows = sorted(rows, key=lambda r: r[0])
        now_min = int(time.time() // 60) * 60
        cs = [patterns.Candle(float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows if r[0] < now_min]
        self.cache[pool] = (time.time(), cs)       # only finished minutes are kept
        return cs
