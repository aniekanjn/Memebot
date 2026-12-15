"""The strategies the bot tests side by side. Each one gets its own paper account.

Why these four (research, December 2026):
- Fresh Pump.fun graduates usually peak ~8 minutes after migrating, then crash; buying them
  lost money in every study found. Kept as a control so you can see it for yourself.
- Market cap above ~$160k plus 5-minute momentum was the only signal in one study
  (1,401 migrations, Sep 2026) that held up on held-out coins: +20% before -15% about 56%
  of the time, above the 42.9% break-even before fees.
- Bigger, older coins ($500k+ market cap, $50k+ liquidity) survive longer (about 36%
  alive after 24 hours) but no study shows they are profitable to trade.
- Entry hour: one small study (190 trades) found better results 14:00-18:00 UTC,
  but it was not statistically significant.
No strategy here has proven profits. The point is to measure them honestly.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from config import Settings


@dataclass
class StrategySpec:
    id: str
    name: str
    summary: str
    evidence: str
    overrides: dict = field(default_factory=dict)
    kind: str = "spot"          # "spot": graduates; "perp_short": futures shorts; "launch": new launches

    def settings(self, base: Settings) -> Settings:
        return replace(base, **self.overrides)


SURVIVOR = {
    "min_age_min": 15, "max_age_min": 24 * 60,
    "min_mcap_usd": 160_000, "min_liquidity_usd": 25_000,
    "min_volume_m5_usd": 3_000, "min_buys_m5": 10, "min_buy_sell_ratio_m5": 1.0,
    "min_change_m5_pct": 1.0, "max_price_change_h1_pct": 300,
    "stop_loss_pct": 15, "take_profits": [(1.2, 1.0)], "time_stop_min": 60, "time_stop_min_gain_pct": 5,
}

STRATEGIES: list[StrategySpec] = [
    StrategySpec(
        id="graduate",
        name="Fresh graduates",
        summary="Buys coins 3–30 minutes after they leave Pump.fun. Uses the rules on the Settings page.",
        evidence="Control. Studies found this loses money: most coins crash within minutes of graduating.",
    ),
    StrategySpec(
        id="survivor",
        name="Survivor momentum",
        summary="Waits 15 minutes, then buys coins above $160k market cap that are rising. Sells at +20% or −15%.",
        evidence="The one signal that held up on fresh test data in a 1,401-coin study. Not yet proven after fees.",
        overrides=SURVIVOR,
    ),
    StrategySpec(
        id="survivor_day",
        name="Survivor momentum, daytime",
        summary="Same as Survivor momentum, but only buys 15:00–21:00 Nigeria time (14:00–20:00 UTC).",
        evidence="One small study found better results in US daytime hours. Not statistically proven.",
        overrides={**SURVIVOR, "active_hours_utc": (14, 20)},
    ),
    StrategySpec(
        id="runner",
        name="Big runners",
        summary="Buys coins at least 1 hour old with $500k+ market cap and $50k+ liquidity that are rising. Sells at +30% or −20%.",
        evidence="Bigger coins live longer, but no study shows they are profitable to trade. Experimental.",
        overrides={
            "min_age_min": 60, "max_age_min": 24 * 60,
            "min_mcap_usd": 500_000, "min_liquidity_usd": 50_000,
            "min_volume_m5_usd": 5_000, "min_buys_m5": 15, "min_buy_sell_ratio_m5": 1.0,
            "min_change_m5_pct": 1.0, "min_change_h1_pct": 0.0, "max_price_change_h1_pct": 300,
            "stop_loss_pct": 20, "take_profits": [(1.3, 1.0)], "time_stop_min": 120, "time_stop_min_gain_pct": 5,
        },
    ),
    StrategySpec(
        id="short_memes",
        name="Short big meme coins",
        summary="Bets against established meme coins on Hyperliquid futures when they are already falling and shorts are being paid. No leverage. Covers at +15% (loss) or −20% (profit).",
        evidence="Meme coins fell about 48% in 2026 and shorts usually earn funding, but squeezes are common and no independent study proves this profits.",
        kind="perp_short",
    ),
    StrategySpec(
        id="launch",
        name="Launch sniper",
        summary="Buys brand-new Pump.fun coins seconds after launch when the creator bought at least 1 SOL. Sells at +30% or −30%, and always after 5 minutes.",
        evidence="Based on a published replay of a single hour (+40 SOL on 1,034 trades, best of 270 settings), with the hold time raised from 2 to 5 minutes at your request. Likely over-fitted; most launches are rugs and faster bots get there first.",
        kind="launch",
        overrides={
            "position_size_pct": 1.0, "max_open_positions": 10,
            "stop_loss_pct": 30, "take_profits": [(1.3, 1.0)],
            "time_stop_min": 5, "time_stop_min_gain_pct": 100000,   # always out after 5 minutes
            "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25,        # Pump.fun 1.25% fee + ~1% tip; price impact is added separately
        },
    ),
    StrategySpec(
        id="launch_scalp",
        name="Launch scalper",
        summary="Watches new Pump.fun coins (creator bought 1+ SOL) for up to 60 seconds and buys only once the price starts rising: 0.5+ SOL of net buying in the last 6 seconds and a higher price than the read before. Sells at +7% (about +2% after fees), stop-loss −21%, out after 5 minutes.",
        evidence="Your idea: many small, fast wins. Buying at launch often catches the top of the first jump, so it waits for buying to pick up. A +2% win against a −21% stop (about −25% after fees) needs roughly 91 wins in every 100 trades to break even. Not yet proven to profit.",
        kind="launch",
        overrides={
            "launch_confirm_window_sec": 60, "launch_confirm_flow_sol": 0.5, "launch_confirm_secs": 6,
            "position_size_pct": 1.0, "max_open_positions": 10,
            "stop_loss_pct": 21, "take_profits": [(1.07, 1.0)],
            "time_stop_min": 5, "time_stop_min_gain_pct": 100000,
            "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25,
        },
    ),
    StrategySpec(
        id="launch_survivor",
        name="Launch, first-minute survivors",
        summary="Waits 60 seconds after launch. Buys only if the creator has not dumped, 1+ SOL is still flowing in, the creator bought 0.3–2 SOL and has no other launch today. Sells at +30% or −30%, or after 5 minutes.",
        evidence="Research: 53.6% of creators sell within 60 s; big creator buys go with insider bundles (74.6% of heavily bundled launches rugged); serial launchers graduate 0.5% of coins. Not yet proven to profit.",
        kind="launch",
        overrides={
            "launch_delay_sec": 60, "launch_min_dev_sol": 0.3, "launch_max_dev_sol": 2.0,
            "launch_max_creator_launches": 1, "launch_min_inflow_sol": 1.0, "launch_require_no_dump": True,
            "position_size_pct": 1.0, "max_open_positions": 10,
            "stop_loss_pct": 30, "take_profits": [(1.3, 1.0)],
            "time_stop_min": 5, "time_stop_min_gain_pct": 100000,
            "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25,
        },
    ),
    StrategySpec(
        id="launch_runner",
        name="Survivors, let winners run",
        summary="Same first-minute checks as the survivors strategy, but no fixed take-profit: once a coin is up 20% a trailing stop follows it 25% below its peak. Stop-loss −20%, out after 10 minutes.",
        evidence="Meme coin returns are heavy-tailed: a few big runners pay for many small losses, and a fixed +30% exit cuts them off. A one-day study of 45,000 Pump.fun launches found early buyers who rode the run did best. Not yet proven to profit.",
        kind="launch",
        overrides={
            "launch_delay_sec": 60, "launch_min_dev_sol": 0.3, "launch_max_dev_sol": 2.0,
            "launch_max_creator_launches": 1, "launch_min_inflow_sol": 1.0, "launch_require_no_dump": True,
            "position_size_pct": 1.0, "max_open_positions": 10,
            "stop_loss_pct": 20, "take_profits": [],
            "trailing_stop_pct": 25, "trail_activate_mult": 1.2,
            "time_stop_min": 10, "time_stop_min_gain_pct": 100000,
            "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25,
        },
    ),
    StrategySpec(
        id="launch_momentum",
        name="Launch momentum (mid-curve)",
        summary="Doesn't buy at launch. Watches coins 1–5 minutes old and buys when 19–80 SOL is in the curve and 0.25+ SOL of net buying came in over the last 10 seconds. Quick exits: +8% profit, −18% stop, out after 6 minutes.",
        evidence="The only setting that made money in a published replay of Pump.fun trading (\"momentum-lite\": buy mid-curve on strong recent buying, small take-profit). A single replay, so not proven.",
        kind="launch",
        overrides={
            "launch_mode": "momentum", "momentum_min_age_sec": 60, "momentum_max_age_sec": 300,
            "launch_min_real_sol": 19.0, "launch_max_real_sol": 80.0, "launch_min_recent_flow": 0.25,
            "position_size_pct": 1.0, "max_open_positions": 10,
            "stop_loss_pct": 18, "take_profits": [(1.08, 1.0)], "trailing_stop_pct": 22,
            "time_stop_min": 6, "time_stop_min_gain_pct": 100000,
            "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25,
        },
    ),
    StrategySpec(
        id="launch_learned",
        name="Launch sniper, learned",
        summary="Uses the launch rule that made money on newer launches it was not chosen on. Sits idle until such a rule exists. Re-checked every 20 minutes.",
        evidence="Learned from this bot's own shadow tests of every launch. Can still stop working: re-checked constantly.",
        kind="launch",
        overrides={"position_size_pct": 1.0, "max_open_positions": 10, "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25},
    ),
]

BY_ID = {s.id: s for s in STRATEGIES}
