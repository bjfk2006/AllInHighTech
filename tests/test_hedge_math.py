import unittest
from decimal import Decimal

from binance_trader.hedge.math import (
    buy_quote,
    eligibility,
    shock_uni_mmr,
    summarize_positions,
    validate_open_qty,
)


class ShockTests(unittest.TestCase):
    def test_screenshot_size_fails_two_percent_gate(self):
        ratio = shock_uni_mmr(
            equity="1000",
            loser_notional="48000",
            shock_pct="0.02",
            mm_rate="0.004",
        )
        self.assertLess(ratio, Decimal("1.5"))

    def test_small_hedge_passes_two_percent_gate(self):
        ratio = shock_uni_mmr(
            equity="95",
            loser_notional="3036",
            shock_pct="0.02",
            mm_rate="0.004",
        )
        self.assertGreaterEqual(ratio, Decimal("1.5"))


class BuyTests(unittest.TestCase):
    def test_five_times_equity_caps_the_buy(self):
        amount = buy_quote(
            realized="605",
            fee="0",
            equity="93",
            existing="0",
            multiple="5",
            mm="29",
            kill="1.5",
            shock_pct="0.03",
            cvr="1",
        )
        self.assertEqual(amount, Decimal("465.00"))

    def test_amount_under_five_is_skipped(self):
        amount = buy_quote(
            realized="4",
            fee="0",
            equity="100",
            existing="0",
            multiple="5",
            mm="1",
            kill="1.5",
            shock_pct="0.03",
            cvr="1",
        )
        self.assertEqual(amount, Decimal("0"))


class QuantityTests(unittest.TestCase):
    def test_target_must_be_a_multiple_of_the_slice(self):
        with self.assertRaises(ValueError):
            validate_open_qty("0.1", "0.03")

    def test_slice_must_fit_the_exchange_step(self):
        validate_open_qty("0.1", "0.01", step="0.001")
        with self.assertRaises(ValueError):
            validate_open_qty("0.1", "0.015", step="0.01")


class PositionSummaryTests(unittest.TestCase):
    def test_equal_legs_are_marked_balanced(self):
        summary = summarize_positions(
            [
                _row("BTCUSDT", "LONG", "0.3", "80000", "75400", "2000.79"),
                _row("BTCUSDT", "SHORT", "0.3", "81200", "75400", "-2001.53"),
                _row("ETHUSDT", "LONG", "1", "2000", "2100", "100"),
                _row("ETHUSDT", "SHORT", "1.1", "2000", "2100", "-110"),
            ]
        )
        btc = summary["contracts"][0]
        eth = summary["contracts"][1]
        self.assertTrue(btc["balanced"])
        self.assertEqual(btc["label"], "两腿已平")
        self.assertEqual(btc["net_qty"], "0")
        self.assertFalse(eth["balanced"])
        usdt = summary["quotes"][0]
        self.assertEqual(usdt["quote"], "USDT")
        self.assertEqual(summary["balanced_count"], 1)
        self.assertEqual(summary["contract_count"], 2)


class EligibilityTests(unittest.TestCase):
    def test_unknown_when_the_read_failed(self):
        ok, reason = eligibility(None, None, "网络错误")
        self.assertIsNone(ok)
        self.assertIn("网络错误", reason)

    def test_refuse_one_way_or_abnormal_status(self):
        self.assertFalse(eligibility(False, "NORMAL", "")[0])
        self.assertFalse(eligibility(True, "REDUCE_ONLY", "")[0])
        self.assertTrue(eligibility(True, "NORMAL", "")[0])


def _row(symbol, side, qty, entry, mark, upnl):
    return {
        "symbol": symbol,
        "positionSide": side,
        "positionAmt": qty,
        "entryPrice": entry,
        "markPrice": mark,
        "unRealizedProfit": upnl,
        "leverage": "100",
    }
