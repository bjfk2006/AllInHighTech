import unittest

from binance_trader.client import BinanceAPIError
from binance_trader.spot import SpotAPI, build_spot_order
from binance_trader.um import UmAPI, build_um_order, validate_leverage, validate_margin_type


class SpotOrderTests(unittest.TestCase):
    def test_limit_requires_price_quantity_and_time_in_force(self):
        with self.assertRaises(ValueError):
            build_spot_order(symbol="BTCUSDT", side="BUY", order_type="LIMIT", quantity="0.001", time_in_force="GTC")

    def test_market_rejects_both_quantity_and_quote(self):
        with self.assertRaises(ValueError):
            build_spot_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity="0.001", quote_order_qty="10")

    def test_market_requires_one_amount(self):
        with self.assertRaises(ValueError):
            build_spot_order(symbol="BTCUSDT", side="BUY", order_type="MARKET")

    def test_market_quote_order(self):
        params = build_spot_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quote_order_qty="10")
        self.assertEqual(params["quoteOrderQty"], "10")
        self.assertNotIn("quantity", params)

    def test_default_order_path_is_test(self):
        captured = {}

        class Client:
            def request(self, method, path, params=None, signed=False):
                captured["path"] = path
                return {}

        SpotAPI(Client()).new_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity="0.001", live=False)
        self.assertEqual(captured["path"], "/api/v3/order/test")


class UmOrderTests(unittest.TestCase):
    def test_market_rejects_quote_order_qty(self):
        with self.assertRaises(ValueError):
            build_um_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quote_order_qty="10")

    def test_limit_requires_time_in_force(self):
        with self.assertRaises(ValueError):
            build_um_order(symbol="BTCUSDT", side="BUY", order_type="LIMIT", quantity="0.001", price="50000")

    def test_hedge_rejects_reduce_only(self):
        with self.assertRaises(ValueError):
            build_um_order(
                symbol="BTCUSDT",
                side="SELL",
                order_type="MARKET",
                quantity="0.001",
                position_side="LONG",
                reduce_only=True,
            )

    def test_one_way_market_can_omit_position_side(self):
        params = build_um_order(symbol="BTCUSDT", side="BUY", order_type="MARKET", quantity="0.001")
        self.assertNotIn("positionSide", params)
        self.assertEqual(params["quantity"], "0.001")

    def test_live_flag_selects_real_order_path(self):
        captured = {}

        class Client:
            def request(self, method, path, params=None, signed=False):
                captured["path"] = path
                captured["signed"] = signed
                return {}

        UmAPI(Client()).new_order(
            symbol="BTCUSDT",
            side="BUY",
            order_type="LIMIT",
            quantity="0.001",
            price="50000",
            time_in_force="GTC",
            position_side="BOTH",
            live=True,
        )
        self.assertEqual(captured["path"], "/papi/v1/um/order")
        self.assertTrue(captured["signed"])

    def test_without_live_does_not_send(self):
        class Client:
            def request(self, method, path, params=None, signed=False):
                raise AssertionError("should not send")

        with self.assertRaises(BinanceAPIError):
            UmAPI(Client()).new_order(
                symbol="BTCUSDT",
                side="BUY",
                order_type="MARKET",
                quantity="0.001",
                live=False,
            )

    def test_leverage_range(self):
        self.assertEqual(validate_leverage(5), 5)
        with self.assertRaises(ValueError):
            validate_leverage(0)
        with self.assertRaises(ValueError):
            validate_leverage(126)
        self.assertEqual(validate_margin_type("isolated"), "ISOLATED")
        with self.assertRaises(ValueError):
            validate_margin_type("CROSS")


if __name__ == "__main__":
    unittest.main()
