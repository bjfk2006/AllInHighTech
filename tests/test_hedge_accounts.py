import http.client
import json
import os
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path

from binance_trader.client import BinanceAPIError
from binance_trader.hedge.accounts import Account, load_accounts
from binance_trader.hedge.alerts import Alerter, feishu_payload, risk_level
from binance_trader.hedge.halt import flatten_all
from binance_trader.hedge.machine import run_task
from binance_trader.hedge.market import position_view
from binance_trader.hedge.store import Store
from binance_trader.hedge.transfer import check_source, transfer_fields
from binance_trader.hedge.web import _pct, _settings_fields, make_server
from binance_trader.hedge.worker import run_once

ACCOUNTS = {
    "master": Account("master", "master", "", "k", "s"),
    "sub1": Account("sub1", "sub", "sub1@example.com", "k1", "s1"),
}


class FakeExchange:
    def __init__(self, positions=None, usdt_free="100", equity="100", maint="10", transfer_error=None, history=None):
        self.rows = positions or []
        self.usdt_free = usdt_free
        self.equity = equity
        self.maint = maint
        self.transfer_error = transfer_error
        self.history = history or []
        self.calls = []

    def account(self):
        return {"accountEquity": self.equity, "accountMaintMargin": self.maint, "uniMMR": "10", "accountStatus": "NORMAL"}

    def position_mode(self):
        return {"dualSidePosition": True}

    def positions(self, symbol=None):
        return [dict(row) for row in self.rows]

    def balances(self):
        return [{"asset": "USDT", "crossMarginFree": self.usdt_free, "totalWalletBalance": self.usdt_free}]

    def open_orders(self, symbol=None):
        return [{"symbol": "BTCUSDT"}] if self.rows else []

    def cancel_all(self, symbol):
        self.calls.append(("cancel", symbol))

    def place_um(self, **order):
        self.calls.append(("order", order))
        self.rows = [row for row in self.rows if row["positionSide"] != order["positionSide"]]
        return {"orderId": len(self.calls), "status": "FILLED"}

    def spot_free(self, asset):
        return Decimal("5")

    def universal_transfer(self, **request):
        self.calls.append(("transfer", request))
        if self.transfer_error:
            raise BinanceAPIError(self.transfer_error)
        return {"tranId": 77}

    def transfer_history(self, **kwargs):
        self.calls.append(("history", kwargs))
        return self.history

    def book(self, symbol):
        return {"bids": [], "asks": []}

    def api_restrictions(self):
        return {"enableReading": True, "ipRestrict": True, "permitsUniversalTransfer": True}

    def sub_accounts(self):
        return [{"email": "sub1@example.com"}]


class FakeExchanges:
    def __init__(self, exchanges):
        self.accounts = ACCOUNTS
        self.public = None
        self.exchanges = exchanges

    def get(self, alias):
        return self.exchanges[alias]


class AccountTests(unittest.TestCase):
    def test_single_master_fallback(self):
        found = load_accounts({"BINANCE_API_KEY": "a", "BINANCE_API_SECRET": "b"})
        self.assertEqual(list(found), ["master"])
        self.assertTrue(found["master"].public()["has_key"])
        self.assertEqual(set(found["master"].public()), {"alias", "role", "email", "has_key"})

    def test_sub_requires_email_and_one_master(self):
        with self.assertRaises(ValueError):
            load_accounts({"HEDGE_ACCOUNTS": "master,sub1"})
        with self.assertRaises(ValueError):
            load_accounts({"HEDGE_ACCOUNTS": "sub1", "HEDGE_ACCOUNT_SUB1_EMAIL": "x@y"})
        found = load_accounts({"HEDGE_ACCOUNTS": "master,sub1", "HEDGE_ACCOUNT_SUB1_EMAIL": "x@y", "HEDGE_ACCOUNT_SUB1_KEY": "k", "HEDGE_ACCOUNT_SUB1_SECRET": "s"})
        self.assertEqual(found["sub1"].role, "sub")


