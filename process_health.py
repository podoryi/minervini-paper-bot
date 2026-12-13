"""Fail-open process heartbeat sidecar for local PAPER runtime health."""
from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Callable


class ProcessHealthMonitor:
    """Persist heartbeat and explicit graceful/failure shutdown state."""

    def __init__(
        self,
        path: str | os.PathLike[str] = "paper_logs/process_health.json",
        *,
        run_id: str | None = None,
        heartbeat_interval_seconds: float = 30.0,
        heartbeat_timeout_seconds: float = 300.0,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        if heartbeat_interval_seconds <= 0 or heartbeat_timeout_seconds <= 0:
            raise ValueError("Heartbeat interval and timeout must be positive.")
        self.path = Path(path)
        self.run_id = run_id or uuid.uuid4().hex
        self.heartbeat_interval_seconds = float(heartbeat_interval_seconds)
        self.heartbeat_timeout_seconds = float(heartbeat_timeout_seconds)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._monotonic = monotonic or time.monotonic
        self._lock = Lock()
        self._started = False
        self._last_write_monotonic: float | None = None
        self._record: dict[str, object] = {
            "run_id": self.run_id, "pid": os.getpid(), "status": "NOT_STARTED",
            "started_at_utc": None, "last_heartbeat_at_utc": None,
            "finished_at_utc": None, "heartbeat_seq": 0,
            "heartbeat_interval_seconds": self.heartbeat_interval_seconds,
            "heartbeat_timeout_seconds": self.heartbeat_timeout_seconds,
            "last_stage": "NOT_STARTED", "exit_reason": "", "failure": "",
        }

    def _timestamp(self) -> str:
        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat(timespec="seconds")

    def _persist(self) -> bool:
        """Atomic best-effort write. Telemetry failures never interrupt trading."""
        temp_path: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            runs: list[dict[str, object]] = []
            if self.path.is_file():
                with self.path.open("r", encoding="utf-8") as source:
                    previous = json.load(source)
                if not isinstance(previous, dict) or not isinstance(previous.get("runs"), list):
                    return False
                runs = [
                    item for item in previous["runs"]
                    if isinstance(item, dict) and str(item.get("run_id", "")) != self.run_id
                ]
            runs.append(dict(self._record))
            payload = {
                "schema_version": "1.0",
                "heartbeat_timeout_seconds": self.heartbeat_timeout_seconds,
                "runs": runs,
            }
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="\n",
                dir=str(self.path.resolve().parent),
                prefix=".process_health_", suffix=".tmp", delete=False,
            ) as target:
                temp_path = target.name
                json.dump(payload, target, ensure_ascii=False, indent=2)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp_path, self.path)
            return True
        except Exception:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            return False

    def start(self) -> bool:
        with self._lock:
            now = self._timestamp()
            self._record.update({
                "status": "RUNNING", "started_at_utc": now,
                "last_heartbeat_at_utc": now, "finished_at_utc": None,
                "heartbeat_seq": 1, "last_stage": "STARTUP",
                "exit_reason": "", "failure": "",
            })
            self._started = True
            self._last_write_monotonic = self._monotonic()
            return self._persist()

    def heartbeat(self, stage: str = "MAIN_LOOP", *, force: bool = False) -> bool:
        """Write at most once per interval unless explicitly forced."""
        with self._lock:
            if not self._started or self._record.get("status") != "RUNNING":
                return False
            current = self._monotonic()
            if (
                not force and self._last_write_monotonic is not None
                and current - self._last_write_monotonic < self.heartbeat_interval_seconds
            ):
                return False
            self._record["last_heartbeat_at_utc"] = self._timestamp()
            self._record["heartbeat_seq"] = int(self._record["heartbeat_seq"]) + 1
            self._record["last_stage"] = str(stage)[:120]
            self._last_write_monotonic = current
            return self._persist()

    def stop(self, reason: str = "NORMAL_SHUTDOWN") -> bool:
        return self._finish("STOPPED", reason=reason)

    def fail(self, error: BaseException) -> bool:
        return self._finish(
            "FAILED",
            reason="UNHANDLED_EXCEPTION",
            failure=f"{type(error).__name__}: {error}"[:500],
        )

    def _finish(self, status: str, *, reason: str, failure: str = "") -> bool:
        with self._lock:
            if not self._started or self._record.get("status") != "RUNNING":
                return False
            now = self._timestamp()
            self._record.update({
                "status": status, "last_heartbeat_at_utc": now,
                "finished_at_utc": now,
                "heartbeat_seq": int(self._record["heartbeat_seq"]) + 1,
                "last_stage": "SHUTDOWN", "exit_reason": str(reason)[:160],
                "failure": failure,
            })
            self._last_write_monotonic = self._monotonic()
            return self._persist()
