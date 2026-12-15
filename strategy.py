"""Entry filter and exit rules. Pure functions, so they can be tested without the network."""
from __future__ import annotations

from dataclasses import dataclass, field

from config import Settings

SOL_SYMBOLS = {"SOL", "WSOL"}


def pick_sol_pair(pairs: list[dict]) -> dict | None:
    """Choose the SOL-quoted pair with the most liquidity (prices are tracked in SOL)."""
    sol_pairs = [
        p for p in pairs
        if (p.get("quoteToken") or {}).get("symbol", "").upper() in SOL_SYMBOLS and p.get("priceNative")
    ]
    if not sol_pairs:
        return None
    return max(sol_pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))


def pair_metrics(pair: dict) -> dict:
    txns_m5 = (pair.get("txns") or {}).get("m5") or {}
    buys = int(txns_m5.get("buys") or 0)
    sells = int(txns_m5.get("sells") or 0)
    price_native = float(pair.get("priceNative") or 0)
    price_usd = float(pair.get("priceUsd") or 0)
    pc = pair.get("priceChange") or {}
    return {
        "mcap": float(pair.get("marketCap") or pair.get("fdv") or 0),
        "change_m5": float(pc.get("m5") or 0),
        "price_sol": price_native,
        "sol_usd": (price_usd / price_native) if price_native else 0.0,
        "liquidity_usd": float((pair.get("liquidity") or {}).get("usd") or 0),
        "volume_m5": float((pair.get("volume") or {}).get("m5") or 0),
        "change_h1": float((pair.get("priceChange") or {}).get("h1") or 0),
        "buys_m5": buys,
        "sells_m5": sells,
        "buy_sell_ratio": buys / max(sells, 1),
        "has_socials": bool((pair.get("info") or {}).get("socials") or (pair.get("info") or {}).get("websites")),
    }


def _usd_short(v: float) -> str:
    v = float(v)
    if v >= 1_000_000:
        return f"${v / 1_000_000:.1f}M"
    if v >= 100_000:
        return f"${v / 1000:.0f}k"
    if v >= 1_000:
        return f"${v / 1000:.1f}k"
    return f"${v:,.0f}"


def _age_limits(s: Settings) -> tuple[float, float]:
    lo = s.min_age_min * 60 if s.min_age_min is not None else s.watch_delay_sec
    hi = s.max_age_min * 60 if s.max_age_min is not None else s.watch_window_sec
    return lo, hi


def _fmt_age(sec: float) -> str:
    sec = max(0, sec)
    return f"{sec / 3600:.1f} h" if sec >= 3600 else f"{sec / 60:.0f} min"


def entry_checks(pair: dict, s: Settings, age_sec: float | None = None) -> list[dict]:
    """Each entry check with how close the coin is to passing it (pct 0-100)."""
    m = pair_metrics(pair)

    def at_least(name, label, value, target, have, need):
        pct = 100.0 if target <= 0 else min(100.0, max(0.0, value / target * 100))
        return {"name": name, "label": label, "ok": value >= target, "pct": round(pct),
                "have": have, "need": need}

    checks = [
        at_least("liquidity", "Liquidity", m["liquidity_usd"], s.min_liquidity_usd,
                 _usd_short(m["liquidity_usd"]), _usd_short(s.min_liquidity_usd)),
        at_least("volume", "5-min volume", m["volume_m5"], s.min_volume_m5_usd,
                 _usd_short(m["volume_m5"]), _usd_short(s.min_volume_m5_usd)),
        at_least("buys", "Buys in 5 min", m["buys_m5"], s.min_buys_m5, str(m["buys_m5"]), str(s.min_buys_m5)),
        at_least("ratio", "Buys per sell", m["buy_sell_ratio"], s.min_buy_sell_ratio_m5,
                 f"{m['buy_sell_ratio']:.2f}", f"{s.min_buy_sell_ratio_m5:g}"),
    ]
    if s.min_mcap_usd:
        checks.insert(0, at_least("mcap", "Market cap", m["mcap"], s.min_mcap_usd,
                                  _usd_short(m["mcap"]), _usd_short(s.min_mcap_usd)))
    if age_sec is not None:
        lo, _hi = _age_limits(s)
        if lo > 0:
            checks.insert(0, at_least("age", "Age", age_sec, lo, _fmt_age(age_sec), _fmt_age(lo)))
    if s.min_change_m5_pct is not None:
        ok = m["change_m5"] >= s.min_change_m5_pct
        checks.append({"name": "m5", "label": "Rising (5 min)", "ok": ok,
                       "pct": 100 if ok else max(0, min(99, round(50 + m["change_m5"] * 5))),
                       "have": f"{m['change_m5']:+.1f}%", "need": f"+{s.min_change_m5_pct:g}%"})
    rise_ok = m["change_h1"] <= s.max_price_change_h1_pct
    rise_pct = 100.0 if rise_ok else max(0.0, s.max_price_change_h1_pct / max(m["change_h1"], 1) * 100)
    checks.append({"name": "rise", "label": "Rise in 1 hour", "ok": rise_ok, "pct": round(rise_pct),
                   "have": f"{m['change_h1']:+.0f}%", "need": f"under {s.max_price_change_h1_pct:g}%"})
    return checks


def readiness(checks: list[dict]) -> int:
    return round(sum(c["pct"] for c in checks) / len(checks)) if checks else 0


