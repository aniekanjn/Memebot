"""Launch strategies: buy brand-new Pump.fun coins within seconds.

"Launch sniper" uses a fixed published rule (creator buy >= 1 SOL, +30% / -30%, out after
120 s). "Launch sniper, learned" uses only a rule that held up on newer launches (insights.py).

Prices come straight from each coin's Pump.fun bonding curve on the Solana blockchain
(free public RPC), read every 2 seconds. To be honest about speed, the bot does NOT buy at
the launch price: it buys at the first price it can read after deciding (a second or two
later, like a real bot on a phone), plus Pump.fun's fee and slippage.

Every launch with a creator buy of 0.3 SOL or more is also shadow-tested: its price is
recorded for 5 minutes whether or not anything buys it, so the rule finder learns from
hundreds of launches an hour instead of a handful of trades.

"Launch momentum (mid-curve)" works differently: instead of deciding at launch, it watches
young coins (1-5 minutes old) and buys when 19-80 SOL is really in the curve and buying
pressure is strong (0.25+ SOL net in over the last ~10 seconds, and still rising).
"""
from __future__ import annotations

import base64
import logging
import os
import struct
import time
from collections import deque

from insights import DUMP_MIN_SOL, VIRTUAL_SOL_START, simulate
import patterns
from net import get_json, post_json

log = logging.getLogger("launch")

RPC_URL = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
LAMPORTS = 1_000_000_000
TOKEN_DECIMALS = 1_000_000
TOTAL_SUPPLY = 1_000_000_000          # every Pump.fun coin has 1 billion tokens

PENDING_TIMEOUT_SEC = 10              # give up on a buy if no price can be read within 10 s
SHADOW_MIN_DEV_SOL = 0.3
SHADOW_MAX = 150                      # launches shadow-tested at the same time
SHADOW_SECONDS = 600                  # 10 minutes, so long holds and trailing stops can be tested


async def read_trade_stats(curve: str) -> dict | None:
    """Trades on a bonding curve so far (one Solana transaction each), from its signature list.
    Also counts buys that landed in the creation slot: 3+ there means a bundled launch."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "getSignaturesForAddress", "params": [curve, {"limit": 1000}]}
    status, data = await post_json(RPC_URL, body, timeout=10)
    sigs = (data or {}).get("result") if isinstance(data, dict) else None
    if status != 200 or not isinstance(sigs, list) or not sigs:
        return None
    ok = [s for s in sigs if not s.get("err")]
    if not ok:
        return None
    first_slot = min(s["slot"] for s in ok)
    complete = len(sigs) < 1000                      # we can see back to the creation
    return {"trades": max(len(ok) - 1, 1),         # minus the create transaction
            "bundle": max(sum(1 for s in ok if s["slot"] == first_slot) - 1, 0) if complete else None}


IPFS_GATEWAYS = ("https://ipfs.io/ipfs/", "https://cloudflare-ipfs.com/ipfs/")


async def read_socials(uri: str) -> dict | None:
    """Telegram / X / website links from the coin's metadata file (set by its creator)."""
    if not uri:
        return None
    urls = [uri]
    if "/ipfs/" in uri:
        cid = uri.split("/ipfs/", 1)[1]
        urls += [g + cid for g in IPFS_GATEWAYS]
    for u in urls:
        status, meta = await get_json(u, timeout=4)
        if status == 200 and isinstance(meta, dict):
            return {k: bool(str(meta.get(k) or "").strip()) for k in ("telegram", "twitter", "website")}
    return None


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
    """{curve_key: decoded curve} for bonding curve accounts, 100 per request."""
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
                curve = decode_curve(base64.b64decode(acc["data"][0]))
                if curve:
                    out[key] = curve
    return out


def _launch_price(ev: dict) -> float:
    v_sol = float(ev.get("vSolInBondingCurve") or 0)
    v_tok = float(ev.get("vTokensInBondingCurve") or 0)
    return v_sol / v_tok if v_sol and v_tok else 0.0


