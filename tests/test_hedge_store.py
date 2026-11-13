import tempfile
import unittest
from pathlib import Path

from binance_trader.hedge.store import Store


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "hedge.sqlite")

    def tearDown(self):
        self.dir.cleanup()

    def test_claim_allows_only_one_running_task(self):
        first = self.store.create_task(kind="open", symbol="BTCUSDT", slice_qty="0.01", target_qty="0.02")
        second = self.store.create_task(kind="flatten", symbol="BTCUSDT")
        claimed = self.store.claim()
        again = self.store.claim()
        self.assertEqual(claimed["id"], first["id"])
        self.assertEqual(again["id"], first["id"])
        self.assertEqual(self.store.get(second["id"])["status"], "queued")
        running = self.store.list_tasks(status="running", limit=10)
        self.assertEqual(len(running), 1)

    def test_finish_only_from_running(self):
        task = self.store.create_task(kind="flatten", symbol="BTCUSDT")
        with self.assertRaises(ValueError):
            self.store.finish(task["id"], "succeeded", "")
        self.store.claim()
        self.store.finish(task["id"], "failed", "闸门未过")
        self.assertEqual(self.store.get(task["id"])["status"], "failed")
        self.assertEqual(self.store.get(task["id"])["last_error"], "闸门未过")

    def test_events_are_read_by_task_id(self):
        task = self.store.create_task(kind="open", symbol="BTCUSDT", slice_qty="0.01", target_qty="0.01")
        other = self.store.create_task(kind="open", symbol="ETHUSDT", slice_qty="0.01", target_qty="0.01")
        self.store.add_event(task["id"], state="FLAT", decision="未发送", detail={"quantity": "0.01"})
        self.store.add_event(other["id"], state="FLAT", decision="其他", detail={})
        events = self.store.events(task["id"], limit=20)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["decision"], "未发送")
        self.assertEqual(events[0]["detail"]["quantity"], "0.01")
        self.assertNotIn("api", str(events[0]).lower())
