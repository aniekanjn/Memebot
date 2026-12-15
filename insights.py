"""Rule finder for the launch strategies.

Every qualifying launch is "shadow-tested": the bot records its price and the SOL in its
bonding curve for 5 minutes, whether it trades it or not. Each recorded launch is replayed
against many rules:

  entry timing   buy at once, or wait 30 or 60 seconds (more than half of creators sell
                 within 60 s, so waiting lets the bot see who dumped)
  entry filters  creator buy size (at least / at most), creator's launches in the last 24 h
                 (serial launchers), SOL still flowing in, no dump before entry, and how far
                 above the launch price the bot would buy
  exits          take-profit, stop-loss and maximum hold time

The best rule is picked on the OLDER 60% of launches and checked on the NEWER 40% it never
saw. A rule only counts if it still makes money on those newer launches.
"""
from __future__ import annotations

import json
import sqlite3
from itertools import product
from math import sqrt
from statistics import mean, pstdev

COST_PER_SIDE = 0.03          # Pump.fun fee + slippage + tip

DELAYS = [0, 30, 60]
TAKE_PROFITS = [1.2, 1.3, 1.5, 2.0]
STOP_LOSSES = [0.8, 0.7]
HOLDS_SEC = [60, 120, 300]
EXIT_GRID = [(tp, sl, h) for tp in TAKE_PROFITS for sl in STOP_LOSSES for h in HOLDS_SEC]

DEV_MINS = [0.3, 1.0]
DEV_MAXES = [None, 2.0]
CREATOR_MAXES = [None, 1]       # 1 = creator's first launch in the last 24 hours
INFLOW_MINS = [None, 1.0]       # SOL added to the curve between first price and entry
NO_DUMPS = [False, True]
ABOVE_MAXES = [None, 25.0]

CURRENT_RULE = (0, 1.3, 0.7, 300)   # what the Launch sniper uses now: delay, tp, sl, hold
DUMP_MIN_SOL = 0.5


def exit_key(delay: int, tp: float, sl: float, hold: int) -> str:
    return f"{delay}|{tp:g}|{sl:g}|{hold}"


def _exits_from(path: list[tuple], start: int) -> dict[tuple, float]:
    """Net return of every exit rule when buying at path[start]."""
    t_in, p0 = path[start][0], path[start][1]
    entry = p0 * (1 + COST_PER_SIDE)
    out = {}
    for tp, sl, hold in EXIT_GRID:
        exit_px = path[-1][1]
        for pt in path[start + 1:]:
            t, p, done = pt[0], pt[1], pt[2]
            m = p / entry
            if m >= tp or m <= sl or t - t_in >= hold or done:
                exit_px = p
                break
        out[(tp, sl, hold)] = exit_px * (1 - COST_PER_SIDE) / entry - 1
    return out


def simulate(path: list[tuple], dev_sol: float, launch_px: float) -> dict:
    """path: [(seconds since first price, price_sol, graduated, v_sol)].
    Returns entry features for each delay and the net return of every exit rule."""
    feats, results = {}, {}
    if len(path) < 2:
        return {"feats": feats, "results": results}
    v0 = path[0][3] if len(path[0]) > 3 else 0.0
    for d in DELAYS:
        idx = next((i for i, pt in enumerate(path) if pt[0] >= d), None)
        if idx is None or idx >= len(path) - 1 or path[idx][2]:
            continue
        p, v = path[idx][1], (path[idx][3] if len(path[idx]) > 3 else 0.0)
        peak_v = max((pt[3] if len(pt) > 3 else 0.0) for pt in path[:idx + 1])
        feats[str(d)] = {
            "above": (p / launch_px - 1) * 100 if launch_px else 0.0,
            "inflow": v - v0,
            "dumped": peak_v - v >= max(DUMP_MIN_SOL, 0.5 * dev_sol) if d > 0 else False,
        }
        for (tp, sl, hold), r in _exits_from(path, idx).items():
            results[exit_key(d, tp, sl, hold)] = r
    return {"feats": feats, "results": results}


