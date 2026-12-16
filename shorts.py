"""Paper strategy: short established meme coins on Hyperliquid perpetual futures.

New Pump.fun coins cannot be shorted (nobody lends them and they have no futures), so this
strategy only bets against big meme coins that have futures on Hyperliquid, and only when
they are already falling and shorts are being paid funding.

Data: Hyperliquid's free public API (no account, no key).
Costs: 0.045% taker fee each way, 0.1% slippage each way, and hourly funding
(positive funding = longs pay shorts, which this strategy collects).
A short's loss grows if the price rises, so every short has a hard stop-loss and uses
no leverage (1x): a 15% rise costs about 15% of that trade, never the whole account.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime

from net import post_json

log = logging.getLogger("shorts")

INFO_URL = "https://api.hyperliquid.xyz/info"

# Meme coins that have (or have had) Hyperliquid perps. Only names that are listed and
# liquid right now are traded; the rest are ignored automatically.
MEME_COINS = [
    "DOGE", "kPEPE", "WIF", "kBONK", "POPCAT", "TRUMP", "FARTCOIN", "PENGU", "kSHIB", "MEW",
    "BRETT", "MOODENG", "GOAT", "PNUT", "SPX", "MELANIA", "kFLOKI", "TURBO", "BOME", "MEME",
    "kNEIRO", "CHILLGUY", "AIXBT", "ZEREBRO", "kDOGS", "PURR", "VINE", "BABY", "ANIME",
]


@dataclass
class ShortRules:
    position_size_pct: float = 5.0      # % of this strategy's balance per short (1x, no leverage)
    max_open: int = 4
    min_volume_usd: float = 2_000_000   # thin markets are easy to squeeze and manipulate
    max_change_24h_pct: float = -3.0    # must already be down at least 3% over 24 hours
    below_avg_pct: float = 2.0          # price must be at least 2% under its 3-day average
    min_funding_hourly: float = 0.0     # shorts must not be paying funding
    stop_loss_pct: float = 15.0         # cover if price rises 15% above entry
    take_profit_pct: float = 20.0       # cover if price falls 20% below entry
    max_hold_h: float = 72.0
    taker_fee_pct: float = 0.045
    slippage_pct: float = 0.1
    daily_loss_limit_pct: float = 10.0
    cooldown_h: float = 12.0            # do not re-short a coin for 12 hours after closing it


@dataclass
class Short:
    coin: str
    entry_px: float
    notional_usd: float
    collateral_sol: float      # SOL set aside for this short
    sol_usd_entry: float
    opened_at: float
    funding_usd: float = 0.0   # positive = received
    fees_usd: float = 0.0
    last_funding_ts: float = 0.0
    last_px: float = 0.0
    side: str = "short"                 # "short" or "long"
    tp_pct: float | None = None         # this position's own exits (tested ones), if set
    sl_pct: float | None = None
    max_hold_s: float | None = None
    pattern: str = ""

    @property
    def mint(self) -> str:      # the app identifies trades by "mint"
        return f"PERP:{self.coin}"

    @property
    def symbol(self) -> str:
        return f"{self.coin} {self.side}"

    def pnl_usd(self, px: float) -> float:
        move = (self.entry_px - px) / self.entry_px if self.side == "short" else (px - self.entry_px) / self.entry_px
        return self.notional_usd * move + self.funding_usd - self.fees_usd


class ShortBook:
    """A paper account for shorts, kept in SOL like the other strategies."""

    def __init__(self, start_sol: float, rules: ShortRules):
        self.rules = rules
        self.balance_sol = start_sol
        self.positions: dict[str, Short] = {}
        self.day = datetime.now().strftime("%Y-%m-%d")
        self.day_start_equity = start_sol
        self.day_realized = 0.0
        self.sol_usd = 0.0
        self.prices: dict[str, float] = {}

    def _roll_day(self):
        today = datetime.now().strftime("%Y-%m-%d")
        if today != self.day:
            self.day, self.day_realized = today, 0.0
            self.day_start_equity = self.equity()

    def equity(self, _prices=None) -> float:
        total = self.balance_sol
        for p in self.positions.values():
            px = self.prices.get(p.coin, p.last_px or p.entry_px)
            sol_usd = self.sol_usd or p.sol_usd_entry
            total += p.collateral_sol + p.pnl_usd(px) / sol_usd
        return total

    def can_open(self) -> tuple[bool, str]:
        self._roll_day()
        if len(self.positions) >= self.rules.max_open:
            return False, "max open positions reached"
        if -self.day_realized >= self.day_start_equity * self.rules.daily_loss_limit_pct / 100:
            return False, f"daily loss limit hit ({self.day_realized:.3f} SOL)"
        if not self.sol_usd:
            return False, "waiting for the SOL price"
        return True, ""

    def open(self, coin: str, px: float, now: float, side: str = "short") -> Short:
        from config import trade_size_sol
        size_sol = (trade_size_sol(self.base, self.balance_sol, self.sol_usd) if getattr(self, "base", None)
                    else round(self.balance_sol * self.rules.position_size_pct / 100, 6))
        notional = size_sol * self.sol_usd
        slip = self.rules.slippage_pct / 100
        fill = px * (1 - slip) if side == "short" else px * (1 + slip)    # always a slightly worse price
        fee = notional * self.rules.taker_fee_pct / 100
        self.balance_sol -= size_sol
        s = Short(coin=coin, entry_px=fill, notional_usd=notional, collateral_sol=size_sol,
                  sol_usd_entry=self.sol_usd, opened_at=now, fees_usd=fee, last_funding_ts=now, last_px=px,
                  side=side)
        self.positions[coin] = s
        return s

    def accrue_funding(self, s: Short, hourly_rate: float, now: float):
        hours = max(0.0, (now - s.last_funding_ts) / 3600)
        # positive funding: longs pay shorts, so a short receives it and a long pays it
        sign = 1 if s.side == "short" else -1
        s.funding_usd += sign * s.notional_usd * hourly_rate * hours
        s.last_funding_ts = now

    def close(self, s: Short, px: float) -> tuple[float, float]:
        """Cover a short. Returns (SOL returned to balance, realized P&L in SOL)."""
        slip = self.rules.slippage_pct / 100
        fill = px * (1 + slip) if s.side == "short" else px * (1 - slip)  # closing: slightly worse price
        s.fees_usd += s.notional_usd * (fill / s.entry_px) * self.rules.taker_fee_pct / 100
        pnl_usd = s.pnl_usd(fill)
        sol_usd = self.sol_usd or s.sol_usd_entry
        pnl_sol = pnl_usd / sol_usd
        returned = max(0.0, s.collateral_sol + pnl_sol)   # 1x: losses are capped by the stop, never below zero
        self.balance_sol += returned
        self.positions.pop(s.coin, None)
        self._roll_day()
        self.day_realized += returned - s.collateral_sol
        return returned, returned - s.collateral_sol


def exit_reason(s: Short, px: float, now: float, r: ShortRules) -> str | None:
    move = (px - s.entry_px) / s.entry_px * 100
    gain = -move if s.side == "short" else move          # how much the position is up
    sl = s.sl_pct if s.sl_pct is not None else r.stop_loss_pct
    tp = s.tp_pct if s.tp_pct is not None else r.take_profit_pct
    hold = s.max_hold_s if s.max_hold_s is not None else r.max_hold_h * 3600
    if gain <= -sl:
        return f"stop-loss: price {'up' if s.side == 'short' else 'down'} {abs(move):.1f}%"
    if gain >= tp:
        return f"take-profit: price {'down' if s.side == 'short' else 'up'} {abs(move):.1f}%"
    if now - s.opened_at >= hold:
        return f"time limit after {hold / 3600:g} h ({gain:+.1f}% for the {s.side})"
    return None


def entry_check(ctx: dict, avg_3d: float | None, r: ShortRules) -> tuple[bool, list[str]]:
    reasons = []
    px = float(ctx.get("markPx") or 0)
    prev = float(ctx.get("prevDayPx") or 0)
    vol = float(ctx.get("dayNtlVlm") or 0)
    funding = float(ctx.get("funding") or 0)
    if px <= 0 or prev <= 0:
        return False, ["no price"]
    change = (px - prev) / prev * 100
    if vol < r.min_volume_usd:
        reasons.append(f"volume ${vol / 1e6:.1f}M < ${r.min_volume_usd / 1e6:.0f}M")
    if change > r.max_change_24h_pct:
        reasons.append(f"24h change {change:+.1f}%, needs {r.max_change_24h_pct:g}% or lower")
    if funding < r.min_funding_hourly:
        reasons.append(f"shorts are paying funding ({funding * 100:.4f}%/h)")
    if avg_3d is None:
        reasons.append("no 3-day price history")
    elif px > avg_3d * (1 - r.below_avg_pct / 100):
        reasons.append(f"not below its 3-day average by {r.below_avg_pct:g}%")
    return (not reasons), reasons


class HyperliquidData:
    def __init__(self):
        self.avg_cache: dict[str, tuple[float, float]] = {}

    async def markets(self) -> dict[str, dict]:
        """{coin: asset context} for every listed perp."""
        status, data = await post_json(INFO_URL, {"type": "metaAndAssetCtxs"}, timeout=15)
        if status != 200 or not isinstance(data, list) or len(data) != 2:
            raise ConnectionError(f"Hyperliquid status {status}")
        meta, ctxs = data
        out = {}
        for u, c in zip(meta.get("universe", []), ctxs):
            if not u.get("isDelisted"):
                out[u["name"]] = c
        return out

    async def avg_3d(self, coin: str) -> float | None:
        cached = self.avg_cache.get(coin)
        if cached and time.time() - cached[0] < 900:
            return cached[1]
        end = int(time.time() * 1000)
        body = {"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h",
                                                   "startTime": end - 72 * 3600 * 1000, "endTime": end}}
        status, data = await post_json(INFO_URL, body, timeout=15)
        if status != 200 or not isinstance(data, list) or len(data) < 24:
            return None
        closes = [float(c["c"]) for c in data if c.get("c")]
        avg = sum(closes) / len(closes)
        self.avg_cache[coin] = (time.time(), avg)
        return avg


async def hl_candles(coin: str, interval: str = "15m", hours: int = 48) -> list | None:
    """Finished Hyperliquid candles, oldest first."""
    import patterns
    end = int(time.time() * 1000)
    body = {"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
                                               "startTime": end - hours * 3600 * 1000, "endTime": end}}
    status, data = await post_json(INFO_URL, body, timeout=15)
    if status != 200 or not isinstance(data, list):
        return None
    return [patterns.Candle(float(c["o"]), float(c["h"]), float(c["l"]), float(c["c"]))
            for c in data if c.get("T", 0) < end]


class ShortRunner:
    """Plugs the short strategy into the bot's leaderboard, like the other strategies."""

    def __init__(self, spec, base):
        self.spec = spec
        self.base = base
        self.rules = ShortRules()
        self.broker = ShortBook(base.starting_balance_sol, self.rules)
        self.traded: set[str] = set()
        self.cooldown: dict[str, float] = {}
        self.equity_history: deque = deque(maxlen=1440)
        self.data = HyperliquidData()
        self.watch: list[dict] = []        # what the strategy is looking at, for the app
        self.status = "Starting"

    @property
    def enabled(self) -> bool:
        return self.base.strategy_enabled.get(self.spec.id, True)

    def settings(self):
        # your Money settings apply to the shorts too
        self.rules.position_size_pct = self.base.position_size_pct
        self.rules.max_open = self.base.max_open_positions
        self.rules.daily_loss_limit_pct = self.base.daily_loss_limit_pct
        self.broker.base = self.base                      # trade size mode: % / SOL / dollars
        from config import exits_for
        tp, sl = exits_for(self.base, self.spec.id)
        self.rules.take_profit_pct = tp or ShortRules.take_profit_pct
        self.rules.stop_loss_pct = sl or ShortRules.stop_loss_pct
        return self.base

    # ---------- saved state ----------
    def to_state(self) -> dict:
        b = self.broker
        return {"balance_sol": b.balance_sol, "day": b.day, "day_start_equity": b.day_start_equity,
                "day_realized": b.day_realized, "positions": [asdict(p) for p in b.positions.values()],
                "cooldown": self.cooldown, "equity_history": list(self.equity_history), "sol_usd": b.sol_usd,
                "prices": b.prices}

    def load_state(self, st: dict):
        b = self.broker
        b.balance_sol = st["balance_sol"]
        b.day = st.get("day", b.day)
        b.day_start_equity = st.get("day_start_equity", b.balance_sol)
        b.day_realized = st.get("day_realized", 0.0)
        b.sol_usd = st.get("sol_usd", 0.0)
        b.prices = st.get("prices", {})
        for p in st.get("positions", []):
            s = Short(**p)
            b.positions[s.coin] = s
        self.cooldown = st.get("cooldown", {})
        self.equity_history = deque((tuple(x) for x in st.get("equity_history", [])), maxlen=1440)

    # ---------- one cycle: update, exit, enter ----------
    async def cycle(self, bot) -> None:
        self.settings()
        now = time.time()
        try:
            markets = await self.data.markets()
        except Exception as e:
            self.status = f"Can't reach Hyperliquid ({e})"
            log.warning(self.status)
            return
        b = self.broker
        if "SOL" in markets:
            b.sol_usd = float(markets["SOL"].get("markPx") or b.sol_usd)
        for coin, ctx in markets.items():
            if coin in MEME_COINS:
                b.prices[coin] = float(ctx.get("markPx") or 0)

        # exits first
        for coin, s in list(b.positions.items()):
            ctx = markets.get(coin)
            if not ctx:
                continue
            px = float(ctx.get("markPx") or 0)
            if px <= 0:
                continue
            b.accrue_funding(s, float(ctx.get("funding") or 0), now)
            s.last_px = px
            reason = exit_reason(s, px, now, self.rules)
            if reason:
                await bot.close_short(self, s, px, reason)
                self.cooldown[coin] = now

        # entries
        listed = [c for c in MEME_COINS if c in markets]
        watch = []
        candidates = []
        for coin in listed:
            ctx = markets[coin]
            px = float(ctx.get("markPx") or 0)
            prev = float(ctx.get("prevDayPx") or 0)
            quick_fail = (float(ctx.get("dayNtlVlm") or 0) < self.rules.min_volume_usd
                          or prev <= 0 or (px - prev) / prev * 100 > self.rules.max_change_24h_pct)
            avg = None if quick_fail else await self.data.avg_3d(coin)
            ok, reasons = entry_check(ctx, avg, self.rules)
            change = (px - prev) / prev * 100 if prev else 0
            watch.append({"coin": coin, "price": px, "change_24h": change,
                          "funding_apr": float(ctx.get("funding") or 0) * 24 * 365 * 100,
                          "volume": float(ctx.get("dayNtlVlm") or 0), "ok": ok, "reasons": reasons,
                          "open": coin in b.positions})
            in_cooldown = now - self.cooldown.get(coin, 0) < self.rules.cooldown_h * 3600
            if ok and coin not in b.positions and not in_cooldown:
                candidates.append((change, coin, px))
        self.watch = sorted(watch, key=lambda w: (not w["open"], not w["ok"], w["change_24h"]))
        self.status = f"Watching {len(listed)} meme coin futures"

        for _change, coin, px in sorted(candidates):   # weakest coins first
            if bot.paused:
                break
            can, why = b.can_open()
            if not can:
                self.status = f"Not shorting: {why}"
                break
            book = None
            if self.base.book_rules:
                import patterns
                cs = await hl_candles(coin)
                book = patterns.book_signal(cs or [], "short", self.base.book_swing_pct_shorts)
                if not book["ok"]:
                    for wd in self.watch:
                        if wd["coin"] == coin:
                            wd["ok"] = False
                            wd["reasons"] = [f"waiting for a pattern from the book: {book['why']}"]
                    continue
            await bot.open_short(self, coin, px, book)
