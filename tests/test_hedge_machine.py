import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from binance_trader.client import BinanceAPIError
from binance_trader.hedge.machine import run_task
from binance_trader.hedge.store import Store
from binance_trader.hedge.worker import run_once


class FakeExchange:
    def __init__(self):
        self.calls = []
        self.rows = []
        self.fail_short_open = False
        self.equity = "100"
        self.bfusd = "0"
        self.free = "100"
        self.mark = "120"
        self.dual = True
        self.status = "NORMAL"
        self.maint = "1"

    def account(self):
        return {
            "accountEquity": self.equity,
            "uniMMR": "3",
            "accountStatus": self.status,
            "accountMaintMargin": self.maint,
        }

    def position_mode(self):
        return {"dualSidePosition": self.dual}

    def positions(self, symbol=None):
        if symbol is None:
            return list(self.rows)
        return [row for row in self.rows if row["symbol"] == symbol]

    def balances(self):
        return [
            {"asset": "USDT", "totalWalletBalance": self.free, "crossMarginFree": self.free, "umWalletBalance": "0"},
            {"asset": "BFUSD", "totalWalletBalance": self.bfusd, "crossMarginFree": self.bfusd, "umWalletBalance": "0"},
        ]

    def book(self, symbol):
        return {"bids": [[self.mark, "1"]], "asks": [[self.mark, "1"]]}

    def open_orders(self, symbol):
        return []

    def filters(self, symbol):
        return {"step": Decimal("0.001"), "min_qty": Decimal("0.001")}

    def mm_rate(self, symbol, notional):
        return Decimal("0.004")

    def collateral_rate(self, asset="BFUSD"):
        return Decimal("1")

    def place_um(self, **order):
        self.calls.append(("POST", "/papi/v1/um/order", order))
        if self.fail_short_open and order.get("positionSide") == "SHORT" and order.get("side") == "SELL":
            raise BinanceAPIError("-2019 Margin is insufficient.", code=-2019)
        self._apply(order)
        return {"status": "FILLED", "orderId": len(self.calls), "clientOrderId": order["new_client_order_id"]}

    def query_um(self, symbol, client_order_id):
        self.calls.append(("GET", "/papi/v1/um/order", {"symbol": symbol, "origClientOrderId": client_order_id}))
        return {"status": "FILLED", "clientOrderId": client_order_id}

    def collect_usdt(self):
        self.calls.append(("POST", "/papi/v1/asset-collection", {"asset": "USDT"}))
        self.free = "100"
        return {"msg": "success"}

    def margin_order(self, **order):
        self.calls.append(("POST", "/papi/v1/margin/order", order))
        return {"orderId": len(self.calls)}

    def _apply(self, order):
        side = order["positionSide"]
        qty = Decimal(order["quantity"])
        current = _qty(self.rows, order["symbol"], side)
        if order["side"] == "BUY" and side == "LONG":
            current += qty
        elif order["side"] == "SELL" and side == "SHORT":
            current += qty
        elif order["side"] == "SELL" and side == "LONG":
            current -= qty
        elif order["side"] == "BUY" and side == "SHORT":
            current -= qty
        _set_qty(self, order["symbol"], side, current)


