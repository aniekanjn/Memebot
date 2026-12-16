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
    "min_age_min": 5, "max_age_min": 20,     # first check after 5 minutes, dropped after 20
    "min_mcap_usd": 160_000, "min_liquidity_usd": 25_000,
    "min_volume_m5_usd": 3_000, "min_buys_m5": 10, "min_buy_sell_ratio_m5": 1.0,
    "min_change_m5_pct": 1.0, "max_price_change_h1_pct": 300,
    "stop_loss_pct": 15, "take_profits": [(1.2, 1.0)], "time_stop_min": 60, "time_stop_min_gain_pct": 5,
}

STRATEGIES: list[StrategySpec] = [
    StrategySpec(
        id="survivor",
        name="Survivor momentum",
        summary="Buys Pump.fun graduates 5–20 minutes old, above $160k market cap and rising. Sells at +20% or −15%. Replaces Fresh graduates, the daytime version and Big runners, which made no money.",
        evidence="The one signal that held up on fresh test data in a 1,401-coin study. Not yet proven after fees.",
        overrides=SURVIVOR,
    ),
    StrategySpec(
        id="short_memes",
        name="Short big meme coins",
        summary="Bets against established meme coins on Hyperliquid futures when they are already falling and shorts are being paid. No leverage. Covers at +15% (loss) or −20% (profit).",
        evidence="Meme coins fell about 48% in 2026 and shorts usually earn funding, but squeezes are common and no independent study proves this profits.",
        kind="perp_short",
    ),
    StrategySpec(
        id="launch_scalp",
        name="Launch scalper",
        summary="Watches new Pump.fun coins (creator bought 1+ SOL) for up to 3 minutes and buys only once the price starts rising and a pattern from the book shows up: 0.5+ SOL of net buying in the last 6 seconds and a higher price than the read before. Sells at +14% (about +9% after fees), stop-loss −21%, out after 5 minutes.",
        evidence="Merged with the old Launch sniper (−10.8% over 104 trades). Your idea: many small, fast wins. Buying at launch often catches the top of the first jump, so it waits for buying to pick up. A +9% win against a −21% stop (about −25% after fees) needs roughly 73 wins in every 100 trades to break even. Not yet proven to profit.",
        kind="launch",
        overrides={
            "launch_confirm_window_sec": 180, "launch_confirm_flow_sol": 0.5, "launch_confirm_secs": 6,
            "stop_loss_pct": 21, "take_profits": [(1.14, 1.0)],
            "time_stop_min": 5, "time_stop_min_gain_pct": 100000,
            "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25,
        },
    ),
    StrategySpec(
        id="launch_survivor",
        name="Launch survivors",
        summary="Waits 60 seconds after launch. Buys only if the creator has not dumped, 1+ SOL is still flowing in, the creator bought 0.3–2 SOL and has no other launch today. No fixed take-profit: once up 20% it sells 25% below the peak. Stop-loss −20%, out after 10 minutes.",
        evidence="Merged from 'First-minute survivors' and 'Let winners run'. Research: 53.6% of creators sell within 60 s; serial launchers graduate 0.5% of coins; meme returns are heavy-tailed, so a trailing stop keeps the rare big runners. Not yet proven to profit.",
        kind="launch",
        overrides={
            "launch_delay_sec": 60, "launch_min_dev_sol": 0.3, "launch_max_dev_sol": 2.0,
            "launch_max_creator_launches": 1, "launch_min_inflow_sol": 1.0, "launch_require_no_dump": True,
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
            "stop_loss_pct": 18, "take_profits": [(1.08, 1.0)], "trailing_stop_pct": 22,
            "time_stop_min": 6, "time_stop_min_gain_pct": 100000,
            "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25,
        },
    ),
    StrategySpec(
        id="launch_best",
        name="Research checklist",
        summary="Buys only coins that pass every check from the research: 1–3 minutes old with 19–80 SOL already in the curve (fast growth), 0.25+ SOL of net buying in the last 10 seconds, creator's first launch today with a buy of 0.3–2 SOL, a Telegram, X or website link, a few large buys rather than many small bot trades (0.3+ SOL per trade), no bundled launch, and a pattern from the book. Out after 10 minutes.",
        evidence="Studies of 650,000–830,000 Pump.fun launches: coins with Telegram graduated about 9x more often (all three links about 17x); fast SOL accumulation in few, large trades was the strongest predictor of graduation, and bot-dominated coins graduated less. Your own research rows: mid-curve buying made money; serial creators and creator buys over 2 SOL lost. Under 1% of coins ever graduate, so this trades rarely. Not yet proven to profit.",
        kind="launch",
        overrides={
            "launch_mode": "momentum", "momentum_min_age_sec": 60, "momentum_max_age_sec": 180,
            "launch_min_real_sol": 19.0, "launch_max_real_sol": 80.0, "launch_min_recent_flow": 0.25,
            "launch_max_dev_sol": 2.0, "launch_max_creator_launches": 1,
            "launch_checklist": True, "launch_min_socials": 1, "launch_min_sol_per_trade": 0.3,
            "launch_max_bundle": 2,
            "stop_loss_pct": 15, "take_profits": [(1.15, 1.0)],
            "time_stop_min": 10, "time_stop_min_gain_pct": 100000,
            "rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25,
        },
    ),
    StrategySpec(
        id="futures_book",
        name="Meme futures, book patterns",
        summary="Trades meme coin futures on Hyperliquid (DOGE, PEPE, WIF, BONK and others), long or short, when one of the book's patterns completes on the 15-minute chart. Before trading, it replays a month of history and only trades the side (long or short), swing size and take-profit / stop-loss that made money on the newest part of that month. Re-tested every 12 hours. 1x, no leverage.",
        evidence="Thousands of replays showed every Pump.fun launch rule losing 6–17% a trade, partly because costs there are about 2.25% each way. Hyperliquid costs about 0.1% each way, and these liquid, long-running charts are what the book's methods were made for. Trades only after passing the same check as everything else: profit on newer data with 95% confidence.",
        kind="perp_book",
    ),
    StrategySpec(
        id="launch_learned",
        name="Launch sniper, learned",
        summary="Uses the launch rule that made money on newer launches it was not chosen on. Sits idle until such a rule exists. Re-checked every 20 minutes.",
        evidence="Learned from this bot's own shadow tests of every launch. Can still stop working: re-checked constantly.",
        kind="launch",
        overrides={"rug_liquidity_drop_pct": 60, "sim_fee_pct": 2.25},
    ),
]

BY_ID = {s.id: s for s in STRATEGIES}
