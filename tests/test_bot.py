import asyncio
import time
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import safety  # noqa: E402
import strategy  # noqa: E402
from config import Settings, _parse_take_profits  # noqa: E402
from paper import PaperBroker  # noqa: E402


import strategies as _strategies  # noqa: E402
import pytest  # noqa: E402

REAL_IDS = [sp.id for sp in _strategies.STRATEGIES]

# Strategies removed from the app in the 6-strategy merge. The tests keep plain copies of them to
# exercise the shared buying, selling and saving code with simple rules.
_TEST_ONLY = [
    _strategies.StrategySpec(id="graduate", name="Fresh graduates", summary="test", evidence="test"),
    _strategies.StrategySpec(id="survivor_day", name="Survivor momentum, daytime", summary="test", evidence="test",
                             overrides={**_strategies.SURVIVOR, "active_hours_utc": (14, 20)}),
    _strategies.StrategySpec(id="launch", name="Launch sniper", summary="test", evidence="test", kind="launch",
                             overrides={"position_size_pct": 1.0, "max_open_positions": 10, "stop_loss_pct": 30,
                                        "take_profits": [(1.3, 1.0)], "time_stop_min": 5,
                                        "time_stop_min_gain_pct": 100000, "rug_liquidity_drop_pct": 60,
                                        "sim_fee_pct": 2.25}),
]


@pytest.fixture(autouse=True)
def _with_test_strategies(monkeypatch):
    specs = _TEST_ONLY + list(_strategies.STRATEGIES)
    monkeypatch.setattr(_strategies, "STRATEGIES", specs)
    monkeypatch.setattr(_strategies, "BY_ID", {sp.id: sp for sp in specs})
    import bot as _bot
    monkeypatch.setattr(_bot, "STRATEGIES", specs)
    monkeypatch.setattr(_bot, "BY_ID", {sp.id: sp for sp in specs})


def test_app_has_eight_strategies():
    assert REAL_IDS == ["survivor", "short_memes", "launch_scalp", "launch_survivor", "launch_momentum",
                        "launch_best", "futures_book", "launch_learned"]


def S(**kw):
    s = Settings()
    s.all_take_profit_pct = s.all_stop_loss_pct = 0   # most tests check each strategy's own exits
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def clean_report():
    return {
        "mintAuthority": None,
        "freezeAuthority": None,
        "rugged": False,
        "risks": [{"name": "Low amount of LP Providers", "level": "warn"}],
        "markets": [{"pubkey": "POOL", "liquidityAAccount": "VAULT_A", "liquidityBAccount": "VAULT_B",
                     "lp": {"lpLockedPct": 100}}],
        "topHolders": [{"address": "VAULT_A", "pct": 40.0}] + [{"address": f"W{i}", "pct": 2.0} for i in range(12)],
        "graphInsidersDetected": 0,
    }


def pair(price=0.000001, sol_usd=150, liq=50_000, vol=20_000, buys=80, sells=40, h1=50, socials=True, quote="SOL"):
    return {
        "baseToken": {"address": "MINT", "symbol": "TEST"},
        "quoteToken": {"symbol": quote},
        "priceNative": str(price),
        "priceUsd": str(price * sol_usd),
        "liquidity": {"usd": liq},
        "volume": {"m5": vol},
        "priceChange": {"h1": h1},
        "txns": {"m5": {"buys": buys, "sells": sells}},
        "info": {"socials": [{"type": "telegram"}] if socials else []},
    }


# ---------- safety ----------
def test_clean_token_passes_and_pool_vault_is_excluded():
    ok, reasons = safety.evaluate(clean_report(), S())
    assert ok, reasons
    assert abs(safety.top10_pct_excluding_pools(clean_report()) - 20.0) < 1e-9


def test_each_red_flag_rejects():
    cases = {
        "mint authority": {"mintAuthority": "DEV"},
        "freeze authority": {"freezeAuthority": "DEV"},
        "rugged": {"rugged": True},
        "danger": {"risks": [{"name": "Single holder ownership", "level": "danger"}]},
        "LP locked": {"markets": [{"pubkey": "POOL", "lp": {"lpLockedPct": 0}}]},
        "insider": {"graphInsidersDetected": 2},
        "extension": {"token_extensions": {"transferFeeConfig": {"newerTransferFee": {"transferFeeBasisPoints": 500}}}},
    }
    for label, patch in cases.items():
        r = clean_report()
        r.update(patch)
        ok, reasons = safety.evaluate(r, S())
        assert not ok, label
        assert any(label.split()[0].lower() in x.lower() for x in reasons), (label, reasons)


def test_concentrated_holders_reject():
    r = clean_report()
    r["topHolders"] = [{"address": "WHALE", "pct": 35.0}]
    ok, reasons = safety.evaluate(r, S())
    assert not ok and "top 10" in reasons[0]


def test_empty_report_rejects():
    assert safety.evaluate({}, S())[0] is False


# ---------- entry ----------
def test_entry_filter():
    assert strategy.evaluate_entry(pair(), S())[0]
    assert not strategy.evaluate_entry(pair(liq=5_000), S())[0]
    assert not strategy.evaluate_entry(pair(buys=30, sells=40), S())[0]
    assert not strategy.evaluate_entry(pair(h1=900), S())[0]
    assert strategy.pick_sol_pair([pair(quote="USDC")]) is None
    assert strategy.pair_metrics(pair())["sol_usd"] == 150


# ---------- exits ----------
def make_pos(entry=1.0, liq=50_000):
    return strategy.Position(mint="M", symbol="T", entry_price=entry, tokens=100, cost_sol=100,
                             opened_at=0, entry_liquidity_usd=liq)


def test_stop_loss():
    acts = strategy.exit_actions(make_pos(), 0.64, 50_000, 10, S())
    assert acts and acts[0][0] == 1.0 and "stop-loss" in acts[0][1]


def test_take_profits_then_trailing_stop():
    s = S()
    pos = make_pos()
    assert strategy.exit_actions(pos, 2.1, 50_000, 10, s) == [(0.5, "take-profit 2x")]
    assert strategy.exit_actions(pos, 2.2, 50_000, 20, s) == []
    acts = strategy.exit_actions(pos, 6.0, 50_000, 30, s)  # 5x level
    assert acts == [(0.5, "take-profit 5x")]
    acts = strategy.exit_actions(pos, 6.0 * 0.69, 50_000, 40, s)  # 31% off peak
    assert acts[0][0] == 1.0 and "trailing" in acts[0][1]


def test_gap_up_hits_several_levels():
    acts = strategy.exit_actions(make_pos(), 11.0, 50_000, 10, S())
    assert [a[1] for a in acts] == ["take-profit 2x", "take-profit 5x", "take-profit 10x"]


def test_time_stop_and_rug_exit():
    s = S()
    assert "time stop" in strategy.exit_actions(make_pos(), 1.05, 50_000, s.time_stop_min * 60 + 1, s)[0][1]
    assert strategy.exit_actions(make_pos(), 1.2, 50_000, s.time_stop_min * 60 + 1, s) == []
    assert "liquidity" in strategy.exit_actions(make_pos(), 1.5, 10_000, 10, s)[0][1]


# ---------- paper broker ----------
def test_paper_round_trip_accounting():
    s = S(starting_balance_sol=10, position_size_pct=10, sim_fee_pct=1.0)
    b = PaperBroker(s)
    pos = b.buy("M", "T", price_sol=0.001, sol_usd=150, liquidity_usd=1e12, now=0)
    assert abs(b.balance_sol - 9.0) < 1e-9
    assert pos.entry_price > 0.001  # fee included in break-even price
    received, pnl = b.sell(pos, 1.0, 0.002, 150, 1e12)
    # bought 0.99 SOL of tokens at 0.001, sold at 2x minus 1% fee
    assert abs(received - 0.99 * 2 * 0.99) < 1e-6
    assert abs(pnl - (received - 1.0)) < 1e-9
    assert "M" not in b.positions and pos.closed
    assert abs(b.balance_sol - (9.0 + received)) < 1e-9


def test_partial_sells_keep_cost_basis_consistent():
    b = PaperBroker(S(starting_balance_sol=10, position_size_pct=10, sim_fee_pct=0))
    pos = b.buy("M", "T", 0.001, 150, 1e12, now=0)
    b.sell(pos, 0.5, 0.001, 150, 1e12)
    assert abs(pos.cost_sol - 0.5) < 1e-6 and not pos.closed
    _, pnl = b.sell(pos, 1.0, 0.001, 150, 1e12)
    assert abs(pnl) < 1e-6 and pos.closed


def test_price_impact_makes_small_pools_expensive():
    b = PaperBroker(S(starting_balance_sol=100, position_size_pct=10, sim_fee_pct=0))
    big = b.buy("A", "A", 0.001, 150, 1_000_000, now=0)
    small = b.buy("B", "B", 0.001, 150, 20_000, now=0)
    assert small.entry_price > big.entry_price * 1.1


def test_limits():
    b = PaperBroker(S(starting_balance_sol=10, max_open_positions=1, daily_loss_limit_pct=5, sim_fee_pct=0))
    pos = b.buy("A", "A", 0.001, 150, 1e12, now=0)
    assert b.can_open() == (False, "max open positions reached")
    b.sell(pos, 1.0, 0.0001, 150, 1e12)  # lose ~0.18 SOL of the 0.2 position
    b.day_realized = -0.6
    ok, why = b.can_open()
    assert not ok and "daily loss" in why


def test_parse_take_profits():
    assert _parse_take_profits("5:25, 2:50") == [(2.0, 0.5), (5.0, 0.25)]


# ---------- full simulated run ----------
def test_full_bot_cycle_with_fake_market(monkeypatch):
    import bot as botmod

    prices = iter([0.000001] * 2 + [0.0000021] * 2 + [0.0000012] * 50)

    class FakeDex:
        def __init__(self, *_):
            pass

        async def pairs(self, mints):
            p = next(prices, 0.0000012)
            out = {}
            for m in mints:
                pr = pair(price=p)
                pr["baseToken"]["address"] = m
                out[m] = [pr]
            return out

    class FakeRug:
        def __init__(self, *_):
            pass

        async def report(self, mint):
            r = clean_report()
            if mint == "SCAM":
                r["freezeAuthority"] = "DEV"
            return r

    async def fake_graduations(**_kw):
        yield {"mint": "GOOD"}
        yield {"mint": "SCAM"}
        while True:
            await asyncio.sleep(3600)
            yield {}

    monkeypatch.setattr(botmod, "DexScreener", FakeDex)
    monkeypatch.setattr(botmod, "RugCheck", FakeRug)
    monkeypatch.setattr(botmod, "graduations", fake_graduations)

    db = tempfile.mktemp(suffix=".db")
    s = S(watch_delay_sec=0, recheck_every_sec=0.01, price_poll_sec=0.01, db_path=db, sim_fee_pct=1.0,
          book_rules=False)

    async def run():
        b = botmod.Bot(s, session=None)
        tasks = [asyncio.create_task(c) for c in (b.listen(), b.scan(), b.manage())]
        await asyncio.sleep(0.5)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return b

    b = asyncio.run(run())
    rows = b.store.db.execute("SELECT mint, side, reason FROM trades ORDER BY rowid").fetchall()
    mints = {r[0] for r in rows}
    assert "SCAM" not in mints, "token with freeze authority must never be bought"
    assert rows[0][:2] == ("GOOD", "buy")
    assert any(r[1] == "sell" and "take-profit 2x" in r[2] for r in rows), rows
    assert any(r[1] == "sell" and "trailing" in r[2] for r in rows), rows
    assert not b.broker.positions
    assert b.broker.balance_sol > s.starting_balance_sol  # took profit on half at 2x
    rejected = b.store.db.execute("SELECT reasons FROM checks WHERE mint='SCAM' AND passed=0").fetchone()
    assert "freeze authority" in rejected[0]

    import report
    report.main(db)


# ---------- standard-library networking ----------
def test_websocket_client_against_local_server():
    import pytest
    websockets = pytest.importorskip("websockets")
    import json as _json
    from sources import graduations

    big = "x" * 70000  # exercises the 64-bit length path

    async def handler(ws):
        sub = _json.loads(await ws.recv())
        assert sub == {"method": "subscribeMigration"}
        await ws.ping()
        await ws.send(_json.dumps({"txType": "migrate", "mint": "MINT1", "pad": "y" * 300}))
        await ws.send("not json")
        await ws.send(_json.dumps({"message": "ok"}))
        await ws.send(_json.dumps({"mint": "MINT2", "pad": big}))
        await asyncio.sleep(1)

    async def run():
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            got = []
            gen = graduations(f"ws://127.0.0.1:{port}/api/data")
            async for ev in gen:
                got.append(ev["mint"])
                if len(got) == 2:
                    break
            await gen.aclose()
            return got

    assert asyncio.run(asyncio.wait_for(run(), 10)) == ["MINT1", "MINT2"]


