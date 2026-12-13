import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from broker_api import MockUSBroker
from paper_health_check import build_health_report
from process_health import ProcessHealthMonitor


class FakeClock:
    def __init__(self):
        self.current = datetime(2026, 12, 13, 10, 0, tzinfo=timezone.utc)
        self.monotonic_value = 0.0

    def now(self):
        return self.current

    def monotonic(self):
        return self.monotonic_value

    def advance(self, seconds):
        self.current += timedelta(seconds=seconds)
        self.monotonic_value += seconds


class PaperHealthCheckTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous_cwd = Path.cwd()
        import os
        os.chdir(self.temp.name)
        Path("paper_logs").mkdir()
        self.clock = FakeClock()
        self.broker = MockUSBroker(initial_cash=1000.0, slippage_pct=0.0)
        self.broker.update_price("ABC", 10.0)
        self.broker.buy_market("ABC", 2.0, price=10.0)

    def tearDown(self):
        import os
        os.chdir(self.previous_cwd)
        self.temp.cleanup()

    def _monitor(self, run_id="preflight-run"):
        return ProcessHealthMonitor(
            path="paper_logs/process_health.json",
            run_id=run_id,
            heartbeat_interval_seconds=30,
            heartbeat_timeout_seconds=300,
            clock=self.clock.now,
            monotonic=self.clock.monotonic,
        )

    def _report(self, timeout=300):
        return build_health_report(
            heartbeat_timeout_seconds=timeout,
            now_utc=self.clock.now(),
        )

    def test_fresh_running_process_and_account_are_healthy(self):
        monitor = self._monitor()
        self.assertTrue(monitor.start())
        self.clock.advance(60)
        report = self._report()
        self.assertEqual(report["status"], "HEALTHY_RUNNING")
        self.assertEqual(report["account"]["status"], "PASS")
        self.assertEqual(report["process"]["status"], "RUNNING")
        self.assertTrue(report["claims"]["read_only"])

    def test_stale_running_process_is_reported_with_nonzero_exit_code(self):
        monitor = self._monitor()
        self.assertTrue(monitor.start())
        self.clock.advance(360)
        report = self._report()
        self.assertEqual(report["status"], "PROCESS_HEALTH_FAIL")
        self.assertEqual(report["process"]["status"], "STALE_HEARTBEAT")
        self.assertEqual(report["exit_code"], 2)

    def test_graceful_stop_is_not_reported_as_stale(self):
        monitor = self._monitor()
        self.assertTrue(monitor.start())
        self.clock.advance(7200)
        self.assertTrue(monitor.stop("KEYBOARD_INTERRUPT"))
        report = self._report()
        self.assertEqual(report["status"], "HEALTHY_STOPPED")
        self.assertEqual(report["process"]["status"], "STOPPED")
        self.assertEqual(report["exit_code"], 0)

    def test_failed_process_exit_is_reported(self):
        monitor = self._monitor()
        self.assertTrue(monitor.start())
        self.assertTrue(monitor.fail(RuntimeError("synthetic failure")))
        report = self._report()
        self.assertEqual(report["status"], "PROCESS_HEALTH_FAIL")
        self.assertEqual(report["process"]["status"], "FAILED")
        self.assertIn("synthetic failure", report["process"]["failure"])

    def test_account_ledger_mismatch_is_reported_without_repair(self):
        state_path = Path("paper_logs/paper_state.json")
        before = state_path.read_bytes()
        state = json.loads(before)
        state["cash"] = 999.0
        state_path.write_text(json.dumps(state), encoding="utf-8")
        corrupted = state_path.read_bytes()

        self._monitor().start()
        report = self._report()
        self.assertEqual(report["status"], "ACCOUNT_STATE_FAIL")
        self.assertEqual(report["account"]["status"], "FAIL")
        self.assertEqual(state_path.read_bytes(), corrupted)
        self.assertNotEqual(before, corrupted)

    def test_missing_process_health_is_not_assumed_healthy(self):
        report = self._report()
        self.assertEqual(report["status"], "PROCESS_HEALTH_NOT_AVAILABLE")
        self.assertEqual(report["process"]["status"], "NOT_AVAILABLE")
        self.assertEqual(report["exit_code"], 3)

    def test_custom_timeout_can_allow_a_longer_heartbeat_window(self):
        monitor = self._monitor()
        self.assertTrue(monitor.start())
        self.clock.advance(420)
        report = self._report(timeout=600)
        self.assertEqual(report["status"], "HEALTHY_RUNNING")
        self.assertEqual(report["process"]["status"], "RUNNING")

    def test_corrupt_health_sidecar_is_reported(self):
        Path("paper_logs/process_health.json").write_text("{broken", encoding="utf-8")
        report = self._report()
        self.assertEqual(report["status"], "PROCESS_HEALTH_FAIL")
        self.assertEqual(report["process"]["status"], "INVALID_PROCESS_HEALTH")


if __name__ == "__main__":
    unittest.main()
