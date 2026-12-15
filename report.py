"""Paper-trading results from the database.

Run: python report.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
from collections import defaultdict


def _short_reason(r: str) -> str:
    return r.split(" at ")[0].split(" (")[0].split(" after")[0].split(" to $")[0]


def _has_strategy(db) -> bool:
    return "strategy" in [r[1] for r in db.execute("PRAGMA table_info(trades)")]


def summarize(path: str = "memebot.db", strategy: str | None = None) -> dict:
    out = {"opened": 0, "closed": 0, "wins": 0, "losses": 0, "win_rate": None, "avg_win": None,
           "avg_loss": None, "total_pnl": 0.0, "best": None, "worst": None, "exit_reasons": {}, "rejections": []}
    if not os.path.exists(path):
        return out
    db = sqlite3.connect(path)
    try:
        col = "strategy" if _has_strategy(db) else "'graduate'"
        rows = db.execute(f"SELECT mint, symbol, side, sol, pnl_sol, reason, {col} FROM trades ORDER BY ts").fetchall()
        if strategy:
            rows = [r for r in rows if r[6] == strategy]
        rejects = db.execute(
            "SELECT reasons, COUNT(*) FROM checks WHERE stage='safety' AND passed=0 "
            "GROUP BY reasons ORDER BY 2 DESC LIMIT 10"
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    finally:
        db.close()

    per: dict[str, dict] = defaultdict(lambda: {"symbol": "", "pnl": 0.0, "exits": [], "cost": 0.0})
    for mint, symbol, side, sol, pnl, reason, strat in rows:
        t = per[f"{strat}:{mint}"]
        t["symbol"] = symbol
        if side in ("buy", "short"):
            t["cost"] += sol or 0.0
        if side in ("sell", "cover"):
            t["pnl"] += pnl
            t["exits"].append(reason)
    closed = [t for t in per.values() if t["exits"]]
    wins = [t["pnl"] for t in closed if t["pnl"] > 0]
    losses = [t["pnl"] for t in closed if t["pnl"] <= 0]
    reasons: dict[str, int] = defaultdict(int)
    for t in closed:
        for r in t["exits"]:
            reasons[_short_reason(r)] += 1
    win_pct = [t["pnl"] / t["cost"] for t in closed if t["pnl"] > 0 and t["cost"] > 0]
    loss_pct = [t["pnl"] / t["cost"] for t in closed if t["pnl"] <= 0 and t["cost"] > 0]
    aw = sum(win_pct) / len(win_pct) if win_pct else None
    al = sum(loss_pct) / len(loss_pct) if loss_pct else None
    out.update(
        avg_win_pct=aw, avg_loss_pct=al,
        # win rate needed to break even with these average win and loss sizes
        breakeven_win_rate=(-al / (aw - al)) if aw is not None and al is not None and aw - al > 0 else None,
        opened=len(per), closed=len(closed), wins=len(wins), losses=len(losses),
        win_rate=(len(wins) / len(closed)) if closed else None,
        avg_win=(sum(wins) / len(wins)) if wins else None,
        avg_loss=(sum(losses) / len(losses)) if losses else None,
        total_pnl=sum(t["pnl"] for t in closed),
        best=max((t["pnl"] for t in closed), default=None),
        worst=min((t["pnl"] for t in closed), default=None),
        exit_reasons=dict(sorted(reasons.items(), key=lambda x: -x[1])),
        rejections=[{"reasons": r, "count": n} for r, n in rejects],
    )
    return out


def recent_trades(path: str = "memebot.db", limit: int = 40) -> list[dict]:
    if not os.path.exists(path):
        return []
    db = sqlite3.connect(path)
    try:
        col = "strategy" if _has_strategy(db) else "'graduate'"
        rows = db.execute(
            f"SELECT ts, mint, symbol, side, sol, pnl_sol, reason, {col} FROM trades ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        db.close()
    return [dict(zip(("ts", "mint", "symbol", "side", "sol", "pnl", "reason", "strategy"), r)) for r in rows]


def main(path: str = "memebot.db") -> None:
    if not os.path.exists(path):
        print("No results yet. Start the bot first and let it run for a while.")
        return
    s = summarize(path)
    if not s["opened"]:
        print("No trades yet.")
    else:
        print(f"Trades opened:     {s['opened']}")
        print(f"Trades with exits: {s['closed']}")
        if s["win_rate"] is not None:
            print(f"Win rate:          {s['win_rate']:.0%}")
        if s["avg_win"] is not None:
            print(f"Average win:       {s['avg_win']:+.4f} SOL")
        if s["avg_loss"] is not None:
            print(f"Average loss:      {s['avg_loss']:+.4f} SOL")
        print(f"Total P&L:         {s['total_pnl']:+.4f} SOL")
        if s["exit_reasons"]:
            print("\nExit reasons:")
            for r, n in s["exit_reasons"].items():
                print(f"  {n:4d}  {r}")
    if s["rejections"]:
        print("\nTop safety rejections:")
        for r in s["rejections"]:
            print(f"  {r['count']:4d}  {r['reasons'][:100]}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "memebot.db")
