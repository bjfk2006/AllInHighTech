import re
import unittest
from datetime import datetime
from pathlib import Path

from binance_trader.scheduler import State, client_order_id, cron_matches, is_due, load_jobs, tick
from binance_trader.scheduler import Job


ROOT = Path(__file__).resolve().parents[1]
CLIENT_ID = re.compile(r"^[\.A-Z:/a-z0-9_-]{1,36}$")


def _um_job(**overrides):
    data = dict(
        id="daily-btc-um",
        market="um",
        enabled=True,
        schedule="5 8 * * *",
        once_at=None,
        symbol="BTCUSDT",
        side="BUY",
        order_type="MARKET",
        quantity="0.001",
        position_side="BOTH",
    )
    data.update(overrides)
    return Job(**data)


class SchedulerTests(unittest.TestCase):
    def test_client_order_id_fits_exchange_rule(self):
        when = datetime(2026, 11, 9, 8, 5)
        cid = client_order_id("um", "daily-btc-um", when)
        self.assertEqual(cid, "u-daily-btc-um-202611090805")
        self.assertLessEqual(len(cid), 36)
        self.assertIsNotNone(CLIENT_ID.fullmatch(cid))
        long_id = client_order_id("spot", "x" * 40, when)
        self.assertLessEqual(len(long_id), 36)
        self.assertTrue(long_id.startswith("s-"))

    def test_cron_matches_only_the_scheduled_minute(self):
        self.assertTrue(cron_matches("0 8 * * *", datetime(2026, 11, 9, 8, 0, 30)))
        self.assertFalse(cron_matches("0 8 * * *", datetime(2026, 11, 9, 8, 1)))
        self.assertTrue(cron_matches("5 8 * * *", datetime(2026, 11, 9, 8, 5)))

    def test_same_trigger_submits_once_and_survives_restart(self):
        calls = []

        def executor(job, cid, live):
            calls.append((cid, live))
            return {"orderId": 1}

        path = Path(self.id().replace(".", "_") + "-state.json")
        state = State(ROOT / "data" / path.name)
        now = datetime(2026, 11, 9, 8, 5, 10)
        job = _um_job()
        try:
            tick([job], now, False, state, executor)
            tick([job], now.replace(second=40), False, state, executor)
            restarted = State(state.path)
            tick([job], now, False, restarted, executor)
        finally:
            if state.path.exists():
                state.path.unlink()
        self.assertEqual(calls, [("u-daily-btc-um-202611090805", False)])

    def test_late_once_at_is_not_backfilled(self):
        calls = []
        job = _um_job(schedule=None, once_at=datetime(2026, 11, 9, 8, 0))
        state = State(ROOT / "data" / "late-once.json")
        try:
            tick([job], datetime(2026, 11, 9, 8, 5), False, state, lambda *args: calls.append(args))
            self.assertEqual(calls, [])
            self.assertTrue(state.has("missed-u-daily-btc-um-202611090800"))
        finally:
            if state.path.exists():
                state.path.unlink()

    def test_once_at_fires_in_its_minute(self):
        job = _um_job(schedule=None, once_at=datetime(2026, 11, 9, 8, 0))
        self.assertTrue(is_due(job, datetime(2026, 11, 9, 8, 0, 12)))
        self.assertFalse(is_due(job, datetime(2026, 11, 9, 8, 1)))

    def test_failed_order_is_not_retried_in_the_same_minute(self):
        from binance_trader.client import BinanceAPIError

        calls = {"n": 0}

        def executor(job, cid, live):
            calls["n"] += 1
            raise BinanceAPIError("-2010 insufficient balance", code=-2010)

        state = State(ROOT / "data" / "failed-order.json")
        now = datetime(2026, 11, 9, 8, 5, 10)
        try:
            tick([_um_job()], now, False, state, executor)
            tick([_um_job()], now.replace(second=20), False, state, executor)
        finally:
            if state.path.exists():
                state.path.unlink()
        self.assertEqual(calls["n"], 1)

    def test_example_file_and_leverage_rejection(self):
        jobs = load_jobs(ROOT / "config" / "jobs.example.yaml")
        self.assertEqual([job.market for job in jobs], ["spot", "um"])
        text = "jobs:\n  - id: bad\n    market: um\n    schedule: '0 8 * * *'\n    symbol: BTCUSDT\n    side: BUY\n    type: MARKET\n    quantity: '0.001'\n    leverage: 20\n"
        path = ROOT / "data" / "bad-job.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        try:
            with self.assertRaises(ValueError):
                load_jobs(path)
        finally:
            path.unlink()


if __name__ == "__main__":
    unittest.main()