class TransferTests(unittest.TestCase):
    def fields(self, **extra):
        body = {"direction": "to_sub", "sub": "sub1", "asset": "usdt", "amount": "10", **extra}
        return transfer_fields(body, ACCOUNTS)

    def test_fields_validate(self):
        fields = self.fields()
        self.assertEqual((fields["source"], fields["asset"], fields["from_type"]), ("master", "USDT", "MARGIN"))
        for bad in ({"direction": "out"}, {"sub": "master"}, {"amount": "-1"}, {"amount": "0.000000001"}, {"from_type": "FUTURE"}):
            with self.assertRaises(ValueError):
                self.fields(**bad)

    def test_check_source_balance_and_margin(self):
        with self.assertRaises(ValueError):
            check_source(self.fields(amount="200"), FakeExchange(), Decimal("1.6"))
        with self.assertRaises(ValueError):
            check_source(self.fields(amount="90"), FakeExchange(equity="100", maint="10"), Decimal("1.6"))
        info = check_source(self.fields(amount="10"), FakeExchange(), Decimal("1.6"))
        self.assertEqual(info["unimmr_after"], "9")

    def task(self):
        return {"id": 5, "kind": "transfer", "account": "master", "symbol": "USDT", "live": 1, "params": self.fields()}

    def test_timeout_queries_and_never_resends(self):
        exchange = FakeExchange(transfer_error="请求超时", history=[{"clientTranId": "ht5", "tranId": 9, "status": "SUCCESS"}])
        result = run_task(self.task(), exchange, live=True)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual([call[0] for call in exchange.calls], ["transfer", "history"])
        exchange = FakeExchange(transfer_error="网络错误")
        result = run_task(self.task(), exchange, live=True)
        self.assertEqual(result.status, "failed")
        self.assertEqual([call[0] for call in exchange.calls], ["transfer", "history"])

    def test_preview_and_halt_do_not_send(self):
        exchange = FakeExchange()
        self.assertEqual(run_task({**self.task(), "live": 0}, exchange, live=False).events[-1]["decision"], "未发送")
        result = run_task(self.task(), exchange, live=True, guard=lambda: "已暂停")
        self.assertEqual(result.status, "stopped")
        self.assertEqual(exchange.calls, [])


class HaltTests(unittest.TestCase):
    def test_flatten_all_closes_legs_and_halts(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "h.sqlite")
            store.create_task(kind="open", symbol="BTCUSDT", slice_qty="1", target_qty="1", live=True)
            rows = [
                {"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmt": "1"},
                {"symbol": "BTCUSDT", "positionSide": "SHORT", "positionAmt": "-1"},
            ]
            master, sub = FakeExchange(positions=rows), FakeExchange()
            report = flatten_all(store, FakeExchanges({"master": master, "sub1": sub}), ["master", "sub1"], sell_bfusd=False, clock=lambda: 1)
            self.assertTrue(store.halted())
            self.assertEqual(report["stopped_tasks"], 1)
            self.assertTrue(report["accounts"]["master"]["ok"])
            orders = [call[1] for call in master.calls if call[0] == "order"]
            self.assertEqual({(o["side"], o["positionSide"]) for o in orders}, {("SELL", "LONG"), ("BUY", "SHORT")})
            self.assertTrue(all("reduceOnly" not in o for o in orders))
            self.assertIn(("cancel", "BTCUSDT"), master.calls)

            run_once(store, master)
            self.assertEqual(store.list_tasks()[0]["status"], "stopped")


class AlertTests(unittest.TestCase):
    def test_levels_and_dedupe(self):
        self.assertEqual(risk_level("4", 3, 1.5), "ok")
        self.assertEqual(risk_level("2", 3, 1.5), "warn")
        self.assertEqual(risk_level("1.2", 3, 1.5), "danger")
        self.assertIsNone(risk_level("", 3, 1.5))
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "a.sqlite")
            sent = []
            alerter = Alerter(store, webhook="https://example.invalid/hook", secret="", sender=lambda url, payload: sent.append(payload) or True)
            alerter.track_risk("sub1", "2", 3, 1.5)
            alerter.track_risk("sub1", "2", 3, 1.5)
            alerter.track_risk("sub1", "1.2", 3, 1.5)
            alerter.track_risk("sub1", "5", 3, 1.5)
            self.assertEqual(len(sent), 3)
            self.assertIn("危险", sent[1]["content"]["text"])

    def test_signed_payload(self):
        payload = feishu_payload("hi", "sec", now=1700000000)
        self.assertEqual(payload["timestamp"], "1700000000")
        self.assertTrue(payload["sign"])
        self.assertNotIn("sec", json.dumps(payload))


class MarketTests(unittest.TestCase):
    def test_position_view_hint(self):
        rows = [
            {"positionSide": "LONG", "positionAmt": "1", "entryPrice": "100", "markPrice": "121", "unRealizedProfit": "21"},
            {"positionSide": "SHORT", "positionAmt": "-1", "entryPrice": "100", "markPrice": "121", "unRealizedProfit": "-21"},
        ]
        view = position_view({"accountEquity": "100", "uniMMR": "5"}, rows, min_move_pct="0.2", shock_pct="0.02", kill_unimmr="1.5", mm_rate=Decimal("0.004"))
        self.assertEqual(view["hint"]["winner"], "LONG")
        self.assertTrue(view["hint"]["move_ready"])
        self.assertEqual(view["net_qty"], "0")


