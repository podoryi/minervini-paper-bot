import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from broker_api import BrokerPersistenceError, MockUSBroker
from startup_guard import StartupStateError, acquire_instance_lock, verify_startup_state


class PaperPersistenceSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous_cwd = os.getcwd()
        os.chdir(self.temp.name)
        Path("paper_logs").mkdir()
        self.broker = MockUSBroker(initial_cash=1000.0, slippage_pct=0.0)

    def tearDown(self):
        os.chdir(self.previous_cwd)
        self.temp.cleanup()

    def _state(self):
        return json.loads(Path("paper_logs/paper_state.json").read_text(encoding="utf-8"))

    def _trades(self):
        with Path("paper_logs/paper_trades.csv").open(
            "r", encoding="utf-8-sig", newline=""
        ) as handle:
            return list(csv.DictReader(handle))

    def _position(self):
        return SimpleNamespace(
            shares=2.0, avg_price=10.0, pivot_price=9.8, stop_price=9.4,
            entry_date=datetime.now(timezone.utc), days_held=0, tranche=1,
            highest_price=10.0, partial_sold=False, is_legacy_v41=False,
            be_armed=False, eight_week_hold=False, last_counted_date="",
        )

    def test_deferred_fill_commits_only_after_strategy_position_is_ready(self):
        self.broker.update_price("ABC", 10.0)
        old_state = self._state()
        price = self.broker.buy_market(
            "ABC", 2.0, reason="ENTRY", price=10.0, defer_state_save=True
        )
        self.assertEqual(price, 10.0)
        self.assertTrue(self.broker._state_commit_pending)
        self.assertEqual(self._state(), old_state)
        self.assertEqual(len(self._trades()), 1)
        with self.assertRaises(StartupStateError):
            verify_startup_state()

        engine = SimpleNamespace(positions={"ABC": self._position()})
        self.broker.save_engine_positions(engine)
        self.assertFalse(self.broker._state_commit_pending)
        saved = self._state()["holdings"]["ABC"]
        self.assertEqual(saved["pivot_price"], 9.8)
        self.assertEqual(saved["stop_price"], 9.4)
        self.assertEqual(saved["shares"], 2.0)
        self.assertEqual(verify_startup_state()["status"], "PASS")

    def test_price_snapshot_is_saved_even_when_strategy_holdings_are_unchanged(self):
        self.broker.update_price("SPY", 500.0)
        engine = SimpleNamespace(positions={})
        self.assertTrue(self.broker.save_engine_positions(engine))
        state = self._state()
        self.assertEqual(state["last_prices"]["SPY"], 500.0)
        self.assertFalse(self.broker.save_engine_positions(engine))

    def test_trade_append_failure_is_fatal_and_marks_commit_uncertain(self):
        self.broker.update_price("ABC", 10.0)

        def fail_append(_row):
            raise OSError("injected append failure")

        self.broker._append_trade_row = fail_append
        with self.assertRaises(BrokerPersistenceError):
            self.broker.buy_market("ABC", 2.0, price=10.0)
        self.assertTrue(self.broker._state_commit_pending)
        self.assertEqual(self._trades(), [])

    def test_state_save_failure_after_csv_append_blocks_next_start(self):
        self.broker.update_price("ABC", 10.0)

        def fail_save():
            raise BrokerPersistenceError("injected replace failure")

        self.broker._save_state = fail_save
        with self.assertRaises(BrokerPersistenceError):
            self.broker.buy_market("ABC", 2.0, price=10.0)
        self.assertEqual(len(self._trades()), 1)
        with self.assertRaises(StartupStateError):
            verify_startup_state()

    def test_startup_gate_rejects_invalid_strategy_stop(self):
        self.broker.buy_market("ABC", 2.0, price=10.0)
        engine = SimpleNamespace(positions={"ABC": self._position()})
        self.broker.save_engine_positions(engine)
        state = self._state()
        state["holdings"]["ABC"]["stop_price"] = 0
        Path("paper_logs/paper_state.json").write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(StartupStateError):
            verify_startup_state()

    def test_startup_gate_checks_notional_with_display_rounding_tolerance(self):
        self.broker.buy_market("ABC", 50.0, price=10.1234)
        self.assertEqual(verify_startup_state()["status"], "PASS")

        rows = self._trades()
        rows[0]["amount_usd"] = "510.00"
        rows[0]["cash_after_usd"] = "490.00"
        with Path("paper_logs/paper_trades.csv").open(
            "w", encoding="utf-8-sig", newline=""
        ) as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerow(rows[0])

        state = self._state()
        state["cash"] = 490.0
        Path("paper_logs/paper_state.json").write_text(
            json.dumps(state), encoding="utf-8"
        )
        with self.assertRaises(StartupStateError):
            verify_startup_state()

    def test_startup_gate_rejects_string_encoded_strategy_boolean(self):
        self.broker.buy_market("ABC", 2.0, price=10.0)
        state = self._state()
        state["holdings"]["ABC"]["be_armed"] = "false"
        Path("paper_logs/paper_state.json").write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(StartupStateError):
            verify_startup_state()

    def test_startup_gate_rejects_non_finite_mark_price(self):
        self.broker.buy_market("ABC", 2.0, price=10.0)
        state = self._state()
        state["last_prices"] = {"ABC": float("nan")}
        Path("paper_logs/paper_state.json").write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(StartupStateError):
            verify_startup_state()

    def _run_child(self, code):
        root = str(Path(__file__).resolve().parents[1])
        env = os.environ.copy()
        env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run(
            [sys.executable, "-c", code], cwd=self.temp.name, env=env,
            capture_output=True, text=True, timeout=15, check=False,
        )

    def test_os_exit_before_csv_append_leaves_previous_state_valid(self):
        code = """
import os
from broker_api import MockUSBroker
b = MockUSBroker(initial_cash=1000.0, slippage_pct=0.0)
b.update_price('ABC', 10.0)
b._append_trade_row = lambda row: os._exit(41)
b.buy_market('ABC', 2.0, price=10.0)
"""
        result = self._run_child(code)
        self.assertEqual(result.returncode, 41)
        self.assertEqual(verify_startup_state()["status"], "PASS")
        self.assertEqual(self._trades(), [])
        self.assertEqual(self._state()["cash"], 1000.0)

    def test_os_exit_after_csv_append_before_state_commit_blocks_restart(self):
        code = """
import os
from broker_api import MockUSBroker
b = MockUSBroker(initial_cash=1000.0, slippage_pct=0.0)
b.update_price('ABC', 10.0)
append = b._append_trade_row
def append_then_exit(row):
    append(row)
    os._exit(42)
b._append_trade_row = append_then_exit
b.buy_market('ABC', 2.0, price=10.0)
"""
        result = self._run_child(code)
        self.assertEqual(result.returncode, 42)
        self.assertEqual(len(self._trades()), 1)
        with self.assertRaises(StartupStateError):
            verify_startup_state()

    def test_process_lock_rejects_second_process(self):
        held = acquire_instance_lock("paper_logs/bot.lock")
        code = """
from startup_guard import acquire_instance_lock
try:
    acquire_instance_lock('paper_logs/bot.lock')
except RuntimeError:
    raise SystemExit(7)
raise SystemExit(0)
"""
        result = self._run_child(code)
        self.assertEqual(result.returncode, 7)
        held.close()


if __name__ == "__main__":
    unittest.main()
