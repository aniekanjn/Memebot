"""Paper strategy: buy brand-new Pump.fun launches within seconds ("Launch sniper").

Rule (from a published replay test, not proven on fresh data): buy when the creator's own
first buy is at least 1 SOL, sell at +30% or -30%, and always sell after 120 seconds.

Prices come straight from the coin's Pump.fun bonding curve on the Solana blockchain
(free public RPC), read every 2 seconds. To be honest about speed, the bot does NOT buy at
the launch price: it buys at the first price it can read after deciding (a second or two
later, like a real bot on a phone), plus Pump.fun's fee and extra slippage.
"""
from __future__ import annotations

import base64
import logging
import os
import struct
import time
from collections import deque

from net import post_json

log = logging.getLogger("launch")

RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
LAMPORTS = 1_000_000_000
TOKEN_DECIMALS = 1_000_000
TOTAL_SUPPLY = 1_000_000_000          # every Pump.fun coin has 1 billion tokens

MIN_DEV_BUY_SOL = 1.0
PENDING_TIMEOUT_SEC = 10              # give up on a buy if no price can be read within 10 s


def decode_curve(data: bytes) -> dict | None:
    """Pump.fun bonding curve account: 8-byte tag, then 5 x u64 and a 'complete' flag."""
    if len(data) < 8 + 8 * 5 + 1:
        return None
    v_tokens, v_sol, r_tokens, r_sol, supply = struct.unpack_from("<5Q", data, 8)
    complete = bool(data[48])
    if v_tokens == 0:
        return None
    price_sol = (v_sol / LAMPORTS) / (v_tokens / TOKEN_DECIMALS)
    return {"price_sol": price_sol, "v_sol": v_sol / LAMPORTS, "real_sol": r_sol / LAMPORTS,
            "complete": complete, "mcap_sol": price_sol * TOTAL_SUPPLY}


async def read_curves(keys: list[str]) -> dict[str, dict]:
    """{curve_key: decoded curve} for up to 100 bonding curve accounts in one request."""
    out: dict[str, dict] = {}
    for i in range(0, len(keys), 100):
        chunk = keys[i:i + 100]
        body = {"jsonrpc": "2.0", "id": 1, "method": "getMultipleAccounts",
                "params": [chunk, {"encoding": "base64", "commitment": "processed"}]}
        status, data = await post_json(RPC_URL, body, timeout=10)
        if status != 200 or not isinstance(data, dict) or "result" not in data:
            raise ConnectionError(f"Solana RPC status {status}")
        for key, acc in zip(chunk, data["result"].get("value") or []):
            if acc and acc.get("data"):
                raw = base64.b64decode(acc["data"][0])
                curve = decode_curve(raw)
                if curve:
                    out[key] = curve
    return out


