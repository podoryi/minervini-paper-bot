"""Append-only, fail-safe decision audit log for paper strategy diagnostics.

This module records why a candidate was filtered, why an intraday entry did or
did not trigger, which guards blocked it, and what quantity the paper broker
actually added. It never changes trading decisions and must never raise into
the strategy process.
"""
from __future__ import annotations

import csv
import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")

FIELDS = [
    "schema_version", "event_id", "decision_id", "client_order_id", "fill_id",
    "event_time_kst", "event_time_et", "event_time_utc",
    "session_date_et", "run_id", "scan_id",
    "seq_no", "dropped_since_last_ok", "dropped_total",
    "stage", "event", "outcome",
    "reason_code", "reason_detail", "ticker", "market_regime",
    "strategy_source", "current_price", "open_price", "pivot_price",
    "max_buy_price", "projected_volume", "volume_sma50", "volume_ratio",
    "sector", "sector_open_positions", "cash_usd", "equity_usd",
    "open_positions_count", "max_positions_setting",
    "initial_position_pct", "target_shares", "filled_shares",
    "fill_price_usd", "extra_json",
]


def _scalar(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return str(value)


class DecisionAuditLogger:
    """CSV audit logger whose failures are isolated from trading logic."""

    def __init__(self, path: str | os.PathLike[str] = "paper_logs/decision_audit.csv",
                 run_id: str | None = None):
        self.path = Path(path)
        self.health_path = self.path.with_name("audit_health.json")
        self.run_id = run_id or uuid.uuid4().hex
        self.current_scan_id = ""
        self._seq_no = 0
        self._last_successful_seq_no = 0
        self._dropped_since_last_ok = 0
        self._dropped_total = 0
        self._last_error = ""
        self._last_error_utc = ""
        self._seen: set[tuple[str, ...]] = set()
        self._lock = Lock()
        self._schema_ready = True
        try:
            self._ensure_schema()
        except Exception:
            # Schema migration is diagnostic I/O and must not stop the strategy.
            self._schema_ready = False

    def set_scan_id(self, scan_id: str) -> None:
        """Set the active screening cycle inherited by subsequent audit events."""
        self.current_scan_id = str(scan_id or "")

    def _ensure_schema(self) -> None:
        """Atomically migrate a legacy event CSV to the current header."""
        if not self.path.exists() or self.path.stat().st_size == 0:
            return
        required = {
            "schema_version", "event_id", "event_time_kst", "event_time_et",
            "session_date_et", "run_id", "stage", "event", "outcome", "ticker",
        }
        with self.path.open("r", newline="", encoding="utf-8-sig") as source:
            reader = csv.DictReader(source)
            old_fields = list(reader.fieldnames or [])
            if not old_fields:
                raise ValueError("decision_audit.csv exists but has no readable header")
            missing = required - set(old_fields)
            if missing:
                raise ValueError(
                    "decision_audit.csv is missing required columns: "
                    + ", ".join(sorted(missing))
                )
            new_fields = FIELDS + [field for field in old_fields if field not in FIELDS]
            if new_fields == old_fields:
                return
            rows = list(reader)

        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", newline="", encoding="utf-8-sig",
                dir=str(self.path.resolve().parent),
                prefix=".decision_audit_schema_", suffix=".tmp", delete=False,
            ) as target:
                temp_path = target.name
                writer = csv.DictWriter(target, fieldnames=new_fields, extrasaction="ignore")
                writer.writeheader()
                for row in rows:
                    writer.writerow(row)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp_path, self.path)
        except Exception:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise

    def _write_health_snapshot(self, status: str) -> None:
        """Best-effort atomic sidecar so trailing log failures survive process exit."""
        try:
            previous = {"schema_version": "1.0", "runs": []}
            if self.health_path.is_file():
                with self.health_path.open("r", encoding="utf-8") as handle:
                    loaded = json.load(handle)
                if isinstance(loaded, dict):
                    previous = loaded
            runs = [
                item for item in previous.get("runs", [])
                if str(item.get("run_id", "")) != self.run_id
            ]
            runs.append({
                "run_id": self.run_id,
                "status": status,
                "last_attempted_seq_no": self._seq_no,
                "last_successful_seq_no": self._last_successful_seq_no,
                "dropped_since_last_ok": self._dropped_since_last_ok,
                "dropped_total": self._dropped_total,
                "last_error": self._last_error,
                "last_error_utc": self._last_error_utc,
                "updated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            })
            payload = {"schema_version": "1.0", "runs": runs[-100:]}
            temp_path = None
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=str(self.health_path.resolve().parent),
                prefix=".audit_health_", suffix=".tmp", delete=False,
            ) as target:
                temp_path = target.name
                json.dump(payload, target, ensure_ascii=False, indent=2)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp_path, self.health_path)
        except Exception:
            # Health telemetry is also fail-open; it must never affect trading.
            try:
                if "temp_path" in locals() and temp_path and os.path.exists(temp_path):
                    os.remove(temp_path)
            except OSError:
                pass

    def record(
        self,
        *,
        stage: str,
        event: str,
        outcome: str,
        ticker: str = "",
        reason_code: str = "",
        reason_detail: str = "",
        now: datetime | None = None,
        dedupe_key: tuple[Any, ...] | None = None,
        **context: Any,
    ) -> bool:
        """Append one event. I/O failure is recorded in memory and a sidecar."""
        seq_assigned = False
        try:
            timestamp = now or datetime.now(timezone.utc)
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                timestamp = timestamp.replace(tzinfo=ET)
            timestamp_et = timestamp.astimezone(ET)
            timestamp_kst = timestamp.astimezone(KST)
            key = None
            if dedupe_key is not None:
                key = tuple(str(x) for x in (
                    timestamp_et.date().isoformat(), self.current_scan_id,
                    stage, ticker, *dedupe_key
                ))

            with self._lock:
                if key is not None and key in self._seen:
                    return False

                # Every non-deduplicated attempt consumes a sequence number,
                # including failed writes. The next successful row exposes gaps.
                self._seq_no += 1
                seq_assigned = True
                if not self._schema_ready:
                    self._ensure_schema()
                    self._schema_ready = True

                self.path.parent.mkdir(parents=True, exist_ok=True)
                exists = self.path.exists() and self.path.stat().st_size > 0
                row = {field: "" for field in FIELDS}
                row.update({
                    "schema_version": "1.3",
                    "event_id": uuid.uuid4().hex,
                    "event_time_kst": timestamp_kst.isoformat(timespec="seconds"),
                    "event_time_et": timestamp_et.isoformat(timespec="seconds"),
                    "event_time_utc": timestamp_et.astimezone(timezone.utc).isoformat(timespec="seconds"),
                    "session_date_et": timestamp_et.date().isoformat(),
                    "run_id": self.run_id,
                    "scan_id": self.current_scan_id,
                    "seq_no": self._seq_no,
                    "dropped_since_last_ok": self._dropped_since_last_ok,
                    "dropped_total": self._dropped_total,
                    "stage": stage,
                    "event": event,
                    "outcome": outcome,
                    "reason_code": reason_code,
                    "reason_detail": str(reason_detail)[:800],
                    "ticker": str(ticker).strip().upper(),
                })
                for name, value in context.items():
                    if name in row and name not in {
                        "schema_version", "event_id", "event_time_kst",
                        "event_time_et", "event_time_utc", "session_date_et",
                        "run_id", "scan_id", "seq_no",
                        "dropped_since_last_ok", "dropped_total",
                        "stage", "event", "outcome", "reason_code",
                        "reason_detail", "ticker",
                    }:
                        row[name] = _scalar(value)
                extra = {
                    name: _scalar(value)
                    for name, value in context.items() if name not in row
                }
                if extra:
                    row["extra_json"] = json.dumps(
                        extra, ensure_ascii=False, sort_keys=True
                    )
                with self.path.open("a", newline="", encoding="utf-8-sig") as handle:
                    writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction="ignore")
                    if not exists:
                        writer.writeheader()
                    writer.writerow(row)
                    handle.flush()
                    os.fsync(handle.fileno())

                if key is not None:
                    self._seen.add(key)
                had_drops = self._dropped_since_last_ok > 0
                self._last_successful_seq_no = self._seq_no
                self._dropped_since_last_ok = 0
                if had_drops:
                    self._write_health_snapshot("RECOVERED_WITH_DROPS")
                return True
        except Exception as exc:
            if seq_assigned:
                with self._lock:
                    self._dropped_since_last_ok += 1
                    self._dropped_total += 1
                    self._last_error = f"{type(exc).__name__}: {str(exc)[:400]}"
                    self._last_error_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self._write_health_snapshot("DEGRADED")
            # The strategy must continue even if both audit outputs fail.
            return False

    def record_batch(
        self,
        records: list[dict[str, Any]],
        *,
        now: datetime | None = None,
    ) -> int:
        """Write a batch of low-priority audit events with one flush/fsync.

        All accepted rows consume sequence numbers. A failed batch stays fail-open,
        increments the drop counter for every row whose durability is uncertain,
        and writes a best-effort health sidecar.
        """
        if not records:
            return 0
        seq_assigned_count = 0
        accepted_keys: list[tuple[str, ...]] = []
        rows: list[dict[str, Any]] = []
        try:
            timestamp = now or datetime.now(timezone.utc)
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                timestamp = timestamp.replace(tzinfo=ET)
            timestamp_et = timestamp.astimezone(ET)
            timestamp_kst = timestamp.astimezone(KST)
            with self._lock:
                pending_keys: set[tuple[str, ...]] = set()
                for record in records:
                    stage = str(record.get("stage", "SCREEN"))
                    event = str(record.get("event", "SCREEN_FILTER"))
                    outcome = str(record.get("outcome", "INFO"))
                    ticker = str(record.get("ticker", "") or "").strip().upper()
                    reason_code = str(record.get("reason_code", "") or "")
                    dedupe_key = record.get("dedupe_key")
                    key = None
                    if dedupe_key is not None:
                        key = tuple(str(x) for x in (
                            timestamp_et.date().isoformat(), self.current_scan_id,
                            stage, ticker, *tuple(dedupe_key)
                        ))
                        if key in self._seen or key in pending_keys:
                            continue
                        pending_keys.add(key)

                    self._seq_no += 1
                    seq_assigned_count += 1
                    row = {field: "" for field in FIELDS}
                    row.update({
                        "schema_version": "1.3",
                        "event_id": uuid.uuid4().hex,
                        "event_time_kst": timestamp_kst.isoformat(timespec="seconds"),
                        "event_time_et": timestamp_et.isoformat(timespec="seconds"),
                        "event_time_utc": timestamp_et.astimezone(timezone.utc).isoformat(timespec="seconds"),
                        "session_date_et": timestamp_et.date().isoformat(),
                        "run_id": self.run_id,
                        "scan_id": self.current_scan_id,
                        "seq_no": self._seq_no,
                        "dropped_since_last_ok": self._dropped_since_last_ok,
                        "dropped_total": self._dropped_total,
                        "stage": stage,
                        "event": event,
                        "outcome": outcome,
                        "reason_code": reason_code,
                        "reason_detail": str(record.get("reason_detail", "") or "")[:800],
                        "ticker": ticker,
                    })
                    reserved = {
                        "stage", "event", "outcome", "ticker", "reason_code",
                        "reason_detail", "dedupe_key",
                    }
                    context = {k: v for k, v in record.items() if k not in reserved}
                    for name, value in context.items():
                        if name in row and name not in {
                            "schema_version", "event_id", "event_time_kst",
                            "event_time_et", "event_time_utc", "session_date_et",
                            "run_id", "scan_id", "seq_no",
                            "dropped_since_last_ok", "dropped_total",
                        }:
                            row[name] = _scalar(value)
                    extra = {name: _scalar(value) for name, value in context.items() if name not in row}
                    if extra:
                        row["extra_json"] = json.dumps(extra, ensure_ascii=False, sort_keys=True)
                    rows.append(row)
                    if key is not None:
                        accepted_keys.append(key)

                if not rows:
                    return 0
                # Consume sequence numbers before schema migration as well:
                # a failed legacy-header rewrite is itself an auditable drop.
                if not self._schema_ready:
                    self._ensure_schema()
                    self._schema_ready = True

                self.path.parent.mkdir(parents=True, exist_ok=True)
                exists = self.path.exists() and self.path.stat().st_size > 0
                with self.path.open("a", newline="", encoding="utf-8-sig") as handle:
                    writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction="ignore")
                    if not exists:
                        writer.writeheader()
                    writer.writerows(rows)
                    handle.flush()
                    os.fsync(handle.fileno())

                self._seen.update(accepted_keys)
                had_drops = self._dropped_since_last_ok > 0
                self._last_successful_seq_no = self._seq_no
                self._dropped_since_last_ok = 0
                if had_drops:
                    self._write_health_snapshot("RECOVERED_WITH_DROPS")
                return len(rows)
        except Exception as exc:
            if seq_assigned_count:
                with self._lock:
                    self._dropped_since_last_ok += seq_assigned_count
                    self._dropped_total += seq_assigned_count
                    self._last_error = f"{type(exc).__name__}: {str(exc)[:400]}"
                    self._last_error_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self._write_health_snapshot("DEGRADED")
            return 0

    def record_scan_rows(self, rows: list[dict[str, Any]], *,
                         regime: str, now: datetime | None = None) -> int:
        batch = []
        for row in rows:
            payload = dict(row)
            payload["ticker"] = str(payload.pop("ticker", "") or "")
            payload["stage"] = str(payload.pop("stage", "SCREEN"))
            payload["event"] = str(payload.pop("event", "SCREEN_FILTER"))
            payload["outcome"] = str(payload.pop("outcome", "INFO"))
            payload["reason_code"] = str(payload.pop("reason_code", "") or "")
            payload["reason_detail"] = str(payload.pop("reason_detail", "") or "")
            payload.pop("reason", None)
            payload["market_regime"] = regime
            payload["dedupe_key"] = (
                payload["event"], payload["reason_code"]
            )
            batch.append(payload)
        return self.record_batch(batch, now=now)

