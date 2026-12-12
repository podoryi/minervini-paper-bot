"""Read-only local preflight for PAPER account files and process heartbeat."""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from startup_guard import StartupStateError, verify_startup_state


def _parse_utc(value: Any) -> datetime | None:
    if value is None or not str(value).strip():
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _latest_run(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    valid = [item for item in records if isinstance(item, dict)]
    if not valid:
        return None
    def key(item: dict[str, Any]) -> datetime:
        return (
            _parse_utc(item.get("started_at_utc"))
            or _parse_utc(item.get("last_heartbeat_at_utc"))
            or datetime.min.replace(tzinfo=timezone.utc)
        )
    return max(valid, key=key)


def build_health_report(
    trades_path: str | Path = "paper_logs/paper_trades.csv",
    state_path: str | Path = "paper_logs/paper_state.json",
    process_health_path: str | Path = "paper_logs/process_health.json",
    *,
    heartbeat_timeout_seconds: float = 300.0,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Read account consistency and newest process state without writing inputs."""
    if heartbeat_timeout_seconds <= 0:
        raise ValueError("Heartbeat timeout must be positive.")
    trades_file = Path(trades_path)
    state_file = Path(state_path)
    health_file = Path(process_health_path)
    report_now = now_utc or datetime.now(timezone.utc)
    if report_now.tzinfo is None:
        report_now = report_now.replace(tzinfo=timezone.utc)
    report_now = report_now.astimezone(timezone.utc)

    try:
        account = verify_startup_state(trades_file, state_file)
        account_result = {
            "status": account.get("status", "UNKNOWN"),
            "trade_rows": account.get("trades", 0),
            "holdings": account.get("holdings", 0),
            "cash_usd": account.get("cash"),
            "error": None,
        }
    except StartupStateError as exc:
        account_result = {
            "status": "FAIL",
            "trade_rows": None,
            "holdings": None,
            "cash_usd": None,
            "error": str(exc),
        }

    process_result: dict[str, Any] = {
        "status": "NOT_AVAILABLE",
        "run_id": None,
        "pid": None,
        "last_stage": None,
        "last_heartbeat_at_utc": None,
        "heartbeat_age_seconds": None,
        "timeout_seconds": heartbeat_timeout_seconds,
        "exit_reason": None,
        "failure": None,
        "error": None,
    }
    if health_file.is_file():
        try:
            payload = json.loads(health_file.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict) or payload.get("schema_version") != "1.0":
                raise ValueError("Unsupported or invalid process-health schema.")
            records = payload.get("runs")
            if not isinstance(records, list):
                raise ValueError("process-health sidecar must contain a runs array.")
            latest = _latest_run(records)
            if latest is None:
                process_result["status"] = "INVALID_PROCESS_HEALTH"
                process_result["error"] = "No process-run record exists in the sidecar."
            else:
                run_status = str(latest.get("status", "") or "").strip().upper()
                heartbeat = _parse_utc(latest.get("last_heartbeat_at_utc"))
                process_result.update({
                    "run_id": latest.get("run_id"),
                    "pid": latest.get("pid"),
                    "last_stage": latest.get("last_stage"),
                    "last_heartbeat_at_utc": latest.get("last_heartbeat_at_utc"),
                    "exit_reason": latest.get("exit_reason"),
                    "failure": latest.get("failure"),
                })
                if heartbeat is None:
                    process_result["status"] = "INVALID_PROCESS_HEALTH"
                    process_result["error"] = "Latest process record has no valid heartbeat timestamp."
                else:
                    age = (report_now - heartbeat).total_seconds()
                    process_result["heartbeat_age_seconds"] = round(max(0.0, age), 1)
                    if age < -5:
                        state = "INVALID_PROCESS_HEALTH"
                        process_result["error"] = "Heartbeat timestamp is in the future."
                    elif run_status == "RUNNING":
                        state = "STALE_HEARTBEAT" if age > heartbeat_timeout_seconds else "RUNNING"
                    elif run_status == "STOPPED":
                        state = "STOPPED"
                    elif run_status == "FAILED":
                        state = "FAILED"
                    else:
                        state = "INVALID_PROCESS_HEALTH"
                        process_result["error"] = f"Unrecognized process status: {run_status or '<blank>'}."
                    process_result["status"] = state
        except Exception as exc:
            process_result["status"] = "INVALID_PROCESS_HEALTH"
            process_result["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"

    if account_result["status"] == "FAIL":
        overall = "ACCOUNT_STATE_FAIL"
        exit_code = 1
    elif process_result["status"] in {"STALE_HEARTBEAT", "FAILED", "INVALID_PROCESS_HEALTH"}:
        overall = "PROCESS_HEALTH_FAIL"
        exit_code = 2
    elif account_result["status"] == "NEW_ACCOUNT" or process_result["status"] == "NOT_AVAILABLE":
        overall = "PROCESS_HEALTH_NOT_AVAILABLE"
        exit_code = 3
    elif process_result["status"] == "STOPPED":
        overall = "HEALTHY_STOPPED"
        exit_code = 0
    else:
        overall = "HEALTHY_RUNNING"
        exit_code = 0

    return {
        "schema_version": "0.1.0",
        "report_type": "READ_ONLY_PAPER_RUNTIME_PREFLIGHT",
        "status": overall,
        "exit_code": exit_code,
        "generated_at_utc": report_now.isoformat(timespec="seconds"),
        "heartbeat_timeout_seconds": heartbeat_timeout_seconds,
        "inputs": {
            "trades_path": str(trades_file.resolve()),
            "state_path": str(state_file.resolve()),
            "process_health_path": str(health_file.resolve()),
            "process_health_exists": health_file.is_file(),
        },
        "account": account_result,
        "process": process_result,
        "claims": {
            "read_only": True,
            "strategy_logic_changed": False,
            "live_broker_connected": False,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only PAPER account and process-health preflight."
    )
    parser.add_argument("--trades", default="paper_logs/paper_trades.csv")
    parser.add_argument("--state", default="paper_logs/paper_state.json")
    parser.add_argument("--process-health", default="paper_logs/process_health.json")
    parser.add_argument("--heartbeat-timeout-seconds", type=float, default=300.0)
    parser.add_argument("--json", action="store_true", help="Print the complete JSON report.")
    args = parser.parse_args()
    try:
        report = build_health_report(
            args.trades,
            args.state,
            args.process_health,
            heartbeat_timeout_seconds=args.heartbeat_timeout_seconds,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"PAPER_PREFLIGHT={report['status']}")
        print(f"ACCOUNT={report['account']['status']} "
              f"TRADES={report['account']['trade_rows']} "
              f"HOLDINGS={report['account']['holdings']} "
              f"CASH_USD={report['account']['cash_usd']}")
        process = report["process"]
        print(f"PROCESS={process['status']} RUN_ID={process['run_id']} "
              f"HEARTBEAT_AGE_SEC={process['heartbeat_age_seconds']} "
              f"STAGE={process['last_stage']}")
        if report["account"]["error"]:
            print(f"ACCOUNT_ERROR={report['account']['error']}")
        if process["error"]:
            print(f"PROCESS_ERROR={process['error']}")
        print("READ_ONLY=True")
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
