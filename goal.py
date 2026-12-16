"""Your goal: +10% in 4 hours, at least twice.

Every strategy's balance is recorded each minute. This module measures, per strategy:
  last_4h   change over the last 4 hours (or since it started, if younger)
  best_4h   the best 4-hour change seen in the last 24 hours
  hits      how many separate 4-hour blocks reached the goal
and decides which strategies to pause automatically: one that has had a full day and enough
trades, lost money over that day, and never came anywhere near the goal in any 4-hour stretch.
The bot keeps at least two strategies running, and you can switch a paused one back on in Settings.
"""
from __future__ import annotations

GOAL_PCT = 10.0
WINDOW_MIN = 240                 # 4 hours
PAUSE_AFTER_MIN = 24 * 60        # judge a strategy only after a full day
PAUSE_MIN_TRADES = 15
PAUSE_IF_BEST_BELOW_PCT = 3.0    # never even reached +3% in any 4 hours
NEVER_PAUSE = {"launch_learned"}     # idle until a rule is proven; costs nothing
KEEP_RUNNING = 2


def _value_at(hist: list[tuple], ts: float):
    """Balance at or just before time ts (history is [(time, balance)] oldest first)."""
    best = None
    for t, v in hist:
        if t <= ts:
            best = v
        else:
            break
    return best


def measure(hist: list[tuple], now: float) -> dict:
    hist = [h for h in hist if h[1] and h[1] > 0]
    if len(hist) < 2:
        return {"last_4h": None, "best_4h": None, "hits": 0, "minutes": 0}
    start_t, cur = hist[0][0], hist[-1][1]
    minutes = (hist[-1][0] - start_t) / 60
    base = _value_at(hist, now - WINDOW_MIN * 60) or hist[0][1]
    last = (cur / base - 1) * 100
    # best 4 hours: for each minute, compare with the lowest balance in the 4 hours before it
    best, j = None, 0
    for i, (t, v) in enumerate(hist):
        while hist[j][0] < t - WINDOW_MIN * 60:
            j += 1
        lo = min(x[1] for x in hist[j:i + 1])
        ch = (v / lo - 1) * 100
        best = ch if best is None else max(best, ch)
    # separate 4-hour blocks (from the start of the record) that reached the goal
    hits, block_start = 0, hist[0]
    for t, v in hist:
        if t - block_start[0] >= WINDOW_MIN * 60:
            if (v / block_start[1] - 1) * 100 >= GOAL_PCT:
                hits += 1
            block_start = (t, v)
    if (hist[-1][1] / block_start[1] - 1) * 100 >= GOAL_PCT and hist[-1][0] > block_start[0]:
        hits += 1            # the current block has already reached the goal
    return {"last_4h": last, "best_4h": best, "hits": hits, "minutes": minutes,
            "day": (cur / hist[0][1] - 1) * 100}


def should_pause(sid: str, m: dict, finished_trades: int) -> str | None:
    """Reason to pause this strategy, or None."""
    if sid in NEVER_PAUSE or m["minutes"] < PAUSE_AFTER_MIN - 5 or finished_trades < PAUSE_MIN_TRADES:
        return None
    if m.get("day") is not None and m["day"] < 0 and (m["best_4h"] or 0) < PAUSE_IF_BEST_BELOW_PCT:
        return (f"lost {m['day']:.1f}% over a day of {finished_trades} trades and never gained more than "
                f"{m['best_4h'] or 0:.1f}% in any 4 hours, so +{GOAL_PCT:.0f}% in 4 hours is out of reach")
    return None
