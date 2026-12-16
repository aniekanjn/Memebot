"""Rule finder for the launch strategies.

Every qualifying launch is "shadow-tested": the bot records its price and the SOL in its
bonding curve for 10 minutes, whether it trades it or not. Each recorded launch is replayed
against many rules:

  entry timing   buy at once, or wait 30, 60 or 120 seconds (more than half of creators
                 sell within 60 s, so waiting lets the bot see who dumped)
  entry filters  creator buy size, serial launchers, no dump while waiting, SOL still
                 flowing in, curve progress (19-80 SOL really in the curve) and buying
                 pressure in the last ~10 seconds
  exits          take-profit (or none), stop-loss, trailing stop, maximum hold time.
                 Meme coin returns are heavy-tailed: a low take-profit cuts off the rare
                 runners that pay for the many small losses, so trailing stops are tested too.

The best rule is picked on the OLDER 60% of launches and checked on the NEWER 40% it never
saw. It only counts if the newer-launch result is above zero with 95% confidence AND at
least 6 of the 10 best rules agree.
"""
from __future__ import annotations

import json
import sqlite3
from itertools import product
from math import sqrt
from statistics import mean, pstdev

# Pump.fun's bonding-curve fee is 1.25% per buy and per sell; about 1% more for the priority
# tip on a small trade. Price impact and the delay before a fill are modelled separately.
COST_PER_SIDE = 0.0225
VIRTUAL_SOL_START = 30.0       # a Pump.fun curve starts with 30 virtual SOL
FORMAT = 3                     # version of the recorded data this finder understands

DELAYS = [0, 30, 60, 120]
TAKE_PROFITS = [1.15, 1.3, 2.0, None]      # None = no take-profit: the trailing stop or time does the work
STOP_LOSSES = [0.85, 0.7]
TRAILS = [None, 0.25]                      # trailing stop distance from the peak, once up 20%
TRAIL_ACTIVATE = 1.2
HOLDS_SEC = [120, 300, 600]
EXIT_GRID = [(tp, sl, tr, h) for tp in TAKE_PROFITS for sl in STOP_LOSSES for tr in TRAILS for h in HOLDS_SEC
             if not (tp is None and tr is None)]   # no take-profit needs a trailing stop

# exits scored on every launch for the app's signal rows, but not searched by the rule finder
SCALP_EXIT = (1.14, 0.79, None, 300)     # Launch scalper: +14% / −21%, 5 min
RISE_WINDOW, RISE_SECS, RISE_FLOW = 60, 6, 0.5   # scalper waits up to 60 s for 0.5+ SOL of buying in 6 s
EXTRA_EXITS = [SCALP_EXIT]

# Launch momentum (mid-curve): its entry replayed with several exits, to tune it from data
MOMO_EXITS = [
    ((1.08, 0.82, None, 360), "now: +8% / −18%"),
    ((1.08, 0.90, None, 360), "tighter stop: +8% / −10%"),
    ((1.05, 0.82, None, 360), "faster profit: +5% / −18%"),
    ((1.15, 0.82, None, 360), "bigger profit: +15% / −18%"),
]

DEV_MINS = [0.3, 1.0]
DEV_MAXES = [None, 2.0]
CREATOR_MAXES = [None, 1]       # 1 = creator's first launch in the last 24 hours
NO_DUMPS = [False, True]
INFLOW_MINS = [None, 1.0]       # SOL added to the curve between first price and entry
CURVE_BANDS = [None, (19.0, 80.0)]   # SOL really in the curve at entry (mid-curve)
FLOW_MINS = [None, 0.25]        # net SOL into the curve over the ~10 s before entry

CURRENT_RULE = (0, 1.3, 0.7, None, 300)   # Launch sniper now: delay, tp, sl, trail, hold
DUMP_MIN_SOL = 0.5


def exit_key(delay: int, tp, sl: float, trail, hold: int) -> str:
    return f"{delay}|{'-' if tp is None else f'{tp:g}'}|{sl:g}|{'-' if trail is None else f'{trail:g}'}|{hold}"