def load_rows(db_path: str, limit: int = 4000) -> list[dict]:
    try:
        db = sqlite3.connect(db_path)
        cols = [r[1] for r in db.execute("PRAGMA table_info(launch_shadow)")]
        if "feats" not in cols:
            db.close()
            return []
        rows = db.execute(
            "SELECT ts, dev_sol, creator_n, feats, results FROM launch_shadow WHERE feats IS NOT NULL "
            "ORDER BY ts DESC LIMIT ?", (limit,)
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
    if f["above_max"] is not None and ft["above"] > f["above_max"]:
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
    # what waiting a minute and the research signals do (same exits, bought 60 s in)
    k60 = exit_key(60, 1.3, 0.7, 300)
    k2 = exit_key(0, 1.3, 0.7, 120)
    signals = [
        ("Buy at once, out after 5 min (current)", lambda r: ck in r["results"], ck),
        ("Buy at once, out after 2 min (before)", lambda r: k2 in r["results"], k2),
        ("Wait 60 s, any coin", lambda r: k60 in r["results"], k60),
        ("Wait 60 s, creator did not dump", lambda r: k60 in r["results"] and not r["feats"]["60"]["dumped"], k60),
        ("Wait 60 s, 1+ SOL still flowing in", lambda r: k60 in r["results"] and r["feats"]["60"]["inflow"] >= 1, k60),
        ("Creator's first launch today", lambda r: ck in r["results"] and r["creator_n"] <= 1, ck),
        ("Creator launched 2+ today", lambda r: ck in r["results"] and r["creator_n"] > 1, ck),
        ("Creator buy over 2 SOL", lambda r: ck in r["results"] and r["dev_sol"] > 2, ck),
    ]
    for label, ok, key in signals:
        report["by_signal"].append({"label": label, **_stats([r["results"][key] for r in rows if ok(r)])})

    split = int(n * 0.6)
    train, test = rows[:split], rows[split:]
    if len(train) < min_train or len(test) < min_test:
        report["needed"] = max(0, int(max(min_train / 0.6, min_test / 0.4)) - n)
        return report

    scored = []
    for delay, dev_min, dev_max, creator_max, inflow_min, no_dump, above_max in product(
            DELAYS, DEV_MINS, DEV_MAXES, CREATOR_MAXES, INFLOW_MINS, NO_DUMPS, ABOVE_MAXES):
        if delay == 0 and (no_dump or inflow_min is not None):
            continue        # nothing to observe before an instant buy
        f = {"delay": delay, "dev_min": dev_min, "dev_max": dev_max, "creator_max": creator_max,
             "inflow_min": inflow_min, "no_dump": no_dump, "above_max": above_max}
        tr = [r for r in train if passes(r, f)]
        if len(tr) < min_train:
            continue
        te = [r for r in test if passes(r, f)]
        for tp, sl, hold in EXIT_GRID:
            k = exit_key(delay, tp, sl, hold)
            tr_s = _stats([r["results"][k] for r in tr if k in r["results"]])
            if tr_s["n"] < min_train:
                continue
            te_s = _stats([r["results"][k] for r in te if k in r["results"]])
            scored.append({**f, "tp": tp, "sl": sl, "hold": hold, "train": tr_s, "test": te_s})
    report["rules_tested"] = len(scored)
    if not scored:
        report["needed"] = min_train
        return report
    # rank by reliability (t-score), not raw average: a rule backed by many launches beats a rule
    # that filtered its way down to a few lucky ones
    def reliability(x):
        tt = x["train"]["t"]
        if tt is None:
            return -1e9
        return tt if tt != float("inf") else 1e9    # no spread at all: perfectly consistent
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
    return {
        "launch_delay_sec": best["delay"], "launch_min_dev_sol": best["dev_min"],
        "launch_max_dev_sol": best["dev_max"], "launch_max_creator_launches": best["creator_max"],
        "launch_min_inflow_sol": best["inflow_min"], "launch_require_no_dump": best["no_dump"],
        "launch_max_above_pct": best["above_max"],
        "take_profits": [(best["tp"], 1.0)], "stop_loss_pct": round((1 - best["sl"]) * 100, 4),
        "time_stop_min": best["hold"] / 60, "time_stop_min_gain_pct": 100000,
    }
