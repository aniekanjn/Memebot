"""SQLite log of every token checked and every trade. Doubles as your tax record."""
from __future__ import annotations

import json
import sqlite3
import time


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS checks (
                ts REAL, mint TEXT, symbol TEXT, stage TEXT, passed INTEGER, reasons TEXT, data TEXT
            );
            CREATE TABLE IF NOT EXISTS trades (
                ts REAL, mint TEXT, symbol TEXT, side TEXT, tokens REAL, price_sol REAL,
                sol REAL, pnl_sol REAL, reason TEXT, mode TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_trades_mint ON trades(mint);
            CREATE TABLE IF NOT EXISTS launch_shadow (
                ts REAL, mint TEXT, symbol TEXT, dev_sol REAL, delay_s REAL, above_pct REAL,
                v_sol REAL, hour INTEGER, results TEXT
            );
            """
        )
        scols = [r[1] for r in self.db.execute("PRAGMA table_info(launch_shadow)")]
        for col, kind in (("creator", "TEXT"), ("creator_n", "INTEGER"), ("feats", "TEXT")):
            if col not in scols:
                self.db.execute(f"ALTER TABLE launch_shadow ADD COLUMN {col} {kind}")
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(trades)")]
        if "strategy" not in cols:  # databases from older versions
            self.db.execute("ALTER TABLE trades ADD COLUMN strategy TEXT DEFAULT 'graduate'")
        self.db.commit()

    def log_check(self, mint: str, symbol: str, stage: str, passed: bool, reasons: list[str], data: dict | None = None):
        self.db.execute(
            "INSERT INTO checks VALUES (?,?,?,?,?,?,?)",
            (time.time(), mint, symbol, stage, int(passed), "; ".join(reasons), json.dumps(data or {})[:4000]),
        )
        self.db.commit()

    def log_trade(self, mint: str, symbol: str, side: str, tokens: float, price_sol: float,
                  sol: float, pnl_sol: float, reason: str, mode: str = "paper", strategy: str = "graduate"):
        self.db.execute(
            "INSERT INTO trades (ts, mint, symbol, side, tokens, price_sol, sol, pnl_sol, reason, mode, strategy) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), mint, symbol, side, tokens, price_sol, sol, pnl_sol, reason, mode, strategy),
        )
        self.db.commit()

    def log_shadow(self, row: dict):
        """One shadow-tested launch: its features and the net return of every exit rule."""
        self.db.execute(
            "INSERT INTO launch_shadow (ts, mint, symbol, dev_sol, delay_s, above_pct, v_sol, hour, results, "
            "creator, creator_n, feats) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (row["ts"], row["mint"], row["symbol"], row["dev_sol"], row["delay_s"], row["above_pct"],
             row["v_sol"], row["hour"], json.dumps(row["results"]), row.get("creator", ""),
             row.get("creator_n", 1), json.dumps(row["feats"]) if "feats" in row else None),
        )
        self._shadow_writes = getattr(self, "_shadow_writes", 0) + 1
        if self._shadow_writes % 200 == 1:     # keep the newest 8,000 recordings so the phone's storage stays small
            self.db.execute("DELETE FROM launch_shadow WHERE rowid NOT IN "
                            "(SELECT rowid FROM launch_shadow ORDER BY ts DESC LIMIT 8000)")
        self.db.commit()