def test_get_json_against_local_http_server():
    import http.server
    import threading
    from net import get_json, post_json

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code = 429 if "limited" in self.path else 200
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b'[{"ok": 1}]')

        def do_POST(self):
            n = int(self.headers["Content-Length"])
            body = self.rfile.read(n)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    assert asyncio.run(get_json(base + "/x")) == (200, [{"ok": 1}])
    assert asyncio.run(get_json(base + "/limited"))[0] == 429
    assert asyncio.run(post_json(base + "/p", {"a": 1})) == (200, {"a": 1})
    assert asyncio.run(get_json("http://127.0.0.1:1/nothing", timeout=2))[0] == 0
    srv.shutdown()


def test_quiet_feed_does_not_disconnect():
    """A healthy but quiet connection (no messages, but pongs) must stay open."""
    import pytest
    websockets = pytest.importorskip("websockets")
    import json as _json
    from sources import graduations

    connections = []

    async def handler(ws):
        connections.append(1)
        await ws.recv()
        await asyncio.sleep(2.0)  # silent for 2s, far longer than the 0.6s idle timeout
        await ws.send(_json.dumps({"mint": "LATE"}))
        await asyncio.sleep(1)

    async def run():
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            gen = graduations(f"ws://127.0.0.1:{port}/", idle_timeout=0.6, ping_every=0.2)
            ev = await gen.__anext__()
            await gen.aclose()
            return ev["mint"]

    assert asyncio.run(asyncio.wait_for(run(), 10)) == "LATE"
    assert len(connections) == 1, "should not have reconnected"


def test_dead_server_triggers_reconnect():
    """A server that stops answering pings must be detected and reconnected."""
    import socket
    import threading
    from net import WebSocket, WebSocketClosed

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]

    def serve():
        c, _ = srv.accept()
        c.recv(4096)
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
        threading.Event().wait(5)  # then go silent: never answer pings

    threading.Thread(target=serve, daemon=True).start()

    async def run():
        ws = await WebSocket.connect(f"ws://127.0.0.1:{port}/")
        try:
            async for _ in ws.messages(idle_timeout=0.5, ping_every=0.1):
                pass
        except WebSocketClosed as e:
            return str(e)

    assert "no data" in asyncio.run(asyncio.wait_for(run(), 5))


# ---------- the app ----------
def test_app_api(monkeypatch, tmp_path):
    import bot as botmod
    from net import get_json, post_json
    from server import App

    class FakeDex:
        def __init__(self, *_):
            pass

        async def pairs(self, mints):
            return {m: [dict(pair(price=0.000002), baseToken={"address": m, "symbol": "TEST"})] for m in mints}

    monkeypatch.setattr(botmod, "DexScreener", FakeDex)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("MODE=paper\nSTOP_LOSS_PCT=35\n")
    s = S(db_path=str(tmp_path / "t.db"))

    async def run():
        b = botmod.Bot(s)
        app = App(b, port=0, env_path=str(tmp_path / ".env"))
        await app.start()
        base = f"http://127.0.0.1:{app.port}"

        status, state = await get_json(base + "/api/state")
        g = next(x for x in state["strategies"] if x["id"] == "graduate")
        assert status == 200 and g["balance_sol"] == s.starting_balance_sol and state["positions"] == []
        assert len(state["strategies"]) == len(_strategies.STRATEGIES)

        # pause / resume
        assert (await post_json(base + "/api/pause", {}))[0] == 200 and b.paused
        assert (await post_json(base + "/api/resume", {}))[0] == 200 and not b.paused

        # settings: good and bad values
        status, fields = await get_json(base + "/api/settings")
        assert any(f["key"] == "TAKE_PROFITS" and f["value"] == "2:50,5:50,10:50" for f in fields)
        status, r = await post_json(base + "/api/settings", {"STOP_LOSS_PCT": "40", "TAKE_PROFITS": "3:50,6:100"})
        assert status == 200 and b.s.stop_loss_pct == 40 and b.s.take_profits == [(3.0, 0.5), (6.0, 1.0)]
        env = (tmp_path / ".env").read_text()
        assert "STOP_LOSS_PCT=40" in env and "TAKE_PROFITS=3:50,6:100" in env and "MODE=paper" in env
        status, r = await post_json(base + "/api/settings", {"STOP_LOSS_PCT": "abc"})
        assert status == 400 and "Stop-loss" in r["message"] and b.s.stop_loss_pct == 40

        # manual sell of an open position
        b.broker.buy("MINTX", "TEST", 0.000001, 150, 1e9, now=0)
        status, state = await get_json(base + "/api/state")
        assert len(state["positions"]) == 1
        status, r = await post_json(base + "/api/sell", {"mint": "MINTX"})
        assert status == 200 and not b.broker.positions and b.broker.balance_sol > s.starting_balance_sol
        status, state = await get_json(base + "/api/state")
        assert state["trades"][0]["side"] == "sell" and state["trades"][0]["reason"] == "sold by you"
        assert state["trades"][0]["strategy"] == "graduate"
        assert (await post_json(base + "/api/sell", {"mint": "MINTX"}))[0] == 400

        # state survives a restart
        b2 = botmod.Bot(s)
        assert abs(b2.broker.balance_sol - b.broker.balance_sol) < 1e-9

        # reset
        assert (await post_json(base + "/api/reset", {}))[0] == 200
        status, state = await get_json(base + "/api/state")
        assert all(x["balance_sol"] == s.starting_balance_sol for x in state["strategies"]) and state["trades"] == []

        # static files and unknown routes
        import urllib.request
        html = await asyncio.to_thread(lambda: urllib.request.urlopen(base + "/").read())
        assert b"Memebot" in html
        assert (await get_json(base + "/nope"))[0] == 404
        app.server.close()

    asyncio.run(run())


# ---------- dead coins and readiness ----------
def test_dead_coin_detection():
    s = S()
    assert strategy.is_dead(pair(liq=1), s).startswith("pool emptied")
    assert strategy.is_dead(pair(liq=50_000, buys=0, sells=0), s) == "no trades in the last 5 minutes"
    assert strategy.is_dead(pair(liq=17_000, buys=5, sells=3), s) is None


def test_readiness_scores():
    s = S()
    checks = strategy.entry_checks(pair(liq=17_687, vol=20_000, buys=80, sells=40, h1=50), s)
    by = {c["name"]: c for c in checks}
    assert by["liquidity"]["pct"] == 88 and not by["liquidity"]["ok"]
    assert by["volume"]["ok"] and by["buys"]["ok"] and by["ratio"]["ok"] and by["rise"]["ok"]
    assert strategy.readiness(checks) == round((88 + 400) / 5)
    hot = {c["name"]: c for c in strategy.entry_checks(pair(h1=3513), s)}["rise"]
    assert not hot["ok"] and hot["pct"] == round(300 / 3513 * 100)
    assert strategy.readiness(strategy.entry_checks(pair(), s)) == 100


def test_scan_drops_dead_and_scores_live(monkeypatch, tmp_path):
    import bot as botmod

    class FakeDex:
        def __init__(self, *_):
            pass

        async def pairs(self, mints):
            out = {}
            for m in mints:
                p = {"DEAD": pair(liq=1), "QUIET": pair(buys=0, sells=0), "CLOSE": pair(liq=17_687)}[m]
                p["baseToken"] = {"address": m, "symbol": m}
                out[m] = [p]
            return out

    monkeypatch.setattr(botmod, "DexScreener", FakeDex)
    b = botmod.Bot(S(db_path=str(tmp_path / "d.db"), watch_delay_sec=0))
    for m in ("DEAD", "QUIET", "CLOSE"):
        b.watchlist[m] = botmod.Watched(mint=m, graduated_at=time.time() - 10)
    asyncio.run(b.scan_once())
    assert set(b.watchlist) == {"CLOSE"}
    assert b.dead_dropped == 2
    snap = b.snapshot()
    w = snap["watchlist"][0]
    assert w["ready"] == 98 and w["checks"][0]["have"] == "$17.7k" and snap["dead_dropped_today"] == 2


def test_pumpfun_token2022_with_null_extensions_passes():
    """Real RugCheck shape for a Pump.fun coin: extension fields present but null = OFF."""
    r = clean_report()
    r["token_extensions"] = {
        "nonTransferable": False, "transferFeeConfig": None, "permanentDelegate": None,
        "metadataPointer": {"metadataAddress": "MINT"}, "mintCloseAuthority": None, "transferHook": None,
    }
    ok, reasons = safety.evaluate(r, S())
    assert ok, reasons


def test_really_active_extensions_reject():
    cases = [
        {"transferFeeConfig": {"transferFeeConfigAuthority": None,
                               "newerTransferFee": {"epoch": 800, "maximumFee": 0, "transferFeeBasisPoints": 300}}},
        {"transferFeeConfig": {"transferFeeConfigAuthority": "DEV",
                               "newerTransferFee": {"epoch": 800, "maximumFee": 0, "transferFeeBasisPoints": 0}}},
        {"permanentDelegate": {"delegate": "DEV"}},
        {"transferHook": {"authority": "DEV", "programId": "HOOK"}},
        {"nonTransferable": True},
        {"defaultAccountState": {"state": "frozen"}},
    ]
    for ext in cases:
        r = clean_report()
        r["token_extensions"] = ext
        ok, reasons = safety.evaluate(r, S())
        assert not ok and "extension" in reasons[0], ext
    # a zero-fee config with no authority is harmless
    r = clean_report()
    r["token_extensions"] = {"transferFeeConfig": {"transferFeeConfigAuthority": None,
                             "newerTransferFee": {"epoch": 800, "maximumFee": 0, "transferFeeBasisPoints": 0}}}
    assert safety.evaluate(r, S())[0]



# ---------- strategy lab ----------
def _pair_full(price=0.000001, mcap=200_000, m5=3.0, h1=20, liq=40_000, vol=8_000, buys=30, sells=20):
    p = pair(price=price, liq=liq, vol=vol, buys=buys, sells=sells, h1=h1)
    p["marketCap"] = mcap
    p["priceChange"]["m5"] = m5
    return p


def test_survivor_rules():
    from strategies import BY_ID
    base = S()
    sv = BY_ID["survivor"].settings(base)
    noon = 1797336000  # 2026-12-15 12:00 UTC
    assert strategy.evaluate_entry(_pair_full(), sv, age_sec=10 * 60, now=noon)[0]
    ok, _, why = strategy.evaluate_entry(_pair_full(), sv, age_sec=3 * 60, now=noon)
    assert not ok and "too new" in why[0]
    ok, _, why = strategy.evaluate_entry(_pair_full(), sv, age_sec=25 * 60, now=noon)
    assert not ok and "too old" in " ".join(why)                  # dropped after 20 minutes
    ok, _, why = strategy.evaluate_entry(_pair_full(mcap=90_000), sv, age_sec=10 * 60, now=noon)
    assert not ok and any("market cap" in r for r in why)
    ok, _, why = strategy.evaluate_entry(_pair_full(m5=-2), sv, age_sec=10 * 60, now=noon)
    assert not ok and any("not rising" in r for r in why)
    # daytime variant: 12:00 UTC is outside 14-20, 15:00 UTC is inside
    day = BY_ID["survivor_day"].settings(base)
    assert not strategy.evaluate_entry(_pair_full(), day, age_sec=10 * 60, now=noon)[0]
    assert strategy.evaluate_entry(_pair_full(), day, age_sec=10 * 60, now=noon + 3 * 3600)[0]
    # exits: sell everything at +20%, stop at -15%
    pos = make_pos()
    assert strategy.exit_actions(pos, 1.21, 50_000, 10, sv) == [(1.0, "take-profit 1.2x")]
    assert "stop-loss" in strategy.exit_actions(make_pos(), 0.84, 50_000, 10, sv)[0][1]
    # base settings are not changed by a strategy
    assert base.min_mcap_usd == 0 and base.stop_loss_pct == 35


