"""Settings for the meme coin bot. Every value can be overridden in the .env file."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _load_dotenv(path: str = ".env") -> None:
    """Minimal .env loader so no extra package is needed."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _f(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _i(name: str, default: int) -> int:
    return int(os.getenv(name, default))


def _parse_take_profits(raw: str) -> list[tuple[float, float]]:
    """"2:50,5:50,10:50" -> [(2.0, 0.5), (5.0, 0.5), (10.0, 0.5)]
    Each pair is (price multiple of entry, fraction of the REMAINING tokens to sell)."""
    levels = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        mult, pct = part.split(":")
        levels.append((float(mult), float(pct) / 100.0))
    return sorted(levels)


@dataclass
class Settings:
    mode: str = "paper"                      # "paper" only for now; live trading comes later

    # Money
    starting_balance_sol: float = 5.0        # paper balance
    position_size_pct: float = 2.0           # % of current balance per trade
    max_open_positions: int = 5
    daily_loss_limit_pct: float = 10.0       # pause new buys after losing this % of the day's starting balance

    # Which tokens to watch
    watch_delay_sec: int = 180               # wait this long after graduation before considering a buy
    watch_window_sec: int = 1800             # drop a token from the watchlist after this long
    recheck_every_sec: int = 45

    # Market filters (DexScreener data)
    min_liquidity_usd: float = 20_000
    min_volume_m5_usd: float = 5_000
    min_buy_sell_ratio_m5: float = 1.2
    max_price_change_h1_pct: float = 300.0   # skip coins that already ran too far
    min_buys_m5: int = 20
    dead_liquidity_usd: float = 2_000         # drop a coin from the watchlist if its pool falls below this

    # Safety filters (RugCheck data)
    max_top10_pct: float = 30.0
    min_lp_locked_pct: float = 90.0
    max_insider_networks: int = 0

    # Exits
    stop_loss_pct: float = 35.0
    take_profits: list[tuple[float, float]] = field(
        default_factory=lambda: [(2.0, 0.5), (5.0, 0.5), (10.0, 0.5)]
    )
    trailing_stop_pct: float = 30.0          # active after the first take-profit
    time_stop_min: int = 45                  # exit if still below the time-stop target after this long
    time_stop_min_gain_pct: float = 10.0
    rug_liquidity_drop_pct: float = 60.0     # exit everything if liquidity falls this much from entry
    price_poll_sec: int = 5

    # Extra entry rules some strategies use (None/0 = not used)
    min_age_min: float | None = None         # None: use watch_delay_sec
    max_age_min: float | None = None         # None: use watch_window_sec
    min_mcap_usd: float = 0
    min_change_m5_pct: float | None = None   # price must be up at least this much over 5 minutes
    min_change_h1_pct: float | None = None
    active_hours_utc: tuple | None = None    # (start_hour, end_hour) in UTC, end not included
    launch_min_dev_sol: float = 1.0          # launch strategies: creator's own first buy must be at least this
    launch_max_above_pct: float | None = None  # launch strategies: skip if the fill is this far above launch price
    launch_delay_sec: float = 0              # launch strategies: wait this long after launch before buying
    launch_max_dev_sol: float | None = None  # skip launches whose creator bought more than this (bundle sign)
    launch_max_creator_launches: int | None = None  # skip serial launchers (launches by this creator in 24 h)
    launch_min_inflow_sol: float | None = None  # SOL that must flow into the curve while waiting
    launch_require_no_dump: bool = False     # skip if the curve lost a dump-sized amount of SOL while waiting
    launch_min_real_sol: float | None = None   # curve progress band: SOL really in the curve at entry
    launch_max_real_sol: float | None = None
    launch_min_recent_flow: float | None = None  # net SOL into the curve over the last ~10 s before entry
    launch_mode: str = "launch"              # "launch": decide at launch; "momentum": scan young coins for a setup
    momentum_min_age_sec: float = 60
    momentum_max_age_sec: float = 300
    launch_confirm_window_sec: float | None = None   # wait up to this long for the price to start rising
    launch_confirm_flow_sol: float = 0.5             # net SOL bought over the last launch_confirm_secs
    launch_confirm_secs: float = 6
    # research checklist (Launch checklist strategy)
    launch_checklist: bool = False
    launch_min_socials: int = 1             # Telegram / X / website links in the coin's metadata
    launch_min_sol_per_trade: float = 0.3   # SOL raised per trade: a few large buys, not many small bot trades
    launch_max_bundle: int = 2              # buys in the creation slot besides the creator's (3+ = bundled launch)
    # rules from "Candlesticks, Fibonacci, and Chart Pattern Trading Tools": no trade without one of its patterns
    # trade size: "percent" of the strategy's balance, a fixed amount of "sol", or a fixed amount of "usd"
    trade_size_mode: str = "percent"
    trade_size_sol: float = 0.5
    trade_size_usd: float = 50.0
    # exits for ONE strategy: {strategy id: {"tp": %, "sl": %}}; these win over the shared ones below
    strategy_exits: dict = field(default_factory=dict)
    # your exits for EVERY strategy (0 = let each strategy use its own)
    all_take_profit_pct: float = 75.0
    all_stop_loss_pct: float = 15.0
    book_rules: bool = True
    book_wait_sec: float = 120        # launch coins: how long to wait for a pattern before giving up
    book_candle_sec: float = 10       # launch coins: candle length built from price reads
    book_swing_pct: float = 10        # launch coins: smallest impulse wave that counts
    book_swing_pct_graduates: float = 5   # 1-minute candles
    book_swing_pct_shorts: float = 3      # 15-minute candles
    trail_activate_mult: float | None = None   # trailing stop switches on once price reaches entry x this

    # Paper-trading costs, per buy and per sell. Research measured 4-10% per round trip
    # (pool fee ~1.25%, terminal/bot fee, priority tip, slippage), so 2% each way is realistic.
    sim_fee_pct: float = 2.0

    # Which strategies run (ids from strategies.py)
    strategy_enabled: dict = field(default_factory=dict)

    # Alerts
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    db_path: str = "memebot.db"

    # Self-update from GitHub
    update_repo: str = "aniekanjn/memebot"
    update_branch: str = "main"
    auto_update: bool = True
    update_check_min: float = 10

    @classmethod
    def load(cls) -> "Settings":
        _load_dotenv()
        s = cls()
        s.mode = os.getenv("MODE", s.mode)
        s.starting_balance_sol = _f("STARTING_BALANCE_SOL", s.starting_balance_sol)
        s.position_size_pct = _f("POSITION_SIZE_PCT", s.position_size_pct)
        s.max_open_positions = _i("MAX_OPEN_POSITIONS", s.max_open_positions)
        s.daily_loss_limit_pct = _f("DAILY_LOSS_LIMIT_PCT", s.daily_loss_limit_pct)
        s.watch_delay_sec = _i("WATCH_DELAY_SEC", s.watch_delay_sec)
        s.watch_window_sec = _i("WATCH_WINDOW_SEC", s.watch_window_sec)
        s.recheck_every_sec = _i("RECHECK_EVERY_SEC", s.recheck_every_sec)
        s.min_liquidity_usd = _f("MIN_LIQUIDITY_USD", s.min_liquidity_usd)
        s.min_volume_m5_usd = _f("MIN_VOLUME_M5_USD", s.min_volume_m5_usd)
        s.min_buy_sell_ratio_m5 = _f("MIN_BUY_SELL_RATIO_M5", s.min_buy_sell_ratio_m5)
        s.max_price_change_h1_pct = _f("MAX_PRICE_CHANGE_H1_PCT", s.max_price_change_h1_pct)
        s.min_buys_m5 = _i("MIN_BUYS_M5", s.min_buys_m5)
        s.dead_liquidity_usd = _f("DEAD_LIQUIDITY_USD", s.dead_liquidity_usd)
        s.max_top10_pct = _f("MAX_TOP10_PCT", s.max_top10_pct)
        s.min_lp_locked_pct = _f("MIN_LP_LOCKED_PCT", s.min_lp_locked_pct)
        s.max_insider_networks = _i("MAX_INSIDER_NETWORKS", s.max_insider_networks)
        s.stop_loss_pct = _f("STOP_LOSS_PCT", s.stop_loss_pct)
        if os.getenv("TAKE_PROFITS"):
            s.take_profits = _parse_take_profits(os.environ["TAKE_PROFITS"])
        s.trailing_stop_pct = _f("TRAILING_STOP_PCT", s.trailing_stop_pct)
        s.time_stop_min = _i("TIME_STOP_MIN", s.time_stop_min)
        s.time_stop_min_gain_pct = _f("TIME_STOP_MIN_GAIN_PCT", s.time_stop_min_gain_pct)
        s.rug_liquidity_drop_pct = _f("RUG_LIQUIDITY_DROP_PCT", s.rug_liquidity_drop_pct)
        s.price_poll_sec = _i("PRICE_POLL_SEC", s.price_poll_sec)
        s.sim_fee_pct = _f("COST_PER_TRADE_PCT", s.sim_fee_pct)
        s.trade_size_mode = (os.getenv("TRADE_SIZE_MODE") or s.trade_size_mode).strip().lower()
        if s.trade_size_mode not in ("percent", "sol", "usd"):
            s.trade_size_mode = "percent"
        s.trade_size_sol = _f("TRADE_SIZE_SOL", s.trade_size_sol)
        s.trade_size_usd = _f("TRADE_SIZE_USD", s.trade_size_usd)
        s.strategy_exits = {}
        for k, v in os.environ.items():
            for prefix, part in (("EXIT_TP_", "tp"), ("EXIT_SL_", "sl")):
                if k.startswith(prefix):
                    try:
                        num = float(v)
                    except ValueError:
                        continue
                    if num > 0:
                        s.strategy_exits.setdefault(k[len(prefix):].lower(), {})[part] = num
        s.all_take_profit_pct = _f("ALL_TAKE_PROFIT_PCT", s.all_take_profit_pct)
        s.all_stop_loss_pct = _f("ALL_STOP_LOSS_PCT", s.all_stop_loss_pct)
        s.book_rules = os.getenv("BOOK_RULES", "1").strip().lower() in ("1", "true", "yes", "on")
        s.book_wait_sec = _f("BOOK_WAIT_SEC", s.book_wait_sec)
        for key, val in os.environ.items():
            if key.startswith("STRATEGY_"):
                s.strategy_enabled[key[len("STRATEGY_"):].lower()] = val.strip().lower() in ("1", "true", "yes", "on")
        s.telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
        s.telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
        s.db_path = os.getenv("DB_PATH", s.db_path)
        s.update_repo = os.getenv("UPDATE_REPO", s.update_repo).strip()
        s.update_branch = os.getenv("UPDATE_BRANCH", s.update_branch).strip()
        s.auto_update = os.getenv("AUTO_UPDATE", "1").strip().lower() in ("1", "true", "yes", "on")
        s.update_check_min = _f("UPDATE_CHECK_MIN", s.update_check_min)
        if s.mode != "paper":
            raise SystemExit("Only MODE=paper is supported in this version.")
        return s


def trade_size_sol(s: Settings, balance_sol: float, sol_usd: float) -> float:
    """SOL to put into one trade, by your chosen trade-size mode, never more than the balance."""
    if s.trade_size_mode == "sol":
        size = s.trade_size_sol
    elif s.trade_size_mode == "usd" and sol_usd > 0:
        size = s.trade_size_usd / sol_usd
    else:                                 # percent (also used until the SOL price is known)
        size = balance_sol * s.position_size_pct / 100
    return round(max(0.0, min(size, balance_sol)), 6)


def exits_for(s: Settings, sid: str) -> tuple[float | None, float | None]:
    """(take-profit %, stop-loss %) you set for this strategy, else the shared ones, else None."""
    own = s.strategy_exits.get(sid, {})
    tp = own.get("tp") or (s.all_take_profit_pct if s.all_take_profit_pct and s.all_take_profit_pct > 0 else None)
    sl = own.get("sl") or (s.all_stop_loss_pct if s.all_stop_loss_pct and s.all_stop_loss_pct > 0 else None)
    return tp, sl