class LaunchDesk:
    """Feeds new launches to the launch strategies and shadow-tests them for the rule finder."""

    def __init__(self):
        self.pending: dict[tuple[str, str], dict] = {}   # (strategy id, mint) -> launch waiting for a price
        self.curve_of: dict[str, str] = {}               # mint -> bonding curve account
        self.shadow: dict[str, dict] = {}                # mint -> recorded price path
        self.prices: dict[str, list] = {}               # mint -> [(time, price)] for the book's candles
        self.checks: dict[str, dict] = {}               # mint -> research checklist results (cached)
        self.seen = 0
        self.passed = 0
        self.skipped = 0
        self.missed = 0
        self.shadowed = 0
        self.creators: dict[str, deque] = {}             # creator wallet -> launch times (last 24 h)
        self.status = "Waiting for new launches"
        self.recent: deque = deque(maxlen=20)

    def consider(self, ev: dict, runners: list, paused: bool) -> None:
        """Called for every new Pump.fun launch."""
        self.seen += 1
        mint, curve = ev.get("mint"), ev.get("bondingCurveKey")
        dev_sol = float(ev.get("solAmount") or 0)
        symbol = str(ev.get("symbol") or "?")[:16]
        creator = str(ev.get("traderPublicKey") or "")
        now = time.time()
        creator_n = self._count_creator(creator, now) if creator else 1
        if not mint or not curve:
            self.skipped += 1
            return
        if dev_sol >= SHADOW_MIN_DEV_SOL and len(self.shadow) < SHADOW_MAX and mint not in self.shadow:
            self.shadow[mint] = {"t0": now, "curve": curve, "dev_sol": dev_sol, "symbol": symbol,
                                 "launch_px": _launch_price(ev), "path": [], "first": None,
                                 "creator": creator, "creator_n": creator_n, "uri": ev.get("uri") or ""}
            self.curve_of[mint] = curve
        qualified = False
        for r in runners:
            rs = r.settings()
            if rs.launch_mode != "launch":
                continue            # momentum strategies pick coins later, from the shadow tests
            if dev_sol < rs.launch_min_dev_sol:
                continue
            if rs.launch_max_dev_sol is not None and dev_sol > rs.launch_max_dev_sol:
                continue
            if rs.launch_max_creator_launches is not None and creator_n > rs.launch_max_creator_launches:
                continue
            qualified = True
            entry = {"ts": time.time(), "mint": mint, "symbol": symbol, "dev_sol": dev_sol,
                     "strategy": r.spec.name, "result": ""}
            if paused:
                entry["result"] = "Skipped: buying paused"
            elif not r.enabled:
                continue
            elif getattr(r, "needs_rule", False) and not getattr(r, "dynamic", None):
                continue        # the learned strategy waits for a rule that held up
            elif mint in r.traded or (r.spec.id, mint) in self.pending:
                continue
            else:
                can, why = r.broker.can_open()
                if not can:
                    entry["result"] = f"Skipped: {why}"
                else:
                    delay = float(rs.launch_delay_sec or 0)
                    entry["result"] = f"Waiting {delay:g}s to see if the creator dumps…" if delay else "Buying…"
                    self.pending[(r.spec.id, mint)] = {**ev, "_decided": now, "_ready": now + delay, "_entry": entry,
                                                       "_v0": None, "_peak": 0.0, "_hist": []}
                    self.curve_of[mint] = curve
            self.recent.appendleft(entry)
        if qualified:
            self.passed += 1
        else:
            self.skipped += 1

    def _count_creator(self, creator: str, now: float) -> int:
        q = self.creators.setdefault(creator, deque())
        q.append(now)
        while q and now - q[0] > 86400:
            q.popleft()
        if len(self.creators) > 50_000:            # keep memory bounded on a phone
            for k in list(self.creators)[:10_000]:
                self.creators.pop(k, None)
        return len(q)

    async def cycle(self, bot, runners: list) -> None:
        """Every ~2 seconds: fill pending buys, manage open launch trades, record shadow prices."""
        by_id = {r.spec.id: r for r in runners}
        held = [m for r in runners for m in r.broker.positions]
        mints = list(dict.fromkeys([m for (_sid, m) in self.pending] + held + list(self.shadow)))
        keys = [self.curve_of[m] for m in mints if m in self.curve_of]
        if not keys:
            return
        try:
            curves = await read_curves(keys)
        except Exception as e:
            self.status = f"Can't read prices from Solana ({e})"
            log.warning(self.status)
            return
        self.status = "Live"
        now = time.time()
        sol_usd = bot.sol_usd or 0.0
        for m in mints:
            c = curves.get(self.curve_of.get(m, ""))
            if c:
                h = self.prices.setdefault(m, [])
                h.append((now, c["price_sol"]))
                if len(h) > 600:
                    del h[:len(h) - 600]

        # 1. fill pending buys at the first price we can actually read
        for (sid, mint), ev in list(self.pending.items()):
            r = by_id.get(sid)
            entry = ev["_entry"]
            c = curves.get(self.curve_of.get(mint, ""))
            if r is None:
                self.pending.pop((sid, mint), None)
                continue
            if not c:
                if now - ev["_ready"] > PENDING_TIMEOUT_SEC:
                    self.pending.pop((sid, mint), None)
                    self.missed += 1
                    entry["result"] = "Missed: no price in time"
                continue
            if ev["_v0"] is None:
                ev["_v0"] = c["v_sol"]
            ev["_peak"] = max(ev["_peak"], c["v_sol"])
            ev["_hist"].append((now, c["v_sol"]))
            ev["_hist"] = [h for h in ev["_hist"] if now - h[0] <= 12]
            if now < ev["_ready"] and not c["complete"]:
                continue        # still waiting out the first minute
            rs0 = r.settings()
            if rs0.launch_confirm_window_sec and not c["complete"] and not ev.get("_confirmed"):
                # buy only once the coin is actually rising: net buying over the last few seconds
                # and the latest read higher than the one before. The buy fills at the NEXT read.
                h = ev["_hist"]
                win = [x for x in h if now - x[0] <= rs0.launch_confirm_secs + 0.5]
                flow = h[-1][1] - win[0][1] if len(win) >= 2 else 0.0
                rising = len(h) >= 2 and h[-1][1] > h[-2][1]
                if flow >= rs0.launch_confirm_flow_sol and rising:
                    ev["_confirmed"], ev["_rise_flow"] = True, flow
                    entry["result"] = f"Rising ({flow:+.2f} SOL in {rs0.launch_confirm_secs:g} s), buying…"
                elif now - ev["_decided"] >= rs0.launch_confirm_window_sec:
                    self.pending.pop((sid, mint), None)
                    entry["result"] = f"Skipped: never started rising within {rs0.launch_confirm_window_sec:g} s"
                else:
                    entry["result"] = "Waiting for the price to start rising…"
                continue
            self.pending.pop((sid, mint), None)
            if c["complete"] or not sol_usd:
                entry["result"] = "Missed: " + ("already graduated" if c["complete"] else "waiting for the SOL price")
                continue
            rs = r.settings()
            dev_sol = float(ev.get("solAmount") or 0)
            inflow = c["v_sol"] - ev["_v0"]
            if rs.launch_require_no_dump and ev["_peak"] - c["v_sol"] >= max(DUMP_MIN_SOL, 0.5 * dev_sol):
                entry["result"] = f"Skipped: {ev['_peak'] - c['v_sol']:.1f} SOL pulled out while waiting (dump)"
                continue
            if rs.launch_min_inflow_sol is not None and inflow < rs.launch_min_inflow_sol:
                entry["result"] = f"Skipped: only {inflow:+.1f} SOL flowed in while waiting"
                continue
            real = c["v_sol"] - VIRTUAL_SOL_START
            if not ev.get("_momentum"):
                if rs.launch_min_real_sol is not None and real < rs.launch_min_real_sol:
                    entry["result"] = f"Skipped: only {real:.1f} SOL in the curve (needs {rs.launch_min_real_sol:g})"
                    continue
                if rs.launch_max_real_sol is not None and real > rs.launch_max_real_sol:
                    entry["result"] = f"Skipped: {real:.1f} SOL in the curve, too close to graduating"
                    continue
                if rs.launch_min_recent_flow is not None:
                    flow = c["v_sol"] - ev["_hist"][0][1] if ev["_hist"] else 0.0
                    if flow < rs.launch_min_recent_flow:
                        entry["result"] = f"Skipped: only {flow:+.2f} SOL of buying in the last 10 s"
                        continue
            launch_px = _launch_price(ev)
            above = (c["price_sol"] / launch_px - 1) * 100 if launch_px else 0.0
            if rs.launch_max_above_pct is not None and above > rs.launch_max_above_pct:
                entry["result"] = f"Skipped: already {above:+.0f}% above launch (limit {rs.launch_max_above_pct:g}%)"
                continue
            if rs.book_rules and not ev.get("_book"):
                sig = self.book_check(mint, rs, now)
                if sig["ok"]:
                    # pattern found on this read: buy at the NEXT read, like a real order would
                    ev["_book"] = sig
                    self.pending[(sid, mint)] = ev
                    entry["result"] = f"Book pattern: {sig['pattern']}. Buying…"
                    continue
                start = ev.setdefault("_book_wait", now)
                if now - start < rs.book_wait_sec:
                    ev["_confirmed"] = False          # the price must show it is rising again, too
                    self.pending[(sid, mint)] = ev
                    entry["result"] = f"Waiting for a pattern from the book: {sig['why']}"
                else:
                    entry["result"] = f"Skipped: no pattern from the book within {rs.book_wait_sec:g} s ({sig['why']})"
                continue
            can, why = r.broker.can_open()
            if not can:
                entry["result"] = f"Skipped: {why}"
                continue
            pos = r.broker.buy(mint, str(ev.get("symbol") or "?")[:16], c["price_sol"], sol_usd,
                               2 * c["v_sol"] * sol_usd, now=now)
            r.traded.add(mint)
            bot.last_prices[mint] = c["price_sol"]
            if ev.get("_momentum"):
                entry["result"] = (f"Bought at {now - ev['_launched']:.0f}s old with {real:.1f} SOL in the curve, "
                                   f"{ev['_flow']:+.2f} SOL of buying in the last 10 s")
                if ev.get("_check"):
                    entry["result"] += f". Checklist passed: {ev['_check']['why']}"
            elif ev.get("_confirmed"):
                entry["result"] = (f"Bought {now - ev['_decided']:.0f}s after launch while rising "
                                   f"({ev['_rise_flow']:+.2f} SOL of buying), {above:+.0f}% above launch price")
            else:
                entry["result"] = (f"Bought {now - ev['_decided']:.0f}s after launch, {above:+.0f}% above launch price"
                                   + (f", {inflow:+.1f} SOL flowed in" if rs.launch_delay_sec else ""))
            book = ev.get("_book")
            if book:
                entry["result"] += f". Book: {book['pattern']} ({book['why']})"
            bot.store.log_trade(mint, pos.symbol, "buy", pos.tokens, pos.entry_price, pos.cost_sol, 0.0,
                                f"dev bought {float(ev.get('solAmount') or 0):.2f} SOL, {above:+.0f}% above launch"
                                + (f"; book: {book['pattern']}" if book else ""),
                                strategy=r.spec.id)
            bot.save_state()

        # 2. exits for open launch trades
        from strategy import exit_actions
        for r in runners:
            rs = r.settings()
            for mint, pos in list(r.broker.positions.items()):
                c = curves.get(self.curve_of.get(mint, ""))
                if not c:
                    continue
                su = sol_usd or 1.0
                m = {"price_sol": c["price_sol"], "sol_usd": su, "liquidity_usd": 2 * c["v_sol"] * su}
                bot.last_prices[mint] = c["price_sol"]
                if c["complete"]:
                    await bot._sell(r, pos, 1.0, m, "graduated while held")
                    continue
                for fraction, reason in exit_actions(pos, m["price_sol"], m["liquidity_usd"], now, rs):
                    await bot._sell(r, pos, fraction, m, reason)
                    if pos.closed:
                        break

        # 3. shadow tests: record the price path, then score every exit rule
        for mint, sh in list(self.shadow.items()):
            c = curves.get(sh["curve"])
            if c is None:
                if sh["first"] is None and now - sh["t0"] > PENDING_TIMEOUT_SEC:
                    self.shadow.pop(mint, None)       # never got a price: like a missed buy
                continue
            if sh["first"] is None:
                sh["first"] = now
            sh["path"].append((now - sh["first"], c["price_sol"], c["complete"], c["v_sol"]))
            if (c["complete"] or now - sh["first"] >= SHADOW_SECONDS) and len(sh["path"]) >= 2:
                self._finish_shadow(bot, mint, sh)

        # 4. momentum strategies: look for a mid-curve setup among the coins being recorded
        for r in runners:
            rs = r.settings()
            if rs.launch_mode != "momentum" or not r.enabled or bot.paused:
                continue
            for mint, sh in list(self.shadow.items()):     # a copy: new launches can arrive while we wait
                if (r.spec.id, mint) in self.pending or mint in r.traded or not sh["path"]:
                    continue
                age = now - sh["t0"]
                if not (rs.momentum_min_age_sec <= age <= rs.momentum_max_age_sec):
                    continue
                if rs.launch_max_dev_sol is not None and sh["dev_sol"] > rs.launch_max_dev_sol:
                    continue                   # big creator buys go with insider bundles
                if rs.launch_max_creator_launches is not None and sh.get("creator_n", 1) > rs.launch_max_creator_launches:
                    continue                   # serial launchers
                last = sh["path"][-1]
                real = last[3] - VIRTUAL_SOL_START
                if last[2] or not ((rs.launch_min_real_sol or 0) <= real <= (rs.launch_max_real_sol or 1e9)):
                    continue
                window = [pt for pt in sh["path"] if pt[0] >= last[0] - 10]
                flow = last[3] - window[0][3] if window else 0.0
                rising = len(sh["path"]) >= 2 and last[3] > sh["path"][-2][3]
                if flow < (rs.launch_min_recent_flow or 0) or not rising:
                    continue
                if rs.book_rules and not self.book_check(mint, rs, now)["ok"]:
                    continue
                check = None
                if rs.launch_checklist:
                    check = await self.checklist(mint, sh, rs, real)
                    if not check["ok"]:
                        continue
                can, why = r.broker.can_open()
                if not can:
                    break
                entry = {"ts": now, "mint": mint, "symbol": sh["symbol"], "dev_sol": sh["dev_sol"],
                         "strategy": r.spec.name, "result": "Buying…"}
                self.pending[(r.spec.id, mint)] = {
                    "mint": mint, "symbol": sh["symbol"], "solAmount": sh["dev_sol"], "_decided": now, "_ready": now,
                    "_entry": entry, "_v0": None, "_peak": 0.0, "_hist": [], "_momentum": True,
                    "_launched": sh["t0"], "_flow": flow, "vSolInBondingCurve": 0, "vTokensInBondingCurve": 0,
                    "_check": check}
                self.recent.appendleft(entry)

        # forget curves nobody needs any more
        live = {m for (_sid, m) in self.pending} | set(held) | set(self.shadow)
        for mint in list(self.curve_of):
            if mint not in live:
                self.curve_of.pop(mint, None)
        for mint in list(self.prices):
            if mint not in live:
                self.prices.pop(mint, None)
        for mint in list(self.checks):
            if mint not in live:
                self.checks.pop(mint, None)

    async def checklist(self, mint: str, sh: dict, rs, real: float) -> dict:
        """The research checklist. Every item must pass:
        - social links: coins with Telegram graduate ~9x more often, with Telegram+X+website ~17x
        - a few large buys, not many small ones: fast SOL accumulation in few trades is the strongest
          predictor of graduation; bot-dominated coins graduate less
        - no bundled launch: 3+ buys in the creation slot means one actor holds a big hidden share
        (first-launch creator, creator buy size, curve stage, buying pressure and the book's pattern
        are checked before this)"""
        c = self.checks.setdefault(mint, {})
        if "socials" not in c:
            c["socials"] = await read_socials(sh.get("uri", ""))
        soc = c["socials"]
        n_soc = sum(soc.values()) if soc else 0
        if n_soc < rs.launch_min_socials:
            return {"ok": False, "why": "no Telegram, X or website link"}
        if time.time() - c.get("stats_t", 0) > 10:
            c["stats"], c["stats_t"] = await read_trade_stats(sh["curve"]), time.time()
        st = c["stats"]
        if not st:
            return {"ok": False, "why": "could not count trades"}
        per_trade = real / st["trades"] if st["trades"] else 0.0
        if per_trade < rs.launch_min_sol_per_trade:
            return {"ok": False, "why": f"{st['trades']} small trades ({per_trade:.2f} SOL each): looks like bots"}
        if st["bundle"] is None or st["bundle"] > rs.launch_max_bundle:
            return {"ok": False, "why": "bundled launch" if st["bundle"] is not None else "too many trades to check for bundles"}
        names = [n for n, k in (("Telegram", "telegram"), ("X", "twitter"), ("website", "website")) if soc.get(k)]
        return {"ok": True, "why": (f"{', '.join(names)}; {st['trades']} trades averaging {per_trade:.2f} SOL; "
                                    f"{st['bundle']} buys in the creation slot")}

    def book_check(self, mint: str, rs, now: float) -> dict:
        """Is one of the book's buy patterns on this coin's chart (candles from our own price reads)?"""
        cs = patterns.candles_from_points(self.prices.get(mint, []), rs.book_candle_sec, now)
        return patterns.book_signal(cs, "long", rs.book_swing_pct)

    def _finish_shadow(self, bot, mint: str, sh: dict) -> None:
        self.shadow.pop(mint, None)
        path = sh["path"]
        if len(path) < 2:
            return
        p0 = path[0][1]
        above = (p0 / sh["launch_px"] - 1) * 100 if sh["launch_px"] else 0.0
        sim = simulate(path, sh["dev_sol"], sh["launch_px"])
        bot.store.log_shadow({
            "ts": sh["t0"], "mint": mint, "symbol": sh["symbol"], "dev_sol": sh["dev_sol"],
            "delay_s": sh["first"] - sh["t0"], "above_pct": above, "v_sol": path[0][3],
            "hour": time.gmtime(sh["t0"]).tm_hour, "results": sim["results"], "feats": sim["feats"],
            "creator": sh["creator"], "creator_n": sh["creator_n"],
        })
        self.shadowed += 1

    def info(self) -> dict:
        return {"status": self.status, "seen": self.seen, "passed": self.passed, "skipped": self.skipped,
                "missed": self.missed, "pending": len(self.pending), "shadow_live": len(self.shadow),
                "shadowed": self.shadowed, "recent": list(self.recent)}