def test_strategies_trade_separately(monkeypatch, tmp_path):
    import bot as botmod

    class FakeDex:
        def __init__(self, *_):
            pass

        async def pairs(self, mints):
            out = {}
            for m in mints:
                p = _pair_full(mcap=250_000, liq=40_000)
                p["baseToken"] = {"address": m, "symbol": m}
                out[m] = [p]
            return out

    class FakeRug:
        def __init__(self, *_):
            pass

        async def report(self, mint):
            return clean_report()

    monkeypatch.setattr(botmod, "DexScreener", FakeDex)
    monkeypatch.setattr(botmod, "RugCheck", FakeRug)
    s = S(db_path=str(tmp_path / "lab.db"))
    s.strategy_enabled = {"survivor_day": False}
    s.book_rules = False          # this test is about separate accounts
    s.watch_window_sec = 4 * 60   # the test-only "graduate" strategy looks at coins 3-4 minutes old
    b = botmod.Bot(s)
    now = time.time()
    b.watchlist["NEW"] = botmod.Watched(mint="NEW", graduated_at=now - 3.5 * 60)   # fresh: graduate only
    b.watchlist["OLD"] = botmod.Watched(mint="OLD", graduated_at=now - 10 * 60)    # 10 min: survivor only
    asyncio.run(b.scan_once())
    held = {sid: set(r.broker.positions) for sid, r in b.runners.items()}
    assert held["graduate"] == {"NEW"}
    assert held["survivor"] == {"OLD"}
    assert held["survivor_day"] == set()
    # each account paid for its own trade
    assert b.runners["graduate"].broker.balance_sol < s.starting_balance_sol
    assert b.runners["survivor_day"].broker.balance_sol == s.starting_balance_sol
    rows = b.store.db.execute("SELECT mint, strategy FROM trades").fetchall()
    assert set(rows) == {("NEW", "graduate"), ("OLD", "survivor")}
    # a second scan does not buy the same coin twice
    for w in b.watchlist.values():
        w.next_check = 0
    asyncio.run(b.scan_once())
    assert b.store.db.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 2
    # snapshot and per-strategy stats
    snap = b.snapshot()
    assert {p["strategy"] for p in snap["positions"]} == {"graduate", "survivor"}
    st = {x["id"]: x for x in snap["strategies"]}
    assert st["survivor"]["open"] == 1 and st["survivor_day"]["enabled"] is False
    # state survives a restart, per strategy
    b2 = botmod.Bot(s)
    assert set(b2.runners["survivor"].broker.positions) == {"OLD"}


def test_old_single_account_state_is_kept(tmp_path):
    import json
    import bot as botmod
    s = S(db_path=str(tmp_path / "old.db"))
    (tmp_path / "old_state.json").write_text(json.dumps({"balance_sol": 4.2, "positions": [], "traded": ["X"]}))
    b = botmod.Bot(s)
    assert b.runners["graduate"].broker.balance_sol == 4.2
    assert b.runners["survivor"].broker.balance_sol == s.starting_balance_sol


def test_realistic_costs_default():
    assert Settings().sim_fee_pct == 2.0


def test_strategy_toggles_via_settings(tmp_path):
    import bot as botmod
    from server import App
    s = S(db_path=str(tmp_path / "t.db"))
    b = botmod.Bot(s)
    app = App(b, env_path=str(tmp_path / ".env"))
    ok, _ = app.apply_settings({"STRATEGY_GRADUATE": "0"})
    assert ok and not b.runners["graduate"].enabled
    assert "STRATEGY_GRADUATE=0" in (tmp_path / ".env").read_text()
    ok, msg = app.apply_settings({k: "0" for k in ("STRATEGY_GRADUATE", "STRATEGY_SURVIVOR", "STRATEGY_SURVIVOR_DAY", "STRATEGY_RUNNER", "STRATEGY_SHORT_MEMES", "STRATEGY_LAUNCH", "STRATEGY_LAUNCH_SURVIVOR", "STRATEGY_LAUNCH_LEARNED", "STRATEGY_LAUNCH_RUNNER", "STRATEGY_LAUNCH_MOMENTUM", "STRATEGY_LAUNCH_SCALP", "STRATEGY_LAUNCH_BEST", "STRATEGY_FUTURES_BOOK")})
    assert not ok and "at least one" in msg
    fields = app.settings_payload()
    assert fields[0]["type"] == "bool" and fields[0]["value"] is False


def test_watchlist_survives_restart(tmp_path):
    import bot as botmod
    s = S(db_path=str(tmp_path / "w.db"))
    b = botmod.Bot(s)
    now = time.time()
    b.watchlist["KEEP"] = botmod.Watched(mint="KEEP", graduated_at=now - 600, symbol="KEEP", ready=80,
                                         checks=[{"name": "liquidity", "pct": 80}], next_check=now + 500)
    b.watchlist["EXPIRED"] = botmod.Watched(mint="EXPIRED", graduated_at=now - 30 * 3600)
    b.watchlist["BAD"] = botmod.Watched(mint="BAD", graduated_at=now - 60, rejected=True)
    b.rejections.appendleft({"ts": now, "mint": "BAD", "symbol": "BAD", "reasons": ["freeze authority still active"]})
    b.dead_dropped = 7
    b.save_state()
    b2 = botmod.Bot(s)
    assert set(b2.watchlist) == {"KEEP"}
    w = b2.watchlist["KEEP"]
    assert w.symbol == "KEEP" and w.ready == 80 and w.next_check == 0.0
    assert b2.rejections[0]["mint"] == "BAD" and b2.dead_dropped == 7


