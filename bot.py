"""Meme coin bot: a paper-trading strategy lab with a phone-friendly app at http://127.0.0.1:8080

Several strategies watch the same stream of Pump.fun graduates. Each one has its own
paper account, so you can see which (if any) makes money after realistic costs.

Flow: graduation -> tracked for up to 24h -> each strategy's entry rules (DexScreener)
      -> shared safety check (RugCheck) -> paper buy in that strategy's account
      -> that strategy's exit rules every few seconds -> everything logged to SQLite.

Run:  python bot.py
Stop: Ctrl+C
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from dataclasses import asdict, dataclass, field, replace

import report
import safety
import strategy
from config import Settings
from notify import Notifier
from paper import PaperBroker
from server import App
from sources import FEED, DexScreener, GeckoCandles, RugCheck, graduations
from storage import Store
import goal
import insights
import patterns
from launch import LaunchDesk, read_curves
from perpbook import PerpBookRunner
from shorts import ShortRunner
from strategies import BY_ID, STRATEGIES, StrategySpec
from updater import Updater

log = logging.getLogger("bot")

FAST_RECHECK_UNTIL_SEC = 30 * 60   # coins younger than this are checked every recheck_every_sec
SLOW_RECHECK_SEC = 120             # older coins are checked every 2 minutes


class LogBuffer(logging.Handler):
    """Keeps recent log lines so the app can show them."""

    def __init__(self, size: int = 150):
        super().__init__(logging.INFO)
        self.lines: deque = deque(maxlen=size)

    def emit(self, record):
        try:
            self.lines.append({"ts": record.created, "level": record.levelname.lower(), "text": record.getMessage()})
        except Exception:
            pass


LOG_BUFFER = LogBuffer()


def setup_logging():
    root = logging.getLogger()
    if not any(isinstance(h, LogBuffer) for h in root.handlers):
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        root.addHandler(LOG_BUFFER)


@dataclass
class Watched:
    mint: str
    graduated_at: float
    symbol: str = "?"
    safety_checked: bool = False
    rejected: bool = False
    status: str = "Waiting"
    reasons: list = field(default_factory=list)
    checks: list = field(default_factory=list)
    ready: int = 0
    best: str = ""
    next_check: float = 0.0


class Runner:
    """One strategy with its own paper account."""

    def __init__(self, spec: StrategySpec, base: Settings):
        self.spec = spec
        self.base = base
        self.broker = PaperBroker(self.settings())
        self.traded: set[str] = set()
        self.equity_history: deque = deque(maxlen=1440)

    dynamic: dict | None = None      # rule learned at run time (Launch sniper, learned)
    book_tune: dict | None = None    # best-proven book settings for this strategy (candle length, swing size)
    exit_tune: dict | None = None    # best-proven take-profit / stop-loss for this strategy
    needs_rule: bool = False

    def settings(self) -> Settings:
        """This strategy's rules: your Settings plus the strategy's own overrides (always current)."""
        s = self.spec.settings(self.base)
        if self.dynamic:
            s = replace(s, **self.dynamic)
        if self.book_tune:
            s = replace(s, **self.book_tune)
        if self.exit_tune:
            s = replace(s, **self.exit_tune)
        # your Settings win over everything: same exits for every strategy
        if self.base.all_take_profit_pct and self.base.all_take_profit_pct > 0:
            s = replace(s, take_profits=[(1 + self.base.all_take_profit_pct / 100, 1.0)])
        if self.base.all_stop_loss_pct and self.base.all_stop_loss_pct > 0:
            s = replace(s, stop_loss_pct=self.base.all_stop_loss_pct)
        if hasattr(self, "broker"):
            self.broker.s = s
        return s

    @property
    def enabled(self) -> bool:
        return self.base.strategy_enabled.get(self.spec.id, True)

    def to_state(self) -> dict:
        b = self.broker
        return {"balance_sol": b.balance_sol, "day": b.day, "day_start_equity": b.day_start_equity,
                "day_realized": b.day_realized, "positions": [asdict(p) for p in b.positions.values()],
                "traded": list(self.traded)[-2000:], "equity_history": list(self.equity_history)}

    def load_state(self, st: dict):
        b = self.broker
        b.balance_sol = st["balance_sol"]
        b.day = st.get("day", b.day)
        b.day_start_equity = st.get("day_start_equity", b.balance_sol)
        b.day_realized = st.get("day_realized", 0.0)
        for p in st.get("positions", []):
            pos = strategy.Position(**p)
            b.positions[pos.mint] = pos
        self.traded = set(st.get("traded", []))
        self.equity_history = deque((tuple(x) for x in st.get("equity_history", [])), maxlen=1440)


class Bot:
    def __init__(self, s: Settings, session=None, state_path: str | None = None):
        self.s = s
        self.dex = DexScreener()
        self.gecko = GeckoCandles()
        self.rug = RugCheck()
        self.notify = Notifier(s.telegram_bot_token, s.telegram_chat_id)
        self.runners: dict = {spec.id: self._make_runner(spec, s) for spec in STRATEGIES}
        self.store = Store(s.db_path)
        self.state_path = state_path or os.path.splitext(s.db_path)[0] + "_state.json"
        self.watchlist: dict[str, Watched] = {}
        self.rejections: deque = deque(maxlen=30)
        self.last_prices: dict[str, float] = {}
        self.sol_usd = 0.0
        self.paused = False
        self.started_at = time.time()
        self.launch_desk = LaunchDesk()
        self.auto_paused: dict[str, dict] = {}     # strategy -> {"ts", "reason"}: paused by the goal check
        self.goal: dict = {}
        self.insights: dict = {}
        self.dead_dropped = 0
        self.dead_day = time.strftime("%Y-%m-%d")
        self.updater = Updater(s.update_repo, s.update_branch, s.auto_update, s.update_check_min)
        self.updater.on_before_restart = self.save_state
        self.load_state()

    @staticmethod
    def _make_runner(spec: StrategySpec, s: Settings):
        if spec.kind == "perp_short":
            return ShortRunner(spec, s)
        if spec.kind == "perp_book":
            return PerpBookRunner(spec, s)
        r = Runner(spec, s)
        r.needs_rule = spec.id == "launch_learned"
        return r

    def spot_runners(self) -> list:
        return [r for r in self.runners.values() if r.spec.kind == "spot"]

    def launch_runners(self) -> list:
        return [r for r in self.runners.values() if r.spec.kind == "launch"]

    def short_runners(self) -> list:
        return [r for r in self.runners.values() if r.spec.kind in ("perp_short", "perp_book")]

    # The original single-account API, kept for tools and tests: the "Fresh graduates" account.
    @property
    def broker(self) -> PaperBroker:
        return self.spot_runners()[0].broker

    @property
    def traded(self) -> set:
        return set().union(*(r.traded for r in self.runners.values()))

    def active_runners(self) -> list[Runner]:
        """Enabled strategies that trade Pump.fun graduates."""
        return [r for r in self.spot_runners() if r.enabled]

    # ---------- saved state (survives restarts) ----------
    def save_state(self):
        state = {
            "version": 2, "paused": self.paused, "last_prices": self.last_prices, "sol_usd": self.sol_usd,
            "start_balance": self.s.starting_balance_sol,
            "runners": {sid: r.to_state() for sid, r in self.runners.items()},
            "watchlist": [asdict(w) for w in self.watchlist.values() if not w.rejected],
            "rejections": list(self.rejections),
            "dead": [self.dead_day, self.dead_dropped],
            "learned_rule": self.runners["launch_learned"].dynamic if "launch_learned" in self.runners else None,
            "auto_paused": self.auto_paused,
            "launch_curves": {m: k for m, k in self.launch_desk.curve_of.items()
                              if any(m in r.broker.positions for r in self.launch_runners())},
            "saved_at": time.time(),
        }
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, self.state_path)

    def load_state(self):
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                st = json.load(f)
            if st.get("version") == 2:
                for sid, rst in st.get("runners", {}).items():
                    if sid in self.runners:
                        self.runners[sid].load_state(rst)
            else:  # single-account state from older versions -> the "Fresh graduates" account
                self.spot_runners()[0].load_state(st)
            self.paused = st.get("paused", False)
            window = self.track_window_sec()
            now = time.time()
            for wd in st.get("watchlist", []):
                try:
                    w = Watched(**wd)
                except TypeError:
                    continue
                if not w.rejected and now - w.graduated_at <= window:
                    w.next_check = 0.0  # check again straight away
                    self.watchlist[w.mint] = w
            self.rejections = deque(st.get("rejections", []), maxlen=30)
            self.launch_desk.curve_of.update(st.get("launch_curves", {}))
            lr = st.get("learned_rule")
            if lr and "launch_learned" in self.runners:
                if "take_profits" in lr:
                    lr["take_profits"] = [tuple(x) for x in lr["take_profits"]]
                self.runners["launch_learned"].dynamic = lr
            if st.get("dead"):
                self.dead_day, self.dead_dropped = st["dead"]
            self.auto_paused = {k: v for k, v in (st.get("auto_paused") or {}).items() if k in self.runners}
            for sid in self.auto_paused:
                self.s.strategy_enabled[sid] = False
            self.last_prices = st.get("last_prices", {})
            self.sol_usd = st.get("sol_usd", 0.0)
            if "start_balance" in st:
                self.s.starting_balance_sol = st["start_balance"]
            open_n = sum(len(r.broker.positions) for r in self.runners.values())
            log.info("Restored paper accounts: %d open trade(s), %d coin(s) on the watchlist", open_n, len(self.watchlist))
        except Exception as e:
            log.warning("Could not read saved state (%s); starting fresh", e)

    def reset_account(self):
        for sid, spec in BY_ID.items():
            self.runners[sid] = self._make_runner(spec, self.s)
        self.watchlist.clear()
        self.launch_desk = LaunchDesk()
        for sid in self.auto_paused:                 # a reset gives paused strategies a fresh start
            self.s.strategy_enabled[sid] = True
        self.auto_paused.clear()
        self.rejections.clear()
        self.last_prices.clear()
        self.store.db.execute("DELETE FROM trades")
        self.store.db.execute("DELETE FROM checks")
        self.store.db.commit()
        self.save_state()
        log.info("Paper accounts reset to %.3f SOL each", self.s.starting_balance_sol)

    def set_paused(self, paused: bool):
        self.paused = paused
        self.save_state()
        log.info("Buying %s", "paused" if paused else "resumed")

    def track_window_sec(self) -> float:
        windows = [strategy._age_limits(r.settings())[1] for r in self.active_runners()] or [self.s.watch_window_sec]
        return max(windows)

    def first_check_sec(self) -> float:
        starts = [strategy._age_limits(r.settings())[0] for r in self.active_runners()] or [self.s.watch_delay_sec]
        return min(starts)

    # ---------- 1. discovery ----------
    def on_new_token(self, ev: dict):
        self.launch_desk.consider(ev, self.launch_runners(), self.paused)

    async def listen(self):
        on_create = self.on_new_token if self.launch_runners() else None
        async for event in graduations(on_create=on_create):
            mint = event["mint"]
            if mint in self.watchlist:
                continue
            self.watchlist[mint] = Watched(mint=mint, graduated_at=time.time())
            log.info("Graduated: %s (watching %d)", mint, len(self.watchlist))

    # ---------- 2. filtering and entries ----------
    def _reject(self, w: Watched, reasons: list[str]):
        w.rejected = True
        w.status = "Rejected"
        w.reasons = reasons
        self.rejections.appendleft({"ts": time.time(), "mint": w.mint, "symbol": w.symbol, "reasons": reasons})

    def _count_dead(self):
        today = time.strftime("%Y-%m-%d")
        if today != self.dead_day:
            self.dead_day, self.dead_dropped = today, 0
        self.dead_dropped += 1

    def check_goal(self, now: float | None = None) -> dict:
        """Measure every strategy against +10% in 4 hours; pause the hopeless ones."""
        now = now or time.time()
        rows = []
        for sid, r in self.runners.items():
            m = goal.measure(list(r.equity_history) + [(now, self.equity(r))], now)
            st = report.summarize(self.s.db_path, sid)
            reason = goal.should_pause(sid, m, st.get("closed", 0)) if r.enabled else None
            running = [x for x in self.runners.values() if x.enabled and x.spec.id not in goal.NEVER_PAUSE]
            if reason and len(running) > goal.KEEP_RUNNING:
                self.s.strategy_enabled[sid] = False
                self.auto_paused[sid] = {"ts": now, "reason": reason}
                log.warning("Paused %s: %s", r.spec.name, reason)
            rows.append({"id": sid, "name": r.spec.name, "enabled": r.enabled, **m,
                         "paused_reason": (self.auto_paused.get(sid) or {}).get("reason")})
        rows.sort(key=lambda x: (x["last_4h"] is None, -(x["last_4h"] or 0)))
        self.goal = {"goal_pct": goal.GOAL_PCT, "window_h": goal.WINDOW_MIN / 60, "rows": rows,
                     "reached_twice": [x["name"] for x in rows if x["hits"] >= 2], "checked_at": now}
        return self.goal

    async def goal_loop(self):
        await asyncio.sleep(30)
        while True:
            try:
                await asyncio.to_thread(self.check_goal)
            except Exception:
                log.exception("Goal check failed")
            await asyncio.sleep(600)

    async def _safe(self, what: str, coro) -> None:
        """Run one cycle of a background loop. An unexpected error is logged and the loop carries
        on with its next cycle, instead of stopping the whole bot."""
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            self.loop_errors = getattr(self, "loop_errors", 0) + 1
            log.exception("Error in the %s loop (the bot keeps running)", what)

    async def scan(self):
        while True:
            await asyncio.sleep(self.s.recheck_every_sec)
            await self._safe("scan", self.scan_once())

    async def scan_once(self):
        now = time.time()
        window = self.track_window_sec()
        for mint, w in list(self.watchlist.items()):
            if w.rejected or now - w.graduated_at > window:
                self.watchlist.pop(mint, None)
        first = self.first_check_sec()
        due = [w for w in self.watchlist.values() if now - w.graduated_at >= first and now >= w.next_check]
        if not due:
            return

        pairs_by_mint = await self.dex.pairs([w.mint for w in due])
        runners = self.active_runners()
        candidates = []
        for w in due:
            age = now - w.graduated_at
            w.next_check = now + (self.s.recheck_every_sec if age < FAST_RECHECK_UNTIL_SEC else SLOW_RECHECK_SEC)
            pair = strategy.pick_sol_pair(pairs_by_mint.get(w.mint, []))
            if not pair:
                w.status, w.reasons = "No SOL market yet", []
                continue
            w.symbol = (pair.get("baseToken") or {}).get("symbol", "?")
            m = strategy.pair_metrics(pair)
            if m["sol_usd"]:
                self.sol_usd = m["sol_usd"]
            dead = strategy.is_dead(pair, self.s)
            if dead:
                self.watchlist.pop(w.mint, None)
                self._count_dead()
                self.store.log_check(w.mint, w.symbol, "dead", False, [dead])
                log.info("Dropped %s: %s", w.symbol, dead)
                continue

            best = None
            for r in runners:
                rs = r.settings()
                lo, hi = strategy._age_limits(rs)
                if age > hi:
                    continue
                checks = strategy.entry_checks(pair, rs, age)
                ready = strategy.readiness(checks)
                ok, score, reasons = strategy.evaluate_entry(pair, rs, age, now)
                # show the strategy this coin is closest to (a passing one wins)
                if best is None or (ok, ready) > (best[3], best[0]):
                    best = (ready, r, checks, ok, reasons)
                if ok and w.mint not in r.traded and w.mint not in r.broker.positions:
                    candidates.append((score, w, pair, r))
            if best:
                ready, r, checks, ok, reasons = best
                w.ready, w.checks, w.best = ready, checks, r.spec.name
                w.status, w.reasons = ("Passed market check", []) if ok else ("Not strong enough yet", reasons)

        for score, w, pair, r in sorted(candidates, key=lambda c: c[0], reverse=True):
            if w.rejected:
                continue
            if self.paused:
                w.status = "Passed, buying paused"
                continue
            can, why = r.broker.can_open()
            if not can:
                w.status = f"Passed, but {r.spec.name}: {why}"
                continue
            if not w.safety_checked:
                report_data = await self.rug.report(w.mint)
                passed, reasons = safety.evaluate(report_data, self.s)
                w.safety_checked = True
                self.store.log_check(w.mint, w.symbol, "safety", passed, reasons)
                if not passed:
                    self._reject(w, reasons)
                    log.info("Rejected %s: %s", w.symbol, "; ".join(reasons))
                    continue
            book = None
            if r.settings().book_rules:
                pool = pair.get("pairAddress") or ""
                cs = await self.gecko.candles(pool) if pool else None
                if cs is None:
                    w.status = "Passed, but no chart available to check the book's patterns"
                    continue
                book = patterns.book_signal(cs, "long", r.settings().book_swing_pct_graduates)
                if not book["ok"]:
                    w.status = f"Passed, waiting for a pattern from the book: {book['why']}"
                    continue
            self.store.log_check(w.mint, w.symbol, "market", True, [], strategy.pair_metrics(pair))
            await self.open(r, w, pair, score, book)

    async def open(self, r: Runner, w: Watched, pair: dict, score: float, book: dict | None = None):
        m = strategy.pair_metrics(pair)
        r.settings()  # keep the broker's settings current
        pos = r.broker.buy(w.mint, w.symbol, m["price_sol"], m["sol_usd"], m["liquidity_usd"])
        r.traded.add(w.mint)
        self.last_prices[w.mint] = m["price_sol"]
        self.store.log_trade(w.mint, w.symbol, "buy", pos.tokens, pos.entry_price, pos.cost_sol, 0.0,
                             f"score {score:.1f}" + (f"; book: {book['pattern']} ({book['why']})" if book else ""),
                             strategy=r.spec.id)
        self.save_state()
        await self.notify.send(
            f"PAPER BUY {w.symbol} ({r.spec.name})\n{pos.cost_sol:.3f} SOL, market cap ${m['mcap']:,.0f}\n"
            f"Liquidity ${m['liquidity_usd']:,.0f}\nhttps://dexscreener.com/solana/{w.mint}"
        )

    # ---------- 3. exits ----------
    async def _sell(self, r: Runner, pos, fraction: float, m: dict, reason: str):
        tokens_before = pos.tokens
        r.settings()
        received, pnl = r.broker.sell(pos, fraction, m["price_sol"], m["sol_usd"], m["liquidity_usd"])
        self.store.log_trade(pos.mint, pos.symbol, "sell", tokens_before * fraction, m["price_sol"], received, pnl,
                             reason, strategy=r.spec.id)
        self.save_state()
        await self.notify.send(
            f"PAPER SELL {pos.symbol} ({r.spec.name}, {fraction:.0%})\n{reason}\n"
            f"Received {received:.3f} SOL, P&L {pnl:+.3f} SOL"
        )

    async def manage(self):
        while True:
            await asyncio.sleep(self.s.price_poll_sec)
            await self._safe("price check", self.manage_once())

    async def manage_once(self):
        held = sorted({mint for r in self.spot_runners() for mint in r.broker.positions})
        if not held:
            return
        pairs_by_mint = await self.dex.pairs(held)
        now = time.time()
        for r in self.spot_runners():
            rs = r.settings()
            for mint, pos in list(r.broker.positions.items()):
                pair = strategy.pick_sol_pair(pairs_by_mint.get(mint, []))
                if not pair:
                    continue  # temporary data gap; try again next poll
                m = strategy.pair_metrics(pair)
                self.last_prices[mint] = m["price_sol"]
                if m["sol_usd"]:
                    self.sol_usd = m["sol_usd"]
                for fraction, reason in strategy.exit_actions(pos, m["price_sol"], m["liquidity_usd"], now, rs):
                    await self._sell(r, pos, fraction, m, reason)
                    if pos.closed:
                        break

    async def close_position(self, mint: str, strategy_id: str | None = None) -> tuple[bool, str]:
        if mint.startswith("PERP:"):
            coin = mint[len("PERP:"):]
            for r in self.short_runners():
                s = r.broker.positions.get(coin)
                if s:
                    try:
                        px = float((await r.data.markets())[coin]["markPx"])
                    except Exception:
                        return False, "No price right now. Try again in a few seconds."
                    await self.close_short(r, s, px, "covered by you")
                    r.cooldown[coin] = time.time()
                    return True, f"Covered {s.symbol}"
            return False, "That trade is already closed."
        runner = None
        for r in self.runners.values():
            if r.spec.kind not in ("perp_short", "perp_book") and mint in r.broker.positions and (strategy_id in (None, "", r.spec.id)):
                runner = r
                break
        if not runner:
            return False, "That trade is already closed."
        pos = runner.broker.positions[mint]
        if runner.spec.kind == "launch":
            key = self.launch_desk.curve_of.get(mint)
            try:
                c = (await read_curves([key])).get(key) if key else None
            except Exception:
                c = None
            if not c:
                return False, "No price right now. Try again in a few seconds."
            su = self.sol_usd or 1.0
            m = {"price_sol": c["price_sol"], "sol_usd": su, "liquidity_usd": 2 * c["v_sol"] * su}
            await self._sell(runner, pos, 1.0, m, "sold by you")
            return True, f"Sold {pos.symbol}"
        pairs = await self.dex.pairs([mint])
        pair = strategy.pick_sol_pair(pairs.get(mint, []))
        if not pair:
            return False, "No price right now. Try again in a few seconds."
        m = strategy.pair_metrics(pair)
        await self._sell(runner, pos, 1.0, m, "sold by you")
        return True, f"Sold {pos.symbol}"

    # ---------- 3a. launch sniper ----------
    async def launch_loop(self):
        while True:
            await asyncio.sleep(2)
            await self._safe("launch", self.launch_desk.cycle(self, self.launch_runners()))

    def refresh_rule(self) -> dict:
        """Re-run the rule finder on the shadow tests and update the learned strategy."""
        rows = insights.load_rows(self.s.db_path)
        report = insights.find_rule(rows)
        r = self.runners.get("launch_learned")
        if r is not None:
            new = insights.rule_overrides(report["best"]) if report["validated"] else None
            if new != r.dynamic:
                r.dynamic = new
                log.info("Learned launch rule %s", "updated" if new else "paused: no rule holds up on newer launches")
        tuning = insights.tune_book(rows)
        for sid, tb in tuning.items():
            r2 = self.runners.get(sid)
            if r2 is not None:
                new_tune = {"book_candle_sec": tb["candle"], "book_swing_pct": tb["swing"]} if tb["validated"] else None
                if new_tune != r2.book_tune:
                    r2.book_tune = new_tune
                    log.info("Book settings for %s: %s", r2.spec.name,
                             f"{tb['candle']} s candles, {tb['swing']}% swing (proven better)" if new_tune
                             else "default (no better setting proven)")
        exits = insights.tune_exits(rows)
        for sid, xt in exits.items():
            r2 = self.runners.get(sid)
            if r2 is None:
                continue
            tp, sl, _tr, _hold = xt["exit"]
            new_x = {"take_profits": [(tp, 1.0)], "stop_loss_pct": round((1 - sl) * 100, 4)} if xt["validated"] else None
            if new_x != r2.exit_tune:
                r2.exit_tune = new_x
                log.info("Exits for %s: %s", r2.spec.name,
                         f"+{(tp - 1) * 100:.0f}% / -{(1 - sl) * 100:.0f}% (proven better)" if new_x else "unchanged")
        report["exit_tuning"] = [{"strategy": self.runners[sid].spec.name if sid in self.runners else sid,
                                  "tp": xt["exit"][0], "sl": xt["exit"][1], "validated": xt["validated"],
                                  "result": xt["result"], "tested": xt["tested"]} for sid, xt in exits.items()]
        report["book_tuning"] = [{"strategy": self.runners[sid].spec.name if sid in self.runners else sid,
                                  "candle": tb["candle"], "swing": tb["swing"], "validated": tb["validated"],
                                  "result": tb["result"], "tested": tb["tested"]} for sid, tb in tuning.items()]
        self.insights = report
        return report

    async def insights_loop(self):
        while True:
            try:
                await asyncio.to_thread(self.refresh_rule)
            except Exception as e:
                log.warning("Rule finder error: %s", e)
            await asyncio.sleep(1200)

    # ---------- 3b. meme coin futures shorts ----------
    async def shorts_loop(self):
        await asyncio.sleep(5)
        while True:
            for r in self.short_runners():
                if r.enabled:
                    await self._safe("shorts", r.cycle(self))
            await asyncio.sleep(60)

    async def open_short(self, r, coin: str, px: float, book: dict | None = None, side: str = "short",
                         exits: tuple | None = None):
        s = r.broker.open(coin, px, time.time(), side=side)
        if exits:
            s.tp_pct, s.sl_pct, s.max_hold_s = exits
        s.pattern = (book or {}).get("pattern") or ""
        r.traded.add(s.mint)
        why = (f"book pattern; tested exits +{exits[0]:g}% / -{exits[1]:g}%, {exits[2] / 3600:g} h" if exits
               else "24h down, funding paid to shorts")
        self.store.log_trade(s.mint, s.symbol, "short" if side == "short" else "buy", s.notional_usd / s.entry_px,
                             s.entry_px, s.collateral_sol, 0.0, f"{why}; notional ${s.notional_usd:,.0f}"
                             + (f"; book: {book['pattern']} ({book['why']})" if book else ""),
                             strategy=r.spec.id)
        self.save_state()
        log.info("Paper %s %s at %s ($%.0f)", side, coin, px, s.notional_usd)
        await self.notify.send(f"PAPER {side.upper()} {coin} ({r.spec.name})\n{s.collateral_sol:.3f} SOL at ${px:g}")

    async def close_short(self, r, s, px: float, reason: str):
        returned, pnl = r.broker.close(s, px)
        word = "cover" if s.side == "short" else "sell"
        self.store.log_trade(s.mint, s.symbol, word, s.notional_usd / s.entry_px, px, returned, pnl, reason,
                             strategy=r.spec.id)
        self.save_state()
        log.info("Paper %s %s: %s, P&L %+.3f SOL", word, s.coin, reason, pnl)
        await self.notify.send(f"PAPER {word.upper()} {s.coin} ({r.spec.name})\n{reason}\nP&L {pnl:+.3f} SOL")

    # ---------- 4. status ----------
    def equity(self, r: Runner | None = None) -> float:
        if r is None:
            return sum(x.broker.equity(self.last_prices) for x in self.runners.values())
        return r.broker.equity(self.last_prices)

    async def track_equity(self):
        n = 0
        while True:
            try:
                ts = round(time.time())
                for r in self.runners.values():
                    r.equity_history.append((ts, round(self.equity(r), 6)))
                n += 1
                self.save_state()  # every minute, so a restart loses at most a minute of tracking
            except Exception:
                log.exception("Saving state failed; trying again in a minute")
            await asyncio.sleep(60)

    async def status(self):
        while True:
            await asyncio.sleep(600)
            try:
                lines = [f"{r.spec.name}: {self.equity(r):.3f} SOL" for r in self.runners.values() if r.enabled]
                await self.notify.send("Status\n" + "\n".join(lines))
            except Exception:
                log.exception("Status message failed")

    def snapshot(self) -> dict:
        """Everything the app shows, in one JSON-friendly dict."""
        now = time.time()
        strategies_out, positions = [], []
        short_watch, short_status = [], ""
        futures_book = {}
        for r in self.runners.values():
            rs = r.settings()
            b = r.broker
            if r.spec.kind in ("perp_short", "perp_book"):
                for sh in b.positions.values():
                    px = b.prices.get(sh.coin, sh.last_px or sh.entry_px)
                    sol_usd = b.sol_usd or sh.sol_usd_entry
                    positions.append({
                        "strategy": r.spec.id, "strategy_name": r.spec.name, "side": sh.side,
                        "mint": sh.mint, "symbol": sh.symbol, "opened_at": sh.opened_at,
                        "multiple": px / sh.entry_px if sh.entry_px else 1,
                        "cost_sol": sh.collateral_sol, "pnl_sol": sh.pnl_usd(px) / sol_usd,
                        "funding_sol": sh.funding_usd / sol_usd,
                        "stop": (1 + (sh.sl_pct if sh.sl_pct is not None else r.rules.stop_loss_pct) / 100
                                 if sh.side == "short" else
                                 1 - (sh.sl_pct if sh.sl_pct is not None else r.rules.stop_loss_pct) / 100),
                        "next_tp": (1 - (sh.tp_pct if sh.tp_pct is not None else r.rules.take_profit_pct) / 100
                                    if sh.side == "short" else
                                    1 + (sh.tp_pct if sh.tp_pct is not None else r.rules.take_profit_pct) / 100),
                    })
                if r.spec.kind == "perp_short":
                    short_watch, short_status = r.watch, r.status
                else:
                    futures_book = {"status": r.status, "report": r.report, "watch": r.watch,
                                    "tested_at": r.tested_at, "testing": r.testing}
                max_pos = r.rules.max_open
            else:
                max_pos = rs.max_open_positions
            for p in (b.positions.values() if r.spec.kind in ("spot", "launch") else []):
                price = self.last_prices.get(p.mint, p.entry_price)
                value = p.tokens * price
                positions.append({
                    "strategy": r.spec.id, "strategy_name": r.spec.name,
                    "mint": p.mint, "symbol": p.symbol, "opened_at": p.opened_at,
                    "multiple": price / p.entry_price if p.entry_price else 0,
                    "cost_sol": p.cost_sol, "value_sol": value,
                    "pnl_sol": value - p.cost_sol + p.realized_sol, "realized_sol": p.realized_sol,
                    "tp_hits": p.tp_hits,
                    "next_tp": rs.take_profits[p.tp_hits][0] if p.tp_hits < len(rs.take_profits) else None,
                    "stop": 1 - rs.stop_loss_pct / 100,
                })
            eq = self.equity(r)
            can, why = b.can_open()
            strategies_out.append({
                "id": r.spec.id, "name": r.spec.name, "summary": r.spec.summary, "evidence": r.spec.evidence,
                "enabled": r.enabled, "balance_sol": b.balance_sol, "equity_sol": eq,
                "start_sol": self.s.starting_balance_sol, "day_realized": b.day_realized,
                "open": len(b.positions), "max_positions": max_pos, "kind": r.spec.kind,
                "can_open": can, "blocked_reason": why,
                "equity_history": list(r.equity_history) + [(round(now), round(eq, 6))],
                "stats": report.summarize(self.s.db_path, r.spec.id),
            })
        return {
            "now": now, "mode": self.s.mode, "paused": self.paused, "started_at": self.started_at,
            "feed": dict(FEED), "sol_usd": self.sol_usd, "cost_pct": self.s.sim_fee_pct,
            "strategies": strategies_out,
            "positions": sorted(positions, key=lambda x: -x["opened_at"]),
            "watchlist": [
                {"mint": w.mint, "symbol": w.symbol, "graduated_at": w.graduated_at, "status": w.status,
                 "reasons": w.reasons, "checks": w.checks, "ready": w.ready, "best": w.best,
                 "ready_at": w.graduated_at + self.first_check_sec(),
                 "drop_at": w.graduated_at + self.track_window_sec()}
                for w in sorted(self.watchlist.values(), key=lambda w: (-(w.ready if w.checks else -1), -w.graduated_at))
            ][:60],
            "watch_total": len(self.watchlist),
            "dead_dropped_today": self.dead_dropped if self.dead_day == time.strftime("%Y-%m-%d") else 0,
            "rejections": list(self.rejections),
            "trades": report.recent_trades(self.s.db_path, 60),
            "stats": report.summarize(self.s.db_path),
            "log": list(LOG_BUFFER.lines)[-60:],
            "update": self.updater.info(),
            "launch": self.launch_desk.info(),
            "insights": self.insights,
            "goal": self.goal,
            "futures_book": futures_book,
            "exits_override": {"tp": self.s.all_take_profit_pct or None, "sl": self.s.all_stop_loss_pct or None},
            "short_watch": short_watch,
            "short_status": short_status,
        }

    async def run(self, port: int = 8080):
        app = App(self, port=port)
        await app.start()
        names = ", ".join(r.spec.name for r in self.runners.values() if r.enabled)
        await self.notify.send(f"Bot version {self.updater.local} started in PAPER mode. Testing: {names}")
        try:
            await asyncio.gather(self.listen(), self.scan(), self.manage(), self.status(), self.track_equity(),
                                 self.shorts_loop(), self.launch_loop(), self.insights_loop(),
                                 self.updater.loop(), self.goal_loop())
        finally:
            self.save_state()  # also save when you stop the bot with Ctrl+C
            log.info("Saved %d coin(s) on the watchlist", len(self.watchlist))


async def main():
    setup_logging()
    s = Settings.load()
    port = int(os.getenv("APP_PORT", "8080"))
    await Bot(s).run(port)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Stopped.")
    except OSError as e:
        if "address already in use" in str(e).lower() or getattr(e, "errno", None) in (48, 98, 10048):
            print("\nThe bot is already running in another window. Open http://127.0.0.1:8080 in your browser.")
        else:
            raise
