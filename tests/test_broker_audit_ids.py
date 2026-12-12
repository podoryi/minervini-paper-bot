import csv
import os
import tempfile
import unittest
from pathlib import Path

from broker_api import MockUSBroker


class PaperBrokerAuditIdTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous_cwd = os.getcwd()
        os.chdir(self.temp.name)
        Path("paper_logs").mkdir()

    def tearDown(self):
        os.chdir(self.previous_cwd)
        self.temp.cleanup()

    def read_trades(self):
        path = Path("paper_logs/paper_trades.csv")
        with path.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            return list(reader.fieldnames or []), list(reader)

    def test_new_trade_csv_persists_ids_for_buy_and_sell(self):
        broker = MockUSBroker(initial_cash=1000.0, slippage_pct=0.0)
        broker.update_price("ABC", 10.0)

        buy_price = broker.buy_market(
            "ABC", 2.0, reason="PIVOT_TRIAL_VCP",
            decision_id="decision-buy", client_order_id="order-buy",
            fill_id="fill-buy", run_id="run-buy", scan_id="scan-buy",
        )
        sell_price = broker.sell_market(
            "ABC", 1.0, reason="STOP_LOSS",
            decision_id="decision-sell", client_order_id="order-sell",
            fill_id="fill-sell", run_id="run-sell", scan_id="scan-sell",
        )

        headers, rows = self.read_trades()
        self.assertIn("decision_id", headers)
        self.assertIn("client_order_id", headers)
        self.assertIn("fill_id", headers)
        self.assertIn("run_id", headers)
        self.assertIn("scan_id", headers)
        self.assertEqual(buy_price, 10.0)
        self.assertEqual(sell_price, 10.0)
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            (rows[0]["decision_id"], rows[0]["client_order_id"], rows[0]["fill_id"], rows[0]["run_id"], rows[0]["scan_id"]),
            ("decision-buy", "order-buy", "fill-buy", "run-buy", "scan-buy"),
        )
        self.assertEqual(
            (rows[1]["decision_id"], rows[1]["client_order_id"], rows[1]["fill_id"], rows[1]["run_id"], rows[1]["scan_id"]),
            ("decision-sell", "order-sell", "fill-sell", "run-sell", "scan-sell"),
        )

    def test_legacy_csv_is_migrated_without_losing_old_rows(self):
        path = Path("paper_logs/paper_trades.csv")
        legacy_headers = [
            "kst_time", "et_time", "action", "ticker", "shares",
            "fill_price_usd", "amount_usd", "pnl_usd", "pnl_pct",
            "cash_after_usd", "total_equity_usd", "reason", "legacy_tag",
        ]
        with path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(legacy_headers)
            writer.writerow([
                "2026-12-01 10:00:00", "2026-12-01 20:00:00",
                "BUY", "OLD", "1.25", "40.00", "50.00", "0", "0",
                "950.00", "1000.00", "PIVOT_TRIAL_OLD", "keep-me",
            ])

        broker = MockUSBroker(initial_cash=1000.0, slippage_pct=0.0)
        headers, rows = self.read_trades()
        self.assertEqual(headers[:len(legacy_headers)], legacy_headers)
        self.assertTrue({"decision_id", "client_order_id", "fill_id"}.issubset(headers))
        self.assertIn("scan_id", headers)
        self.assertIn("run_id", headers)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ticker"], "OLD")
        self.assertEqual(rows[0]["shares"], "1.25")
        self.assertEqual(rows[0]["legacy_tag"], "keep-me")
        self.assertEqual(rows[0]["decision_id"], "")
        self.assertEqual(rows[0]["fill_id"], "")

        broker.update_price("NEW", 5.0)
        broker.buy_market(
            "NEW", 2.0, reason="PIVOT_TRIAL_NEW",
            decision_id="d-new", client_order_id="o-new", fill_id="f-new",
            run_id="run-new", scan_id="scan-new",
        )
        headers_after, rows_after = self.read_trades()
        self.assertEqual(headers_after, headers)
        self.assertEqual(len(rows_after), 2)
        self.assertEqual(rows_after[0]["ticker"], "OLD")
        self.assertEqual(rows_after[1]["fill_id"], "f-new")
        self.assertEqual(rows_after[1]["scan_id"], "scan-new")
        self.assertEqual(rows_after[1]["run_id"], "run-new")
        self.assertEqual(rows_after[1]["legacy_tag"], "")
        self.assertFalse(list(Path("paper_logs").glob(".paper_trades_audit_*.tmp")))


if __name__ == "__main__":
    unittest.main()
