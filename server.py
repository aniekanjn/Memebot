"""Local web app for the bot (standard library only).

Serves the dashboard at http://127.0.0.1:8080 and a small JSON API.
It only listens on this device (127.0.0.1), so nobody else on the network can reach it.
"""
from __future__ import annotations

import asyncio
import json
import math
import logging
import os
from urllib.parse import urlparse

from config import _parse_take_profits

log = logging.getLogger("app")

UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/manifest.json": ("manifest.json", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}

# env key, attribute, type, label, help, group
SETTINGS = [
    ("ALL_TAKE_PROFIT_PCT", "all_take_profit_pct", float, "Take-profit for every strategy (%)",
     "Sell everything once a trade is up this much. Overrides each strategy's own take-profit and the automatic tuning. 0 = let each strategy use its own.",
     "Exits for every strategy"),
    ("ALL_STOP_LOSS_PCT", "all_stop_loss_pct", float, "Stop-loss for every strategy (%)",
     "Sell everything once a trade is down this much. Overrides each strategy's own stop-loss and the automatic tuning. 0 = let each strategy use its own.",
     "Exits for every strategy"),
    ("BOOK_RULES", "book_rules", bool, "Only trade on a pattern from the book",
     "Every strategy waits for a Fibonacci correction, a candlestick reversal at a Fibonacci level, or a 3-point chart pattern (three rising valleys, double bottom; mirrored for shorts) from \u201cCandlesticks, Fibonacci, and Chart Pattern Trading Tools\u201d before it trades.",
     "Trading rules from the book"),
    ("BOOK_WAIT_SEC", "book_wait_sec", float, "How long a new coin may wait for a pattern (seconds)",
     "Launch strategies give up on a coin if no pattern from the book shows up in this time.", "Trading rules from the book"),
    ("TRADE_SIZE_MODE", "trade_size_mode", str, "Size each trade by",
     "Applies to every strategy, from the next trade.", "Money"),
    ("POSITION_SIZE_PCT", "position_size_pct", float, "Trade size (% of balance)", "How much of each strategy's balance one trade uses.", "Money"),
    ("TRADE_SIZE_SOL", "trade_size_sol", float, "Trade size (SOL)", "The same amount of SOL in every trade (never more than the strategy has).", "Money"),
    ("TRADE_SIZE_USD", "trade_size_usd", float, "Trade size (dollars)", "The same dollar amount in every trade, turned into SOL at the current SOL price.", "Money"),
    ("MAX_OPEN_POSITIONS", "max_open_positions", int, "Most trades open at once", "Per strategy. Applies to every strategy.", "Money"),
    ("DAILY_LOSS_LIMIT_PCT", "daily_loss_limit_pct", float, "Daily loss limit (%)", "Per strategy: no new trades for the rest of the day after losing this much. Applies to every strategy.", "Money"),
    ("STARTING_BALANCE_SOL", "starting_balance_sol", float, "Starting balance (SOL)", "Each strategy starts with this much. Only takes effect when you tap Reset paper accounts below.", "Money"),
    ("WATCH_DELAY_SEC", "watch_delay_sec", int, "Wait after graduation (seconds)", "Most rugs show themselves in the first few minutes.", "Basic trade rules"),
    ("MIN_LIQUIDITY_USD", "min_liquidity_usd", float, "Minimum liquidity ($)", "", "Basic trade rules"),
    ("MIN_VOLUME_M5_USD", "min_volume_m5_usd", float, "Minimum 5-minute volume ($)", "", "Basic trade rules"),
    ("MIN_BUYS_M5", "min_buys_m5", int, "Minimum buys in 5 minutes", "", "Basic trade rules"),
    ("MIN_BUY_SELL_RATIO_M5", "min_buy_sell_ratio_m5", float, "Minimum buys per sell", "1.2 means 12 buys for every 10 sells.", "Basic trade rules"),
    ("MAX_PRICE_CHANGE_H1_PCT", "max_price_change_h1_pct", float, "Skip coins already up more than (% in 1 hour)", "", "Basic trade rules"),
    ("DEAD_LIQUIDITY_USD", "dead_liquidity_usd", float, "Drop coins whose pool falls below ($)", "Also dropped: coins with no trades in the last 5 minutes.", "Basic trade rules"),
    ("MAX_TOP10_PCT", "max_top10_pct", float, "Most the top 10 wallets may hold (%)", "", "Safety"),
    ("MIN_LP_LOCKED_PCT", "min_lp_locked_pct", float, "Liquidity that must be locked or burned (%)", "", "Safety"),
    ("STOP_LOSS_PCT", "stop_loss_pct", float, "Stop-loss (%)", "Sell everything after this drop from the buy price.", "Basic trade rules"),
    ("TAKE_PROFITS", "take_profits", str, "Take-profit steps", "2:50,5:50 means: at 2x sell 50% of what is left, at 5x sell 50% again.", "Basic trade rules"),
    ("TRAILING_STOP_PCT", "trailing_stop_pct", float, "Trailing stop (%)", "After the first take-profit, sell if price falls this much from its high.", "Basic trade rules"),
    ("TIME_STOP_MIN", "time_stop_min", int, "Time stop (minutes)", "Sell a trade that is not up 10% after this long.", "Basic trade rules"),
    ("COST_PER_TRADE_PCT", "sim_fee_pct", float, "Cost of each buy and each sell (%)", "Pool fee, bot fee, priority tip and slippage. Research measured about 2% each way.", "Money"),
    ("AUTO_UPDATE", "auto_update", bool, "Install updates automatically", "The bot checks GitHub every 10 minutes and restarts itself with the new version. Your settings, balances and trades are kept.", "Updates"),
    ("TELEGRAM_BOT_TOKEN", "telegram_bot_token", str, "Telegram bot token", "Optional. Get one from @BotFather.", "Alerts"),
    ("TELEGRAM_CHAT_ID", "telegram_chat_id", str, "Telegram chat ID", "", "Alerts"),
]


