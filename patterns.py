"""Entry patterns from "Candlesticks, Fibonacci, and Chart Pattern Trading Tools" (R. & J. Fischer, 2003).

Every strategy asks book_signal() before it buys (or, for shorts, before it sells short).
A trade is only allowed when one of the book's setups is on the chart:

  1. Fibonacci correction (ch. 3-4). After an impulse wave of at least the minimum swing size,
     price corrects 38.2%, 50% or 61.8% without breaking the start of the impulse. The book's
     entry rule then needs a break of the previous candle highs: 1 candle after 61.8%, 2 after
     50%, 3 after 38.2% (Table 4.2). Stop: below the correction low.
  2. A candlestick reversal inside that Fibonacci zone (ch. 6: candlesticks fine-tune the entry,
     they are not enough on their own): hammer (confirmed), engulfing, piercing / dark-cloud,
     morning / evening star, harami, belt-hold.
  3. 3-point chart patterns (ch. 2-3, "the magic figure three"): three rising valleys (buy on a
     close above the second peak), double bottom (close above the peak between the bottoms).

A bearish candlestick on the latest candles vetoes a buy, and a bullish one vetoes a short.
Shorts use the mirror image of every rule.

Candles are (open, high, low, close) built from the bot's own price reads (launch coins),
GeckoTerminal 1-minute candles (graduates) or Hyperliquid 15-minute candles (shorts).

The PHI-ellipse, PHI-channel and the book's WINPHI software are proprietary and not described in
enough detail to rebuild, so they are not used.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Candle:
    o: float
    h: float
    l: float
    c: float

    @property
    def body(self) -> float:
        return abs(self.c - self.o)

    @property
    def rng(self) -> float:
        return max(self.h - self.l, 1e-18)

    @property
    def white(self) -> bool:
        return self.c > self.o

    @property
    def black(self) -> bool:
        return self.c < self.o

    @property
    def top(self) -> float:
        return max(self.o, self.c)

    @property
    def bottom(self) -> float:
        return min(self.o, self.c)


def candles_from_points(points: list[tuple], secs: float, now: float | None = None) -> list[Candle]:
    """Group (time, price) reads into candles of `secs` seconds. Only finished candles are returned,
    so a pattern is never read off a candle that is still forming."""
    out: list[Candle] = []
    if not points:
        return out
    t0 = points[0][0]
    cur, cur_k = None, None
    for t, p in points:
        k = int((t - t0) // secs)
        if k != cur_k:
            if cur is not None:
                out.append(cur)
            # a candle opens at the previous close, so there are no artificial gaps between reads
            o = out[-1].c if out else p
            cur, cur_k = Candle(o, max(o, p), min(o, p), p), k
        else:
            cur.h, cur.l, cur.c = max(cur.h, p), min(cur.l, p), p
    last_t = now if now is not None else points[-1][0]
    if cur is not None and int((last_t - t0) // secs) > cur_k:
        out.append(cur)        # the last candle is finished too
    return out


def _avg_body(cs: list[Candle]) -> float:
    return sum(c.body for c in cs) / len(cs) if cs else 0.0


def _move(cs: list[Candle], end: int, n: int) -> float:
    """Fractional close-to-close change over the n candles before index `end` (exclusive)."""
    if end - n - 1 < 0:
        return 0.0
    a, b = cs[end - n - 1].c, cs[end - 1].c
    return (b - a) / a if a else 0.0


# ---------- candlestick formations (ch. 3) ----------
def bullish_candle(cs: list[Candle], trend_pct: float) -> str | None:
    """A bullish reversal formation completed by the last candle, after a fall of trend_pct."""
    n = len(cs)
    if n < 3:
        return None
    k, p = cs[-1], cs[-2]
    avg = _avg_body(cs[-7:-1]) or k.body
    falling = lambda end: _move(cs, end, 3) <= -trend_pct / 100   # noqa: E731
    # engulfing: a white body covers the previous black body
    if p.black and k.white and k.o <= p.c and k.c >= p.o and k.body > p.body and falling(n - 1):
        return "bullish engulfing"
    # piercing: white body closes above the middle of the previous black body
    if p.black and k.white and k.o <= p.c and (p.o + p.c) / 2 < k.c < p.o and p.body >= avg and falling(n - 1):
        return "piercing pattern"
    # morning star: big black, small star below it, white closing above the first body's middle
    if n >= 4:
        a, s = cs[-3], cs[-2]
        if (a.black and a.body >= avg and s.body <= 0.35 * a.body and s.top <= a.c + 0.1 * a.body
                and k.white and k.c >= (a.o + a.c) / 2 and falling(n - 2)):
            return "morning star"
    # hammer, confirmed by the next candle closing above its high
    h = p
    lower, upper = h.bottom - h.l, h.h - h.top
    if (lower >= 2.5 * max(h.body, 1e-18) and upper <= max(h.body, 0.1 * h.rng) and lower >= 0.6 * h.rng
            and k.c > h.h and falling(n - 1)):
        return "hammer (confirmed)"
    # harami: small white body inside the previous big black body
    if p.black and p.body >= avg and k.white and k.o >= p.c and k.c <= p.o and k.body <= 0.5 * p.body and falling(n - 1):
        return "bullish harami"
    # belt-hold: opens on its low and closes near the high, bigger than usual
    if k.white and (k.o - k.l) <= 0.05 * k.rng and k.body >= 0.7 * k.rng and k.body >= 1.5 * avg and falling(n - 1):
        return "bullish belt-hold"
    return None


def bearish_candle(cs: list[Candle], trend_pct: float) -> str | None:
    """The mirror image: a bearish reversal formation after a rise of trend_pct."""
    n = len(cs)
    if n < 3:
        return None
    k, p = cs[-1], cs[-2]
    avg = _avg_body(cs[-7:-1]) or k.body
    rising = lambda end: _move(cs, end, 3) >= trend_pct / 100   # noqa: E731
    if p.white and k.black and k.o >= p.c and k.c <= p.o and k.body > p.body and rising(n - 1):
        return "bearish engulfing"
    if p.white and k.black and k.o >= p.c and p.o < k.c < (p.o + p.c) / 2 and p.body >= avg and rising(n - 1):
        return "dark-cloud cover"
    if n >= 4:
        a, s = cs[-3], cs[-2]
        if (a.white and a.body >= avg and s.body <= 0.35 * a.body and s.bottom >= a.c - 0.1 * a.body
                and k.black and k.c <= (a.o + a.c) / 2 and rising(n - 2)):
            return "evening star"
    h = p
    lower, upper = h.bottom - h.l, h.h - h.top
    if (lower >= 2.5 * max(h.body, 1e-18) and upper <= max(h.body, 0.1 * h.rng) and lower >= 0.6 * h.rng
            and k.c < h.l and rising(n - 1)):
        return "hanging man (confirmed)"
    if p.white and p.body >= avg and k.black and k.o <= p.c and k.c >= p.o and k.body <= 0.5 * p.body and rising(n - 1):
        return "bearish harami"
    if k.black and (k.h - k.o) <= 0.05 * k.rng and k.body >= 0.7 * k.rng and k.body >= 1.5 * avg and rising(n - 1):
        return "bearish belt-hold"
    return None


# ---------- swings (peaks and valleys) ----------
def swings(cs: list[Candle], swing_pct: float) -> list[tuple[int, float, str]]:
    """Peaks ("H") and valleys ("L") that are at least swing_pct apart (a zig-zag on highs and lows).
    The last swing point is still provisional."""
    if not cs:
        return []
    th = swing_pct / 100
    piv: list[tuple[int, float, str]] = []
    trend, ext = None, 0
    hi_i = lo_i = 0
    for i, c in enumerate(cs):
        if trend is None:
            if c.h > cs[hi_i].h:
                hi_i = i
            if c.l < cs[lo_i].l:
                lo_i = i
            low_first = lo_i < hi_i or (lo_i == hi_i and c.white)       # one candle can hold both
            if low_first and cs[hi_i].h >= cs[lo_i].l * (1 + th):
                piv.append((lo_i, cs[lo_i].l, "L"))
                trend, ext = "up", hi_i
            elif not low_first and cs[lo_i].l <= cs[hi_i].h * (1 - th):
                piv.append((hi_i, cs[hi_i].h, "H"))
                trend, ext = "down", lo_i
        elif trend == "up":
            if c.h > cs[ext].h:
                ext = i
            if ext != i and c.l <= cs[ext].h * (1 - th):
                piv.append((ext, cs[ext].h, "H"))
                trend, ext = "down", i
        else:
            if c.l < cs[ext].l:
                ext = i
            if ext != i and c.h >= cs[ext].l * (1 + th):
                piv.append((ext, cs[ext].l, "L"))
                trend, ext = "up", i
    if trend == "up":
        piv.append((ext, cs[ext].h, "H"))
    elif trend == "down":
        piv.append((ext, cs[ext].l, "L"))
    return piv


# ---------- Fibonacci corrections (ch. 3-4, Table 4.2) ----------
FIB_ENTRY = [(0.618, 1), (0.5, 2), (0.382, 3)]   # correction level -> break of the previous N candle highs


def fib_long(cs: list[Candle], swing_pct: float) -> dict | None:
    """Impulse up of swing_pct+, correction to a Fibonacci level that holds above the impulse start,
    then the book's entry rule: the latest candle breaks the high of the previous N candles."""
    n = len(cs)
    if n < 5:
        return None
    # impulse: the highest high before the latest candle, and the lowest low before that high
    peak_i = max(range(n - 1), key=lambda i: cs[i].h)
    if peak_i < 1 or peak_i >= n - 2:
        return None
    start_i = min(range(peak_i), key=lambda i: cs[i].l)
    a, b = cs[start_i].l, cs[peak_i].h
    if a <= 0 or (b - a) / a < swing_pct / 100:
        return None
    low_i = min(range(peak_i + 1, n - 1), key=lambda i: cs[i].l)
    c_low = cs[low_i].l
    if c_low <= a:
        return None                          # correction broke the start of the impulse: no valid pattern
    retr = (b - c_low) / (b - a)
    if n - 1 - low_i > 6:
        return None                          # the correction low is too old: we would be chasing
    k = cs[-1]
    for level, entry_n in FIB_ENTRY:
        if retr >= level - 0.02:
            prev = cs[-1 - entry_n:-1]
            if len(prev) == entry_n and k.c > max(x.h for x in prev) and k.c < b:
                return {"level": level, "retrace": retr, "impulse": (b - a) / a, "low": c_low, "high": b,
                        "entry_n": entry_n}
            return None
    return None


