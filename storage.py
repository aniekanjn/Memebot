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
            """
        )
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