def _tp_to_text(levels) -> str:
    return ",".join(f"{m:g}:{f * 100:g}" for m, f in levels)


def update_env_file(path: str, values: dict[str, str]) -> None:
    lines = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    seen = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in values:
            lines[i] = f"{key}={values[key]}"
            seen.add(key)
    for key, val in values.items():
        if key not in seen:
            lines.append(f"{key}={val}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)



def _finite(x):
    """Replace infinite or NaN numbers with None so the JSON stays valid."""
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_finite(v) for v in x]
    return x

class App:
    def __init__(self, bot, host: str = "127.0.0.1", port: int = 8080, env_path: str = ".env"):
        self.bot = bot
        self.host = host
        self.port = port
        self.env_path = env_path
        self.server: asyncio.base_events.Server | None = None

    async def start(self):
        self.server = await asyncio.start_server(self._handle, self.host, self.port)
        self.port = self.server.sockets[0].getsockname()[1]
        log.info("App ready: open http://%s:%s in your browser", self.host, self.port)

    # ---------- settings ----------
    def settings_payload(self) -> list[dict]:
        s = self.bot.s
        from strategies import STRATEGIES
        out = [{"key": f"STRATEGY_{sp.id.upper()}", "label": sp.name, "help": sp.summary, "group": "Strategies to test",
                "type": "bool", "value": s.strategy_enabled.get(sp.id, True)} for sp in STRATEGIES]
        for key, attr, typ, label, help_text, group in SETTINGS:
            val = getattr(s, attr)
            if attr == "take_profits":
                val = _tp_to_text(val)
            ftype = "bool" if typ is bool else "text" if typ is str else "number"
            f = {"key": key, "label": label, "help": help_text, "group": group, "type": ftype, "value": val}
            if key == "TRADE_SIZE_MODE":
                f["type"], f["options"] = "choice", [["percent", "% of balance"], ["sol", "Fixed SOL"],
                                                     ["usd", "Fixed dollars"]]
            out.append(f)
        for sp in STRATEGIES:                     # exits for one strategy (shown as a dropdown in the app)
            own = s.strategy_exits.get(sp.id, {})
            for part, label in (("tp", "Take-profit (%)"), ("sl", "Stop-loss (%)")):
                out.append({"key": f"EXIT_{part.upper()}_{sp.id.upper()}", "label": label, "group": "Exits per strategy",
                            "type": "number", "value": own.get(part, ""), "strategy": sp.id, "strategy_name": sp.name,
                            "help": ""})
        return out

    def apply_settings(self, data: dict) -> tuple[bool, str]:
        s = self.bot.s
        parsed: dict[str, tuple[str, object, str]] = {}
        for key, attr, typ, label, _h, _g in SETTINGS:
            if key not in data:
                continue
            raw = str(data[key]).strip()
            try:
                if attr == "take_profits":
                    val = _parse_take_profits(raw)
                    if not val or any(m <= 1 or not 0 < f <= 1 for m, f in val):
                        raise ValueError
                elif typ is bool:
                    val = raw.lower() in ("1", "true", "yes", "on")
                    raw = "1" if val else "0"
                elif typ is str:
                    val = raw
                else:
                    val = typ(float(raw)) if typ is int else typ(raw)
                    if val < 0 or (attr in ("all_stop_loss_pct", "stop_loss_pct") and val >= 100):
                        raise ValueError
            except ValueError:
                return False, f"Check “{label}”: {raw or 'empty'} is not a valid value."
            if key == "TRADE_SIZE_MODE" and val not in ("percent", "sol", "usd"):
                return False, f"Check “{label}”: choose % of balance, SOL or dollars."
            parsed[key] = (attr, val, raw)
        from strategies import STRATEGIES
        exits: dict[str, dict] = {k: dict(v) for k, v in s.strategy_exits.items()}
        exit_raw: dict[str, str] = {}
        for sp in STRATEGIES:
            for part, word in (("tp", "Take-profit"), ("sl", "Stop-loss")):
                key = f"EXIT_{part.upper()}_{sp.id.upper()}"
                if key not in data:
                    continue
                raw = str(data[key]).strip()
                try:
                    num = float(raw) if raw else 0.0
                    if num < 0 or (part == "sl" and num >= 100):
                        raise ValueError
                except ValueError:
                    return False, f"Check {word} for {sp.name}: {raw} is not a valid value."
                if num > 0:
                    exits.setdefault(sp.id, {})[part] = num
                else:
                    exits.get(sp.id, {}).pop(part, None)
                exit_raw[key] = f"{num:g}" if num > 0 else "0"
        toggles = {}
        for sp in STRATEGIES:
            key = f"STRATEGY_{sp.id.upper()}"
            if key in data:
                on = str(data[key]).strip().lower() in ("1", "true", "yes", "on")
                toggles[key] = (sp.id, on)
        if toggles:
            after = {sp.id: s.strategy_enabled.get(sp.id, True) for sp in STRATEGIES}
            after.update({sid: on for sid, on in toggles.values()})
            if not any(after.values()):
                return False, "Keep at least one strategy switched on."
        for key, (attr, val, _raw) in parsed.items():
            setattr(s, attr, val)
        for key, (sid, on) in toggles.items():
            s.strategy_enabled[sid] = on
            if on:
                self.bot.auto_paused.pop(sid, None)     # you switched it back on: your choice wins
        self.bot.updater.auto = s.auto_update
        self.bot.notify.token = s.telegram_bot_token
        self.bot.notify.chat_id = s.telegram_chat_id
        s.strategy_exits = {k: v for k, v in exits.items() if v}
        values = {k: v[2] for k, v in parsed.items()}
        values.update({k: "1" if on else "0" for k, (_sid, on) in toggles.items()})
        values.update(exit_raw)
        update_env_file(self.env_path, values)
        return True, "Settings saved"

    # ---------- HTTP ----------
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            length = min(int(headers.get("content-length", 0) or 0), 65536)
            body = await reader.readexactly(length) if length else b""
            status, ctype, payload = await self.route(method, urlparse(target).path, body)
        except Exception as e:  # never let one bad request hurt the bot
            log.debug("bad request: %s", e)
            status, ctype, payload = 400, "application/json", b'{"ok":false,"message":"Bad request"}'
        reason = {200: "OK", 400: "Bad Request", 404: "Not Found", 405: "Method Not Allowed"}.get(status, "OK")
        writer.write(
            f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(payload)}\r\n"
            f"Cache-Control: no-store\r\nConnection: close\r\n\r\n".encode() + payload
        )
        try:
            await writer.drain()
        finally:
            writer.close()

    def _json(self, obj, status: int = 200):
        # browsers reject Infinity/NaN, which would leave the app stuck on "Connecting"
        return status, "application/json", json.dumps(_finite(obj), default=str, allow_nan=False).encode()

    async def route(self, method: str, path: str, body: bytes):
        if method == "GET" and path in STATIC:
            name, ctype = STATIC[path]
            with open(os.path.join(UI_DIR, name), "rb") as f:
                return 200, ctype, f.read()
        if method == "GET" and path == "/api/state":
            return self._json(self.bot.snapshot())
        if method == "GET" and path == "/api/settings":
            return self._json(self.settings_payload())
        if method != "POST":
            return self._json({"ok": False, "message": "Not found"}, 404)

        data = json.loads(body or b"{}")
        if path == "/api/settings":
            ok, msg = self.apply_settings(data)
            return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
        if path == "/api/pause":
            self.bot.set_paused(True)
            return self._json({"ok": True, "message": "Buying paused"})
        if path == "/api/resume":
            self.bot.set_paused(False)
            return self._json({"ok": True, "message": "Buying resumed"})
        if path == "/api/sell":
            ok, msg = await self.bot.close_position(str(data.get("mint", "")), data.get("strategy"))
            return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
        if path == "/api/update/check":
            await self.bot.updater.check()
            u = self.bot.updater.info()
            return self._json({"ok": True, "message": u["status"], "update": u})
        if path == "/api/update/install":
            ok, msg = await self.bot.updater.install()
            if ok:
                asyncio.get_running_loop().call_later(1.5, self.bot.updater.restart)
            return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
        if path == "/api/reset":
            self.bot.reset_account()
            return self._json({"ok": True, "message": "Paper accounts reset"})
        return self._json({"ok": False, "message": "Not found"}, 404)