class WebFieldTests(unittest.TestCase):
    def test_pct_always_percent(self):
        self.assertEqual(_pct("0.1", "0.2"), "0.001")
        self.assertEqual(_pct("20", "0.2"), "0.2")
        self.assertEqual(_pct("", "0.2"), "0.2")

    def test_settings_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            current = Store(Path(tmp) / "s.sqlite").settings()
        self.assertEqual(current["earn_asset"], "RWUSD")
        self.assertEqual(_settings_fields({"refresh_seconds": "10", "earn_asset": "bfusd", "halt": "0"}, current), {"refresh_seconds": "10", "earn_asset": "BFUSD"})
        for bad in ({"refresh_seconds": "0"}, {"danger_unimmr": "5"}, {"default_slice_qty": "0.3"}, {"max_qty": "-1"}, {"earn_asset": "USDT"}):
            with self.assertRaises(ValueError):
                _settings_fields(bad, current)


class WebCsrfTests(unittest.TestCase):
    def setUp(self):
        self._saved = {key: os.environ.get(key) for key in ("HEDGE_ADMIN_USER", "HEDGE_ADMIN_PASSWORD", "HEDGE_FEISHU_WEBHOOK")}
        os.environ["HEDGE_ADMIN_USER"] = "fukai"
        os.environ["HEDGE_ADMIN_PASSWORD"] = "unit-test-password"
        os.environ["HEDGE_FEISHU_WEBHOOK"] = ""
        self.tmp = tempfile.TemporaryDirectory()
        rows = [{"symbol": "BTCUSDT", "positionSide": "LONG", "positionAmt": "1"}]
        self.master, self.sub = FakeExchange(positions=rows), FakeExchange()
        self.server = make_server(str(Path(self.tmp.name) / "hedge.sqlite"), 0, exchanges=FakeExchanges({"master": self.master, "sub1": self.sub}))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        _, headers, _ = self.request("POST", "/api/login", {"username": "fukai", "password": "unit-test-password"})
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        _, _, body = self.request("GET", "/api/session")
        self.csrf = body["csrf"]

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.tmp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def request(self, method, path, body=None, csrf=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if getattr(self, "cookie", None):
            headers["Cookie"] = self.cookie
        if csrf:
            headers["X-CSRF-Token"] = csrf
        connection.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        response = connection.getresponse()
        raw = response.read()
        result = (response.status, dict(response.getheaders()), json.loads(raw or b"{}"))
        connection.close()
        return result

    def test_post_needs_csrf(self):
        status, _, _ = self.request("POST", "/api/resume", {})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/resume", {}, csrf=self.csrf)
        self.assertEqual(status, 200)

    def test_halt_needs_password_then_flattens(self):
        status, _, _ = self.request("POST", "/api/halt", {"password": "wrong"}, csrf=self.csrf)
        self.assertEqual(status, 401)
        self.assertFalse(self.server.store.halted())
        status, _, body = self.request("POST", "/api/halt", {"password": "unit-test-password"}, csrf=self.csrf)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(self.server.store.halted())
        self.assertEqual([c[1]["side"] for c in self.master.calls if c[0] == "order"], ["SELL"])
        status, _, body = self.request("POST", "/api/tasks", {"action": "start", "live": True, "kind": "flatten", "symbol": "BTCUSDT"}, csrf=self.csrf)
        self.assertEqual(status, 400)
        self.assertIn("暂停", body["error"])

    def test_live_transfer_needs_password_and_queues(self):
        body = {"direction": "to_sub", "sub": "sub1", "asset": "USDT", "amount": "10", "action": "submit", "live": True}
        status, _, _ = self.request("POST", "/api/transfer", {**body, "password": "wrong"}, csrf=self.csrf)
        self.assertEqual(status, 401)
        status, _, data = self.request("POST", "/api/transfer", {**body, "password": "unit-test-password"}, csrf=self.csrf)
        self.assertEqual(status, 200)
        self.assertEqual(data["task"]["status"], "queued")
        self.assertEqual(self.master.calls, [])
        status, _, data = self.request("POST", "/api/transfer", {**body, "live": False}, csrf=self.csrf)
        self.assertEqual(data["events"][-1]["decision"], "未发送")


if __name__ == "__main__":
    unittest.main()
