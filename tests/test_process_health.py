import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from process_health import ProcessHealthMonitor


class FakeClock:
    def __init__(self):
        self.current = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)
        self.monotonic_value = 100.0

    def now(self):
        return self.current

    def monotonic(self):
        return self.monotonic_value

    def advance(self, seconds):
        self.current += timedelta(seconds=seconds)
        self.monotonic_value += seconds


class ProcessHealthMonitorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "paper_logs" / "process_health.json"
        self.clock = FakeClock()

    def tearDown(self):
        self.temp.cleanup()

    def _payload(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _monitor(self, run_id="run-1"):
        return ProcessHealthMonitor(
            self.path, run_id=run_id,
            heartbeat_interval_seconds=30,
            heartbeat_timeout_seconds=300,
            clock=self.clock.now,
            monotonic=self.clock.monotonic,
        )

    def test_start_heartbeat_throttling_and_graceful_stop(self):
        monitor = self._monitor()
        self.assertTrue(monitor.start())
        row = self._payload()["runs"][0]
        self.assertEqual(row["status"], "RUNNING")
        self.assertEqual(row["heartbeat_seq"], 1)
        self.assertFalse(monitor.heartbeat("FAST_LOOP"))

        self.clock.advance(30)
        self.assertTrue(monitor.heartbeat("INTRADAY_MONITOR"))
        row = self._payload()["runs"][0]
        self.assertEqual(row["heartbeat_seq"], 2)
        self.assertEqual(row["last_stage"], "INTRADAY_MONITOR")

        self.clock.advance(5)
        self.assertTrue(monitor.stop("KEYBOARD_INTERRUPT"))
        row = self._payload()["runs"][0]
        self.assertEqual(row["status"], "STOPPED")
        self.assertEqual(row["exit_reason"], "KEYBOARD_INTERRUPT")
        self.assertIsNotNone(row["finished_at_utc"])
        self.assertFalse(monitor.heartbeat("AFTER_STOP"))

    def test_unhandled_exception_is_recorded_without_swallowing_strategy_error(self):
        monitor = self._monitor()
        self.assertTrue(monitor.start())
        self.assertTrue(monitor.fail(RuntimeError("injected runtime failure")))
        row = self._payload()["runs"][0]
        self.assertEqual(row["status"], "FAILED")
        self.assertEqual(row["exit_reason"], "UNHANDLED_EXCEPTION")
        self.assertIn("injected runtime failure", row["failure"])

    def test_process_runs_are_retained_and_same_run_is_updated_in_place(self):
        first = self._monitor("run-1")
        self.assertTrue(first.start())
        self.clock.advance(30)
        self.assertTrue(first.heartbeat("LOOP"))
        self.assertTrue(first.stop())

        self.clock.advance(10)
        second = self._monitor("run-2")
        self.assertTrue(second.start())
        second.heartbeat("SECOND_RUN", force=True)
        payload = self._payload()
        self.assertEqual([row["run_id"] for row in payload["runs"]], ["run-1", "run-2"])
        self.assertEqual(payload["runs"][0]["status"], "STOPPED")
        self.assertEqual(payload["runs"][1]["heartbeat_seq"], 2)

    def test_corrupt_sidecar_is_not_overwritten_and_does_not_raise(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("not-json", encoding="utf-8")
        monitor = self._monitor()
        self.assertFalse(monitor.start())
        self.clock.advance(30)
        self.assertFalse(monitor.heartbeat("RETRY"))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "not-json")


if __name__ == "__main__":
    unittest.main()