class MachineTests(unittest.TestCase):
    def test_open_sends_both_legs_without_reduce_only(self):
        exchange = FakeExchange()
        result = run_task(_open_task(), exchange, live=True)
        posts = [call for call in exchange.calls if call[0] == "POST" and call[1] == "/papi/v1/um/order"]
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(
            [(item[2]["side"], item[2]["positionSide"]) for item in posts],
            [("BUY", "LONG"), ("SELL", "SHORT")],
        )
        for item in posts:
            self.assertNotIn("reduceOnly", item[2])

    def test_failed_second_leg_closes_the_first(self):
        exchange = FakeExchange()
        exchange.fail_short_open = True
        result = run_task(_open_task(), exchange, live=True)
        posts = [call[2] for call in exchange.calls if call[1] == "/papi/v1/um/order"]
        self.assertEqual(result.status, "failed")
        self.assertEqual(
            [(item["side"], item["positionSide"]) for item in posts],
            [("BUY", "LONG"), ("SELL", "SHORT"), ("SELL", "LONG")],
        )

    def test_realize_branch_a_closes_reopens_then_buys(self):
        exchange = _winner_long()
        result = run_task(_realize_task("rehedge_first"), exchange, live=True)
        paths = [call[1] for call in exchange.calls if call[0] == "POST"]
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(
            paths,
            ["/papi/v1/um/order", "/papi/v1/um/order", "/papi/v1/asset-collection", "/papi/v1/margin/order"],
        )
        close_order, reopen_order = [call[2] for call in exchange.calls if call[1] == "/papi/v1/um/order"]
        self.assertEqual((close_order["side"], close_order["positionSide"]), ("SELL", "LONG"))
        self.assertEqual((reopen_order["side"], reopen_order["positionSide"]), ("BUY", "LONG"))
        self.assertNotIn("reduceOnly", close_order)
        margin = [call[2] for call in exchange.calls if call[1] == "/papi/v1/margin/order"][0]
        self.assertEqual(margin["sideEffectType"], "NO_SIDE_EFFECT")
        self.assertEqual(margin["type"], "MARKET")
        self.assertEqual(margin["side"], "BUY")

    def test_gate_blocks_the_close(self):
        exchange = _winner_long()
        exchange.rows[0]["positionAmt"] = "400"
        exchange.rows[1]["positionAmt"] = "400"
        exchange.rows[0]["unRealizedProfit"] = "20000"
        exchange.rows[1]["unRealizedProfit"] = "-20000"
        exchange.equity = "1000"
        result = run_task(_realize_task("rehedge_first"), exchange, live=True)
        self.assertEqual(result.status, "succeeded")
        self.assertFalse(any(call[0] == "POST" for call in exchange.calls))
        self.assertIn("保持对冲", result.events[-1]["decision"])

    def test_flatten_sells_bfusd_then_closes_both_legs(self):
        exchange = _winner_long()
        exchange.rows[0]["unRealizedProfit"] = "-12"
        exchange.rows[1]["unRealizedProfit"] = "-4"
        exchange.bfusd = "30"
        result = run_task(_flatten_task(), exchange, live=True)
        self.assertEqual(result.status, "succeeded")
        margin = [call[2] for call in exchange.calls if call[1] == "/papi/v1/margin/order"][0]
        self.assertEqual(margin["side"], "SELL")
        self.assertEqual(margin["sideEffectType"], "NO_SIDE_EFFECT")
        self.assertEqual(margin["quantity"], "16")
        closes = [call[2] for call in exchange.calls if call[1] == "/papi/v1/um/order"]
        self.assertEqual(
            [(item["side"], item["positionSide"]) for item in closes],
            [("SELL", "LONG"), ("BUY", "SHORT")],
        )

    def test_dry_run_writes_unsent_and_does_not_post(self):
        exchange = FakeExchange()
        result = run_task(_open_task(), exchange, live=False)
        self.assertEqual(result.status, "succeeded")
        self.assertEqual(exchange.calls, [])
        self.assertTrue(any(event["decision"] == "未发送" for event in result.events))

    def test_worker_dry_run_does_not_post(self):
        exchange = FakeExchange()
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "hedge.sqlite")
            store.create_task(kind="open", symbol="BTCUSDT", slice_qty="0.01", target_qty="0.01", live=False)
            run_once(store, exchange)
            self.assertEqual(exchange.calls, [])
            self.assertEqual(store.list_tasks(status="succeeded", limit=10)[0]["live"], 0)


def _open_task():
    return {
        "id": 7,
        "kind": "open",
        "symbol": "BTCUSDT",
        "slice_qty": "0.01",
        "target_qty": "0.01",
        "realize_mode": "rehedge_first",
        "live": 1,
        "params": {},
    }


def _realize_task(mode):
    task = _open_task()
    task["kind"] = "realize"
    task["realize_mode"] = mode
    task["params"] = {"min_move_pct": "0.2", "fee_rate": "0.0004"}
    return task


def _flatten_task():
    task = _open_task()
    task["kind"] = "flatten"
    return task


def _winner_long():
    exchange = FakeExchange()
    exchange.rows = [
        _row("LONG", "1", "100", "130", "30"),
        _row("SHORT", "1", "100", "130", "-30"),
    ]
    return exchange


def _row(side, qty, entry, mark, upnl):
    return {
        "symbol": "BTCUSDT",
        "positionSide": side,
        "positionAmt": qty,
        "entryPrice": entry,
        "markPrice": mark,
        "unRealizedProfit": upnl,
        "leverage": "5",
    }


def _qty(rows, symbol, side):
    for row in rows:
        if row["symbol"] == symbol and row["positionSide"] == side:
            return Decimal(row["positionAmt"])
    return Decimal("0")


def _set_qty(exchange, symbol, side, qty):
    for row in exchange.rows:
        if row["symbol"] == symbol and row["positionSide"] == side:
            row["positionAmt"] = format(qty, "f")
            return
    exchange.rows.append(_row(side, format(qty, "f"), exchange.mark, exchange.mark, "0"))
    exchange.rows[-1]["symbol"] = symbol
