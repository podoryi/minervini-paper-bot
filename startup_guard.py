"""Small fail-closed startup checks for the local paper account files."""
from __future__ import annotations

import csv
import json
import math
import os
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Any


class StartupStateError(RuntimeError):
    """Existing paper files cannot be proven internally consistent."""


def acquire_instance_lock(path: str | os.PathLike[str]):
    """Hold an OS process lock for the lifetime of the caller's open file handle."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\\0")
        handle.flush()
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        raise RuntimeError(f"Another PAPER bot process already owns {lock_path}.") from exc
    return handle


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise StartupStateError(f"{label} is not a valid number.")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise StartupStateError(f"{label} is not a valid number.") from exc
    if not math.isfinite(result):
        raise StartupStateError(f"{label} is not finite.")
    return result


def _timestamp(value: Any, label: str) -> datetime:
    try:
        return datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise StartupStateError(f"{label} is not a valid ISO timestamp.") from exc


def _rounding_half_unit(value: Any, minimum_decimals: int = 2) -> float:
    """Half a unit at the precision retained in a CSV numeric field."""
    rendered = str(value).strip()
    decimals = len(rendered.partition(".")[2]) if "." in rendered else 0
    places = max(minimum_decimals, decimals)
    return 0.5 * (10.0 ** -places)


def verify_startup_state(
    trades_path: str | os.PathLike[str] = "paper_logs/paper_trades.csv",
    state_path: str | os.PathLike[str] = "paper_logs/paper_state.json",
) -> dict[str, Any]:
    """Verify the full trade cash/quantity history against the persisted account state.

    This function never repairs or writes either input file. Any unexplained
    difference blocks startup rather than guessing how to reconstruct strategy state.
    """
    trades_file = Path(trades_path)
    state_file = Path(state_path)
    trades_exists = trades_file.is_file()
    state_exists = state_file.is_file()

    if not state_exists:
        if trades_exists:
            try:
                with trades_file.open("r", encoding="utf-8-sig", newline="") as handle:
                    rows = list(csv.DictReader(handle))
            except (OSError, csv.Error, UnicodeError) as exc:
                raise StartupStateError(f"Trade ledger cannot be read: {exc}") from exc
            if rows:
                raise StartupStateError(
                    "paper_state.json is missing while the trade ledger contains history."
                )
        return {"status": "NEW_ACCOUNT", "trades": 0, "holdings": 0}

    if not trades_exists:
        raise StartupStateError(
            "paper_trades.csv is missing while paper_state.json exists; refusing to infer history."
        )

    try:
        state = json.loads(state_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise StartupStateError(f"paper_state.json cannot be parsed: {exc}") from exc
    if not isinstance(state, dict):
        raise StartupStateError("paper_state.json must contain a JSON object.")

    for key in ("initial_cash", "cash", "holdings"):
        if key not in state:
            raise StartupStateError(f"paper_state.json is missing required field: {key}.")
    initial_cash = _number(state["initial_cash"], "state.initial_cash")
    state_cash = _number(state["cash"], "state.cash")
    state_holdings = state["holdings"]
    if initial_cash < 0 or state_cash < -0.03 or not isinstance(state_holdings, dict):
        raise StartupStateError("Initial cash, current cash or holdings structure is invalid.")

    last_prices = state.get("last_prices", {})
    if not isinstance(last_prices, dict):
        raise StartupStateError("paper_state.json last_prices must be an object.")
    for raw_ticker, raw_price in last_prices.items():
        ticker = str(raw_ticker).strip().upper()
        if not ticker or isinstance(raw_price, bool) or not isinstance(raw_price, (int, float)):
            raise StartupStateError(f"Last price for {ticker or '<blank>'} must be a numeric value.")
        price_value = _number(raw_price, f"last_prices.{ticker}")
        if price_value <= 0:
            raise StartupStateError(f"Last price for {ticker} must be positive.")

    try:
        with trades_file.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            headers = set(reader.fieldnames or [])
            required = {
                "kst_time", "action", "ticker", "shares",
                "amount_usd", "cash_after_usd", "fill_price_usd",
            }
            missing = sorted(required - headers)
            if missing:
                raise StartupStateError(
                    "paper_trades.csv is missing required columns: " + ", ".join(missing)
                )
            trades = list(reader)
    except StartupStateError:
        raise
    except (OSError, csv.Error, UnicodeError) as exc:
        raise StartupStateError(f"paper_trades.csv cannot be read: {exc}") from exc

    if not trades:
        if abs(state_cash - initial_cash) > 0.03 or state_holdings:
            raise StartupStateError(
                "Account state contains cash/positions that cannot be explained by an empty trade ledger."
            )
        return {"status": "PASS", "trades": 0, "holdings": 0}

    cash = initial_cash
    positions: dict[str, dict[str, float]] = defaultdict(
        lambda: {"shares": 0.0, "cost_basis": 0.0}
    )
    latest_trade_time: datetime | None = None

    for line_no, row in enumerate(trades, start=2):
        action = str(row.get("action", "")).strip().upper()
        ticker = str(row.get("ticker", "")).strip().upper()
        if action not in {"BUY", "SELL"} or not ticker:
            raise StartupStateError(f"Trade row {line_no} has an invalid action or ticker.")
        quantity = _number(row.get("shares"), f"trade row {line_no}.shares")
        amount_raw = row.get("amount_usd")
        price_raw = row.get("fill_price_usd")
        amount = _number(amount_raw, f"trade row {line_no}.amount_usd")
        cash_after = _number(row.get("cash_after_usd"), f"trade row {line_no}.cash_after_usd")
        price = _number(price_raw, f"trade row {line_no}.fill_price_usd")
        if quantity <= 0 or amount <= 0 or price <= 0:
            raise StartupStateError(f"Trade row {line_no} has a non-positive quantity, amount or price.")

        notional_tolerance = max(
            0.03,
            quantity * _rounding_half_unit(price_raw) + _rounding_half_unit(amount_raw),
        )
        if abs(amount - quantity * price) > notional_tolerance:
            raise StartupStateError(
                f"Trade row {line_no} amount does not reconcile to shares x fill price "
                f"within recorded CSV precision (amount={amount:.2f}, "
                f"shares_x_price={quantity * price:.2f}, tolerance={notional_tolerance:.4f})."
            )

        expected_cash = cash - amount if action == "BUY" else cash + amount
        if expected_cash < -0.03 or cash_after < -0.03:
            raise StartupStateError(f"Trade row {line_no} produces negative account cash.")
        if abs(expected_cash - cash_after) > 0.03:
            raise StartupStateError(
                f"Trade row {line_no} cash sequence is inconsistent "
                f"(expected {expected_cash:.2f}, recorded {cash_after:.2f})."
            )
        cash = cash_after

        position = positions[ticker]
        if action == "BUY":
            position["shares"] += quantity
            position["cost_basis"] += quantity * price
        else:
            if quantity - position["shares"] > 0.0002:
                raise StartupStateError(
                    f"Trade row {line_no} sells more {ticker} shares than the ledger contains."
                )
            old_shares = position["shares"]
            remaining = max(0.0, old_shares - quantity)
            if old_shares > 0:
                position["cost_basis"] *= remaining / old_shares
            position["shares"] = remaining

        latest_trade_time = _timestamp(row.get("kst_time"), f"trade row {line_no}.kst_time")

    if abs(state_cash - cash) > 0.03:
        raise StartupStateError(
            f"Account cash differs from the trade ledger (state={state_cash:.2f}, ledger={cash:.2f})."
        )

    expected_symbols = {
        ticker for ticker, item in positions.items() if item["shares"] > 0.0002
    }
    actual_symbols = {str(ticker).strip().upper() for ticker in state_holdings}
    if expected_symbols != actual_symbols:
        missing = sorted(expected_symbols - actual_symbols)
        extra = sorted(actual_symbols - expected_symbols)
        raise StartupStateError(
            f"Holdings symbols differ from the trade ledger; missing={missing}, extra={extra}."
        )

    for raw_ticker, holding in state_holdings.items():
        ticker = str(raw_ticker).strip().upper()
        if not isinstance(holding, dict):
            raise StartupStateError(f"Holding {ticker} must be a JSON object.")
        shares = _number(holding.get("shares"), f"{ticker}.shares")
        average = _number(holding.get("avg_price"), f"{ticker}.avg_price")
        pivot = _number(holding.get("pivot_price"), f"{ticker}.pivot_price")
        stop = _number(holding.get("stop_price"), f"{ticker}.stop_price")
        if shares <= 0 or average <= 0 or pivot <= 0 or stop <= 0:
            raise StartupStateError(
                f"Holding {ticker} has invalid shares, average price, pivot price or stop price."
            )
        if not holding.get("entry_date"):
            raise StartupStateError(f"Holding {ticker} is missing entry_date.")
        _timestamp(holding["entry_date"], f"{ticker}.entry_date")
        days_held = _number(holding.get("days_held", 0), f"{ticker}.days_held")
        tranche = _number(holding.get("tranche", 1), f"{ticker}.tranche")
        highest_price = _number(holding.get("highest_price", average), f"{ticker}.highest_price")
        if days_held < 0 or not days_held.is_integer():
            raise StartupStateError(f"Holding {ticker}.days_held must be a non-negative integer.")
        if tranche not in {1.0, 2.0}:
            raise StartupStateError(f"Holding {ticker}.tranche must be 1 or 2.")
        if highest_price <= 0:
            raise StartupStateError(f"Holding {ticker}.highest_price must be positive.")
        for flag in ("partial_sold", "is_legacy_v41", "be_armed", "eight_week_hold"):
            if flag in holding and not isinstance(holding[flag], bool):
                raise StartupStateError(f"Holding {ticker}.{flag} must be boolean.")
        last_counted_date = holding.get("last_counted_date", "")
        if last_counted_date not in (None, ""):
            try:
                date.fromisoformat(str(last_counted_date))
            except ValueError as exc:
                raise StartupStateError(
                    f"Holding {ticker}.last_counted_date must be an ISO date."
                ) from exc

        ledger = positions[ticker]
        if abs(shares - ledger["shares"]) > 0.0002:
            raise StartupStateError(
                f"Holding {ticker} quantity differs from the trade ledger "
                f"(state={shares:.4f}, ledger={ledger['shares']:.4f})."
            )
        ledger_average = ledger["cost_basis"] / ledger["shares"]
        if abs(average - ledger_average) > 0.03:
            raise StartupStateError(
                f"Holding {ticker} average price differs from the trade ledger "
                f"(state={average:.4f}, ledger={ledger_average:.4f})."
            )

    if not state.get("updated_kst"):
        raise StartupStateError("paper_state.json is missing updated_kst.")
    state_time = _timestamp(state["updated_kst"], "state.updated_kst")
    if latest_trade_time and state_time < latest_trade_time:
        raise StartupStateError("paper_state.json predates the latest recorded trade.")

    return {
        "status": "PASS",
        "trades": len(trades),
        "holdings": len(state_holdings),
        "cash": state_cash,
    }
