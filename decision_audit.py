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
        self.run_id = run_id or uuid.uuid4().hex
        self.current_scan_id = ""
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
        """Append one event. Returns False for duplicate or non-fatal I/O error."""
        try:
            timestamp = now or datetime.now(timezone.utc)
            if timestamp.tzinfo is None or timestamp.utcoffset() is None:
                # Naive datetimes are interpreted in US/Eastern because callers
                # pass the monitor's ET clock.
                timestamp = timestamp.replace(tzinfo=ET)
            timestamp_et = timestamp.astimezone(ET)
            timestamp_kst = timestamp.astimezone(KST)
            key = None
            if dedupe_key is not None:
                key = tuple(str(x) for x in (
                    timestamp_et.date().isoformat(), stage, ticker, *dedupe_key
                ))
            with self._lock:
                if not self._schema_ready:
                    self._ensure_schema()
                    self._schema_ready = True
                if key is not None and key in self._seen:
                    return False

                self.path.parent.mkdir(parents=True, exist_ok=True)
                exists = self.path.exists() and self.path.stat().st_size > 0
                row = {field: "" for field in FIELDS}
                row.update({
                    "schema_version": "1.2",
                    "event_id": uuid.uuid4().hex,
                    "event_time_kst": timestamp_kst.isoformat(timespec="seconds"),
                    "event_time_et": timestamp_et.isoformat(timespec="seconds"),
                    "event_time_utc": timestamp_et.astimezone(timezone.utc).isoformat(timespec="seconds"),
                    "session_date_et": timestamp_et.date().isoformat(),
                    "run_id": self.run_id,
                    "scan_id": self.current_scan_id,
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
                        "run_id", "scan_id",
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
                return True
        except Exception:
            # Auditing must never block or alter an entry/exit decision.
            return False

    def record_scan_rows(self, rows: list[dict[str, Any]], *,
                         regime: str, now: datetime | None = None) -> int:
        written = 0
        for row in rows:
            payload = dict(row)
            ticker = str(payload.pop("ticker", "") or "")
            stage = str(payload.pop("stage", "SCREEN"))
            event = str(payload.pop("event", "SCREEN_FILTER"))
            outcome = str(payload.pop("outcome", "INFO"))
            reason_code = str(payload.pop("reason_code", "") or "")
            reason_detail = str(payload.pop("reason_detail", "") or "")
            payload.pop("reason", None)
            if self.record(
                stage=stage, event=event, outcome=outcome, ticker=ticker,
                reason_code=reason_code, reason_detail=reason_detail,
                market_regime=regime, now=now,
                dedupe_key=(event, reason_code),
                **payload,
            ):
                written += 1
        return written
