import csv
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from decision_audit import DecisionAuditLogger, FIELDS


class DecisionAuditLoggerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "paper_logs" / "decision_audit.csv"
        self.logger = DecisionAuditLogger(self.path, run_id="test-run")

    def tearDown(self):
        self.temp.cleanup()

    def rows(self):
        with self.path.open("r", newline="", encoding="utf-8-sig") as handle:
            return list(csv.DictReader(handle))

    def test_writes_header_and_event_context(self):
        now = datetime(2026, 12, 12, 9, 30, tzinfo=ZoneInfo("America/New_York"))
        written = self.logger.record(
            stage="ENTRY_TRIGGER",
            event="BREAKOUT_TRIGGERED",
            outcome="TRIGGERED",
            ticker="abc",
            reason_code="PRICE_AND_VOLUME_BREAKOUT_PASSED",
            current_price=20.5,
            pivot_price=20.0,
            projected_volume=1000,
            volume_sma50=500,
            run_id_extra="kept-in-extra-json",
            now=now,
        )
        self.assertTrue(written)
        with self.path.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            self.assertEqual(reader.fieldnames, FIELDS)
            rows = list(reader)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ticker"], "ABC")
        self.assertEqual(rows[0]["schema_version"], "1.1")
        self.assertEqual(rows[0]["market_regime"], "")
        self.assertEqual(rows[0]["current_price"], "20.5")
        self.assertEqual(rows[0]["run_id"], "test-run")
        self.assertIn("run_id_extra", rows[0]["extra_json"])
        self.assertIn("2026-12-12T23:30:00", rows[0]["event_time_kst"])

    def test_deduplicates_repeated_same_reason_but_keeps_new_reason(self):
        now = datetime(2026, 12, 12, 10, 0, tzinfo=ZoneInfo("America/New_York"))
        common = {
            "stage": "ENTRY_TRIGGER",
            "event": "ENTRY_NOT_TRIGGERED",
            "outcome": "NOT_TRIGGERED",
            "ticker": "ABC",
            "now": now,
        }
        self.assertTrue(self.logger.record(
            **common, reason_code="PRICE_NOT_ABOVE_PIVOT",
            dedupe_key=("PRICE_NOT_ABOVE_PIVOT",),
        ))
        self.assertFalse(self.logger.record(
            **common, reason_code="PRICE_NOT_ABOVE_PIVOT",
            dedupe_key=("PRICE_NOT_ABOVE_PIVOT",),
        ))
        self.assertTrue(self.logger.record(
            **common, reason_code="BREAKOUT_VOLUME_BELOW_THRESHOLD",
            dedupe_key=("BREAKOUT_VOLUME_BELOW_THRESHOLD",),
        ))
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(
            {row["reason_code"] for row in rows},
            {"PRICE_NOT_ABOVE_PIVOT", "BREAKOUT_VOLUME_BELOW_THRESHOLD"},
        )

    def test_scan_rows_preserve_stage_outcome_and_extra_metrics(self):
        written = self.logger.record_scan_rows(
            [{
                "ticker": "XYZ",
                "stage": "SCREEN_RS",
                "event": "CANDIDATE_FILTERED",
                "outcome": "BLOCKED",
                "reason_code": "RS_PERCENTILE_BELOW_THRESHOLD",
                "reason_detail": "rs=75 < min=92",
                "rs_percentile": 75,
            }],
            regime="BEAR",
            now=datetime(2026, 12, 12, 15, 0, tzinfo=ZoneInfo("America/New_York")),
        )
        self.assertEqual(written, 1)
        row = self.rows()[0]
        self.assertEqual(row["stage"], "SCREEN_RS")
        self.assertEqual(row["outcome"], "BLOCKED")
        self.assertEqual(row["market_regime"], "BEAR")
        self.assertIn("rs_percentile", row["extra_json"])

    def test_naive_datetime_is_treated_as_eastern(self):
        self.assertTrue(self.logger.record(
            stage="TEST", event="TEST_EVENT", outcome="INFO",
            now=datetime(2026, 12, 12, 9, 0),
        ))
        row = self.rows()[0]
        self.assertIn("-05:00", row["event_time_et"])

    def test_repeated_same_day_fill_events_are_not_deduplicated_without_explicit_key(self):
        now = datetime(2026, 12, 12, 10, 30, tzinfo=ZoneInfo("America/New_York"))
        common = {
            "stage": "ENTRY_EXECUTION",
            "event": "ENTRY_ORDER_FILLED",
            "outcome": "FILLED",
            "ticker": "ABC",
            "reason_code": "PAPER_BROKER_BUY_FILLED",
            "now": now,
        }
        self.assertTrue(self.logger.record(**common, fill_id="fill-1"))
        self.assertTrue(self.logger.record(**common, fill_id="fill-2"))
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["fill_id"] for row in rows], ["fill-1", "fill-2"])
        self.assertNotEqual(rows[0]["event_id"], rows[1]["event_id"])

    def test_logging_failure_never_raises_into_strategy(self):
        blocked_path = Path(self.temp.name) / "path_is_a_file"
        blocked_path.write_text("not a directory", encoding="utf-8")
        logger = DecisionAuditLogger(blocked_path / "decision_audit.csv")
        result = logger.record(
            stage="TEST", event="TEST_EVENT", outcome="INFO",
            ticker="ABC",
        )
        self.assertFalse(result)


if __name__ == "__main__":
    unittest.main()