def fib_short(cs: list[Candle], swing_pct: float) -> dict | None:
    """Mirror image: impulse down, bounce to a Fibonacci level, then a break of the previous lows."""
    flipped = [Candle(-c.o, -c.l, -c.h, -c.c) for c in cs]
    # work on negated prices, then translate back
    n = len(flipped)
    if n < 5:
        return None
    peak_i = max(range(n - 1), key=lambda i: flipped[i].h)          # = lowest low
    if peak_i < 1 or peak_i >= n - 2:
        return None
    start_i = min(range(peak_i), key=lambda i: flipped[i].l)        # = highest high before it
    a, b = -flipped[start_i].l, -flipped[peak_i].h                  # a = top, b = bottom (real prices)
    if b <= 0 or (a - b) / a < swing_pct / 100:
        return None
    hi_i = min(range(peak_i + 1, n - 1), key=lambda i: flipped[i].l)
    c_high = -flipped[hi_i].l
    if c_high >= a:
        return None
    retr = (c_high - b) / (a - b)
    if n - 1 - hi_i > 6:
        return None
    k = cs[-1]
    for level, entry_n in FIB_ENTRY:
        if retr >= level - 0.02:
            prev = cs[-1 - entry_n:-1]
            if len(prev) == entry_n and k.c < min(x.l for x in prev) and k.c > b:
                return {"level": level, "retrace": retr, "impulse": (a - b) / a, "high": c_high, "low": b,
                        "entry_n": entry_n}
            return None
    return None