def is_dead(pair: dict, s: Settings) -> str | None:
    """Return a reason if the coin is clearly dead or drained, else None."""
    m = pair_metrics(pair)
    if m["liquidity_usd"] < s.dead_liquidity_usd:
        return f"pool emptied ({_usd_short(m['liquidity_usd'])} left)"
    if m["buys_m5"] + m["sells_m5"] == 0:
        return "no trades in the last 5 minutes"
    return None


def evaluate_entry(pair: dict, s: Settings, age_sec: float | None = None,
                   now: float | None = None) -> tuple[bool, float, list[str]]:
    """Return (passed, score, reasons_for_rejection). Higher score = stronger candidate."""
    m = pair_metrics(pair)
    reasons = []
    if age_sec is not None:
        lo, hi = _age_limits(s)
        if age_sec < lo:
            reasons.append(f"too new ({_fmt_age(age_sec)}, needs {_fmt_age(lo)})")
        if age_sec > hi:
            reasons.append(f"too old ({_fmt_age(age_sec)})")
    if s.min_mcap_usd and m["mcap"] < s.min_mcap_usd:
        reasons.append(f"market cap {_usd_short(m['mcap'])} < {_usd_short(s.min_mcap_usd)}")
    if s.min_change_m5_pct is not None and m["change_m5"] < s.min_change_m5_pct:
        reasons.append(f"not rising: {m['change_m5']:+.1f}% in 5m")
    if s.min_change_h1_pct is not None and m["change_h1"] < s.min_change_h1_pct:
        reasons.append(f"down {m['change_h1']:.0f}% in 1h")
    if s.active_hours_utc and now is not None:
        import time as _t
        h = _t.gmtime(now).tm_hour
        start, end = s.active_hours_utc
        if not (start <= h < end):
            reasons.append(f"outside trading hours ({start}:00–{end}:00 UTC)")
    if m["price_sol"] <= 0:
        reasons.append("no price")
    if m["liquidity_usd"] < s.min_liquidity_usd:
        reasons.append(f"liquidity ${m['liquidity_usd']:,.0f} < ${s.min_liquidity_usd:,.0f}")
    if m["volume_m5"] < s.min_volume_m5_usd:
        reasons.append(f"5m volume ${m['volume_m5']:,.0f} < ${s.min_volume_m5_usd:,.0f}")
    if m["buys_m5"] < s.min_buys_m5:
        reasons.append(f"only {m['buys_m5']} buys in 5m")
    if m["buy_sell_ratio"] < s.min_buy_sell_ratio_m5:
        reasons.append(f"buy/sell ratio {m['buy_sell_ratio']:.2f} < {s.min_buy_sell_ratio_m5}")
    if m["change_h1"] > s.max_price_change_h1_pct:
        reasons.append(f"already up {m['change_h1']:.0f}% in 1h")

    score = (
        min(m["liquidity_usd"] / s.min_liquidity_usd, 5)
        + min(m["volume_m5"] / s.min_volume_m5_usd, 5)
        + min(m["buy_sell_ratio"], 3)
        + (1.0 if m["has_socials"] else 0.0)
    )
    return (not reasons), score, reasons


@dataclass
class Position:
    mint: str
    symbol: str
    entry_price: float            # SOL per token, after costs
    tokens: float
    cost_sol: float
    opened_at: float
    entry_liquidity_usd: float
    peak_price: float = 0.0
    tp_hits: int = 0
    realized_sol: float = 0.0
    fees_sol: float = 0.0
    closed: bool = False
    history: list = field(default_factory=list)

    def __post_init__(self):
        if not self.peak_price:
            self.peak_price = self.entry_price


def exit_actions(pos: Position, price: float, liquidity_usd: float, now: float, s: Settings) -> list[tuple[float, str]]:
    """Decide what to sell. Returns a list of (fraction_of_remaining_tokens, reason).
    A fraction of 1.0 closes the position."""
    if pos.closed or pos.tokens <= 0:
        return []
    pos.peak_price = max(pos.peak_price, price)
    multiple = price / pos.entry_price if pos.entry_price else 0

    # 1. Rug or liquidity collapse: get out of everything.
    if pos.entry_liquidity_usd and liquidity_usd < pos.entry_liquidity_usd * (1 - s.rug_liquidity_drop_pct / 100):
        return [(1.0, f"liquidity collapsed to ${liquidity_usd:,.0f}")]

    # 2. Stop-loss.
    if multiple <= 1 - s.stop_loss_pct / 100:
        return [(1.0, f"stop-loss at {multiple:.2f}x")]

    # 3. Trailing stop: after a take-profit, or (if set) once the trade has risen far enough.
    trailing_on = pos.tp_hits > 0 or (
        s.trail_activate_mult is not None and pos.peak_price >= pos.entry_price * s.trail_activate_mult)
    if trailing_on and price <= pos.peak_price * (1 - s.trailing_stop_pct / 100):
        return [(1.0, f"trailing stop ({price / pos.peak_price - 1:.0%} from peak, {multiple:.2f}x)")]

    actions: list[tuple[float, str]] = []
    # 4. Staged take-profits (each level fires once, in order).
    while pos.tp_hits < len(s.take_profits) and multiple >= s.take_profits[pos.tp_hits][0]:
        level, frac = s.take_profits[pos.tp_hits]
        actions.append((frac, f"take-profit {level:g}x"))
        pos.tp_hits += 1
    if actions:
        return actions

    # 5. Time stop: the trade is not working.
    if pos.tp_hits == 0 and now - pos.opened_at >= s.time_stop_min * 60 and multiple < 1 + s.time_stop_min_gain_pct / 100:
        return [(1.0, f"time stop after {s.time_stop_min} min at {multiple:.2f}x")]

    return []