class LaunchDesk:
    """Watches new launches for the Launch sniper strategy and feeds its paper account."""

    def __init__(self):
        self.pending: dict[str, dict] = {}      # mint -> launch event waiting for a first price read
        self.curve_of: dict[str, str] = {}      # mint -> bonding curve account
        self.seen = 0
        self.passed = 0
        self.skipped = 0
        self.missed = 0
        self.status = "Waiting for new launches"
        self.recent: deque = deque(maxlen=20)   # latest launches and what happened to them

    def consider(self, ev: dict, runner, paused: bool) -> None:
        """Called for every new Pump.fun launch."""
        self.seen += 1
        mint = ev.get("mint")
        curve = ev.get("bondingCurveKey")
        dev_sol = float(ev.get("solAmount") or 0)
        symbol = str(ev.get("symbol") or "?")[:16]
        if not mint or not curve:
            self.skipped += 1
            return
        if dev_sol < MIN_DEV_BUY_SOL:
            self.skipped += 1
            return
        self.passed += 1
        entry = {"ts": time.time(), "mint": mint, "symbol": symbol, "dev_sol": dev_sol, "result": ""}
        if paused:
            entry["result"] = "Skipped: buying paused"
        elif not runner.enabled:
            entry["result"] = "Skipped: strategy switched off"
        elif mint in runner.traded or mint in self.pending:
            return
        else:
            can, why = runner.broker.can_open()
            if not can:
                entry["result"] = f"Skipped: {why}"
            else:
                entry["result"] = "Buying…"
                self.pending[mint] = {**ev, "_decided": time.time(), "_entry": entry}
                self.curve_of[mint] = curve
        self.recent.appendleft(entry)

    async def cycle(self, bot, runner) -> None:
        """Every ~2 seconds: fill pending buys and manage open launch trades."""
        held = list(runner.broker.positions)
        mints = list(dict.fromkeys(list(self.pending) + held))
        if not mints:
            return
        keys = [self.curve_of[m] for m in mints if m in self.curve_of]
        try:
            curves = await read_curves(keys)
        except Exception as e:
            self.status = f"Can't read prices from Solana ({e})"
            log.warning(self.status)
            return
        self.status = "Live"
        now = time.time()
        sol_usd = bot.sol_usd or 0.0
        rs = runner.settings()

        # 1. fill pending buys at the first price we can actually read (no launch-price fills)
        for mint, ev in list(self.pending.items()):
            entry = ev["_entry"]
            c = curves.get(self.curve_of.get(mint, ""))
            if not c:
                if now - ev["_decided"] > PENDING_TIMEOUT_SEC:
                    self.pending.pop(mint, None)
                    self.missed += 1
                    entry["result"] = "Missed: no price in time"
                continue
            self.pending.pop(mint, None)
            if c["complete"] or not sol_usd:
                entry["result"] = "Missed: " + ("already graduated" if c["complete"] else "waiting for the SOL price")
                continue
            can, why = runner.broker.can_open()
            if not can:
                entry["result"] = f"Skipped: {why}"
                continue
            launch_px = (float(ev.get("vSolInBondingCurve") or 0) / max(float(ev.get("vTokensInBondingCurve") or 1), 1))
            pos = runner.broker.buy(mint, ev.get("symbol", "?")[:16], c["price_sol"], sol_usd,
                                    2 * c["v_sol"] * sol_usd, now=now)
            runner.traded.add(mint)
            bot.last_prices[mint] = c["price_sol"]
            late = (c["price_sol"] / launch_px - 1) * 100 if launch_px else 0
            entry["result"] = f"Bought {now - ev['_decided']:.1f}s after launch, {late:+.0f}% above launch price"
            bot.store.log_trade(mint, pos.symbol, "buy", pos.tokens, pos.entry_price, pos.cost_sol, 0.0,
                                f"dev bought {float(ev.get('solAmount') or 0):.2f} SOL", strategy=runner.spec.id)
            bot.save_state()

        # 2. exits for open launch trades
        for mint, pos in list(runner.broker.positions.items()):
            c = curves.get(self.curve_of.get(mint, ""))
            if not c:
                continue
            m = {"price_sol": c["price_sol"], "sol_usd": sol_usd or 1.0, "liquidity_usd": 2 * c["v_sol"] * (sol_usd or 1.0)}
            bot.last_prices[mint] = c["price_sol"]
            if c["complete"]:
                await bot._sell(runner, pos, 1.0, m, "graduated while held")
                continue
            from strategy import exit_actions
            for fraction, reason in exit_actions(pos, m["price_sol"], m["liquidity_usd"], now, rs):
                await bot._sell(runner, pos, fraction, m, reason)
                if pos.closed:
                    break
        # forget curves we no longer need
        for mint in list(self.curve_of):
            if mint not in self.pending and mint not in runner.broker.positions:
                self.curve_of.pop(mint, None)

    def info(self) -> dict:
        return {"status": self.status, "seen": self.seen, "passed": self.passed, "skipped": self.skipped,
                "missed": self.missed, "pending": len(self.pending), "recent": list(self.recent)}