def test_state_saved_when_stopped(monkeypatch, tmp_path):
    import bot as botmod

    async def never():
        await asyncio.sleep(3600)

    s = S(db_path=str(tmp_path / "stop.db"))
    b = botmod.Bot(s)
    b.watchlist["X"] = botmod.Watched(mint="X", graduated_at=time.time())
    for name in ("listen", "scan", "manage", "status"):
        monkeypatch.setattr(b, name, never)

    async def run():
        task = asyncio.create_task(b.run(port=0))
        await asyncio.sleep(0.3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert set(botmod.Bot(s).watchlist) == {"X"}


# ---------- self-updater ----------
def _zip_of(files: dict) -> bytes:
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr("memebot-main/" + name, content)
    return buf.getvalue()


def test_versions():
    from updater import is_newer
    assert is_newer("2026.12.15.2", "2026.12.15.1")
    assert is_newer("2026.12.16.1", "2026.12.15.9")
    assert not is_newer("2026.12.15.1", "2026.12.15.1")
    assert not is_newer("2026.12.14.9", "2026.12.15.1")


def test_install_keeps_user_files(tmp_path):
    from updater import install_from_zip
    (tmp_path / "bot.py").write_text("print('old')\n")
    (tmp_path / "VERSION").write_text("1.0\n")
    (tmp_path / ".env").write_text("STOP_LOSS_PCT=40\n")
    (tmp_path / "memebot.db").write_text("trades")
    (tmp_path / "memebot_state.json").write_text("{}")
    data = _zip_of({"bot.py": "print('new')\n", "VERSION": "2.0\n", "ui/index.html": "<html>new</html>",
                    ".env": "STOP_LOSS_PCT=99\n", "memebot.db": "EVIL"})
    assert install_from_zip(data, str(tmp_path)) == "2.0"
    assert (tmp_path / "bot.py").read_text() == "print('new')\n"
    assert (tmp_path / "ui" / "index.html").read_text() == "<html>new</html>"
    assert (tmp_path / ".env").read_text() == "STOP_LOSS_PCT=40\n"
    assert (tmp_path / "memebot.db").read_text() == "trades"
    assert (tmp_path / "memebot_state.json").read_text() == "{}"
    assert (tmp_path / ".backup" / "bot.py").read_text() == "print('old')\n"


def test_broken_update_changes_nothing(tmp_path):
    import pytest
    from updater import install_from_zip
    (tmp_path / "bot.py").write_text("print('old')\n")
    with pytest.raises(Exception):
        install_from_zip(_zip_of({"bot.py": "def broken(:\n", "VERSION": "2.0"}), str(tmp_path))
    assert (tmp_path / "bot.py").read_text() == "print('old')\n"
    with pytest.raises(ValueError):
        install_from_zip(_zip_of({"readme.txt": "no bot here"}), str(tmp_path))


def test_updater_check_and_install(monkeypatch, tmp_path):
    import updater as up
    monkeypatch.setattr(up, "read_version", lambda folder=None: "1.0" if folder is None or folder == up.HERE else open(os.path.join(folder, "VERSION")).read().strip())
    calls = []

    async def fake_get_bytes(url, timeout=30):
        calls.append(url)
        if "raw.githubusercontent.com" in url:
            return 200, b"2.0\n"
        return 200, _zip_of({"bot.py": "print('new')\n", "VERSION": "2.0\n"})

    monkeypatch.setattr(up, "get_bytes", fake_get_bytes)
    monkeypatch.setattr(up, "HERE", str(tmp_path))
    (tmp_path / "bot.py").write_text("print('old')\n")
    u = up.Updater("aniekanjn/memebot")
    u.local = "1.0"
    assert asyncio.run(u.check()) and u.available and "2.0" in u.status
    # install into the temp folder
    orig = up.install_from_zip
    monkeypatch.setattr(up, "install_from_zip", lambda data, target=str(tmp_path): orig(data, target))
    ok, msg = asyncio.run(u.install())
    assert ok and "2.0" in msg and (tmp_path / "bot.py").read_text() == "print('new')\n"
    assert any("codeload.github.com/aniekanjn/memebot/zip/refs/heads/main" in c for c in calls)
    # no update when versions match
    u.local = "2.0"
    assert not asyncio.run(u.check()) and u.status == "Up to date"


def test_auto_update_switch(tmp_path):
    import bot as botmod
    from server import App
    b = botmod.Bot(S(db_path=str(tmp_path / "u.db")))
    app = App(b, env_path=str(tmp_path / ".env"))
    ok, _ = app.apply_settings({"AUTO_UPDATE": "0"})
    assert ok and b.updater.auto is False and "AUTO_UPDATE=0" in (tmp_path / ".env").read_text()
    f = next(x for x in app.settings_payload() if x["key"] == "AUTO_UPDATE")
    assert f["type"] == "bool" and f["value"] is False
    assert b.snapshot()["update"]["local"] == open(os.path.join(os.path.dirname(botmod.__file__), "VERSION")).read().strip()


def test_update_that_crashes_on_start_is_refused(tmp_path):
    """Compiles fine, but fails when loaded: must be refused with nothing changed."""
    import pytest
    from updater import install_from_zip
    (tmp_path / "bot.py").write_text("OLD = True\n")
    files = {"bot.py": "import does_not_exist_anywhere\n", "VERSION": "9.0"}
    with pytest.raises(ValueError, match="does not start"):
        install_from_zip(_zip_of(files), str(tmp_path))
    assert (tmp_path / "bot.py").read_text() == "OLD = True\n"



# ---------- shorting meme coin futures ----------
def _ctx(px=1.0, prev=1.1, vol=5e6, funding=0.0000125):
    return {"markPx": str(px), "prevDayPx": str(prev), "dayNtlVlm": str(vol), "funding": str(funding)}


def test_short_entry_rules():
    from shorts import ShortRules, entry_check
    r = ShortRules()
    assert entry_check(_ctx(), 1.05, r)[0]                                   # down 9%, below 3-day average
    assert "24h change" in entry_check(_ctx(prev=1.0), 1.05, r)[1][0]        # not falling
    assert "volume" in entry_check(_ctx(vol=5e5), 1.05, r)[1][0]             # thin market
    assert "paying funding" in entry_check(_ctx(funding=-0.0001), 1.05, r)[1][0]
    assert "3-day average" in entry_check(_ctx(), 1.0, r)[1][0]             # not below the average
    assert "history" in entry_check(_ctx(), None, r)[1][0]


def test_short_accounting():
    from shorts import ShortBook, ShortRules, exit_reason
    r = ShortRules(slippage_pct=0, taker_fee_pct=0)
    b = ShortBook(10.0, r)
    b.sol_usd = 100.0
    s = b.open("WIF", 2.0, now=0)
    assert abs(b.balance_sol - 9.5) < 1e-9 and abs(s.notional_usd - 50) < 1e-9   # 5% of 10 SOL, 1x
    b.accrue_funding(s, 0.0001, now=10 * 3600)                                   # 10h of 0.01%/h
    assert abs(s.funding_usd - 0.05) < 1e-9
    returned, pnl = b.close(s, 1.6)                                              # price fell 20%
    assert abs(pnl - (10.0 + 0.05) / 100) < 1e-9 and "WIF" not in b.positions
    # a loss when price rises, and the stop / take-profit / time rules
    s2 = b.open("DOGE", 1.0, now=0)
    assert exit_reason(s2, 1.16, 10, r).startswith("stop-loss")
    assert exit_reason(s2, 0.79, 10, r).startswith("take-profit")
    assert exit_reason(s2, 1.0, 73 * 3600, r).startswith("time limit")
    assert exit_reason(s2, 1.05, 10, r) is None
    _ret, pnl2 = b.close(s2, 1.15)
    assert pnl2 < 0 and abs(pnl2 - (-0.15 * s2.notional_usd / 100)) < 1e-9


def test_short_loss_never_below_zero():
    from shorts import ShortBook, ShortRules
    b = ShortBook(10.0, ShortRules(slippage_pct=0, taker_fee_pct=0))
    b.sol_usd = 100.0
    s = b.open("PEPE", 1.0, now=0)
    returned, pnl = b.close(s, 5.0)            # a 5x squeeze straight through the stop
    assert returned == 0 and abs(pnl + s.collateral_sol) < 1e-9


def test_short_strategy_cycle(monkeypatch, tmp_path):
    import bot as botmod

    prices = {"WIF": 1.0}

    class FakeHL:
        def __init__(self):
            pass

        async def markets(self):
            return {"SOL": _ctx(px=100, prev=100), "WIF": _ctx(px=prices["WIF"], prev=1.1),
                    "DOGE": _ctx(px=0.2, prev=0.19), "THIN": _ctx(vol=1)}

        async def avg_3d(self, coin):
            return 1.08

    s = S(db_path=str(tmp_path / "sh.db"), book_rules=False)
    b = botmod.Bot(s)
    r = b.runners["short_memes"]
    r.data = FakeHL()
    asyncio.run(r.cycle(b))
    assert set(r.broker.positions) == {"WIF"}                    # DOGE is rising, THIN is not a meme coin
    snap = b.snapshot()
    pos = [p for p in snap["positions"] if p["side"] == "short"]
    assert pos and pos[0]["symbol"] == "WIF short" and snap["short_watch"]
    # price drops 25%: take profit
    prices["WIF"] = 0.75
    asyncio.run(r.cycle(b))
    assert not r.broker.positions
    rows = b.store.db.execute("SELECT side, strategy, pnl_sol FROM trades ORDER BY rowid").fetchall()
    assert rows[0][:2] == ("short", "short_memes") and rows[1][0] == "cover" and rows[1][2] > 0
    st = {x["id"]: x for x in b.snapshot()["strategies"]}["short_memes"]
    assert st["stats"]["closed"] == 1 and st["stats"]["wins"] == 1
    # cooldown: no new short on WIF straight away, and state survives a restart
    prices["WIF"] = 0.7
    asyncio.run(r.cycle(b))
    assert not r.broker.positions
    b2 = botmod.Bot(s)
    assert abs(b2.runners["short_memes"].broker.balance_sol - r.broker.balance_sol) < 1e-9


def test_cover_short_from_the_app(tmp_path):
    import bot as botmod

    class FakeHL:
        async def markets(self):
            return {"WIF": {"markPx": "0.9"}}

    b = botmod.Bot(S(db_path=str(tmp_path / "c.db")))
    r = b.runners["short_memes"]
    r.data = FakeHL()
    r.broker.sol_usd = 100
    r.broker.open("WIF", 1.0, now=time.time())
    ok, msg = asyncio.run(b.close_position("PERP:WIF", "short_memes"))
    assert ok and "Covered" in msg and not r.broker.positions



# ---------- launch sniper ----------
def _curve_bytes(v_tokens, v_sol, complete=False):
    import struct
    return b"\x00" * 8 + struct.pack("<5Q", v_tokens, v_sol, 0, 0, 10**15) + bytes([1 if complete else 0]) + b"\x00" * 32


def test_decode_curve():
    from launch import decode_curve
    c = decode_curve(_curve_bytes(1_000_000_000 * 10**6, 30 * 10**9))
    assert abs(c["price_sol"] - 3e-8) < 1e-15 and abs(c["mcap_sol"] - 30) < 1e-9 and not c["complete"]
    assert decode_curve(_curve_bytes(10**15, 10**10, complete=True))["complete"]
    assert decode_curve(b"short") is None


def _launch_ev(mint="L1", dev=1.5):
    return {"txType": "create", "mint": mint, "bondingCurveKey": "CURVE_" + mint, "solAmount": dev,
            "symbol": "NEW", "vSolInBondingCurve": 30, "vTokensInBondingCurve": 1_000_000_000}


def test_launch_sniper_trades(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    price = {"CURVE_L1": 3.3e-8}
    complete = {"CURVE_L1": False}

    async def fake_read(keys):
        return {k: {"price_sol": price[k], "v_sol": 33.0, "real_sol": 3, "complete": complete[k],
                    "mcap_sol": price[k] * 1e9} for k in keys if k in price}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    b = botmod.Bot(S(db_path=str(tmp_path / "l.db")))
    b.sol_usd = 100.0
    b.s.book_rules = False      # this test is about other rules
    r = b.runners["launch"]
    b.on_new_token(_launch_ev(dev=0.2, mint="SMALL"))      # creator bought too little
    b.on_new_token(_launch_ev())
    d = b.launch_desk
    assert d.seen == 2 and d.skipped == 1 and ("launch", "L1") in d.pending
    asyncio.run(d.cycle(b, [r]))
    pos = r.broker.positions["L1"]
    assert pos.entry_price > 3.3e-8                             # bought at the read price plus costs, not the launch price
    mine = next(x for x in d.recent if x["mint"] == "L1" and x["strategy"] == "Launch sniper")
    assert "10% above launch price" in mine["result"]
    assert abs(pos.cost_sol - 0.05) < 1e-9                    # 1% of 5 SOL
    # +30% take profit (measured from the real entry, costs included)
    price["CURVE_L1"] = pos.entry_price * 1.31
    asyncio.run(d.cycle(b, [r]))
    assert not r.broker.positions
    rows = b.store.db.execute("SELECT side, strategy, reason FROM trades ORDER BY rowid").fetchall()
    assert rows[0][:2] == ("buy", "launch") and rows[1][0] == "sell" and "take-profit" in rows[1][2]
    assert {x["id"]: x for x in b.snapshot()["strategies"]}["launch"]["stats"]["wins"] == 1


def test_launch_time_stop_graduation_and_missed(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    curves = {}

    async def fake_read(keys):
        return {k: curves[k] for k in keys if k in curves}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    b = botmod.Bot(S(db_path=str(tmp_path / "t.db")))
    b.sol_usd = 100.0
    b.s.book_rules = False      # this test is about other rules
    r, d = b.runners["launch"], b.launch_desk
    curves["CURVE_A"] = {"price_sol": 3e-8, "v_sol": 30.0, "real_sol": 1, "complete": False, "mcap_sol": 30}
    b.on_new_token(_launch_ev("A"))
    asyncio.run(d.cycle(b, [r]))
    pos = r.broker.positions["A"]
    pos.opened_at -= 121                                         # two minutes: now kept
    asyncio.run(d.cycle(b, [r]))
    assert "A" in r.broker.positions
    pos.opened_at -= 180                                         # five minutes pass, price flat
    asyncio.run(d.cycle(b, [r]))
    assert "A" not in r.broker.positions
    assert "time stop" in b.store.db.execute("SELECT reason FROM trades WHERE side='sell'").fetchone()[0]
    # graduates while held
    curves["CURVE_B"] = {"price_sol": 3e-8, "v_sol": 30.0, "real_sol": 1, "complete": False, "mcap_sol": 30}
    b.on_new_token(_launch_ev("B"))
    asyncio.run(d.cycle(b, [r]))
    curves["CURVE_B"] = {**curves["CURVE_B"], "complete": True}
    asyncio.run(d.cycle(b, [r]))
    assert "B" not in r.broker.positions
    # no price within 10 seconds: missed, nothing bought
    b.on_new_token(_launch_ev("C"))
    d.pending[("launch", "C")]["_ready"] -= 11
    d.shadow["C"]["t0"] -= 11
    asyncio.run(d.cycle(b, [r]))
    assert "C" not in r.broker.positions and d.missed == 1
    # switched off: nothing new is bought
    b.s.strategy_enabled["launch"] = False
    b.on_new_token(_launch_ev("D"))
    assert ("launch", "D") not in d.pending


def test_launch_rpc_down_is_harmless(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod

    async def broken(keys):
        raise ConnectionError("Solana RPC status 0")

    monkeypatch.setattr(launchmod, "read_curves", broken)
    b = botmod.Bot(S(db_path=str(tmp_path / "r.db")))
    b.on_new_token(_launch_ev("X"))
    asyncio.run(b.launch_desk.cycle(b, [b.runners["launch"]]))
    assert "Can't read prices" in b.launch_desk.info()["status"]


def test_feed_routes_launches_separately():
    """New-launch messages go to the launch handler and are never treated as graduations."""
    import pytest
    websockets = pytest.importorskip("websockets")
    import json as _json
    from sources import graduations
    subs = []

    async def handler(ws):
        subs.append(_json.loads(await ws.recv()))
        subs.append(_json.loads(await ws.recv()))
        await ws.send(_json.dumps({"txType": "create", "mint": "NEWLAUNCH", "bondingCurveKey": "C"}))
        await ws.send(_json.dumps({"txType": "buy", "mint": "TRADE"}))
        await ws.send(_json.dumps({"txType": "migrate", "mint": "GRAD"}))
        await asyncio.sleep(1)

    created = []

    async def run():
        async with websockets.serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            gen = graduations(f"ws://127.0.0.1:{port}/", on_create=created.append)
            ev = await gen.__anext__()
            await gen.aclose()
            return ev["mint"]

    assert asyncio.run(asyncio.wait_for(run(), 10)) == "GRAD"
    assert [c["mint"] for c in created] == ["NEWLAUNCH"]
    assert {"method": "subscribeNewToken"} in subs



# ---------- shadow tests and the rule finder ----------
def test_simulate_entries_and_exits():
    import insights
    # (seconds, price, graduated, SOL in curve)
    path = [(0, 1.0, False, 30), (2, 1.1, False, 31), (4, 1.45, False, 33), (30, 1.2, False, 33.2),
            (32, 1.7, False, 34), (60, 1.0, False, 30.2), (62, 1.4, False, 33), (130, 1.0, False, 30)]
    sim = insights.simulate(path, dev_sol=1.0, launch_px=1.0)
    r, f = sim["results"], sim["feats"]
    c = insights.COST_PER_SIDE
    e0 = 1.0 * (1 + c)
    k = insights.exit_key
    assert abs(r[k(0, 1.3, 0.7, None, 120)] - (1.45 * (1 - c) / e0 - 1)) < 1e-12        # instant buy hits +30%
    e30 = 1.2 * (1 + c)
    assert abs(r[k(30, 1.3, 0.7, None, 120)] - (1.7 * (1 - c) / e30 - 1)) < 1e-12       # buy at 30 s, +30% at 1.7
    # no take-profit, trailing 25%: rides 1.0 -> 1.45 (trail on), 1.2 is 17% off the peak (holds),
    # 1.7 new peak, 1.0 is 41% off the peak -> out at 1.0
    assert abs(r[k(0, None, 0.7, 0.25, 600)] - (1.0 * (1 - c) / e0 - 1)) < 1e-12
    assert abs(f["30"]["inflow"] - 3.2) < 1e-12 and not f["30"]["dumped"]
    assert abs(f["60"]["inflow"] - 0.2) < 1e-12 and f["60"]["dumped"]       # 3.8 SOL pulled out from the peak
    assert len([k for k in r if k.startswith("0|")]) == len(insights.EXIT_GRID) + len(insights.EXTRA_EXITS)


def _rows(n, edge):
    """Fake shadow rows: first-launch creators who did not dump win when edge=True."""
    import insights
    rows = []
    for i in range(n):
        serial = i % 2 == 0
        feats = {"_v": insights.FORMAT, **{str(d): {"above": 5.0, "inflow": 1.5, "dumped": False, "real": 5.0, "flow": 0.1}
                                            for d in insights.DELAYS}}
        res = {}
        for d in insights.DELAYS:
            for k in insights.EXIT_GRID:
                good = edge and not serial
                res[insights.exit_key(d, *k)] = 0.25 if good else -0.2
        rows.append({"ts": i, "dev_sol": 1.2, "creator_n": 3 if serial else 1, "feats": feats, "results": res})
    return rows


def test_rule_finder_needs_proof_on_newer_launches():
    import insights
    few = insights.find_rule(_rows(20, True))
    assert not few["validated"] and few["needed"] > 0
    real = insights.find_rule(_rows(300, True))
    assert real["validated"] and real["best"]["creator_max"] == 1 and real["best"]["test"]["avg"] > 0
    assert real["rules_tested"] > 1000
    assert not insights.find_rule(_rows(300, False))["validated"]
    rows = _rows(300, True)
    for r in rows[180:]:                       # the edge disappears in newer launches
        r["results"] = {k: -0.2 for k in r["results"]}
    assert not insights.find_rule(rows)["validated"]
    labels = [x["label"] for x in real["by_signal"]]
    assert "Wait 60 s, creator did not dump" in labels and "Creator launched 2+ today" in labels


def _log_rows(store, rows):
    for r in rows:
        store.log_shadow({"ts": r["ts"], "mint": "m", "symbol": "s", "dev_sol": r["dev_sol"], "delay_s": 1,
                          "above_pct": 0, "v_sol": 30, "hour": 12, "results": r["results"], "feats": r["feats"],
                          "creator": "c", "creator_n": r["creator_n"]})


def test_learned_strategy_follows_the_rule(monkeypatch, tmp_path):
    import bot as botmod
    b = botmod.Bot(S(db_path=str(tmp_path / "rule.db")))
    learned = b.runners["launch_learned"]
    b.on_new_token(_launch_ev("Z1", dev=5))
    assert ("launch_learned", "Z1") not in b.launch_desk.pending          # idle without a proven rule
    _log_rows(b.store, _rows(300, True))
    rep = b.refresh_rule()
    assert rep["validated"] and learned.dynamic["launch_max_creator_launches"] == 1
    rs = learned.settings()
    assert rs.launch_max_creator_launches == 1 and rs.take_profits[0][1] == 1.0
    ev = _launch_ev("Z2", dev=1.2)
    ev["traderPublicKey"] = "NEWDEV"
    b.on_new_token(ev)
    assert ("launch_learned", "Z2") in b.launch_desk.pending
    for i in range(2):                                                       # a serial launcher
        e = _launch_ev(f"S{i}", dev=1.2)
        e["traderPublicKey"] = "FACTORY"
        b.on_new_token(e)
    assert ("launch_learned", "S1") not in b.launch_desk.pending
    b.save_state()
    assert botmod.Bot(b.s).runners["launch_learned"].dynamic == learned.dynamic


def test_first_minute_survivor_strategy(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    curves = {}

    async def fake_read(keys):
        return {k: dict(curves[k]) for k in keys if k in curves}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    b = botmod.Bot(S(db_path=str(tmp_path / "sv.db")))
    b.sol_usd = 100.0
    b.s.book_rules = False      # this test is about other rules
    b.s.strategy_enabled = {"launch": False, "launch_learned": False, "launch_runner": False, "launch_momentum": False, "launch_scalp": False, "launch_best": False}
    r, d = b.runners["launch_survivor"], b.launch_desk

    def launch(mint, dev=1.0, creator=None):
        e = _launch_ev(mint, dev=dev)
        e["traderPublicKey"] = creator or ("dev_" + mint)
        b.on_new_token(e)
        curves["CURVE_" + mint] = {"price_sol": 3e-8, "v_sol": 31.0, "real_sol": 1, "complete": False, "mcap_sol": 30}

    def tick(mint, v, price):
        curves["CURVE_" + mint].update(v_sol=v, price_sol=price)
        asyncio.run(d.cycle(b, b.launch_runners()))

    def age(mint, sec):
        d.pending[("launch_survivor", mint)]["_ready"] -= sec

    launch("GOOD")
    tick("GOOD", 31.0, 3e-8)
    assert ("launch_survivor", "GOOD") in d.pending and not r.broker.positions     # still waiting
    tick("GOOD", 33.0, 3.4e-8)
    age("GOOD", 61)
    tick("GOOD", 33.5, 3.5e-8)
    assert "GOOD" in r.broker.positions and "flowed in" in d.recent[0]["result"]

    launch("DUMP")
    tick("DUMP", 34.0, 3.6e-8)
    age("DUMP", 61)
    tick("DUMP", 32.5, 3.1e-8)                                                       # 1.5 SOL pulled out
    assert "DUMP" not in r.broker.positions

    launch("FLAT")
    tick("FLAT", 31.0, 3e-8)
    age("FLAT", 61)
    tick("FLAT", 31.3, 3e-8)                                                         # only +0.3 SOL in
    assert "FLAT" not in r.broker.positions

    launch("BIG", dev=3.0)                                                           # bundle-sized creator buy
    assert ("launch_survivor", "BIG") not in d.pending
    launch("F1", creator="FACTORY")
    launch("F2", creator="FACTORY")                                                  # creator's second launch today
    assert ("launch_survivor", "F2") not in d.pending
    reasons = " ".join(x["result"] for x in d.recent)
    assert "pulled out" in reasons and "flowed in while waiting" in reasons


def test_shadow_launches_are_recorded(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    prices = iter([3.0e-8, 3.3e-8, 3.6e-8, 2.0e-8] + [2.0e-8] * 10)

    async def fake_read(keys):
        p = next(prices)
        return {k: {"price_sol": p, "v_sol": 30.0, "real_sol": 1, "complete": False, "mcap_sol": 30} for k in keys}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    monkeypatch.setattr(launchmod, "SHADOW_SECONDS", 0.0)
    b = botmod.Bot(S(db_path=str(tmp_path / "sh.db")))
    b.sol_usd = 100.0
    b.s.strategy_enabled = {"launch": False, "launch_learned": False, "launch_survivor": False}
    b.on_new_token(_launch_ev("S1", dev=0.4))                   # below the sniper's 1 SOL, but shadow-tested
    asyncio.run(b.launch_desk.cycle(b, b.launch_runners()))
    asyncio.run(b.launch_desk.cycle(b, b.launch_runners()))
    row = b.store.db.execute("SELECT dev_sol, above_pct, results, feats, creator_n FROM launch_shadow").fetchone()
    assert row and row[0] == 0.4 and abs(row[1] - 0.0) < 1e-6 and row[3] and row[4] == 1
    assert b.launch_desk.shadowed == 1 and not any(r.broker.positions for r in b.launch_runners())


def test_launch_momentum_buys_mid_curve_on_buying_pressure(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    curves = {}

    async def fake_read(keys):
        return {k: dict(curves[k]) for k in keys if k in curves}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    b = botmod.Bot(S(db_path=str(tmp_path / "mo.db")))
    b.sol_usd = 100.0
    b.s.book_rules = False      # this test is about other rules
    b.s.strategy_enabled = {k: k == "launch_momentum" for k in ("launch", "launch_survivor", "launch_learned",
                                                                 "launch_runner", "launch_momentum", "launch_scalp", "launch_best")}
    r, d = b.runners["launch_momentum"], b.launch_desk
    b.on_new_token(_launch_ev("MO", dev=0.5))
    assert ("launch_momentum", "MO") not in d.pending                 # doesn't buy at launch
    curves["CURVE_MO"] = {"price_sol": 3e-8, "v_sol": 40.0, "real_sol": 10, "complete": False, "mcap_sol": 30}

    def tick(v):
        curves["CURVE_MO"].update(v_sol=v, price_sol=3e-8 * (v / 30) ** 2)
        asyncio.run(d.cycle(b, b.launch_runners()))

    tick(40.0)
    d.shadow["MO"]["t0"] -= 90                                          # coin is now 90 s old
    tick(40.1)
    assert not d.pending                                                 # only 10 SOL in the curve: too early
    tick(52.0)                                                           # 22 SOL in the curve, strong buying
    assert ("launch_momentum", "MO") in d.pending
    tick(52.5)                                                           # bought at the next price read
    assert "MO" in r.broker.positions and "of buying" in d.recent[0]["result"]


def test_let_winners_run_trails_instead_of_taking_profit():
    from strategy import Position, exit_actions
    from strategies import BY_ID
    from dataclasses import replace
    s = replace(S(), **BY_ID["launch_survivor"].overrides)   # merged: survivors now let winners run
    pos = Position(mint="R", symbol="R", entry_price=1.0, tokens=100, cost_sol=0.05, opened_at=0,
                   entry_liquidity_usd=0)
    assert exit_actions(pos, 1.5, 0, 10, s) == []                       # +50%: no take-profit, keep riding
    assert exit_actions(pos, 3.0, 0, 20, s) == []                       # +200%: still riding
    out = exit_actions(pos, 2.2, 0, 30, s)                               # 27% off the 3.0 peak
    assert out and out[0][0] == 1.0 and "trailing" in out[0][1]
    pos2 = Position(mint="Q", symbol="Q", entry_price=1.0, tokens=100, cost_sol=0.05, opened_at=0,
                    entry_liquidity_usd=0)
    assert exit_actions(pos2, 1.1, 0, 10, s) == []
    assert exit_actions(pos2, 0.85, 0, 20, s) == []                      # trail not on yet (never up 20%)
    assert "stop-loss" in exit_actions(pos2, 0.79, 0, 30, s)[0][1]


def test_rule_with_trailing_stop_becomes_settings():
    import insights
    o = insights.rule_overrides({"delay": 60, "dev_min": 0.3, "dev_max": 2.0, "creator_max": 1, "inflow_min": None,
                                 "no_dump": True, "curve": (19.0, 80.0), "flow_min": 0.25,
                                 "tp": None, "sl": 0.85, "trail": 0.25, "hold": 600})
    assert o["take_profits"] == [] and o["trailing_stop_pct"] == 25 and o["trail_activate_mult"] == 1.2
    assert o["launch_min_real_sol"] == 19.0 and o["launch_min_recent_flow"] == 0.25 and o["time_stop_min"] == 10


def test_old_shadow_rows_are_ignored_and_pruned(tmp_path):
    import insights
    from storage import Store
    st = Store(str(tmp_path / "p.db"))
    st.log_shadow({"ts": 1, "mint": "m", "symbol": "s", "dev_sol": 1, "delay_s": 1, "above_pct": 0, "v_sol": 30,
                   "hour": 1, "results": {"0|1.3|0.7|300": 0.1}, "feats": {"0": {"above": 0}}})
    assert insights.load_rows(str(tmp_path / "p.db")) == []             # recorded before this version
    rows = _rows(3, True)
    _log_rows(st, rows)
    assert len(insights.load_rows(str(tmp_path / "p.db"))) == 3


def test_launch_scalper_takes_small_profit_fast():
    from strategy import Position, exit_actions
    from strategies import BY_ID
    from dataclasses import replace
    s = replace(S(), **BY_ID["launch_scalp"].overrides)
    pos = Position(mint="SC", symbol="SC", entry_price=1.0, tokens=100, cost_sol=0.05, opened_at=0,
                   entry_liquidity_usd=0)
    assert exit_actions(pos, 1.10, 0, 10, s) == []
    out = exit_actions(pos, 1.15, 0, 20, s)
    assert out == [(1.0, "take-profit 1.14x")]
    pos2 = Position(mint="SD", symbol="SD", entry_price=1.0, tokens=100, cost_sol=0.05, opened_at=0,
                    entry_liquidity_usd=0)
    assert exit_actions(pos2, 0.82, 0, 20, s) == []                      # −18%: still holding
    assert "stop-loss" in exit_actions(pos2, 0.78, 0, 30, s)[0][1]       # −22%: past the −21% stop
    pos3 = Position(mint="SE", symbol="SE", entry_price=1.0, tokens=100, cost_sol=0.05, opened_at=0,
                    entry_liquidity_usd=0)
    assert "time stop" in exit_actions(pos3, 0.95, 0, 301, s)[0][1]


def test_app_data_stays_valid_json_with_one_recorded_launch(tmp_path):
    import json
    import insights
    import bot as botmod
    from server import App
    b = botmod.Bot(S(db_path=str(tmp_path / "one.db")))
    rows = [{"ts": 1, "dev_sol": 1.2, "creator_n": 1,
             "feats": {"_v": insights.FORMAT, "60": {"above": 1, "inflow": 2, "dumped": False, "real": 25, "flow": 0.5}},
             "results": {insights.exit_key(60, 1.15, 0.85, None, 300): 0.05}}]
    _log_rows(b.store, rows)
    b.refresh_rule()
    app = App(b, env_path=str(tmp_path / ".env"))
    status, ctype, payload = app._json(b.snapshot())
    text = payload.decode()
    assert "Infinity" not in text and "NaN" not in text
    json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))


def test_scalper_waits_until_the_price_rises(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    curves = {}

    async def fake_read(keys):
        return {k: dict(curves[k]) for k in keys if k in curves}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    b = botmod.Bot(S(db_path=str(tmp_path / "sc.db")))
    b.sol_usd = 100.0
    b.s.book_rules = False      # this test is about other rules
    b.s.strategy_enabled = {k: k == "launch_scalp" for k in ("launch", "launch_survivor", "launch_learned",
                                                              "launch_runner", "launch_momentum", "launch_scalp", "launch_best")}
    r, d = b.runners["launch_scalp"], b.launch_desk
    clock = [1000.0]
    monkeypatch.setattr(launchmod.time, "time", lambda: clock[0])

    def launch(mint):
        b.on_new_token(_launch_ev(mint, dev=1.5))
        curves["CURVE_" + mint] = {"price_sol": 3e-8, "v_sol": 31.0, "real_sol": 1, "complete": False, "mcap_sol": 30}

    def tick(mint, v):
        clock[0] += 2
        curves["CURVE_" + mint].update(v_sol=v, price_sol=3e-8 * (v / 31) ** 2)
        asyncio.run(d.cycle(b, b.launch_runners()))

    launch("UP")
    tick("UP", 31.0)
    tick("UP", 30.8)                                                     # falling: keep waiting
    assert ("launch_scalp", "UP") in d.pending and not r.broker.positions
    tick("UP", 31.1)
    tick("UP", 31.6)                                                     # +0.8 SOL in ~6 s and rising
    assert not r.broker.positions and d.pending[("launch_scalp", "UP")]["_confirmed"]
    tick("UP", 31.9)                                                     # fills at the next read
    assert "UP" in r.broker.positions and "while rising" in d.recent[0]["result"]

    launch("FLAT")
    for _ in range(91):                                                  # 182 s of nothing
        tick("FLAT", 31.0)
    assert ("launch_scalp", "FLAT") not in d.pending and "FLAT" not in r.broker.positions
    assert "never started rising" in d.recent[0]["result"]


def test_simulate_scores_the_rising_entry():
    import insights
    path = [(0, 1.0, False, 31.0), (2, 0.98, False, 30.9), (4, 1.0, False, 31.0), (6, 1.05, False, 31.6),
            (8, 1.06, False, 31.7), (10, 1.3, False, 33.5), (300, 1.0, False, 31.0)]
    r = insights.simulate(path, dev_sol=1.5, launch_px=1.0)["results"]
    c = insights.COST_PER_SIDE
    k = insights.exit_key("rise", *insights.SCALP_EXIT)
    # rise seen at t=6 (+0.7 SOL since t=0, higher than t=4): buys at t=8 (1.06), sells at 1.3 (>= +14%)
    assert abs(r[k] - (1.3 * (1 - c) / (1.06 * (1 + c)) - 1)) < 1e-12


def test_momentum_entry_is_replayed_with_each_exit():
    import insights
    # 2 s reads; SOL in the curve jumps to ~52 (22 really in) after 80 s and keeps rising slowly
    path = [(i * 2, ((30 + (20 if i > 40 else 0) + i * 0.05) / 30) ** 2, False, 30 + (20 if i > 40 else 0) + i * 0.05)
            for i in range(200)]
    r = insights.simulate(path, 1, 1)["results"]
    keys = [insights.exit_key("mom", *e) for e, _ in insights.MOMO_EXITS]
    assert all(k in r for k in keys)
    assert r[keys[3]] > r[keys[0]] > r[keys[2]] > 0          # steady rise: bigger target earns more
    assert r[insights.exit_key("best", *insights.BEST_EXIT)] == r[keys[3]]   # same entry, +15% target
    rep = insights.find_rule([{"ts": 1, "dev_sol": 1, "creator_n": 1, "feats": {"_v": insights.FORMAT}, "results": r}])
    assert [x["label"] for x in rep["by_signal"] if x["label"].startswith("Launch momentum")][0].endswith("6 min")



# ---------- rules from "Candlesticks, Fibonacci, and Chart Pattern Trading Tools" ----------
def _cs(seq):
    from patterns import Candle
    out, prev = [], seq[0]
    for p in seq[1:]:
        out.append(Candle(prev, max(prev, p), min(prev, p), p))
        prev = p
    return out


def test_book_fibonacci_correction_needs_the_entry_rule():
    from patterns import Candle, book_signal
    C = Candle
    cs = [C(100, 101, 99, 100), C(100, 110, 100, 109), C(109, 120, 108, 119), C(119, 130, 118, 129),
          C(129, 129, 120, 121), C(121, 122, 112, 113), C(113, 113.5, 111, 112)]
    assert not book_signal(cs, "long", 10)["ok"]                            # 61.8% reached, no breakout yet
    sig = book_signal(cs + [C(112, 116, 111.5, 115.8)], "long", 10)          # breaks the previous candle's high
    assert sig["ok"] and sig["pattern"] == "61.8% Fibonacci correction" and sig["stop"] == 111
    broken = cs[:5] + [C(121, 122, 98, 99), C(99, 100, 97, 98), C(98, 103, 97, 102)]
    assert not book_signal(broken, "long", 10)["ok"]                         # fell below the impulse start


def test_book_chart_patterns_and_vetoes():
    from patterns import book_signal, swings
    assert book_signal(_cs([100, 90, 105, 95, 110, 100, 112, 104, 115]), "long", 5)["pattern"] == "three rising valleys"
    assert book_signal(_cs([100, 110, 90, 104, 91, 108]), "long", 5)["pattern"] == "double bottom"
    assert book_signal(_cs([100, 120, 105, 118, 100, 115, 101, 96]), "short", 5)["pattern"] == "three falling peaks"
    assert [p[2] for p in swings(_cs([100, 90, 105, 95, 110, 100]), 5)] == ["H", "L", "H", "L", "H", "L"]
    veto = book_signal(_cs([100, 105, 110, 112, 113, 105]), "long", 5)        # big black candle after a rise
    assert not veto["ok"]
    assert not book_signal(_cs([100, 101, 100, 101]), "long", 5)["ok"]       # too few candles


def test_launch_buys_only_with_a_book_pattern(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    curves = {}

    async def fake_read(keys):
        return {k: dict(curves[k]) for k in keys if k in curves}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    clock = [1000.0]
    monkeypatch.setattr(launchmod.time, "time", lambda: clock[0])
    b = botmod.Bot(S(db_path=str(tmp_path / "bk.db")))
    b.sol_usd = 100.0
    b.s.strategy_enabled = {k: k == "launch" for k in ("launch", "launch_survivor", "launch_learned",
                                                       "launch_momentum", "launch_scalp", "launch_best")}
    r, d = b.runners["launch"], b.launch_desk
    b.on_new_token(_launch_ev("BK", dev=1.5))
    curves["CURVE_BK"] = {"price_sol": 1e-8, "v_sol": 31.0, "real_sol": 1, "complete": False, "mcap_sol": 30}

    def tick(price):
        clock[0] += 2
        curves["CURVE_BK"]["price_sol"] = price * 1e-8
        asyncio.run(d.cycle(b, b.launch_runners()))

    # 10 s candles from 2 s reads: impulse 100 -> 130, a 61.8% correction to ~111, then a break higher
    for p in [100] * 5 + [110] * 5 + [120] * 5 + [130] * 5 + [121] * 5 + [113] * 5 + [111.5] * 5:
        tick(p)
        assert not r.broker.positions
    assert "Waiting for a pattern from the book" in d.recent[0]["result"]
    for p in [116] * 5:
        tick(p)
    tick(116)
    tick(117)                                                            # buys at the read after the pattern
    assert "BK" in r.broker.positions
    assert "Book: 61.8% Fibonacci correction" in d.recent[0]["result"]



def test_shorts_need_a_bearish_book_pattern(monkeypatch, tmp_path):
    import bot as botmod
    import shorts as shortsmod

    class FakeHL:
        async def markets(self):
            return {"SOL": _ctx(px=100, prev=100), "WIF": _ctx(px=1.0, prev=1.1)}

        async def avg_3d(self, coin):
            return 1.08

    chart = {"cs": _cs([100, 105, 102, 104, 103, 104])}                    # sideways: no pattern

    async def fake_candles(coin, interval="15m", hours=48):
        return chart["cs"]

    monkeypatch.setattr(shortsmod, "hl_candles", fake_candles)
    b = botmod.Bot(S(db_path=str(tmp_path / "sb.db")))
    r = b.runners["short_memes"]
    r.data = FakeHL()
    asyncio.run(r.cycle(b))
    assert not r.broker.positions
    assert "waiting for a pattern from the book" in [w for w in r.watch if w["coin"] == "WIF"][0]["reasons"][0]
    chart["cs"] = _cs([100, 120, 105, 118, 100, 115, 101, 96])                # three falling peaks
    asyncio.run(r.cycle(b))
    assert set(r.broker.positions) == {"WIF"}
    row = b.store.db.execute("SELECT reason FROM trades").fetchone()
    assert "book: three falling peaks" in row[0]


def test_graduates_need_a_book_pattern(monkeypatch, tmp_path):
    import bot as botmod

    class FakeDex:
        def __init__(self, *_):
            pass

        async def pairs(self, mints):
            out = {}
            for m in mints:
                p = _pair_full(mcap=250_000, liq=40_000)
                p["baseToken"] = {"address": m, "symbol": m}
                p["pairAddress"] = "POOL_" + m
                out[m] = [p]
            return out

    class FakeRug:
        def __init__(self, *_):
            pass

        async def report(self, mint):
            return clean_report()

    chart = {"cs": _cs([100, 101, 100, 101, 100, 101])}                     # flat: no pattern
    asked = []

    class FakeGecko:
        async def candles(self, pool):
            asked.append(pool)
            return chart["cs"]

    monkeypatch.setattr(botmod, "DexScreener", FakeDex)
    monkeypatch.setattr(botmod, "RugCheck", FakeRug)
    s = S(db_path=str(tmp_path / "gb.db"))
    s.strategy_enabled = {"graduate": False, "survivor_day": False}
    b = botmod.Bot(s)
    b.gecko = FakeGecko()
    b.watchlist["OLD"] = botmod.Watched(mint="OLD", graduated_at=time.time() - 10 * 60)
    asyncio.run(b.scan_once())
    assert not b.runners["survivor"].broker.positions and asked == ["POOL_OLD"]
    assert "waiting for a pattern from the book" in b.watchlist["OLD"].status
    chart["cs"] = _cs([100, 110, 90, 104, 91, 108])                           # double bottom
    b.watchlist["OLD"].next_check = 0
    asyncio.run(b.scan_once())
    assert set(b.runners["survivor"].broker.positions) == {"OLD"}
    reason = b.store.db.execute("SELECT reason FROM trades").fetchone()[0]
    assert "book: double bottom" in reason



def test_book_research_rows_and_setting(tmp_path):
    import insights
    import bot as botmod
    from server import App
    # impulse 1.0 -> 1.3 over 40 s, 61.8% correction, then a strong second leg
    prices = [1.0] * 5 + [1.1] * 5 + [1.2] * 5 + [1.3] * 5 + [1.21] * 5 + [1.13] * 5 + [1.115] * 5 + [1.16] * 5 \
        + [1.25] * 5 + [1.40] * 20
    path = [(i * 2, p, False, 30 * p ** 0.5 + 20) for i, p in enumerate(prices)]
    r = insights.simulate(path, 1.5, 1.0)["results"]
    k = insights.exit_key("book", *insights.SCALP_EXIT)
    assert k in r and r[k] > 0                                     # bought after the pattern, sold at +14%
    rep = insights.find_rule([{"ts": 1, "dev_sol": 1.5, "creator_n": 1, "feats": {"_v": insights.FORMAT},
                               "results": r}])
    labels = [x["label"] for x in rep["by_signal"]]
    assert "Book pattern only, any coin: +14% / −21%, 5 min" in labels
    b = botmod.Bot(S(db_path=str(tmp_path / "set.db")))
    app = App(b, env_path=str(tmp_path / ".env"))
    first = app.settings_payload()
    assert any(f["key"] == "BOOK_RULES" and f["value"] is True for f in first)
    ok, _ = app.apply_settings({"BOOK_RULES": "0"})
    assert ok and b.s.book_rules is False and "BOOK_RULES=0" in (tmp_path / ".env").read_text()


def test_book_tuner_switches_only_when_proven(tmp_path):
    import random
    from math import exp
    import insights
    import bot as botmod
    rng = random.Random(5)
    rows = []
    for k in range(600):
        p, path = 1.0, []
        for i in range(300):
            p *= exp(rng.gauss(0, 0.04) - 0.0008)
            path.append((i * 2, p, False, 30 * p ** 0.5 + 20))
        sim = insights.simulate(path, 1.5, 1.0)
        rows.append({"ts": k, "dev_sol": 1.5, "creator_n": 1, "feats": sim["feats"], "results": sim["results"]})
    assert not any(v["validated"] for v in insights.tune_book(rows).values())        # noise: keep defaults
    for r in rows:
        for kk in list(r["results"]):
            if kk.startswith("tb20_6|"):
                r["results"][kk] += 0.12
    tb = insights.tune_book(rows)
    assert tb["launch_scalp"]["validated"] and (tb["launch_scalp"]["candle"], tb["launch_scalp"]["swing"]) == (20, 6)
    b = botmod.Bot(S(db_path=str(tmp_path / "tune.db")))
    _log_rows(b.store, rows)
    rep = b.refresh_rule()
    assert b.runners["launch_scalp"].settings().book_candle_sec == 20
    assert b.runners["launch_scalp"].settings().book_swing_pct == 6
    assert any(x["strategy"] == "Launch scalper" and x["validated"] for x in rep["book_tuning"])



def test_best_of_research_skips_serial_and_big_creators(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    curves = {}

    async def fake_read(keys):
        return {k: dict(curves[k]) for k in keys if k in curves}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)

    async def socials(uri):
        return {"telegram": True, "twitter": False, "website": False}

    async def stats(curve):
        return {"trades": 30, "bundle": 0}

    monkeypatch.setattr(launchmod, "read_socials", socials)
    monkeypatch.setattr(launchmod, "read_trade_stats", stats)
    b = botmod.Bot(S(db_path=str(tmp_path / "best.db")))
    b.sol_usd = 100.0
    b.s.book_rules = False          # this test is about the strategy's own filters
    b.s.strategy_enabled = {k: k == "launch_best" for k in ("launch", "launch_survivor", "launch_learned",
                                                            "launch_momentum", "launch_scalp", "launch_best")}
    r, d = b.runners["launch_best"], b.launch_desk
    s = r.settings()
    assert s.take_profits == [(1.15, 1.0)] and s.stop_loss_pct == 15 and s.time_stop_min == 10 and s.launch_checklist

    def launch(mint, dev, creator):
        ev = _launch_ev(mint, dev=dev)
        ev["traderPublicKey"] = creator
        b.on_new_token(ev)
        curves["CURVE_" + mint] = {"price_sol": 3e-8, "v_sol": 40.0, "real_sol": 10, "complete": False,
                                   "mcap_sol": 30}

    launch("BIG", 3.0, "whale")                     # creator bought over 2 SOL
    launch("SER", 1.0, "serial")
    launch("SER2", 1.0, "serial")                    # creator's second launch today
    launch("OK", 1.0, "fresh")
    for m in ("BIG", "SER", "SER2", "OK"):
        d.shadow[m]["t0"] -= 90

    def tick(v):
        for m in ("BIG", "SER", "SER2", "OK"):
            curves["CURVE_" + m].update(v_sol=v, price_sol=3e-8 * (v / 30) ** 2)
        asyncio.run(d.cycle(b, b.launch_runners()))

    tick(40.0)
    tick(52.0)                                       # 22 SOL in the curve, strong buying, all four qualify
    assert {m for (sid, m) in d.pending if sid == "launch_best"} == {"OK", "SER"}
    tick(52.5)
    assert set(r.broker.positions) == {"OK", "SER"}  # SER was the creator's first launch at the time


def test_money_settings_apply_to_every_strategy(tmp_path):
    import bot as botmod
    from server import App
    b = botmod.Bot(S(db_path=str(tmp_path / "money.db")))
    app = App(b, env_path=str(tmp_path / ".env"))
    ok, _ = app.apply_settings({"POSITION_SIZE_PCT": "7", "MAX_OPEN_POSITIONS": "3", "DAILY_LOSS_LIMIT_PCT": "12"})
    assert ok
    for sid in REAL_IDS:
        r = b.runners[sid]
        if sid in ("short_memes", "futures_book"):
            r.settings()
            assert (r.rules.position_size_pct, r.rules.max_open, r.rules.daily_loss_limit_pct) == (7, 3, 12)
        else:
            s = r.settings()
            assert (s.position_size_pct, s.max_open_positions, s.daily_loss_limit_pct) == (7, 3, 12), sid
            assert r.broker.position_size_sol() == round(r.broker.balance_sol * 0.07, 6) or \
                abs(r.broker.position_size_sol() - r.broker.balance_sol * 0.07) < 1e-6
    env = (tmp_path / ".env").read_text()
    assert "POSITION_SIZE_PCT=7" in env and "MAX_OPEN_POSITIONS=3" in env
    assert {f["key"]: f["value"] for f in app.settings_payload()}["POSITION_SIZE_PCT"] == 7


def _noise_rows(n, seed):
    import random
    from math import exp
    import insights
    rng = random.Random(seed)
    rows = []
    for k in range(n):
        p, path = 1.0, []
        for i in range(300):
            p *= exp(rng.gauss(0, 0.04) - 0.0008)
            path.append((i * 2, p, False, 30 * p ** 0.5 + 20))
        sim = insights.simulate(path, 1.5, 1.0)
        rows.append({"ts": k, "dev_sol": 1.5, "creator_n": 1, "feats": sim["feats"], "results": sim["results"]})
    return rows


def test_exit_tuner_switches_only_when_proven(tmp_path):
    import insights
    import bot as botmod
    rows = _noise_rows(600, 9)
    assert not any(v["validated"] for v in insights.tune_exits(rows).values())      # noise: keep exits
    planted = insights.exit_key("xtmb", 1.2, 0.9, None, 360)
    for r in rows:
        if planted in r["results"]:
            r["results"][planted] += 0.15
    xt = insights.tune_exits(rows)
    assert xt["launch_momentum"]["validated"] and xt["launch_momentum"]["exit"] == (1.2, 0.9, None, 360)
    b = botmod.Bot(S(db_path=str(tmp_path / "xt.db")))
    _log_rows(b.store, rows)
    rep = b.refresh_rule()
    s = b.runners["launch_momentum"].settings()
    assert s.take_profits == [(1.2, 1.0)] and abs(s.stop_loss_pct - 10) < 1e-9
    assert any(x["strategy"] == "Launch momentum (mid-curve)" and x["validated"] for x in rep["exit_tuning"])


def test_stats_show_average_win_loss_and_break_even(tmp_path):
    import report
    from storage import Store
    st = Store(str(tmp_path / "r.db"))
    for i, pnl in enumerate([0.004, 0.004, 0.004, -0.011]):      # 3 wins of +8%, 1 loss of -22% on 0.05 SOL
        st.log_trade(f"M{i}", "S", "buy", 1, 1, 0.05, 0.0, "", strategy="x")
        st.log_trade(f"M{i}", "S", "sell", 1, 1, 0.05 + pnl, pnl, "", strategy="x")
    out = report.summarize(str(tmp_path / "r.db"), "x")
    assert abs(out["avg_win_pct"] - 0.08) < 1e-9 and abs(out["avg_loss_pct"] + 0.22) < 1e-9
    assert abs(out["breakeven_win_rate"] - 0.22 / 0.30) < 1e-9 and out["win_rate"] == 0.75



def test_same_exits_for_every_strategy(tmp_path):
    import bot as botmod
    from config import Settings
    from server import App
    assert (Settings().all_take_profit_pct, Settings().all_stop_loss_pct) == (75.0, 15.0)
    b = botmod.Bot(S(db_path=str(tmp_path / "ex.db"), all_take_profit_pct=75.0, all_stop_loss_pct=15.0))
    b.runners["launch_momentum"].exit_tune = {"take_profits": [(1.2, 1.0)], "stop_loss_pct": 10}   # tuner loses
    for sid in REAL_IDS:
        r = b.runners[sid]
        if sid == "futures_book":
            continue                         # uses the exits its month-long test proved, not the shared ones
        if sid == "short_memes":
            r.settings()
            assert (r.rules.take_profit_pct, r.rules.stop_loss_pct) == (75.0, 15.0)
        else:
            s = r.settings()
            assert s.take_profits == [(1.75, 1.0)] and s.stop_loss_pct == 15.0, sid
    app = App(b, env_path=str(tmp_path / ".env"))
    ok, _ = app.apply_settings({"ALL_TAKE_PROFIT_PCT": "0", "ALL_STOP_LOSS_PCT": "0"})
    assert ok and b.runners["launch_scalp"].settings().take_profits == [(1.14, 1.0)]     # own exits again
    assert b.runners["launch_momentum"].settings().stop_loss_pct == 10                  # tuner applies again
    bad, msg = app.apply_settings({"ALL_STOP_LOSS_PCT": "120"})
    assert not bad and "Stop-loss" in msg
    assert b.snapshot()["exits_override"] == {"tp": None, "sl": None}



def test_research_checklist_items(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    curves, soc, st = {}, {}, {}

    async def fake_read(keys):
        return {k: dict(curves[k]) for k in keys if k in curves}

    async def socials(uri):
        return soc.get(uri)

    async def stats(curve):
        return st.get(curve)

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    monkeypatch.setattr(launchmod, "read_socials", socials)
    monkeypatch.setattr(launchmod, "read_trade_stats", stats)
    b = botmod.Bot(S(db_path=str(tmp_path / "chk.db")))
    b.sol_usd = 100.0
    b.s.book_rules = False
    b.s.strategy_enabled = {k: k == "launch_best" for k in ("launch", "launch_survivor", "launch_learned",
                                                            "launch_momentum", "launch_scalp", "launch_best")}
    r, d = b.runners["launch_best"], b.launch_desk
    cases = {
        "NOSOC": ({"telegram": False, "twitter": False, "website": False}, {"trades": 20, "bundle": 0}),
        "BOTS": ({"telegram": True, "twitter": True, "website": False}, {"trades": 400, "bundle": 0}),
        "BUND": ({"telegram": True, "twitter": False, "website": False}, {"trades": 20, "bundle": 4}),
        "GOOD": ({"telegram": True, "twitter": True, "website": True}, {"trades": 25, "bundle": 1}),
    }
    for i, (m, (s_, t_)) in enumerate(cases.items()):
        ev = _launch_ev(m, dev=1.0)
        ev["traderPublicKey"] = f"creator{i}"
        ev["uri"] = "ipfs://" + m
        b.on_new_token(ev)
        soc["ipfs://" + m], st["CURVE_" + m] = s_, t_
        curves["CURVE_" + m] = {"price_sol": 3e-8, "v_sol": 40.0, "real_sol": 10, "complete": False, "mcap_sol": 30}
        d.shadow[m]["t0"] -= 90

    def tick(v):
        for m in cases:
            curves["CURVE_" + m].update(v_sol=v, price_sol=3e-8 * (v / 30) ** 2)
        asyncio.run(d.cycle(b, b.launch_runners()))

    tick(40.0)
    tick(52.0)                         # 22 SOL in the curve; GOOD: 22 / 25 = 0.88 SOL a trade
    assert {m for (sid, m) in d.pending if sid == "launch_best"} == {"GOOD"}
    tick(52.5)
    assert set(r.broker.positions) == {"GOOD"}
    assert "Checklist passed: Telegram, X, website; 25 trades" in d.recent[0]["result"]
    assert d.checks["BOTS"]["stats"]["trades"] == 400        # 22 SOL over 400 trades: bot-like, skipped


def test_trade_stats_and_socials_parsing(monkeypatch):
    import launch as launchmod

    async def fake_post(url, body, timeout=10):
        return 200, {"result": [{"slot": 105, "err": None}, {"slot": 101, "err": None}, {"slot": 100, "err": None},
                                {"slot": 100, "err": None}, {"slot": 100, "err": None}, {"slot": 102, "err": {"x": 1}}]}

    async def fake_get(url, timeout=4):
        return (200, {"name": "x", "telegram": "https://t.me/x", "twitter": "", "website": "https://x.io"}) \
            if "ipfs.io" in url else (0, None)

    monkeypatch.setattr(launchmod, "post_json", fake_post)
    monkeypatch.setattr(launchmod, "get_json", fake_get)
    st = asyncio.run(launchmod.read_trade_stats("CURVE"))
    assert st == {"trades": 4, "bundle": 2}                 # 5 good txs minus the create; 3 in slot 100
    soc = asyncio.run(launchmod.read_socials("https://cf-ipfs.com/ipfs/QmABC"))
    assert soc == {"telegram": True, "twitter": False, "website": True}
    assert asyncio.run(launchmod.read_socials("")) is None


def test_new_launch_during_checklist_wait_does_not_crash(monkeypatch, tmp_path):
    import bot as botmod
    import launch as launchmod
    curves = {}

    async def fake_read(keys):
        return {k: dict(curves[k]) for k in keys if k in curves}

    b = botmod.Bot(S(db_path=str(tmp_path / "race.db")))
    n = [0]

    async def socials(uri):
        # while the checklist waits on the internet, a brand-new coin launches
        n[0] += 1
        b.on_new_token(_launch_ev(f"LATE{n[0]}", dev=1.0))
        return {"telegram": True, "twitter": False, "website": False}

    async def stats(curve):
        return {"trades": 20, "bundle": 0}

    monkeypatch.setattr(launchmod, "read_curves", fake_read)
    monkeypatch.setattr(launchmod, "read_socials", socials)
    monkeypatch.setattr(launchmod, "read_trade_stats", stats)
    b.sol_usd = 100.0
    b.s.book_rules = False
    b.s.strategy_enabled = {k: k == "launch_best" for k in ("launch", "launch_survivor", "launch_learned",
                                                            "launch_momentum", "launch_scalp", "launch_best")}
    for m in ("A1", "A2"):
        ev = _launch_ev(m, dev=1.0)
        ev["traderPublicKey"] = "c" + m
        b.on_new_token(ev)
        curves["CURVE_" + m] = {"price_sol": 3e-8, "v_sol": 40.0, "real_sol": 10, "complete": False, "mcap_sol": 30}
        b.launch_desk.shadow[m]["t0"] -= 90
    for v in (40.0, 52.0):
        for m in ("A1", "A2"):
            curves["CURVE_" + m].update(v_sol=v, price_sol=3e-8 * (v / 30) ** 2)
        asyncio.run(b.launch_desk.cycle(b, b.launch_runners()))      # used to raise RuntimeError
    assert n[0] >= 2 and "LATE1" in b.launch_desk.shadow


def test_a_loop_error_does_not_stop_the_bot(tmp_path):
    import bot as botmod
    b = botmod.Bot(S(db_path=str(tmp_path / "safe.db")))

    async def boom():
        raise RuntimeError("unexpected")

    asyncio.run(b._safe("launch", boom()))           # logged, not raised
    assert b.loop_errors == 1


def test_goal_measures_4_hour_changes():
    import goal
    t0 = 1_000_000.0
    hist = [(t0 + i * 60, 5.0) for i in range(240)]                       # flat 4 hours
    hist += [(t0 + (240 + i) * 60, 5.0 * (1 + 0.12 * i / 239)) for i in range(240)]   # +12% next 4 hours
    m = goal.measure(hist, hist[-1][0])
    assert abs(m["last_4h"] - 12.0) < 0.2 and m["best_4h"] >= 11.9 and m["hits"] == 1
    hist += [(t0 + (480 + i) * 60, 5.6 * (1 + 0.11 * i / 239)) for i in range(240)]   # +11% again
    assert goal.measure(hist, hist[-1][0])["hits"] == 2
    assert goal.measure(hist[:1], t0)["last_4h"] is None


def test_goal_pauses_only_hopeless_strategies(tmp_path):
    import goal
    import bot as botmod
    from server import App
    b = botmod.Bot(S(db_path=str(tmp_path / "g.db")))
    now = time.time()
    day = [(now - (1440 - i) * 60, 5.0 * (1 - 0.06 * i / 1440)) for i in range(1440)]   # slow bleed, -6%
    b.runners["launch_scalp"].equity_history.extend(day)
    b.runners["launch_scalp"].broker.balance_sol = 4.7
    for i in range(20):
        b.store.log_trade(f"M{i}", "S", "buy", 1, 1, 0.05, 0.0, "", strategy="launch_scalp")
        b.store.log_trade(f"M{i}", "S", "sell", 1, 1, 0.04, -0.01, "", strategy="launch_scalp")
    good = [(now - (1440 - i) * 60, 5.0 * (1 + 0.05 * i / 1440)) for i in range(1440)]
    b.runners["launch_momentum"].equity_history.extend(good)
    g = b.check_goal(now)
    assert not b.runners["launch_scalp"].enabled and "out of reach" in b.auto_paused["launch_scalp"]["reason"]
    assert b.runners["launch_momentum"].enabled and b.runners["launch_learned"].enabled
    assert any(r["id"] == "launch_scalp" and r["paused_reason"] for r in g["rows"])
    b.save_state()
    b2 = botmod.Bot(b.s)
    assert not b2.runners["launch_scalp"].enabled                       # stays paused after a restart
    app = App(b2, env_path=str(tmp_path / ".env"))
    ok, _ = app.apply_settings({"STRATEGY_LAUNCH_SCALP": "1"})
    assert ok and b2.runners["launch_scalp"].enabled and "launch_scalp" not in b2.auto_paused
    assert goal.should_pause("launch_scalp", {"minutes": 60, "day": -9, "best_4h": 0}, 30) is None   # too early



def _hl_chart(seed, drift, n=600):
    import random
    from math import exp
    from patterns import Candle
    rng, p, out = random.Random(seed), 1.0, []
    for _ in range(n):
        o, path = p, [p]
        for _k in range(15):
            p *= exp(rng.gauss(drift, 0.0025))
            path.append(p)
        out.append(Candle(o, max(path), min(path), p))
    return out


def test_futures_backtest_finds_real_edges_only():
    import perpbook
    noise = perpbook.backtest({f"C{k}": _hl_chart(10 + k, 0.0) for k in range(4)})
    assert not any(v["validated"] for v in noise["sides"].values())
    up = perpbook.backtest({f"C{k}": _hl_chart(80 + k, 0.00012, 2976) for k in range(6)})
    assert up["sides"]["long"]["validated"] and not up["sides"]["short"]["validated"]


def test_futures_long_position_and_exits():
    from shorts import ShortBook, ShortRules, exit_reason
    b = ShortBook(5.0, ShortRules())
    b.sol_usd = 100.0
    s = b.open("WIF", 2.0, 0.0, side="long")
    s.tp_pct, s.sl_pct, s.max_hold_s = 4.0, 1.5, 3600
    assert s.entry_px > 2.0 and s.symbol == "WIF long"
    assert exit_reason(s, 2.03, 10, b.rules) is None
    assert "take-profit: price up" in exit_reason(s, 2.1, 10, b.rules)
    assert "stop-loss: price down" in exit_reason(s, 1.96, 10, b.rules)
    assert "time limit after 1 h" in exit_reason(s, 2.0, 3601, b.rules)
    returned, pnl = b.close(s, 2.1)
    assert pnl > 0 and abs(b.balance_sol - (5.0 - 0.25 + returned)) < 1e-9     # 5% of 5 SOL used


def test_futures_strategy_trades_only_proven_sides(monkeypatch, tmp_path):
    import bot as botmod
    import perpbook

    class FakeHL:
        async def markets(self):
            return {"SOL": {"markPx": "100"}, "WIF": {"markPx": "1.0", "dayNtlVlm": "5e7", "funding": "0"},
                    "DOGE": {"markPx": "0.3", "dayNtlVlm": "5e7", "funding": "0"}}

    chart = {"cs": [c for c in _hl_chart(3, 0.0, 60)]}

    async def fake_candles(coin, interval="15m", hours=48):
        return chart["cs"]

    monkeypatch.setattr(perpbook, "hl_candles", fake_candles)
    b = botmod.Bot(S(db_path=str(tmp_path / "fb.db")))
    r = b.runners["futures_book"]
    r.data = FakeHL()
    r.tested_at = time.time()
    r.report = {"sides": {"long": {"validated": False, "best": None}, "short": {"validated": False, "best": None}}}
    asyncio.run(r.cycle(b))
    assert not r.broker.positions and "not trading" in r.status
    r.report["sides"]["long"] = {"validated": True, "best": {"swing": 5.0, "tp": 4.0, "sl": 1.5, "hold": 16}}
    seq = [100, 90, 105, 95, 110, 100, 112, 104, 115]          # three rising valleys on the last candle
    chart["cs"] = _hl_chart(4, 0.0, 40)[:-len(seq) + 1] + _cs(seq)
    asyncio.run(r.cycle(b))
    pos = r.broker.positions
    assert set(pos) == {"WIF", "DOGE"} and pos["WIF"].side == "long" and pos["WIF"].tp_pct == 4.0
    assert pos["WIF"].max_hold_s == 16 * 15 * 60
    row = b.store.db.execute("SELECT side, reason FROM trades").fetchone()
    assert row[0] == "buy" and "book: three rising valleys" in row[1]
    snap = b.snapshot()
    assert snap["futures_book"]["status"].startswith("Trading long")
    assert any(p["side"] == "long" and p["next_tp"] == 1.04 for p in snap["positions"])


def test_trade_size_modes():
    from config import trade_size_sol
    s = S(position_size_pct=10)
    assert trade_size_sol(s, 5.0, 200.0) == 0.5                       # 10% of 5 SOL
    s.trade_size_mode, s.trade_size_sol = "sol", 0.3
    assert trade_size_sol(s, 5.0, 200.0) == 0.3
    assert trade_size_sol(s, 0.2, 200.0) == 0.2                       # never more than the balance
    s.trade_size_mode, s.trade_size_usd = "usd", 50
    assert trade_size_sol(s, 5.0, 200.0) == 0.25                      # $50 at $200 a SOL
    assert trade_size_sol(s, 5.0, 0.0) == 0.5                         # SOL price unknown yet: % instead


def test_trade_size_reaches_every_strategy(tmp_path):
    import bot as botmod
    from server import App
    b = botmod.Bot(S(db_path=str(tmp_path / "ts.db")))
    app = App(b, env_path=str(tmp_path / ".env"))
    ok, msg = app.apply_settings({"TRADE_SIZE_MODE": "usd", "TRADE_SIZE_USD": "40"})
    assert ok, msg
    r = b.runners["launch_momentum"]
    r.settings()                                   # each cycle starts with this, as in the running bot
    assert r.broker.position_size_sol(200.0) == 0.2
    pos = r.broker.buy("M", "M", 1e-6, 200.0, 1e6)
    assert abs(pos.cost_sol - 0.2) < 1e-9
    fb = b.runners["futures_book"]
    fb.settings()
    fb.broker.sol_usd = 200.0
    assert abs(fb.broker.open("WIF", 1.0, 0.0, side="long").collateral_sol - 0.2) < 1e-9
    bad, msg = app.apply_settings({"TRADE_SIZE_MODE": "euros"})
    assert not bad and "choose" in msg


def test_exits_per_strategy(tmp_path, monkeypatch):
    import bot as botmod
    from config import Settings
    from server import App
    b = botmod.Bot(S(db_path=str(tmp_path / "ex2.db"), all_take_profit_pct=75.0, all_stop_loss_pct=15.0))
    app = App(b, env_path=str(tmp_path / ".env"))
    ok, msg = app.apply_settings({"EXIT_TP_LAUNCH_MOMENTUM": "20", "EXIT_SL_LAUNCH_MOMENTUM": "8",
                                  "EXIT_TP_SHORT_MEMES": "12"})
    assert ok, msg
    m = b.runners["launch_momentum"].settings()
    assert m.take_profits == [(1.2, 1.0)] and m.stop_loss_pct == 8                   # its own exits win
    sc = b.runners["launch_scalp"].settings()
    assert sc.take_profits == [(1.75, 1.0)] and sc.stop_loss_pct == 15               # the shared ones
    sh = b.runners["short_memes"]
    sh.settings()
    assert (sh.rules.take_profit_pct, sh.rules.stop_loss_pct) == (12, 15)            # own TP, shared SL
    fields = {f["key"]: f for f in app.settings_payload()}
    assert fields["EXIT_TP_LAUNCH_MOMENTUM"]["value"] == 20 and fields["EXIT_SL_LAUNCH_SCALP"]["value"] == ""
    # empty box: back to the shared setting
    ok, _ = app.apply_settings({"EXIT_TP_LAUNCH_MOMENTUM": ""})
    assert ok and b.runners["launch_momentum"].settings().take_profits == [(1.75, 1.0)]
    assert not app.apply_settings({"EXIT_SL_LAUNCH_BEST": "150"})[0]
    # saved settings come back after a restart
    env = (tmp_path / ".env").read_text()
    assert "EXIT_SL_LAUNCH_MOMENTUM=8" in env and "EXIT_TP_LAUNCH_MOMENTUM=0" in env
    for k in [k for k in __import__("os").environ if k.startswith("EXIT_")]:
        monkeypatch.delenv(k)
    monkeypatch.chdir(tmp_path)
    s2 = Settings.load()
    assert s2.strategy_exits == {"launch_momentum": {"sl": 8.0}, "short_memes": {"tp": 12.0}}
