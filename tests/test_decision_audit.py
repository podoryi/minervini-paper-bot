import csv
import json
import tempfile
import unittest
from unittest.mock import patch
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
        self.assertEqual(rows[0]["schema_version"], "1.3")
        self.assertEqual(rows[0]["event_time_utc"], "2026-12-12T14:30:00+00:00")
        self.assertEqual(rows[0]["seq_no"], "1")
        self.assertEqual(rows[0]["dropped_since_last_ok"], "0")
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

    def test_dedupe_is_scoped_to_scan_cycle(self):
        now = datetime(2026, 12, 12, 10, 0, tzinfo=ZoneInfo("America/New_York"))
        common = {
            "stage": "SCREEN_RS",
            "event": "CANDIDATE_PASSED",
            "outcome": "PASS",
            "ticker": "ABC",
            "reason_code": "RS_PERCENTILE_PASSED",
            "now": now,
            "dedupe_key": ("CANDIDATE_PASSED", "RS_PERCENTILE_PASSED"),
        }
        self.logger.set_scan_id("scan-a")
        self.assertTrue(self.logger.record(**common))
        self.assertFalse(self.logger.record(**common))
        self.logger.set_scan_id("scan-b")
        self.assertTrue(self.logger.record(**common))
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual([row["scan_id"] for row in rows], ["scan-a", "scan-b"])
        self.assertEqual([row["seq_no"] for row in rows], ["1", "2"])

    def test_scan_rows_batch_uses_one_fsync_and_sequential_ids(self):
        self.logger.set_scan_id("scan-batch")
        rows = [
            {
                "ticker": "AAA", "stage": "SCREEN_RS", "event": "CANDIDATE_PASSED",
                "outcome": "PASS", "reason_code": "RS_PERCENTILE_PASSED",
                "rs_percentile": 98.0,
            },
            {
                "ticker": "BBB", "stage": "SCREEN_STAGE2", "event": "CANDIDATE_FILTERED",
                "outcome": "BLOCKED", "reason_code": "STAGE2_TEMPLATE_FAILED",
            },
            {
                "ticker": "CCC", "stage": "SCREEN_TECHNICAL", "event": "CANDIDATE_FILTERED",
                "outcome": "BLOCKED", "reason_code": "NO_TECHNICAL_PATTERN",
            },
        ]
        now = datetime(2026, 12, 12, 10, 0, tzinfo=ZoneInfo("America/New_York"))
        with patch("decision_audit.os.fsync") as fsync:
            written = self.logger.record_scan_rows(rows, regime="BULL", now=now)
        self.assertEqual(written, 3)
        fsync.assert_called_once()
        saved = self.rows()
        self.assertEqual([row["seq_no"] for row in saved], ["1", "2", "3"])
        self.assertEqual({row["scan_id"] for row in saved}, {"scan-batch"})
        self.assertEqual({row["market_regime"] for row in saved}, {"BULL"})

    def test_failed_scan_batch_counts_every_uncertain_row(self):
        blocked_path = Path(self.temp.name) / "scan_locked.csv"
        blocked_path.mkdir()
        self.logger.path = blocked_path
        rows = [
            {"ticker": "AAA", "stage": "SCREEN", "event": "CANDIDATE_PASSED",
             "outcome": "PASS", "reason_code": "PASS"},
            {"ticker": "BBB", "stage": "SCREEN", "event": "CANDIDATE_FILTERED",
             "outcome": "BLOCKED", "reason_code": "FILTERED"},
        ]
        self.assertEqual(self.logger.record_scan_rows(rows, regime="BULL"), 0)
        self.assertEqual(self.logger._seq_no, 2)
        self.assertEqual(self.logger._dropped_since_last_ok, 2)
        self.logger.path = self.path
        self.assertTrue(self.logger.record(
            stage="ENTRY_EXECUTION", event="ENTRY_ORDER_NOT_FILLED",
            outcome="NOT_FILLED", ticker="AAA",
        ))
        saved = self.rows()
        self.assertEqual(saved[0]["seq_no"], "3")
        self.assertEqual(saved[0]["dropped_since_last_ok"], "2")
        self.assertEqual(saved[0]["dropped_total"], "2")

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

    def test_active_scan_id_is_attached_to_events(self):
        self.logger.set_scan_id("scan-abc")
        self.assertTrue(self.logger.record(
            stage="SCREEN_CONTEXT", event="SCREENING_RUN_STARTED",
            outcome="STARTED",
            now=datetime(2026, 12, 12, 9, 30, tzinfo=ZoneInfo("America/New_York")),
        ))
        row = self.rows()[0]
        self.assertEqual(row["scan_id"], "scan-abc")
        self.assertEqual(row["event_time_utc"], "2026-12-12T14:30:00+00:00")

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

    def test_legacy_event_csv_is_migrated_without_losing_rows(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        legacy_fields = [
            field for field in FIELDS
            if field not in {
                "decision_id", "client_order_id", "fill_id", "event_time_utc", "scan_id"
            }
        ]
        legacy_row = {field: "" for field in legacy_fields}
        legacy_row.update({
            "schema_version": "1.0",
            "event_id": "legacy-event",
            "event_time_kst": "2026-12-01T23:00:00+09:00",
            "event_time_et": "2026-12-01T09:00:00-05:00",
            "session_date_et": "2026-12-01",
            "run_id": "legacy-run",
            "stage": "ENTRY_EXECUTION",
            "event": "ENTRY_ORDER_FILLED",
            "outcome": "FILLED",
            "ticker": "OLD",
            "reason_code": "PAPER_BROKER_BUY_FILLED",
            "filled_shares": "1.25",
            "fill_price_usd": "40.0",
        })
        with self.path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=legacy_fields)
            writer.writeheader()
            writer.writerow(legacy_row)

        migrated_logger = DecisionAuditLogger(self.path, run_id="new-run")
        with self.path.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            self.assertEqual(reader.fieldnames, FIELDS)
            rows = list(reader)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_id"], "legacy-event")
        self.assertEqual(rows[0]["schema_version"], "1.0")
        self.assertEqual(rows[0]["ticker"], "OLD")
        self.assertEqual(rows[0]["decision_id"], "")
        self.assertEqual(rows[0]["fill_id"], "")

        self.assertTrue(migrated_logger.record(
            stage="ENTRY_EXECUTION", event="ENTRY_ORDER_FILLED",
            outcome="FILLED", ticker="NEW", decision_id="d1",
            client_order_id="o1", fill_id="f1",
        ))
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["schema_version"], "1.3")
        self.assertEqual(rows[1]["fill_id"], "f1")

    def test_unmigratable_event_csv_fails_open_without_corrupting_file(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        original = "legacy_bad_header\\nnot_a_supported_row\\n"
        self.path.write_text(original, encoding="utf-8")
        logger = DecisionAuditLogger(self.path)
        self.assertFalse(logger.record(
            stage="TEST", event="TEST_EVENT", outcome="INFO",
        ))
        self.assertEqual(self.path.read_text(encoding="utf-8"), original)


    def test_failed_write_creates_sequence_gap_and_recovery_health(self):
        self.assertTrue(self.logger.record(
            stage="TEST", event="FIRST", outcome="INFO",
        ))
        bad_path = Path(self.temp.name) / "locked_directory.csv"
        bad_path.mkdir()
        self.logger.path = bad_path
        self.assertFalse(self.logger.record(
            stage="TEST", event="FAILED_WRITE", outcome="INFO",
        ))
        self.assertEqual(self.logger._dropped_since_last_ok, 1)

        self.logger.path = self.path
        self.assertTrue(self.logger.record(
            stage="TEST", event="RECOVERED_WRITE", outcome="INFO",
        ))
        rows = self.rows()
        self.assertEqual([row["seq_no"] for row in rows], ["1", "3"])
        self.assertEqual(rows[-1]["dropped_since_last_ok"], "1")
        self.assertEqual(rows[-1]["dropped_total"], "1")

        health_path = self.path.with_name("audit_health.json")
        with health_path.open("r", encoding="utf-8") as handle:
            health = json.load(handle)
        run = next(item for item in health["runs"] if item["run_id"] == "test-run")
        self.assertEqual(run["status"], "RECOVERED_WITH_DROPS")
        self.assertEqual(run["last_attempted_seq_no"], 3)
        self.assertEqual(run["last_successful_seq_no"], 3)
        self.assertEqual(run["dropped_total"], 1)

    def test_health_sidecar_retains_history_beyond_one_hundred_runs(self):
        health_path = self.path.with_name("audit_health.json")
        health_path.parent.mkdir(parents=True, exist_ok=True)
        prior_runs = [
            {
                "run_id": f"historical-run-{index:03d}",
                "status": "DEGRADED",
                "last_attempted_seq_no": 2,
                "last_successful_seq_no": 1,
                "dropped_since_last_ok": 1,
                "dropped_total": 1,
                "last_error": "simulated historical write failure",
            }
            for index in range(125)
        ]
        health_path.write_text(
            json.dumps({"schema_version": "1.0", "runs": prior_runs}),
            encoding="utf-8",
        )

        self.logger._write_health_snapshot("DEGRADED")
        saved = json.loads(health_path.read_text(encoding="utf-8"))
        run_ids = {item["run_id"] for item in saved["runs"]}
        self.assertEqual(len(saved["runs"]), 126)
        self.assertIn("historical-run-000", run_ids)
        self.assertIn("historical-run-124", run_ids)
        self.assertIn("test-run", run_ids)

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