BOOK_CANDLE_SEC, BOOK_SWING_PCT = 10, 10       # default for the live launch strategies
# Book settings the tuner tries: (candle length in seconds, smallest impulse wave in %)
BOOK_GRID = [(10, 6), (10, 10), (10, 15), (20, 6), (20, 10), (20, 15)]
BEST_EXIT = (1.15, 0.85, None, 360)             # Best of the research: +15% / −15%, 6 min
SURV_EXIT = (None, 0.8, 0.25, 600)
# Exit tuner: take-profit x stop-loss combinations replayed on each strategy's own entry
SCALP_EXIT_GRID = [(tp, sl, None, 300) for tp in (1.08, 1.14, 1.2, 1.3) for sl in (0.9, 0.85, 0.79)] + [(1.75, 0.85, None, 300)]
MOMO_EXIT_GRID = [(tp, sl, None, 360) for tp in (1.08, 1.12, 1.15, 1.2) for sl in (0.9, 0.85, 0.82)] + [(1.75, 0.85, None, 360)]
USER_SCALP_EXIT, USER_MOMO_EXIT = (1.75, 0.85, None, 300), (1.75, 0.85, None, 360)              # Launch survivors: trailing 25% once up 20%, −20% stop, 10 min


def _book_ok_at(path: list[tuple], candle_sec: float = BOOK_CANDLE_SEC, swing: float = BOOK_SWING_PCT):
    """book_ok(i): would the book's rules allow a buy at read i? Checked on finished candles,
    re-evaluated once per new candle (as the live bot does in effect)."""
    import patterns
    pts = [(pt[0], pt[1]) for pt in path]
    cache: dict[int, bool] = {}

    def ok(i: int) -> bool:
        k = int((path[i][0] - path[0][0]) // candle_sec)
        if k not in cache:
            cs = patterns.candles_from_points(pts[:i + 1], candle_sec, path[i][0])
            cache[k] = patterns.book_signal(cs, "long", swing)["ok"]
        return cache[k]
    return ok


def tune_key(strategy: str, candle_sec: float, swing: float) -> str:
    return f"tb{candle_sec:g}_{swing:g}|{strategy}"


def _first(path: list[tuple], cond, until: float) -> int | None:
    """Index of the read after the first read meeting cond (the order fills a read later)."""
    for i in range(1, len(path) - 1):
        if path[i][0] > until or path[i][2]:
            return None
        if cond(i):
            nxt = i + 1
            return nxt if nxt < len(path) - 1 and not path[nxt][2] else None
    return None


def _rising_at(path: list[tuple], i: int) -> bool:
    t = path[i][0]
    win = [pt for pt in path[:i + 1] if pt[0] >= t - RISE_SECS - 0.5]
    return _v(path[i]) - _v(win[0]) >= RISE_FLOW and _v(path[i]) > _v(path[i - 1])


def _momentum_at(path: list[tuple], i: int) -> bool:
    t, v = path[i][0], _v(path[i])
    if t < 60 or not (19 <= v - VIRTUAL_SOL_START <= 80):
        return False
    win = [pt for pt in path[:i + 1] if pt[0] >= t - 10]
    return v - _v(win[0]) >= 0.25 and v > _v(path[i - 1])


def _rise_index(path: list[tuple]) -> int | None:
    """Where the scalper would buy: the read AFTER the first one (within 60 s) showing net buying of
    0.5+ SOL over the last 6 s and a higher price than the read before."""
    for i in range(1, len(path) - 1):
        t = path[i][0]
        if t > RISE_WINDOW or path[i][2]:
            return None
        win = [pt for pt in path[:i + 1] if pt[0] >= t - RISE_SECS - 0.5]
        if _v(path[i]) - _v(win[0]) >= RISE_FLOW and _v(path[i]) > _v(path[i - 1]):
            nxt = i + 1
            return nxt if nxt < len(path) - 1 and not path[nxt][2] else None
    return None


def _momentum_index(path: list[tuple]) -> int | None:
    """Where Launch momentum would buy: first read 60–300 s in with 19–80 SOL really in the curve,
    0.25+ SOL of net buying over the last 10 s and SOL still rising; it fills at the next read."""
    for i in range(1, len(path) - 1):
        t, v = path[i][0], _v(path[i])
        if t > 300 or path[i][2]:
            return None
        if t < 60 or not (19 <= v - VIRTUAL_SOL_START <= 80):
            continue
        win = [pt for pt in path[:i + 1] if pt[0] >= t - 10]
        if v - _v(win[0]) >= 0.25 and v > _v(path[i - 1]):
            nxt = i + 1
            return nxt if nxt < len(path) - 1 and not path[nxt][2] else None
    return None


def _exits_from(path: list[tuple], start: int, exits=None) -> dict[tuple, float]:
    """Net return of every exit rule when buying at path[start]."""
    t_in, p0 = path[start][0], path[start][1]
    entry = p0 * (1 + COST_PER_SIDE)
    out = {}
    for tp, sl, trail, hold in (exits or EXIT_GRID + EXTRA_EXITS):
        exit_px = path[-1][1]
        peak = p0
        for pt in path[start + 1:]:
            t, p, done = pt[0], pt[1], pt[2]
            peak = max(peak, p)
            m = p / entry
            trailing = trail is not None and peak >= entry * TRAIL_ACTIVATE and p <= peak * (1 - trail)
            if (tp is not None and m >= tp) or m <= sl or trailing or t - t_in >= hold or done:
                exit_px = p
                break
        out[(tp, sl, trail, hold)] = exit_px * (1 - COST_PER_SIDE) / entry - 1
    return out


def _v(pt) -> float:
    return pt[3] if len(pt) > 3 else 0.0


def simulate(path: list[tuple], dev_sol: float, launch_px: float) -> dict:
    """path: [(seconds since first price, price_sol, graduated, v_sol)].
    Returns entry features for each delay and the net return of every exit rule."""
    feats, results = {"_v": FORMAT}, {}
    if len(path) < 2:
        return {"feats": feats, "results": results}
    v0 = _v(path[0])
    for d in DELAYS:
        idx = next((i for i, pt in enumerate(path) if pt[0] >= d), None)
        if idx is None or idx >= len(path) - 1 or path[idx][2]:
            continue
        t_d, p, v = path[idx][0], path[idx][1], _v(path[idx])
        peak_v = max(_v(pt) for pt in path[:idx + 1])
        before = [pt for pt in path[:idx + 1] if pt[0] >= t_d - 10]
        feats[str(d)] = {
            "above": (p / launch_px - 1) * 100 if launch_px else 0.0,
            "inflow": v - v0,
            "dumped": peak_v - v >= max(DUMP_MIN_SOL, 0.5 * dev_sol) if d > 0 else False,
            "real": v - VIRTUAL_SOL_START,
            "flow": v - _v(before[0]) if d > 0 and before else 0.0,
        }
        for (tp, sl, tr, hold), r in _exits_from(path, idx).items():
            results[exit_key(d, tp, sl, tr, hold)] = r
    mi = _momentum_index(path)
    if mi is not None:
        results[exit_key("best", *BEST_EXIT)] = _exits_from(path, mi, [BEST_EXIT])[BEST_EXIT]
        ex = [e for e, _ in MOMO_EXITS]
        for e, r in _exits_from(path, mi, ex).items():
            results[exit_key("mom", *e)] = r
    # the book's rules: buy only on one of its patterns (alone, and on top of the scalper / momentum entries)
    book_ok = _book_ok_at(path)
    bi = _first(path, book_ok, 300)
    if bi is not None:
        for e, r in _exits_from(path, bi, [SCALP_EXIT, MOMO_EXITS[0][0]]).items():
            results[exit_key("book", *e)] = r
    rbi = _first(path, lambda i: _rising_at(path, i) and book_ok(i), 180)
    if rbi is not None:
        res = _exits_from(path, rbi, [SCALP_EXIT] + SCALP_EXIT_GRID)
        results[exit_key("risebook", *SCALP_EXIT)] = res[SCALP_EXIT]
        for e in SCALP_EXIT_GRID:
            results[exit_key("xtrb", *e)] = res[e]
    mbi = _first(path, lambda i: _momentum_at(path, i) and book_ok(i), 300)
    if mbi is not None:
        e = MOMO_EXITS[0][0]
        res = _exits_from(path, mbi, [e, BEST_EXIT] + MOMO_EXIT_GRID)
        results[exit_key("mombook", *e)] = res[e]
        results[exit_key("bestbook", *BEST_EXIT)] = res[BEST_EXIT]
        for g in MOMO_EXIT_GRID:
            results[exit_key("xtmb", *g)] = res[g]
    # the tuner: the same three launch entries under each book setting
    for cs_sec, sw in BOOK_GRID:
        ok = book_ok if (cs_sec, sw) == (BOOK_CANDLE_SEC, BOOK_SWING_PCT) else _book_ok_at(path, cs_sec, sw)
        i1 = _first(path, lambda i: _rising_at(path, i) and ok(i), 180)
        if i1 is not None:
            results[tune_key("scalp", cs_sec, sw)] = _exits_from(path, i1, [SCALP_EXIT])[SCALP_EXIT]
        i2 = _first(path, lambda i: _momentum_at(path, i) and ok(i), 300)
        if i2 is not None:
            e = MOMO_EXITS[0][0]
            results[tune_key("mom", cs_sec, sw)] = _exits_from(path, i2, [e])[e]
        i3 = _first(path, lambda i: path[i][0] >= 60 and ok(i), 180)
        if i3 is not None:
            results[tune_key("surv", cs_sec, sw)] = _exits_from(path, i3, [SURV_EXIT])[SURV_EXIT]
    ri = _rise_index(path)
    if ri is not None:
        results[exit_key("rise", *SCALP_EXIT)] = _exits_from(path, ri, [SCALP_EXIT])[SCALP_EXIT]
    return {"feats": feats, "results": results}


def load_rows(db_path: str, limit: int = 4000) -> list[dict]:
    try:
        db = sqlite3.connect(db_path)
        cols = [r[1] for r in db.execute("PRAGMA table_info(launch_shadow)")]
        if "feats" not in cols:
            db.close()
            return []
        rows = db.execute(
            "SELECT ts, dev_sol, creator_n, feats, results FROM launch_shadow WHERE feats LIKE ? "
            "ORDER BY ts DESC LIMIT ?", (f'%"_v": {FORMAT}%', limit)
        ).fetchall()
        db.close()
    except sqlite3.Error:
        return []
    out = [{"ts": r[0], "dev_sol": r[1], "creator_n": r[2] or 1, "feats": json.loads(r[3]),
            "results": json.loads(r[4])} for r in rows]
    out.reverse()   # oldest first
    return out


MIN_TEST_T = 1.65       # newer-launch result must be above zero with 95% confidence (one-sided)
MIN_TEST_N = 50
MIN_TOP_HELD = 6        # of the 10 best rules on older launches, at least 6 must also win on newer ones


def _stats(rets: list[float]) -> dict:
    if not rets:
        return {"n": 0, "avg": None, "win": None, "t": None}
    n, avg = len(rets), mean(rets)
    sd = pstdev(rets) if n > 1 else 0.0
    t = avg / (sd / sqrt(n)) if sd > 0 else (float("inf") if avg > 0 else 0.0)
    return {"n": n, "avg": avg, "win": sum(1 for r in rets if r > 0) / n, "t": t}


def passes(row: dict, f: dict) -> bool:
    """Does a recorded launch pass a rule's entry filters (f)?"""
    ft = row["feats"].get(str(f["delay"]))
    if ft is None:
        return False
    if row["dev_sol"] < f["dev_min"]:
        return False
    if f["dev_max"] is not None and row["dev_sol"] > f["dev_max"]:
        return False
    if f["creator_max"] is not None and row["creator_n"] > f["creator_max"]:
        return False
    if f["inflow_min"] is not None and ft["inflow"] < f["inflow_min"]:
        return False
    if f["no_dump"] and ft["dumped"]:
        return False
    if f["curve"] is not None and not (f["curve"][0] <= ft.get("real", 0) <= f["curve"][1]):
        return False
    if f["flow_min"] is not None and ft.get("flow", 0) < f["flow_min"]:
        return False
    return True


def find_rule(rows: list[dict], min_train: int = 40, min_test: int = 25) -> dict:
    """Best rule on older launches, checked on newer ones."""
    n = len(rows)
    report = {"launches": n, "validated": False, "best": None, "top_checked": 0, "top_held": 0,
              "current": None, "by_dev": [], "by_signal": [], "rules_tested": 0, "needed": 0}
    if n == 0:
        report["needed"] = 200
        return report
    ck = exit_key(*CURRENT_RULE)
    report["current"] = _stats([r["results"][ck] for r in rows if r["dev_sol"] >= 1.0 and ck in r["results"]])
    for lo, hi, label in [(0.3, 0.5, "0.3–0.5 SOL"), (0.5, 1, "0.5–1 SOL"), (1, 2, "1–2 SOL"),
                          (2, 5, "2–5 SOL"), (5, 1e9, "5+ SOL")]:
        report["by_dev"].append({"label": label, **_stats([r["results"][ck] for r in rows
                                                          if lo <= r["dev_sol"] < hi and ck in r["results"]])})

    k2 = exit_key(0, 1.3, 0.7, None, 120)
    k60 = exit_key(60, 1.3, 0.7, None, 300)
    krun = exit_key(60, None, 0.85, 0.25, 600)
    kmom = exit_key(60, 1.15, 0.85, None, 300)
    kscalp = exit_key(0, *SCALP_EXIT)
    krise = exit_key("rise", *SCALP_EXIT)

    def f60(r):
        return r["feats"].get("60") or {}

    signals = [
        ("Buy at once, out after 5 min (current)", lambda r: ck in r["results"], ck),
        ("Buy at once, out after 2 min (before)", lambda r: k2 in r["results"], k2),
        ("Scalper, buying at once: +14% / −21%, 5 min", lambda r: kscalp in r["results"] and r["dev_sol"] >= 1.0, kscalp),
        ("Scalper, buying only once it rises: +14% / −21%, 5 min",
         lambda r: krise in r["results"] and r["dev_sol"] >= 1.0, krise),
        ("Wait 60 s, any coin", lambda r: k60 in r["results"], k60),
        ("Wait 60 s, creator did not dump", lambda r: k60 in r["results"] and not f60(r).get("dumped"), k60),
        ("Wait 60 s, no dump, let winners run (−15% stop, trailing 25%)",
         lambda r: krun in r["results"] and not f60(r).get("dumped"), krun),
        ("Wait 60 s, mid-curve with buying pressure (+15% / −15%)",
         lambda r: kmom in r["results"] and 19 <= f60(r).get("real", 0) <= 80 and f60(r).get("flow", 0) >= 0.25, kmom),
        ("Creator's first launch today", lambda r: ck in r["results"] and r["creator_n"] <= 1, ck),
        ("Creator launched 2+ today", lambda r: ck in r["results"] and r["creator_n"] > 1, ck),
        ("Creator buy over 2 SOL", lambda r: ck in r["results"] and r["dev_sol"] > 2, ck),
    ]
    kb_s, kb_m = exit_key("book", *SCALP_EXIT), exit_key("book", *MOMO_EXITS[0][0])
    krb, kmb = exit_key("risebook", *SCALP_EXIT), exit_key("mombook", *MOMO_EXITS[0][0])
    kbest, kbestb = exit_key("best", *BEST_EXIT), exit_key("bestbook", *BEST_EXIT)
    best_ok = lambda r: r["dev_sol"] <= 2.0 and r["creator_n"] <= 1   # noqa: E731
    ku_s, ku_m = exit_key("xtrb", *USER_SCALP_EXIT), exit_key("xtmb", *USER_MOMO_EXIT)
    signals += [
        ("Your exits (+75% / −15%) on the scalper's buys, 5 min", lambda r: ku_s in r["results"] and r["dev_sol"] >= 1.0, ku_s),
        ("Your exits (+75% / −15%) on momentum buys, 6 min", lambda r: ku_m in r["results"], ku_m),
        ("Best of the research: mid-curve, first-time creator, ≤2 SOL buy, +15% / −15%, 6 min",
         lambda r: kbest in r["results"] and best_ok(r), kbest),
        ("Best of the research, with book pattern", lambda r: kbestb in r["results"] and best_ok(r), kbestb),
        ("Book pattern only, any coin: +14% / −21%, 5 min", lambda r: kb_s in r["results"], kb_s),
        ("Book pattern only, any coin: +8% / −18%, 6 min", lambda r: kb_m in r["results"], kb_m),
        ("Scalper with book pattern: +14% / −21%, 5 min",
         lambda r: krb in r["results"] and r["dev_sol"] >= 1.0, krb),
        ("Launch momentum with book pattern: +8% / −18%, 6 min", lambda r: kmb in r["results"], kmb),
    ]
    for e, lab in MOMO_EXITS:
        km = exit_key("mom", *e)
        signals.append((f"Launch momentum, {lab}, 6 min", lambda r, km=km: km in r["results"], km))
    for label, ok, key in signals:
        report["by_signal"].append({"label": label, **_stats([r["results"][key] for r in rows if ok(r)])})

    split = int(n * 0.6)
    train, test = rows[:split], rows[split:]
    if len(train) < min_train or len(test) < min_test:
        report["needed"] = max(0, int(max(min_train / 0.6, min_test / 0.4)) - n)
        return report

    scored = []
    for delay, dev_min, dev_max, creator_max, no_dump, inflow_min, curve, flow_min in product(
            DELAYS, DEV_MINS, DEV_MAXES, CREATOR_MAXES, NO_DUMPS, INFLOW_MINS, CURVE_BANDS, FLOW_MINS):
        if delay == 0 and (no_dump or inflow_min is not None or flow_min is not None):
            continue        # nothing to observe before an instant buy
        f = {"delay": delay, "dev_min": dev_min, "dev_max": dev_max, "creator_max": creator_max,
             "no_dump": no_dump, "inflow_min": inflow_min, "curve": curve, "flow_min": flow_min}
        tr = [r for r in train if passes(r, f)]
        if len(tr) < min_train:
            continue
        te = [r for r in test if passes(r, f)]
        for tp, sl, trail, hold in EXIT_GRID:
            k = exit_key(delay, tp, sl, trail, hold)
            tr_s = _stats([r["results"][k] for r in tr if k in r["results"]])
            if tr_s["n"] < min_train:
                continue
            te_s = _stats([r["results"][k] for r in te if k in r["results"]])
            scored.append({**f, "tp": tp, "sl": sl, "trail": trail, "hold": hold, "train": tr_s, "test": te_s})
    report["rules_tested"] = len(scored)
    if not scored:
        report["needed"] = min_train
        return report

    def reliability(x):
        tt = x["train"]["t"]
        if tt is None:
            return -1e9
        return tt if tt != float("inf") else 1e9    # no spread at all: perfectly consistent
    # rank by reliability (t-score), not raw average: a rule backed by many launches beats a rule
    # that filtered its way down to a few lucky ones
    scored.sort(key=reliability, reverse=True)
    best = scored[0]
    report["best"] = best
    top = [x for x in scored[:10] if x["test"]["n"] >= min_test]
    report["top_checked"] = len(top)
    report["top_held"] = sum(1 for x in top if x["test"]["avg"] > 0)
    # Thousands of rules are tested, so the best one always looks good by luck on older launches,
    # and sometimes on newer ones too. It only counts if the newer-launch result is statistically
    # solid AND most of the top rules agree (a real pattern lifts many similar rules, luck lifts one).
    report["validated"] = (best["train"]["avg"] > 0 and best["test"]["n"] >= max(min_test, MIN_TEST_N)
                           and best["test"]["avg"] > 0 and (best["test"]["t"] or 0) >= MIN_TEST_T
                           and report["top_held"] >= MIN_TOP_HELD)
    return report


def rule_overrides(best: dict) -> dict:
    """Settings for the learned strategy from a validated rule."""
    curve = best.get("curve")
    return {
        "launch_delay_sec": best["delay"], "launch_min_dev_sol": best["dev_min"],
        "launch_max_dev_sol": best["dev_max"], "launch_max_creator_launches": best["creator_max"],
        "launch_min_inflow_sol": best["inflow_min"], "launch_require_no_dump": best["no_dump"],
        "launch_max_above_pct": None,
        "launch_min_real_sol": curve[0] if curve else None, "launch_max_real_sol": curve[1] if curve else None,
        "launch_min_recent_flow": best.get("flow_min"),
        "take_profits": [(best["tp"], 1.0)] if best["tp"] is not None else [],
        "stop_loss_pct": round((1 - best["sl"]) * 100, 4),
        "trailing_stop_pct": round(best["trail"] * 100, 4) if best.get("trail") is not None else 30.0,
        "trail_activate_mult": TRAIL_ACTIVATE if best.get("trail") is not None else None,
        "time_stop_min": best["hold"] / 60, "time_stop_min_gain_pct": 100000,
    }


# ---------- book tuner ----------
TUNE_STRATEGIES = {
    "launch_scalp": ("scalp", lambda r: r["dev_sol"] >= 1.0),
    "launch_momentum": ("mom", lambda r: True),
    "launch_survivor": ("surv", lambda r: 0.3 <= r["dev_sol"] <= 2.0 and r["creator_n"] <= 1
                        and not (r["feats"].get("60") or {}).get("dumped", True)
                        and (r["feats"].get("60") or {}).get("inflow", 0) >= 1.0),
}
TUNE_MIN_TEST = 30


def tune_book(rows: list[dict]) -> dict:
    """For each launch strategy: which book setting (candle length, swing size) works best?
    Picked on the older 60% of launches, kept only if it also makes money on the newer 40%
    (95% confidence) AND beats the default there. Otherwise the default stays."""
    out = {}
    for sid, (name, keep) in TUNE_STRATEGIES.items():
        rs = [r for r in rows if keep(r)]
        split = int(len(rs) * 0.6)
        train, test = rs[:split], rs[split:]
        scored = []
        for cs_sec, sw in BOOK_GRID:
            k = tune_key(name, cs_sec, sw)
            tr = _stats([r["results"][k] for r in train if k in r["results"]])
            te = _stats([r["results"][k] for r in test if k in r["results"]])
            scored.append({"candle": cs_sec, "swing": sw, "train": tr, "test": te,
                           "all": _stats([r["results"][k] for r in rs if k in r["results"]])})
        default = next(x for x in scored if (x["candle"], x["swing"]) == (BOOK_CANDLE_SEC, BOOK_SWING_PCT))
        ranked = sorted([x for x in scored if x["train"]["n"] >= 20],
                        key=lambda x: (x["train"]["t"] if x["train"]["t"] not in (None, float("inf")) else
                                       (1e9 if x["train"]["t"] == float("inf") else -1e9)), reverse=True)
        best = ranked[0] if ranked else None
        ok = bool(best and best["train"]["avg"] > 0 and best["test"]["n"] >= TUNE_MIN_TEST
                  and best["test"]["avg"] > 0 and (best["test"]["t"] or 0) >= MIN_TEST_T
                  and (default["test"]["avg"] is None or best["test"]["avg"] > default["test"]["avg"]))
        chosen = best if ok else default
        out[sid] = {"candle": chosen["candle"], "swing": chosen["swing"], "validated": ok,
                    "result": chosen["all"], "tested": len(rs), "options": scored}
    return out


# ---------- exit tuner ----------
# strategy -> (replayed entry, which launches it trades, its current exit, the exits to try)
EXIT_TUNE = {
    "launch_scalp": ("xtrb", lambda r: r["dev_sol"] >= 1.0, SCALP_EXIT, SCALP_EXIT_GRID),
    "launch_momentum": ("xtmb", lambda r: True, MOMO_EXITS[0][0], MOMO_EXIT_GRID),
    "launch_best": ("xtmb", lambda r: r["dev_sol"] <= 2.0 and r["creator_n"] <= 1, BEST_EXIT, MOMO_EXIT_GRID),
}


def tune_exits(rows: list[dict]) -> dict:
    """For each strategy: which take-profit / stop-loss works best on its own entries?
    Chosen on the older 60% of launches; switched on only if it also makes money on the newer 40%
    with 95% confidence AND beats the current exit there. Otherwise the current exit stays."""
    out = {}
    for sid, (entry, keep, current, grid) in EXIT_TUNE.items():
        rs = [r for r in rows if keep(r)]
        split = int(len(rs) * 0.6)
        train, test = rs[:split], rs[split:]
        cur_k = exit_key(entry, *current)
        scored = []
        for e in grid:
            k = exit_key(entry, *e)
            scored.append({"exit": e, "train": _stats([r["results"][k] for r in train if k in r["results"]]),
                           "test": _stats([r["results"][k] for r in test if k in r["results"]]),
                           "all": _stats([r["results"][k] for r in rs if k in r["results"]])})
        cur = next((x for x in scored if x["exit"] == current), None)
        if cur is None:          # current exit is not in the grid: score it on the same launches
            cur = {"exit": current, "test": _stats([r["results"][cur_k] for r in test if cur_k in r["results"]]),
                   "all": _stats([r["results"][cur_k] for r in rs if cur_k in r["results"]])}

        def t_of(x):
            tt = x["train"]["t"]
            return -1e9 if tt is None else (1e9 if tt == float("inf") else tt)
        ranked = sorted([x for x in scored if x["train"]["n"] >= 20], key=t_of, reverse=True)
        best = ranked[0] if ranked else None
        ok = bool(best and best["train"]["avg"] > 0 and best["test"]["n"] >= TUNE_MIN_TEST
                  and best["test"]["avg"] > 0 and (best["test"]["t"] or 0) >= MIN_TEST_T
                  and (cur["test"]["avg"] is None or best["test"]["avg"] > cur["test"]["avg"]))
        chosen = best if ok else cur
        out[sid] = {"exit": chosen["exit"], "validated": ok, "result": chosen["all"], "tested": len(rs),
                    "current": current}
    return out
