import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from host_ops import disk_monitor as dm

GB = dm.GB
DAY1 = datetime(2026, 12, 16, 10, 0, tzinfo=dm.TAIPEI)


class Harness:
    def __init__(self, test):
        folder = tempfile.mkdtemp()
        test.addCleanup(__import__("shutil").rmtree, folder, True)
        self.state_path = os.path.join(folder, "sub", "state.json")
        self.sent, self.send_ok, self.free_gb, self.now = [], True, 100, DAY1

    def run(self, **kwargs):
        def sender(text):
            self.sent.append(text)
            return self.send_ok

        return dm.run_check(
            "C:\\",
            self.state_path,
            now_fn=lambda: self.now,
            disk_fn=lambda path: SimpleNamespace(free=int(self.free_gb * GB)),
            sender=sender,
            **kwargs,
        )

    def state(self):
        with open(self.state_path, encoding="utf-8") as handle:
            return json.load(handle)


class DiskMonitorTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)

    def test_classify_thresholds(self):
        self.assertEqual(dm.classify(20 * GB), "ok")
        self.assertEqual(dm.classify(20 * GB - 1), "warning")
        self.assertEqual(dm.classify(10 * GB), "warning")
        self.assertEqual(dm.classify(10 * GB - 1), "critical")

    def test_ok_sends_nothing(self):
        self.assertEqual(self.h.run(), "none")
        self.assertEqual(self.h.sent, [])

    def test_first_abnormal_notifies_then_same_day_is_quiet(self):
        self.h.free_gb = 15
        self.assertEqual(self.h.run(), "alert")
        self.assertIn("WARNING", self.h.sent[0])
        self.assertIn("15.0 GB", self.h.sent[0])
        self.h.now += timedelta(minutes=10)
        self.assertEqual(self.h.run(), "none")
        self.assertEqual(len(self.h.sent), 1)

    def test_escalation_notifies_immediately(self):
        self.h.free_gb = 15
        self.h.run()
        self.h.free_gb = 5
        self.assertEqual(self.h.run(), "alert")
        self.assertIn("CRITICAL", self.h.sent[1])
        self.assertEqual(self.h.state()["level"], "critical")

    def test_downgrade_is_silent_but_updates_state(self):
        self.h.free_gb = 5
        self.h.run()
        self.h.free_gb = 15
        self.assertEqual(self.h.run(), "none")
        self.assertEqual(len(self.h.sent), 1)
        self.assertEqual(self.h.state()["level"], "warning")

    def test_daily_reminder_on_next_local_day(self):
        self.h.free_gb = 15
        self.h.run()
        self.h.now = datetime(2026, 12, 16, 23, 50, tzinfo=dm.TAIPEI)
        self.assertEqual(self.h.run(), "none")
        self.h.now = datetime(2026, 12, 17, 0, 5, tzinfo=dm.TAIPEI)
        self.assertEqual(self.h.run(), "reminder")
        self.assertIn("reminder", self.h.sent[1])
        self.assertEqual(self.h.run(), "none")

    def test_recovery_notifies_once(self):
        self.h.free_gb = 15
        self.h.run()
        self.h.free_gb = 50
        self.assertEqual(self.h.run(), "recovery")
        self.assertIn("recovered", self.h.sent[1])
        self.assertEqual(self.h.run(), "none")
        self.assertEqual(len(self.h.sent), 2)

    def test_failed_send_is_retried_and_not_marked(self):
        self.h.free_gb = 15
        self.h.send_ok = False
        self.assertEqual(self.h.run(), "send_failed")
        self.assertFalse(os.path.exists(self.h.state_path))
        self.h.send_ok = True
        self.assertEqual(self.h.run(), "alert")
        self.assertEqual(len(self.h.sent), 2)

    def test_failed_recovery_send_is_retried(self):
        self.h.free_gb = 15
        self.h.run()
        self.h.free_gb = 50
        self.h.send_ok = False
        self.assertEqual(self.h.run(), "send_failed")
        self.assertEqual(self.h.state()["level"], "warning")
        self.h.send_ok = True
        self.assertEqual(self.h.run(), "recovery")

    def test_dry_run_neither_sends_nor_writes(self):
        self.h.free_gb = 5
        self.assertEqual(self.h.run(dry_run=True), "alert")
        self.assertEqual(self.h.sent, [])
        self.assertFalse(os.path.exists(self.h.state_path))

    def test_corrupt_state_defaults_to_ok(self):
        os.makedirs(os.path.dirname(self.h.state_path))
        with open(self.h.state_path, "w") as handle:
            handle.write("{broken")
        self.h.free_gb = 15
        self.assertEqual(self.h.run(), "alert")

    def test_downgrade_on_new_day_is_silent_then_reminds_later(self):
        self.h.free_gb = 5
        self.h.run()
        self.h.now = datetime(2026, 12, 17, 9, 0, tzinfo=dm.TAIPEI)
        self.h.free_gb = 15
        self.assertEqual(self.h.run(), "none")
        self.assertEqual(len(self.h.sent), 1)
        self.assertEqual(self.h.state(), {"level": "warning", "last_notified": "2026-12-16"})
        self.h.now += timedelta(minutes=10)
        self.assertEqual(self.h.run(), "reminder")
        self.assertEqual(len(self.h.sent), 2)

    def test_wrong_typed_state_defaults_to_ok(self):
        os.makedirs(os.path.dirname(self.h.state_path))
        self.h.free_gb = 15
        for content in ('{"level": []}', '{"level": 5}', '{"level": {}}', '[1]', '{"level": "warning", "last_notified": 3}'):
            with open(self.h.state_path, "w") as handle:
                handle.write(content)
            self.assertEqual(dm.load_state(self.h.state_path), {"level": "ok", "last_notified": None}, content)
            self.assertEqual(self.h.run(), "alert", content)

    def test_message_has_no_secret_fields(self):
        self.h.free_gb = 5
        self.h.run()
        text = self.h.sent[0]
        for expected in ("Host:", "Disk: C:\\", "Thresholds", "Asia/Taipei"):
            self.assertIn(expected, text)


if __name__ == "__main__":
    unittest.main()
