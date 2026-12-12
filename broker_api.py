import csv
import json
import os
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

US_TZ = ZoneInfo("America/New_York")
KR_TZ = ZoneInfo("Asia/Seoul")
LOG_DIR = "paper_logs"


class BrokerPersistenceError(RuntimeError):
    """A paper fill was recorded or may have been recorded, but durable state is uncertain."""


class MockUSBroker:
    """자본 $1,350.00 영구 저장(JSON) 및 매매·자산·관심종목 일지(CSV) 자동 누적 가상 브로커"""

    def __init__(self, initial_cash: float = 1_350.0, slippage_pct: float = 0.001):
        os.makedirs(LOG_DIR, exist_ok=True)
        self.state_path = os.path.join(LOG_DIR, "paper_state.json")
        self.trades_csv = os.path.join(LOG_DIR, "paper_trades.csv")
        self.equity_csv = os.path.join(LOG_DIR, "paper_equity.csv")
        self.watchlist_csv = os.path.join(LOG_DIR, "paper_watchlist.csv")

        self.initial_cash = float(initial_cash)
        self.cash = float(initial_cash)
        self.slippage_pct = slippage_pct
        self.last_prices: dict = {}
        self.holdings: dict = {}
        self._state_commit_pending = False
        self._last_saved_last_prices: dict = {}

        self._init_csv_files()
        self._load_state()

    def _init_csv_files(self):
        if not os.path.exists(self.trades_csv):
            with open(self.trades_csv, "w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerow([
                    "kst_time", "et_time", "action", "ticker", "shares",
                    "fill_price_usd", "amount_usd", "pnl_usd", "pnl_pct",
                    "cash_after_usd", "total_equity_usd", "reason",
                    "decision_id", "client_order_id", "fill_id", "run_id", "scan_id",
                ])
        else:
            self._ensure_trade_audit_columns()

        with open(self.trades_csv, "r", newline="", encoding="utf-8-sig") as trade_file:
            self.trade_csv_fields = list(csv.reader(trade_file).__next__())

        if not os.path.exists(self.equity_csv):
            with open(self.equity_csv, "w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerow([
                    "et_date", "kst_time", "regime", "cash_usd", "holdings_usd",
                    "total_equity_usd", "total_return_pct", "invested_pct", "open_positions"
                ])

        if not os.path.exists(self.watchlist_csv):
            with open(self.watchlist_csv, "w", newline="", encoding="utf-8-sig") as f:
                csv.writer(f).writerow([
                    "et_date", "kst_time", "regime", "rank", "priority_score", "grade",
                    "ticker", "name", "pattern", "rs_score", "close_usd", "pivot_usd",
                    "stop_usd", "contractions", "fund_summary", "note", "headline"
                ])

    def _ensure_trade_audit_columns(self):
        """Add optional audit IDs to legacy trade CSVs without dropping old rows."""
        required = {"kst_time", "et_time", "action", "ticker", "shares", "fill_price_usd", "reason"}
        with open(self.trades_csv, "r", newline="", encoding="utf-8-sig") as source:
            reader = csv.DictReader(source)
            old_fields = list(reader.fieldnames or [])
            if not old_fields:
                raise ValueError("paper_trades.csv exists but has no readable header")
            missing_core = required - set(old_fields)
            if missing_core:
                raise ValueError(
                    "paper_trades.csv is missing required columns: "
                    + ", ".join(sorted(missing_core))
                )
            new_fields = old_fields + [
                field for field in ("decision_id", "client_order_id", "fill_id", "run_id", "scan_id")
                if field not in old_fields
            ]
            if new_fields == old_fields:
                return
            rows = list(reader)

        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", newline="", encoding="utf-8-sig",
                dir=os.path.dirname(os.path.abspath(self.trades_csv)),
                prefix=".paper_trades_audit_", suffix=".tmp", delete=False,
            ) as target:
                temp_path = target.name
                writer = csv.DictWriter(target, fieldnames=new_fields, extrasaction="ignore")
                writer.writeheader()
                for row in rows:
                    writer.writerow(row)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp_path, self.trades_csv)
        except Exception:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise

    def _append_trade_row(self, row: dict):
        """Append by column name so legacy/custom CSV column order stays intact."""
        with open(self.trades_csv, "a", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=self.trade_csv_fields, extrasaction="ignore"
            )
            writer.writerow(row)
            handle.flush()
            os.fsync(handle.fileno())

    def _load_state(self):
        if os.path.exists(self.state_path):
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            saved_init = float(data.get("initial_cash", self.initial_cash))
            saved_cash = float(data.get("cash", self.cash))
            saved_holdings = data.get("holdings", {})

            if not saved_holdings and abs(saved_cash - saved_init) < 0.01 and abs(saved_init - self.initial_cash) >= 0.01:
                self._save_state()
                print(f"[가상계좌 초기자본 재설정] 초기 자본금: ${self.initial_cash:,.2f}")
                return

            self.initial_cash = saved_init
            self.cash = saved_cash
            self.holdings = saved_holdings
            self.last_prices = data.get("last_prices", {})
            self._last_saved_last_prices = dict(self.last_prices)
            print(
                f"[가상계좌 복원 완료] 현금: ${self.cash:,.2f} | "
                f"보유종목: {list(self.holdings.keys())} | 총 평가액: ${self.get_total_equity():,.2f}"
            )
        else:
            self._save_state()
            print(f"[신규 가상계좌 개설] 초기 자본금: ${self.initial_cash:,.2f}")

    def _save_state(self):
        """Atomically replace the persisted paper account state."""
        data = {
            "initial_cash": round(self.initial_cash, 2),
            "cash": round(self.cash, 2),
            "holdings": self.holdings,
            "last_prices": self.last_prices,
            "updated_kst": datetime.now(KR_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        }
        temp_path = None
        try:
            state_dir = os.path.dirname(os.path.abspath(self.state_path))
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=state_dir,
                prefix=".paper_state_",
                suffix=".tmp",
                delete=False,
            ) as target:
                temp_path = target.name
                json.dump(data, target, ensure_ascii=False, indent=2)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp_path, self.state_path)
            self._last_saved_last_prices = dict(self.last_prices)
            self._state_commit_pending = False
        except Exception as exc:
            self._state_commit_pending = True
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise BrokerPersistenceError(
                "paper_state.json could not be durably committed; stop the paper process."
            ) from exc

    def sync_engine_positions(self, engine):
        from execution_engine import Position
        for ticker, info in self.holdings.items():
            engine.positions[ticker] = Position(
                ticker=ticker,
                shares=float(info["shares"]),
                avg_price=float(info["avg_price"]),
                pivot_price=float(info["pivot_price"]),
                stop_price=float(info["stop_price"]),
                entry_date=datetime.fromisoformat(info["entry_date"]),
                days_held=int(info.get("days_held", 0)),
                tranche=int(info.get("tranche", 1)),
                highest_price=float(info.get("highest_price", info["avg_price"])),
                partial_sold=bool(info.get("partial_sold", False)),
                is_legacy_v41=bool(info.get("is_legacy_v41", False)),
                be_armed=bool(info.get("be_armed", False)),
                eight_week_hold=bool(info.get("eight_week_hold", False)),
                last_counted_date=info.get("last_counted_date", ""),
            )

    def save_engine_positions(self, engine):
        new_holdings = {}
        for ticker, pos in engine.positions.items():
            new_holdings[ticker] = {
                "shares": round(float(pos.shares), 4),
                "avg_price": round(float(pos.avg_price), 4),
                "pivot_price": float(pos.pivot_price),
                "stop_price": float(pos.stop_price),
                "entry_date": (pos.entry_date.isoformat() if hasattr(pos.entry_date, "isoformat") else str(pos.entry_date)),
                "days_held": pos.days_held,
                "tranche": pos.tranche,
                "highest_price": pos.highest_price,
                "partial_sold": bool(getattr(pos, "partial_sold", False)),
                "is_legacy_v41": bool(getattr(pos, "is_legacy_v41", False)),
                "be_armed": bool(getattr(pos, "be_armed", False)),
                "eight_week_hold": bool(getattr(pos, "eight_week_hold", False)),
                "last_counted_date": getattr(pos, "last_counted_date", ""),
            }
        if (
            not self._state_commit_pending
            and new_holdings == self.holdings
            and self.last_prices == self._last_saved_last_prices
        ):
            return False
        self.holdings = new_holdings
        self._save_state()
        return True

    def update_price(self, ticker: str, price: float):
        if price > 0:
            self.last_prices[ticker] = float(price)

    def get_total_equity(self) -> float:
        holdings_val = 0.0
        for ticker, info in self.holdings.items():
            px = self.last_prices.get(ticker, info["avg_price"])
            holdings_val += float(info["shares"]) * px
        return self.cash + holdings_val

    def buy_market(
        self, ticker: str, shares: float, reason: str = "", price: float = None,
        decision_id: str = "", client_order_id: str = "", fill_id: str = "",
        run_id: str = "", scan_id: str = "",
        defer_state_save: bool = False,
    ) -> float:
        ref_px = price or self.last_prices.get(ticker)
        shares = round(float(shares), 4)
        if not ref_px or shares <= 0:
            return 0.0

        fill_price = round(ref_px * (1 + self.slippage_pct), 4)
        cost = round(fill_price * shares, 4)
        if cost > self.cash:
            shares = round(self.cash / fill_price, 4)
            if shares <= 0:
                return 0.0
            cost = round(fill_price * shares, 4)

        self.cash = round(self.cash - cost, 4)
        if ticker in self.holdings:
            old = self.holdings[ticker]
            new_shares = round(float(old["shares"]) + shares, 4)
            new_avg = (old["avg_price"] * float(old["shares"]) + cost) / new_shares
            old["shares"] = new_shares
            old["avg_price"] = round(new_avg, 4)
        else:
            self.holdings[ticker] = {
                "shares": shares,
                "avg_price": fill_price,
                "pivot_price": fill_price,
                "stop_price": round(fill_price * 0.945, 2),
                "entry_date": datetime.now(US_TZ).isoformat(),
            }

        tot_eq = self.get_total_equity()
        kst_str = datetime.now(KR_TZ).strftime("%Y-%m-%d %H:%M:%S")
        et_str = datetime.now(US_TZ).strftime("%Y-%m-%d %H:%M:%S")

        self._state_commit_pending = True
        try:
            self._append_trade_row({
            "kst_time": kst_str, "et_time": et_str, "action": "BUY",
            "ticker": ticker, "shares": shares,
            "fill_price_usd": round(fill_price, 2), "amount_usd": round(cost, 2),
            "pnl_usd": 0.0, "pnl_pct": 0.0,
            "cash_after_usd": round(self.cash, 2),
            "total_equity_usd": round(tot_eq, 2), "reason": reason,
            "decision_id": decision_id, "client_order_id": client_order_id,
            "fill_id": fill_id, "run_id": run_id, "scan_id": scan_id,
        })
        except Exception as exc:
            raise BrokerPersistenceError(
                "paper_trades.csv append failed or is uncertain; stop the paper process."
            ) from exc
        if not defer_state_save:
            self._save_state()
        print(f"[가상 매수 체결 | {kst_str}] {ticker} {shares:.4f}주 @ ${fill_price:,.2f} (${cost:,.2f}) | 사유: {reason}")
        return fill_price

    def sell_market(
        self, ticker: str, shares: float, reason: str = "", price: float = None,
        decision_id: str = "", client_order_id: str = "", fill_id: str = "",
        run_id: str = "", scan_id: str = "",
        defer_state_save: bool = False,
    ) -> float:
        if ticker not in self.holdings or shares <= 0:
            return 0.0

        old = self.holdings[ticker]
        sell_qty = round(min(float(shares), float(old["shares"])), 4)
        ref_px = price or self.last_prices.get(ticker, old["avg_price"])
        fill_price = round(ref_px * (1 - self.slippage_pct), 4)

        proceeds = round(fill_price * sell_qty, 4)
        pnl_usd = (fill_price - old["avg_price"]) * sell_qty
        pnl_pct = (fill_price - old["avg_price"]) / old["avg_price"] * 100.0

        self.cash = round(self.cash + proceeds, 4)
        old["shares"] = round(float(old["shares"]) - sell_qty, 4)
        if old["shares"] <= 0.0001:
            del self.holdings[ticker]

        tot_eq = self.get_total_equity()
        kst_str = datetime.now(KR_TZ).strftime("%Y-%m-%d %H:%M:%S")
        et_str = datetime.now(US_TZ).strftime("%Y-%m-%d %H:%M:%S")

        self._state_commit_pending = True
        try:
            self._append_trade_row({
            "kst_time": kst_str, "et_time": et_str, "action": "SELL",
            "ticker": ticker, "shares": sell_qty,
            "fill_price_usd": round(fill_price, 2), "amount_usd": round(proceeds, 2),
            "pnl_usd": round(pnl_usd, 2), "pnl_pct": round(pnl_pct, 2),
            "cash_after_usd": round(self.cash, 2),
            "total_equity_usd": round(tot_eq, 2), "reason": reason,
            "decision_id": decision_id, "client_order_id": client_order_id,
            "fill_id": fill_id, "run_id": run_id, "scan_id": scan_id,
        })
        except Exception as exc:
            raise BrokerPersistenceError(
                "paper_trades.csv append failed or is uncertain; stop the paper process."
            ) from exc
        if not defer_state_save:
            self._save_state()
        print(
            f"[가상 매도 체결 | {kst_str}] {ticker} {sell_qty:.4f}주 @ ${fill_price:,.2f} | "
            f"손익: ${pnl_usd:+,.2f} ({pnl_pct:+.2f}%) | 사유: {reason}"
        )
        return fill_price


    def is_fractionable(self, ticker: str) -> bool:
        """모의 브로커는 모든 미국 상장 보통주 소수점(0.0001주) 거래 지원"""
        return True

    def close_position(self, ticker: str, price: float, reason: str = ""):
        """소수점 잔량 오차 없이 원장 보유 수량 전량 일괄 청산"""
        tkr = ticker.strip().upper()
        info = (self.positions or {}).get(tkr)
        if not info:
            return None
        rem_shares = float(info.get("shares", 0.0) if isinstance(info, dict) else getattr(info, "shares", 0.0))
        if rem_shares <= 0:
            return None
        return self.sell_market(ticker=tkr, shares=rem_shares, price=price, reason=reason)

    def log_watchlist_snapshot(self, signals: list, regime: str):
        et_date = datetime.now(US_TZ).strftime("%Y-%m-%d")
        kst_str = datetime.now(KR_TZ).strftime("%Y-%m-%d %H:%M:%S")
        with open(self.watchlist_csv, "a", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            for idx, s in enumerate(signals, start=1):
                writer.writerow([
                    et_date, kst_str, regime, idx, s.priority_score, s.fund_grade,
                    s.ticker, s.name, s.pattern_type, s.rs_score, s.close, s.pivot_price,
                    s.suggested_stop, str(s.contractions), s.fund_summary, s.llm_note, s.catalyst_headline
                ])

    def log_daily_equity(self, regime: str):
        et_date = datetime.now(US_TZ).strftime("%Y-%m-%d")
        kst_str = datetime.now(KR_TZ).strftime("%Y-%m-%d %H:%M:%S")
        tot_eq = self.get_total_equity()
        holdings_usd = tot_eq - self.cash
        ret_pct = (tot_eq - self.initial_cash) / self.initial_cash * 100.0
        invested_pct = (holdings_usd / tot_eq * 100.0) if tot_eq > 0 else 0.0

        with open(self.equity_csv, "a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow([
                et_date, kst_str, regime, round(self.cash, 2), round(holdings_usd, 2),
                round(tot_eq, 2), round(ret_pct, 2), round(invested_pct, 1),
                ",".join(self.holdings.keys())
            ])
        print(
            f"[일별 계좌 스냅샷 저장 | {et_date}] 총 평가액: ${tot_eq:,.2f} ({ret_pct:+.2f}%) | "
            f"주식비중: {invested_pct:.1f}% | 보유: {list(self.holdings.keys())}"
        )