"""Rule finder for the Launch sniper.

Every qualifying launch is "shadow-tested": the bot records its price for 5 minutes whether
it trades it or not. Each recorded launch is then replayed against many rule combinations:
  - entry filters: creator buy size, and how far above the launch price the bot would buy
  - exits: take-profit, stop-loss and maximum hold time
The best rule is picked on the OLDER 60% of launches and then checked on the NEWER 40% it
never saw. A rule only counts if it still makes money on those newer launches. Picking the
best of many rules on the same data always looks good; the newer-launch check is what
separates a real pattern from luck.
"""
from __future__ import annotations

import json
import sqlite3
from statistics import mean

COST_PER_SIDE = 0.03          # Pump.fun fee + slippage + tip, same as the Launch sniper

TAKE_PROFITS = [1.2, 1.3, 1.5, 2.0]
STOP_LOSSES = [0.8, 0.7, 0.6]
HOLDS_SEC = [60, 120, 300]
EXIT_GRID = [(tp, sl, h) for tp in TAKE_PROFITS for sl in STOP_LOSSES for h in HOLDS_SEC]

DEV_MINS = [0.3, 0.5, 1.0, 2.0, 3.0]
ABOVE_MAXES = [None, 10.0, 25.0, 50.0]

CURRENT_RULE = (1.3, 0.7, 120)   # what the Launch sniper uses now


def exit_key(tp: float, sl: float, hold: int) -> str:
    return f"{tp:g}|{sl:g}|{hold}"


def simulate_exits(path: list[tuple[float, float, bool]]) -> dict[str, float]:
    """path: [(seconds_since_entry, price_sol, graduated)], first point = our fill.
    Returns {exit_key: net return} for every exit rule, costs included on both sides."""
    if not path:
        return {}
    p0 = path[0][1]
    entry = p0 * (1 + COST_PER_SIDE)
    out = {}
    for tp, sl, hold in EXIT_GRID:
        exit_px = path[-1][1]
        for t, p, done in path[1:]:
            m = p / entry
            if m >= tp or m <= sl or t >= hold or done:
                exit_px = p
                break
        out[exit_key(tp, sl, hold)] = exit_px * (1 - COST_PER_SIDE) / entry - 1
    return out


def load_rows(db_path: str, limit: int = 6000) -> list[dict]:
    try:
        db = sqlite3.connect(db_path)
        rows = db.execute(
            "SELECT ts, dev_sol, above_pct, hour, results FROM launch_shadow ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
        db.close()
    except sqlite3.Error:
        return []
    out = [{"ts": r[0], "dev_sol": r[1], "above_pct": r[2], "hour": r[3], "results": json.loads(r[4])} for r in rows]
    out.reverse()   # oldest first
    return out


def _stats(rets: list[float]) -> dict:
    if not rets:
        return {"n": 0, "avg": None, "win": None}
    return {"n": len(rets), "avg": mean(rets), "win": sum(1 for r in rets if r > 0) / len(rets)}


def _passes(row: dict, dev_min: float, above_max: float | None) -> bool:
    return row["dev_sol"] >= dev_min and (above_max is None or row["above_pct"] <= above_max)


def find_rule(rows: list[dict], min_train: int = 40, min_test: int = 25) -> dict:
    """Best rule on older launches, checked on newer ones."""
    n = len(rows)
    report = {"launches": n, "validated": False, "best": None, "top_checked": 0, "top_held": 0,
              "current": None, "by_dev": [], "by_above": [], "needed": 0}
    if n == 0:
        report["needed"] = 200
        return report
    split = int(n * 0.6)
    train, test = rows[:split], rows[split:]

    # what the current Launch sniper rule would have done on all launches with a 1+ SOL creator buy
    ck = exit_key(*CURRENT_RULE)
    report["current"] = _stats([r["results"][ck] for r in rows if r["dev_sol"] >= 1.0 and ck in r["results"]])

    # simple breakdowns (current exits), so you can see what drives wins
    for lo, hi, label in [(0.3, 0.5, "0.3–0.5 SOL"), (0.5, 1, "0.5–1 SOL"), (1, 2, "1–2 SOL"), (2, 5, "2–5 SOL"), (5, 1e9, "5+ SOL")]:
        s = _stats([r["results"][ck] for r in rows if lo <= r["dev_sol"] < hi and ck in r["results"]])
        report["by_dev"].append({"label": label, **s})
    for lo, hi, label in [(-1e9, 0, "At or below launch"), (0, 10, "0–10% above"), (10, 25, "10–25% above"),
                          (25, 50, "25–50% above"), (50, 1e9, "50%+ above")]:
        s = _stats([r["results"][ck] for r in rows if r["dev_sol"] >= 0.3 and lo <= r["above_pct"] < hi and ck in r["results"]])
        report["by_above"].append({"label": label, **s})

    if len(train) < min_train or len(test) < min_test:
        report["needed"] = max(0, int(max(min_train / 0.6, min_test / 0.4)) - n)
        return report

    scored = []
    for dev_min in DEV_MINS:
        tr_rows = [r for r in train if r["dev_sol"] >= dev_min]
        te_rows = [r for r in test if r["dev_sol"] >= dev_min]
        for above_max in ABOVE_MAXES:
            tr = [r for r in tr_rows if above_max is None or r["above_pct"] <= above_max]
            te = [r for r in te_rows if above_max is None or r["above_pct"] <= above_max]
            if len(tr) < min_train:
                continue
            for tp, sl, hold in EXIT_GRID:
                k = exit_key(tp, sl, hold)
                tr_s = _stats([r["results"][k] for r in tr if k in r["results"]])
                te_s = _stats([r["results"][k] for r in te if k in r["results"]])
                scored.append({"dev_min": dev_min, "above_max": above_max, "tp": tp, "sl": sl, "hold": hold,
                               "train": tr_s, "test": te_s})
    if not scored:
        report["needed"] = min_train
        return report
    scored.sort(key=lambda x: x["train"]["avg"], reverse=True)
    best = scored[0]
    report["best"] = best
    top = [x for x in scored[:10] if x["test"]["n"] >= min_test]
    report["top_checked"] = len(top)
    report["top_held"] = sum(1 for x in top if x["test"]["avg"] > 0)
    report["validated"] = (best["train"]["avg"] > 0 and best["test"]["n"] >= min_test and best["test"]["avg"] > 0)
    return report


def rule_overrides(best: dict) -> dict:
    """Settings for the learned strategy from a validated rule."""
    return {
        "launch_min_dev_sol": best["dev_min"], "launch_max_above_pct": best["above_max"],
        "take_profits": [(best["tp"], 1.0)], "stop_loss_pct": round((1 - best["sl"]) * 100, 4),
        "time_stop_min": best["hold"] / 60, "time_stop_min_gain_pct": 100000,
    }