def _in_fib_zone_long(cs: list[Candle], swing_pct: float) -> bool:
    """Is the latest low inside a 38.2-61.8% correction of an impulse up (for candlestick setups)?"""
    n = len(cs)
    if n < 5:
        return False
    peak_i = max(range(n - 1), key=lambda i: cs[i].h)
    if peak_i < 1 or peak_i >= n - 1:
        return False
    start_i = min(range(peak_i), key=lambda i: cs[i].l)
    a, b = cs[start_i].l, cs[peak_i].h
    if a <= 0 or (b - a) / a < swing_pct / 100:
        return False
    low = min(c.l for c in cs[peak_i + 1:])
    return low > a and 0.382 - 0.02 <= (b - low) / (b - a) <= 0.786


def _in_fib_zone_short(cs: list[Candle], swing_pct: float) -> bool:
    flipped = [Candle(-c.o, -c.l, -c.h, -c.c) for c in cs]
    n = len(flipped)
    if n < 5:
        return False
    peak_i = max(range(n - 1), key=lambda i: flipped[i].h)
    if peak_i < 1 or peak_i >= n - 1:
        return False
    start_i = min(range(peak_i), key=lambda i: flipped[i].l)
    top, bottom = -flipped[start_i].l, -flipped[peak_i].h
    if bottom <= 0 or (top - bottom) / top < swing_pct / 100:
        return False
    high = max(c.h for c in cs[peak_i + 1:])
    return high < top and 0.382 - 0.02 <= (high - bottom) / (top - bottom) <= 0.786


