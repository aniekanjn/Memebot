"""Meme coin futures with the book's patterns, tested on a month of history first.

Why: on Pump.fun launches every rule we tested loses money (thousands of replays, about -6% to
-17% a trade). Costs there are about 2.25% per side. On Hyperliquid meme coin futures they are
about 0.1% per side, and these are liquid, established charts: the kind the book was written for.

How it is decided, with no guessing:
  1. Download about a month of 15-minute candles for each listed meme coin future.
  2. Replay the book's patterns (Fibonacci corrections with the entry rule, candlestick reversals
     at a Fibonacci level, 3-point chart patterns) for longs and for shorts, under 3 swing sizes,
     with 12 take-profit / stop-loss / time-limit combinations. Costs included.
  3. Pick the best setting per side on the OLDER 60% of the month, then check it on the NEWER 40%.
     It is used only if it made money there with 95% confidence and at least 6 of the 10 best
     settings agree. Otherwise that side stays idle.
The live strategy trades only validated sides, 1x (no leverage), and re-runs this every 12 hours.
"""
from __future__ import annotations

import time
from math import sqrt
from statistics import mean, pstdev

import patterns

COST_PER_SIDE = 0.00095          # 0.045% taker fee + 0.05% slippage
CANDLE_MIN = 15
WINDOW = 40                      # candles the pattern check looks at (10 hours)
SWINGS = [2.0, 3.0, 5.0]         # smallest impulse wave, %
EXITS = [(tp, sl, hold) for tp in (2.0, 4.0, 8.0) for sl in (1.5, 3.0) for hold in (16, 48)]   # %, %, candles
MIN_TEST_N = 30
MIN_TEST_T = 1.65
MIN_TOP_HELD = 6


def _stats(rets: list[float]) -> dict:
    if not rets:
        return {"n": 0, "avg": None, "win": None, "t": None}
    n, avg = len(rets), mean(rets)
    sd = pstdev(rets) if n > 1 else 0.0
    t = avg / (sd / sqrt(n)) if sd > 0 else (1e9 if avg > 0 else 0.0)
    return {"n": n, "avg": avg, "win": sum(1 for r in rets if r > 0) / n, "t": t}


def _trade(cs: list, i: int, side: str, tp: float, sl: float, hold: int) -> tuple[float, int]:
    """Enter at the next candle's open; check stop first, then target, on each candle's range
    (the cautious order). Returns (net return, index where it closed)."""
    entry = cs[i + 1].o
    up, dn = entry * (1 + tp / 100), entry * (1 - sl / 100)
    if side == "short":
        up, dn = entry * (1 + sl / 100), entry * (1 - tp / 100)
    end = min(len(cs) - 1, i + hold)
    exit_px, j = cs[end].c, end
    for j in range(i + 1, end + 1):
        c = cs[j]
        if side == "long":
            if c.l <= dn:
                exit_px = dn
                break
            if c.h >= up:
                exit_px = up
                break
        else:
            if c.h >= up:
                exit_px = up
                break
            if c.l <= dn:
                exit_px = dn
                break
    else:
        j = end
    gross = exit_px / entry - 1 if side == "long" else entry / exit_px - 1
    return gross - 2 * COST_PER_SIDE, j


def signals(cs: list, side: str, swing: float) -> list[int]:
    """Candle indexes where the book's pattern completed (on that candle's close)."""
    out = []
    for i in range(WINDOW, len(cs) - 1):
        if patterns.book_signal(cs[i - WINDOW + 1:i + 1], side, swing)["ok"]:
            out.append(i)
    return out


def backtest(charts: dict[str, list]) -> dict:
    """charts: coin -> candles (oldest first), all covering the same month."""
    results = {}          # (side, swing, exit) -> {"train": [...], "test": [...]}
    for coin, cs in charts.items():
        if len(cs) < WINDOW + 50:
            continue
        split = int(len(cs) * 0.6)
        for side in ("long", "short"):
            for swing in SWINGS:
                sig = signals(cs, side, swing)
                for e in EXITS:
                    bucket = results.setdefault((side, swing, e), {"train": [], "test": []})
                    free = -1
                    for i in sig:
                        if i <= free:
                            continue            # one trade at a time per coin
                        r, j = _trade(cs, i, side, *e)
                        free = j
                        bucket["train" if i < split else "test"].append(r)
    scored = []
    for (side, swing, e), b in results.items():
        scored.append({"side": side, "swing": swing, "tp": e[0], "sl": e[1], "hold": e[2],
                       "train": _stats(b["train"]), "test": _stats(b["test"])})
    out = {"coins": len([c for c in charts.values() if len(c) >= WINDOW + 50]), "sides": {}, "tested": len(scored),
           "days": max((len(c) for c in charts.values()), default=0) * CANDLE_MIN / 1440, "checked_at": time.time()}
    for side in ("long", "short"):
        cand = sorted([x for x in scored if x["side"] == side and x["train"]["n"] >= 20],
                      key=lambda x: x["train"]["t"] or -1e9, reverse=True)
        best = cand[0] if cand else None
        top = [x for x in cand[:10] if x["test"]["n"] >= 10]
        held = sum(1 for x in top if (x["test"]["avg"] or 0) > 0)
        ok = bool(best and best["train"]["avg"] > 0 and best["test"]["n"] >= MIN_TEST_N
                  and best["test"]["avg"] > 0 and (best["test"]["t"] or 0) >= MIN_TEST_T and held >= MIN_TOP_HELD)
        out["sides"][side] = {"best": best, "validated": ok, "top_held": held, "top_checked": len(top)}
    return out


