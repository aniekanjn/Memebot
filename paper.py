"""Paper broker: simulates fills with fees and price impact, tracks balance and daily loss limit."""
from __future__ import annotations

import time
from datetime import datetime

from config import Settings, trade_size_sol
from strategy import Position


def price_impact(trade_usd: float, liquidity_usd: float) -> float:
    """Rough constant-product impact: trade size against one side of the pool."""
    if liquidity_usd <= 0:
        return 0.5
    reserve_in = liquidity_usd / 2
    return trade_usd / (reserve_in + trade_usd)


class PaperBroker:
    def __init__(self, s: Settings):
        self.s = s
        self.balance_sol = s.starting_balance_sol
        self.positions: dict[str, Position] = {}
        self.day = self._today()
        self.day_start_equity = self.balance_sol
        self.day_realized = 0.0

    @staticmethod
    def _today() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _roll_day(self) -> None:
        today = self._today()
        if today != self.day:
            self.day = today
            self.day_start_equity = self.balance_sol + sum(p.cost_sol for p in self.positions.values())
            self.day_realized = 0.0

    def can_open(self) -> tuple[bool, str]:
        self._roll_day()
        if len(self.positions) >= self.s.max_open_positions:
            return False, "max open positions reached"
        limit = self.day_start_equity * self.s.daily_loss_limit_pct / 100
        if -self.day_realized >= limit:
            return False, f"daily loss limit hit ({self.day_realized:.3f} SOL)"
        if self.balance_sol <= 0.01:
            return False, "balance too low"
        return True, ""

    def position_size_sol(self, sol_usd: float | None = None) -> float:
        if sol_usd:
            self.sol_usd = sol_usd
        return trade_size_sol(self.s, self.balance_sol, getattr(self, "sol_usd", 0.0))

    def buy(self, mint: str, symbol: str, price_sol: float, sol_usd: float, liquidity_usd: float,
            size_sol: float | None = None, now: float | None = None) -> Position:
        size_sol = size_sol or self.position_size_sol(sol_usd)
        size_sol = min(size_sol, self.balance_sol)
        impact = price_impact(size_sol * sol_usd, liquidity_usd)
        fee = size_sol * self.s.sim_fee_pct / 100
        fill_price = price_sol * (1 + impact)
        tokens = (size_sol - fee) / fill_price
        self.balance_sol -= size_sol
        pos = Position(
            mint=mint, symbol=symbol, entry_price=size_sol / tokens, tokens=tokens, cost_sol=size_sol,
            opened_at=now or time.time(), entry_liquidity_usd=liquidity_usd, fees_sol=fee,
        )
        self.positions[mint] = pos
        return pos

    def sell(self, pos: Position, fraction: float, price_sol: float, sol_usd: float,
             liquidity_usd: float) -> tuple[float, float]:
        """Sell a fraction of the remaining tokens. Returns (sol_received, realized_pnl_sol)."""
        fraction = max(0.0, min(fraction, 1.0))
        qty = pos.tokens * fraction
        if qty <= 0:
            return 0.0, 0.0
        gross = qty * price_sol
        impact = price_impact(gross * sol_usd, liquidity_usd)
        gross *= (1 - impact)
        fee = gross * self.s.sim_fee_pct / 100
        received = gross - fee
        cost_share = pos.cost_sol * (qty / pos.tokens)
        pnl = received - cost_share

        pos.tokens -= qty
        pos.cost_sol -= cost_share
        pos.realized_sol += pnl
        pos.fees_sol += fee
        self.balance_sol += received
        self._roll_day()
        self.day_realized += pnl
        if pos.tokens <= 1e-12 or fraction >= 1.0:
            pos.tokens = 0.0
            pos.closed = True
            self.positions.pop(pos.mint, None)
        return received, pnl

    def equity(self, prices_sol: dict[str, float]) -> float:
        held = sum(p.tokens * prices_sol.get(p.mint, p.entry_price) for p in self.positions.values())
        return self.balance_sol + held