# ---------- 3-point chart patterns (ch. 2-3) ----------
def chart_long(cs: list[Candle], swing_pct: float) -> str | None:
    if len(cs) < 5:
        return None
    piv = swings(cs[:-1], swing_pct)
    close = cs[-1].c
    prev_close = cs[-2].c
    lows = [p for p in piv if p[2] == "L"]
    highs = [p for p in piv if p[2] == "H"]
    # three rising valleys: buy on a close above the second peak (between valley 2 and valley 3)
    if len(lows) >= 3:
        v1, v2, v3 = lows[-3:]
        mid = [h for h in highs if v2[0] < h[0] < v3[0]]
        if v1[1] < v2[1] < v3[1] and mid and close > mid[-1][1] >= prev_close:
            return "three rising valleys"
    # double bottom: two valleys within 3%, close above the peak between them
    if len(lows) >= 2:
        l1, l2 = lows[-2:]
        mid = [h for h in highs if l1[0] < h[0] < l2[0]]
        if mid and abs(l2[1] - l1[1]) / l1[1] <= 0.03 and close > mid[-1][1] >= prev_close:
            return "double bottom"
    return None


def chart_short(cs: list[Candle], swing_pct: float) -> str | None:
    if len(cs) < 5:
        return None
    piv = swings(cs[:-1], swing_pct)
    close = cs[-1].c
    prev_close = cs[-2].c
    lows = [p for p in piv if p[2] == "L"]
    highs = [p for p in piv if p[2] == "H"]
    if len(highs) >= 3:
        p1, p2, p3 = highs[-3:]
        mid = [lo for lo in lows if p2[0] < lo[0] < p3[0]]
        if p1[1] > p2[1] > p3[1] and mid and close < mid[-1][1] <= prev_close:
            return "three falling peaks"
    if len(highs) >= 2:
        h1, h2 = highs[-2:]
        mid = [lo for lo in lows if h1[0] < lo[0] < h2[0]]
        if mid and abs(h2[1] - h1[1]) / h1[1] <= 0.03 and close < mid[-1][1] <= prev_close:
            return "double top"
    return None


# ---------- the check every strategy calls ----------
def book_signal(cs: list[Candle], side: str = "long", swing_pct: float = 10.0) -> dict:
    """{"ok": bool, "pattern": name, "why": plain-English reason}. side: "long" or "short"."""
    if len(cs) < 5:
        return {"ok": False, "pattern": None, "why": f"only {len(cs)} candles so far, the book's patterns need 5+"}
    trend = swing_pct / 2
    if side == "long":
        veto = bearish_candle(cs, trend)
        if not veto and cs[-1].c <= cs[-2].h:          # a pattern one candle back counts unless price closed above it
            veto = bearish_candle(cs[:-1], trend)
        if veto:
            return {"ok": False, "pattern": None, "why": f"{veto} on the chart (the book says don't buy)"}
        fib = fib_long(cs, swing_pct)
        if fib:
            return {"ok": True, "pattern": f"{fib['level'] * 100:.1f}% Fibonacci correction",
                    "why": (f"{fib['impulse'] * 100:.0f}% impulse up, corrected {fib['retrace'] * 100:.0f}%, "
                            f"then broke the previous {fib['entry_n']} candle high{'s' if fib['entry_n'] > 1 else ''}"),
                    "stop": fib["low"]}
        chart = chart_long(cs, swing_pct)
        if chart:
            return {"ok": True, "pattern": chart, "why": f"{chart} completed on a close"}
        candle = bullish_candle(cs, trend)
        if candle and _in_fib_zone_long(cs, swing_pct):
            return {"ok": True, "pattern": f"{candle} at a Fibonacci correction",
                    "why": f"{candle} inside a 38.2–61.8% correction of the last impulse"}
        return {"ok": False, "pattern": None, "why": "no pattern from the book yet"}
    veto = bullish_candle(cs, trend)
    if not veto and cs[-1].c >= cs[-2].l:
        veto = bullish_candle(cs[:-1], trend)
    if veto:
        return {"ok": False, "pattern": None, "why": f"{veto} on the chart (the book says don't short)"}
    fib = fib_short(cs, swing_pct)
    if fib:
        return {"ok": True, "pattern": f"{fib['level'] * 100:.1f}% Fibonacci correction (short)",
                "why": (f"{fib['impulse'] * 100:.0f}% impulse down, bounced {fib['retrace'] * 100:.0f}%, "
                        f"then broke the previous {fib['entry_n']} candle low{'s' if fib['entry_n'] > 1 else ''}"),
                "stop": fib["high"]}
    chart = chart_short(cs, swing_pct)
    if chart:
        return {"ok": True, "pattern": chart, "why": f"{chart} completed on a close"}
    candle = bearish_candle(cs, trend)
    if candle and _in_fib_zone_short(cs, swing_pct):
        return {"ok": True, "pattern": f"{candle} at a Fibonacci correction",
                "why": f"{candle} inside a 38.2–61.8% bounce of the last fall"}
    return {"ok": False, "pattern": None, "why": "no pattern from the book yet"}