# ---------- the live strategy ----------
import asyncio  # noqa: E402
import logging  # noqa: E402

from shorts import MEME_COINS, ShortRunner, hl_candles  # noqa: E402

log = logging.getLogger("perpbook")
RETEST_EVERY_S = 12 * 3600
MIN_VOLUME_USD = 2_000_000


class PerpBookRunner(ShortRunner):
    """Meme coin futures, long or short, on the book's patterns, only on sides proven on history."""

    def __init__(self, spec, base):
        super().__init__(spec, base)
        self.report: dict = {}
        self.tested_at = 0.0
        self.testing = False
        self.last_candle: dict[tuple, int] = {}     # (coin, side) -> candle start already checked

    def settings(self):
        # your Money settings apply; exits come from the tested setting, not from the shared
        # +75% / -15%, because the test proved (or rejected) these exact exits
        self.rules.position_size_pct = self.base.position_size_pct
        self.rules.max_open = self.base.max_open_positions
        self.rules.daily_loss_limit_pct = self.base.daily_loss_limit_pct
        self.broker.base = self.base                      # trade size mode: % / SOL / dollars
        return self.base

    def to_state(self) -> dict:
        st = super().to_state()
        st["report"], st["tested_at"] = self.report, self.tested_at
        return st

    def load_state(self, st: dict):
        super().load_state(st)
        self.report, self.tested_at = st.get("report") or {}, st.get("tested_at", 0.0)

    async def retest(self, listed: list[str]) -> None:
        """Download about a month of 15-minute candles per coin and re-run the backtest."""
        self.testing = True
        self.status = f"Testing the book's patterns on a month of history for {len(listed)} coins…"
        charts = {}
        try:
            for coin in listed:
                cs = await hl_candles(coin, "15m", hours=24 * 31)
                if cs:
                    charts[coin] = cs
                await asyncio.sleep(0.5)                 # be gentle with the free API
            if charts:
                self.report = await asyncio.to_thread(backtest, charts)
                self.tested_at = time.time()
                ok = [s for s, v in self.report["sides"].items() if v["validated"]]
                log.info("Futures backtest on %d coins: %s", len(charts),
                         f"trading {', '.join(ok)}" if ok else "no side proven, staying idle")
        finally:
            self.testing = False

    def proven(self) -> dict:
        return {s: v["best"] for s, v in (self.report.get("sides") or {}).items() if v.get("validated")}

    async def cycle(self, bot) -> None:
        self.settings()
        now = time.time()
        try:
            markets = await self.data.markets()
        except Exception as e:
            self.status = f"Can't reach Hyperliquid ({e})"
            return
        b = self.broker
        if "SOL" in markets:
            b.sol_usd = float(markets["SOL"].get("markPx") or b.sol_usd)
        listed = [c for c in MEME_COINS if c in markets and float(markets[c].get("dayNtlVlm") or 0) >= MIN_VOLUME_USD]
        for coin in listed:
            b.prices[coin] = float(markets[coin].get("markPx") or 0)

        for coin, s in list(b.positions.items()):            # exits first
            ctx = markets.get(coin)
            px = float((ctx or {}).get("markPx") or 0)
            if px <= 0:
                continue
            b.accrue_funding(s, float(ctx.get("funding") or 0), now)
            s.last_px = px
            reason = exit_reason(s, px, now, self.rules)
            if reason:
                await bot.close_short(self, s, px, reason)
                self.cooldown[coin] = now

        if not self.testing and now - self.tested_at >= RETEST_EVERY_S:
            asyncio.ensure_future(self.retest(listed))
            return
        proven = self.proven()
        if not proven:
            self.status = ("Testing…" if self.testing else
                           "No pattern side made money on the last month's history: not trading until one does")
            self.watch = []
            return
        self.status = f"Trading {' and '.join(proven)} setups on {len(listed)} meme coin futures"
        candle_now = int(now // (CANDLE_MIN * 60)) * CANDLE_MIN * 60
        watch = []
        for coin in listed:
            for side, cfg in proven.items():
                if (coin, side) in self.last_candle and self.last_candle[(coin, side)] >= candle_now:
                    continue                                   # already checked this candle
                if coin in b.positions or now - self.cooldown.get(coin, 0) < 3600 or bot.paused:
                    continue
                self.last_candle[(coin, side)] = candle_now
                cs = await hl_candles(coin, "15m", hours=12)
                if not cs or len(cs) < WINDOW:
                    continue
                sig = patterns.book_signal(cs[-WINDOW:], side, cfg["swing"])
                watch.append({"coin": coin, "side": side, "ok": sig["ok"], "why": sig.get("pattern") or sig["why"]})
                if not sig["ok"]:
                    continue
                can, why = b.can_open()
                if not can:
                    self.status = f"Not trading: {why}"
                    break
                px = b.prices.get(coin) or cs[-1].c
                own = self.base.strategy_exits.get(self.spec.id, {})     # only exits you set for THIS strategy
                await bot.open_short(self, coin, px, sig, side=side,
                                     exits=(own.get("tp") or cfg["tp"], own.get("sl") or cfg["sl"],
                                            cfg["hold"] * CANDLE_MIN * 60))
        if watch:
            self.watch = watch


from shorts import exit_reason  # noqa: E402
