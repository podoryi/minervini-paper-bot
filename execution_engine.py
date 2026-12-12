import os
import math
import uuid
from v50_strategy_core import check_v51_sector_and_earnings_guard, check_v51_climax_partial_exit
from v50_strategy_core import V50_CFG, evaluate_v50_exit_action, resolve_effective_v50_regime, ensure_cash_from_sgov
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List
import pandas as pd

from config import TradingConfig
from screener import ScreenerSignal
from risk_manager import RiskManager
from decision_audit import DecisionAuditLogger
from broker_api import BrokerPersistenceError

def calc_composite_score(rs3m: float, rvol: float, rng_ratio: float) -> float:
    """V5.3_G-14_50MA_COMP_H08_P80 복합 주도주 스코어 (100:10:60)"""
    rs_val = float(rs3m) if rs3m is not None else 0.0
    rv_val = min(float(rvol) if rvol is not None else 1.5, 6.0)
    rng_val = float(rng_ratio) if rng_ratio is not None else 0.75
    return (rs_val * 100.0) + (rv_val * 10.0) + ((1.0 - rng_val) * 60.0)


# ==============================================================================
# [V5.3_G CORE] Open Heat 3.5% · -6% 손절 · +10% 본절잠금 · TIER_1 피라미딩 · 20일저점 청산
# ==============================================================================
V53G_VERSION = "V5.3_G-14_50MA_COMP_H08_P80"
OPEN_HEAT_MAX_PCT = 0.035       # 계좌 총자산 대비 미보호(1R 미달) 합산 손절 위험 상한 3.5%
INITIAL_STOP_RISK_PCT = 0.06    # 초기 손절폭 6.0%
BE_TRIGGER_PCT_V53 = 0.10       # +10.0% 도달 시 본절(+0.3%) 잠금 (조기 분할 익절 없음)
TIER1_1R_TRIM_RATIO = 0.00      # [V5.3_G] 조기 부분 익절 폐지 (주도주 100% 추세 추종)
DEFAULT_1R_TRIM_RATIO = 0.00    # [V5.3_G] 조기 부분 익절 폐지
PYRAMID_1R_ADD_RATIO = 0.80     # +10% 본절 잠금 직후 TIER_1 전용 무위험 추가 증액 비율 (+50%)


def _is_spy_below_50ma_v53(default_bear: bool = False) -> bool:
    """SPY 종가가 50일 이동평균선(MA50)을 하회하는 본격 하락 국면인지 판별"""
    try:
        reg_path = os.path.join("paper_logs", "market_regime.json")
        if os.path.exists(reg_path):
            with open(reg_path, encoding="utf-8") as f:
                reg = json.load(f)
            if "spy_below_50ma" in reg:
                return bool(reg["spy_below_50ma"])
            spy_px = float(reg.get("spy_close", reg.get("spy_price", 0.0)) or 0.0)
            spy_ma50 = float(reg.get("spy_ma50", reg.get("ma50", 0.0)) or 0.0)
            if spy_px > 0 and spy_ma50 > 0:
                return spy_px < spy_ma50
    except Exception:
        pass
    try:
        import yfinance as yf
        hist = yf.download("SPY", period="4mo", interval="1d", progress=False, auto_adjust=True)
        if hist is not None and len(hist) >= 50:
            c = hist["Close"].iloc[:, 0] if isinstance(hist["Close"], pd.DataFrame) else hist["Close"]
            return float(c.iloc[-1]) < float(c.rolling(50).mean().iloc[-1])
    except Exception:
        pass
    return default_bear


def calc_open_heat_v52(holdings: dict, total_equity: float) -> tuple[float, float, int]:
    """+10.0% 본절 잠금(be_armed) 전 포지션들의 합산 손절 위험액($, %)과 종목 수 반환 (SGOV 제외)"""
    if not isinstance(holdings, dict) or total_equity <= 0:
        return 0.0, 0.0, 0
    heat_usd = 0.0
    unprotected_cnt = 0
    for tkr, info in holdings.items():
        if str(tkr).upper() in ("SGOV", "BIL", "SHV") or not isinstance(info, dict):
            continue
        shares = float(info.get("shares", 0.0) or 0.0)
        if shares <= 0:
            continue
        if bool(info.get("be_armed", False)):
            continue
        avg_px = float(info.get("avg_price", info.get("entry_price", 0.0)) or 0.0)
        init_cost = float(info.get("init_cost_usd", shares * avg_px) or (shares * avg_px))
        heat_usd += init_cost * INITIAL_STOP_RISK_PCT
        unprotected_cnt += 1
    return heat_usd, (heat_usd / total_equity), unprotected_cnt


def check_open_heat_gate_v52(holdings: dict, total_equity: float, new_alloc_usd: float) -> tuple[bool, str]:
    """신규 매수 주문 집행 전 Open Heat 3.5% 상한 초과 여부 판정"""
    cur_usd, cur_pct, cnt = calc_open_heat_v52(holdings, total_equity)
    add_risk_usd = max(0.0, float(new_alloc_usd)) * INITIAL_STOP_RISK_PCT
    proj_pct = (cur_usd + add_risk_usd) / max(1.0, float(total_equity))
    if proj_pct > OPEN_HEAT_MAX_PCT + 1e-9:
        return False, (
            f"BLOCK_OPEN_HEAT_3_5PCT(현재 {cur_pct*100:.2f}%[{cnt}종목] -> "
            f"진입시 {proj_pct*100:.2f}% > {OPEN_HEAT_MAX_PCT*100:.1f}%)"
        )
    return True, f"PASS_OPEN_HEAT({proj_pct*100:.2f}% <= {OPEN_HEAT_MAX_PCT*100:.1f}%)"


def apply_1r_milestone_v52(
    pos: dict,
    exec_price: float,
    is_bull_regime: bool,
    available_cash: float,
) -> dict:
    """
    [V5.3_G] +10.0% 최초 도달 시:
      1) 조기 분할 익절 없이 물량 100% 보존 + 본절(+0.3%) 잠금
      2) TIER_1(촉매 85점+ / A+) & BULL 레짐 & 가용현금 충족 시 초기 투입금의 +50% 1회 무위험 피라미딩
      3) 통합 평단 위(+0.2%)로 본절 스탑 상향
    """
    shares = float(pos.get("shares", 0.0) or 0.0)
    orig_entry = float(pos.get("entry_price", pos.get("avg_price", exec_price)) or exec_price)
    init_cost = float(pos.get("init_cost_usd", shares * orig_entry) or (shares * orig_entry))
    pos["init_cost_usd"] = init_cost
    pos["entry_price"] = orig_entry

    tier_str = str(pos.get("tier", "")).upper()
    grade_str = str(pos.get("grade", "")).upper()
    cat_score = float(pos.get("catalyst_score", 0.0) or 0.0)
    is_tier1 = (tier_str == "TIER_1") or (grade_str == "A+") or (cat_score >= 85.0)

    pos["be_armed"] = True
    cur_stop = float(pos.get("stop_price", orig_entry * 0.94) or (orig_entry * 0.94))
    base_be_stop = round(orig_entry * 1.003, 4)
    pos["stop_price"] = max(cur_stop, base_be_stop)

    pyramid_shares = 0.0
    pyramid_cost = 0.0
    already_pyramided = bool(pos.get("pyramided", False))
    add_target_usd = round(init_cost * PYRAMID_1R_ADD_RATIO, 2)

    if is_tier1 and (not already_pyramided) and is_bull_regime and shares > 0 and available_cash >= add_target_usd > 0:
        pyramid_cost = add_target_usd
        pyramid_shares = round(pyramid_cost / exec_price, 6)
        rem_cost_basis = (shares * orig_entry) + pyramid_cost
        total_rem_shares = shares + pyramid_shares
        blended_avg = rem_cost_basis / total_rem_shares
        blended_be_stop = round(blended_avg * 1.002, 4)

        pos["shares"] = round(total_rem_shares, 6)
        pos["avg_price"] = round(blended_avg, 4)
        pos["stop_price"] = max(pos["stop_price"], blended_be_stop)
        pos["pyramided"] = True
    else:
        pos["shares"] = round(shares, 6)

    return {
        "is_tier1": is_tier1,
        "trim_ratio": 0.0,
        "trim_shares": 0.0,
        "trim_proceeds": 0.0,
        "pyramided": pyramid_shares > 0,
        "pyramid_shares": pyramid_shares,
        "pyramid_cost": round(pyramid_cost, 2),
        "new_stop_price": pos["stop_price"],
        "new_shares": pos["shares"],
        "new_avg_price": float(pos.get("avg_price", orig_entry)),
    }



@dataclass
class Position:
    ticker: str
    shares: float
    avg_price: float
    pivot_price: float
    stop_price: float
    entry_date: datetime
    days_held: int = 0
    tranche: int = 1
    highest_price: float = 0.0
    partial_sold: bool = False
    is_legacy_v41: bool = False
    last_counted_date: str = ""
    be_armed: bool = False
    eight_week_hold: bool = False
    init_cost_usd: float = 0.0
    pyramided: bool = False
    tier: str = 'TIER_2'
    catalyst_score: float = 0.0


class ExecutionEngine:
    """
    V4.1-SEPA 실전 집행 엔진:
      - 초기 손절: -5.5% (1R)
      - 본절 잠금: +5.5% (1R) 도달 시 +0.3% 스톱 잠금
      - 강세 분할 익절: +11.0% (2R) 도달 시 50% 매도
      - 8주 보유 룰: 진입 후 10거래일 이내 +15.0% 이상 급등 시 최소 40거래일 보유
      - 클라이맥스 매도: +20.0% 이상 수익권 거래량 폭발 급등 또는 대량거래 반전 음봉 시 전량 청산
      - 추세 트레일링: 20MA 종가 이탈 (최대 65거래일)
    """

    def __init__(self, config: TradingConfig, risk_mgr: RiskManager, broker):
        self.cfg = config
        self.risk_mgr = risk_mgr
        self.broker = broker
        from order_router import HybridOrderRouter
        self.router = HybridOrderRouter(self.broker, min_whole_fill_ratio=0.95)
        self.watchlist: Dict[str, ScreenerSignal] = {}
        self.positions: Dict[str, Position] = {}
        self.audit_logger = DecisionAuditLogger()

    def _signal_composite_score(self, sig: ScreenerSignal) -> float:
        rs_raw = float(getattr(sig, "rs_3m", getattr(sig, "rs_return_3m", 0.0)) or 0.0)
        if rs_raw == 0.0:
            rs_pct = float(getattr(sig, "rs_percentile", 0.0) or 0.0)
            rs_raw = max(0.0, (rs_pct - 50.0) / 100.0)
        rvol_v = float(getattr(sig, "rvol", getattr(sig, "vol_ratio", 1.5)) or 1.5)
        rng_v = float(getattr(sig, "rng_ratio", 0.70) or 0.70)
        return calc_composite_score(rs_raw, rvol_v, rng_v)

    def load_watchlist(self, signals: List[ScreenerSignal]):
        filtered = [s for s in signals if s.ticker not in self.positions]
        filtered.sort(key=self._signal_composite_score, reverse=True)
        self.watchlist = {s.ticker: s for s in filtered}

    def _audit_buy_market(self, ticker: str, shares: float, reason: str = "",
                          price: float | None = None, now: datetime | None = None):
        """Call the existing paper broker unchanged and append an add-on fill event."""
        before_shares = None
        try:
            before_shares = float(
                getattr(self.broker, "holdings", {}).get(ticker, {}).get("shares", 0.0)
            )
        except Exception:
            pass

        decision_id = uuid.uuid4().hex
        client_order_id = uuid.uuid4().hex
        fill_id = uuid.uuid4().hex
        scan_id = getattr(self.audit_logger, "current_scan_id", "")
        run_id = self.audit_logger.run_id
        result = self.broker.buy_market(
            ticker, shares, reason=reason, price=price,
            decision_id=decision_id, client_order_id=client_order_id,
            fill_id=fill_id, run_id=run_id, scan_id=scan_id,
            defer_state_save=True,
        )

        after_shares = None
        actual_bought = None
        try:
            after_shares = float(
                getattr(self.broker, "holdings", {}).get(ticker, {}).get("shares", 0.0)
            )
            if before_shares is not None:
                actual_bought = max(0.0, after_shares - before_shares)
        except Exception:
            pass

        self.audit_logger.record(
            stage="ADD_EXECUTION",
            event="ADD_ORDER_FILLED" if result and result > 0 else "ADD_ORDER_NOT_FILLED",
            outcome="FILLED" if result and result > 0 else "NOT_FILLED",
            ticker=ticker,
            reason_code=str(reason or "ADD_ORDER"),
            reason_detail=(
                f"requested_shares={shares}; actual_bought_shares={actual_bought}; "
                f"broker_fill_price={result}; new_broker_shares={after_shares}"
            ),
            now=now,
            market_regime=getattr(self.cfg, "market_regime", ""),
            current_price=price,
            cash_usd=getattr(self.broker, "cash", None),
            open_positions_count=len(self.positions),
            strategy_source="execution_engine",
            target_shares=shares,
            filled_shares=actual_bought,
            fill_price_usd=result if result and result > 0 else None,
            decision_id=decision_id,
            client_order_id=client_order_id,
            fill_id=fill_id if result and result > 0 else "",
            scan_id=scan_id,
        )
        return result

    def _audit_sell_market(self, ticker: str, shares: float, reason: str = "",
                           price: float | None = None, now: datetime | None = None):
        """Call the existing paper broker unchanged and append an execution audit event."""
        before_shares = None
        try:
            before_shares = float(
                getattr(self.broker, "holdings", {}).get(ticker, {}).get("shares", 0.0)
            )
        except Exception:
            pass

        decision_id = uuid.uuid4().hex
        client_order_id = uuid.uuid4().hex
        fill_id = uuid.uuid4().hex
        scan_id = getattr(self.audit_logger, "current_scan_id", "")
        run_id = self.audit_logger.run_id
        result = self.broker.sell_market(
            ticker, shares, reason=reason, price=price,
            decision_id=decision_id, client_order_id=client_order_id,
            fill_id=fill_id, run_id=run_id, scan_id=scan_id,
            defer_state_save=True,
        )

        after_shares = None
        actual_sold = None
        try:
            after_shares = float(
                getattr(self.broker, "holdings", {}).get(ticker, {}).get("shares", 0.0)
            )
            if before_shares is not None:
                actual_sold = max(0.0, before_shares - after_shares)
        except Exception:
            pass

        self.audit_logger.record(
            stage="EXIT_EXECUTION",
            event="EXIT_ORDER_FILLED" if result and result > 0 else "EXIT_ORDER_NOT_FILLED",
            outcome="FILLED" if result and result > 0 else "NOT_FILLED",
            ticker=ticker,
            reason_code=str(reason or "EXIT_ORDER"),
            reason_detail=(
                f"requested_shares={shares}; actual_sold_shares={actual_sold}; "
                f"broker_fill_price={result}; remaining_broker_shares={after_shares}"
            ),
            now=now,
            market_regime=getattr(self.cfg, "market_regime", ""),
            current_price=price,
            cash_usd=getattr(self.broker, "cash", None),
            open_positions_count=len(self.positions),
            strategy_source="execution_engine",
            target_shares=shares,
            filled_shares=actual_sold,
            fill_price_usd=result if result and result > 0 else None,
            decision_id=decision_id,
            client_order_id=client_order_id,
            fill_id=fill_id if result and result > 0 else "",
            scan_id=scan_id,
        )
        return result

    def _build_exit_reason(self, pos: Position, cause: str) -> str:
        tags = []
        if pos.partial_sold:
            tags.append("2R익절")
        if pos.eight_week_hold:
            tags.append("8주룰")
        tags.append(cause)
        return "+".join(tags)


    # ==========================================================================
    # [V5.3_G] Open Heat 3.5% 상한 · TIER_1 30% 익절 · 1R 무위험 피라미딩 메서드
    # ==========================================================================
    def _get_broker_positions_map(self) -> dict:
        if not hasattr(self, "broker"):
            return {}
        pos_obj = getattr(self.broker, "positions", None)
        if isinstance(pos_obj, dict):
            return pos_obj
        if hasattr(self.broker, "get_positions"):
            res = self.broker.get_positions()
            if isinstance(res, dict):
                return res
        return {}

    def _get_total_equity_v52(self) -> float:
        if hasattr(self, "broker"):
            if hasattr(self.broker, "get_total_equity"):
                return float(self.broker.get_total_equity())
            if hasattr(self.broker, "total_equity"):
                return float(self.broker.total_equity)
            cash_val = float(getattr(self.broker, "cash", 0.0) or 0.0)
            pos_map = self._get_broker_positions_map()
            mtm = 0.0
            for tkr, p in pos_map.items():
                sh = float(getattr(p, "shares", 0.0) or 0.0)
                px = float(getattr(p, "last_price", getattr(p, "avg_price", 0.0)) or 0.0)
                mtm += sh * px
            if cash_val + mtm > 0:
                return cash_val + mtm
        return 1350.0

    def _check_squat_filter_v52(self, ticker: str, current_price: float, sig=None, min_clv: float = 0.50) -> tuple[bool, str]:
        day_high = 0.0
        day_low = 0.0
        if sig is not None:
            for hk in ("day_high", "high", "intraday_high"):
                v = getattr(sig, hk, None)
                if v is not None and float(v) > 0:
                    day_high = float(v)
                    break
            for lk in ("day_low", "low", "intraday_low"):
                v = getattr(sig, lk, None)
                if v is not None and float(v) > 0:
                    day_low = float(v)
                    break

        if (day_high <= 0 or day_low <= 0) and hasattr(self, "broker"):
            q_fn = getattr(self.broker, "get_intraday_hl", None)
            if callable(q_fn):
                try:
                    hl = q_fn(ticker)
                    if hl and len(hl) >= 2:
                        day_high, day_low = float(hl[0]), float(hl[1])
                except Exception:
                    pass

        if day_high <= 0 or day_low <= 0:
            try:
                import yfinance as yf
                fi = yf.Ticker(ticker).fast_info
                dh = getattr(fi, "day_high", None) or (fi.get("dayHigh") if isinstance(fi, dict) else None)
                dl = getattr(fi, "day_low", None) or (fi.get("dayLow") if isinstance(fi, dict) else None)
                if dh and dl and float(dh) > 0 and float(dl) > 0:
                    day_high, day_low = float(dh), float(dl)
            except Exception:
                pass

        if day_high <= 0 or day_low <= 0 or day_high <= day_low:
            return True, "PASS_SQUAT_NO_INTRADAY_HL"

        range_pct = (day_high - day_low) / day_low
        if range_pct < 0.005:
            return True, f"PASS_SQUAT_NARROW_RANGE({range_pct*100:.2f}%)"

        clv = max(0.0, min(1.0, (float(current_price) - day_low) / (day_high - day_low)))
        if clv < min_clv:
            return False, (
                f"BLOCK_SQUAT_CLV(CLV={clv*100:.1f}% < {min_clv*100:.0f}% | "
                f"H=${day_high:.2f}, L=${day_low:.2f}, Cur=${current_price:.2f})"
            )
        return True, f"PASS_SQUAT_CLV(CLV={clv*100:.1f}% >= {min_clv*100:.0f}%)"

    def _check_open_heat_gate_v52(self, ticker: str, new_alloc_usd: float) -> tuple[bool, str]:
        if str(ticker).upper() in ("SGOV", "BIL", "SHV"):
            return True, "SGOV_EXEMPT"
        pos_map = self._get_broker_positions_map()
        tot_eq = max(1.0, self._get_total_equity_v52())
        heat_usd = 0.0
        unprotected = 0
        for tkr, p in pos_map.items():
            if str(tkr).upper() in ("SGOV", "BIL", "SHV"):
                continue
            sh = float(getattr(p, "shares", 0.0) or 0.0)
            if sh <= 0 or bool(getattr(p, "be_armed", False)):
                continue
            avg_px = float(getattr(p, "avg_price", 0.0) or 0.0)
            init_c = float(getattr(p, "init_cost_usd", 0.0) or 0.0)
            if init_c <= 0:
                init_c = sh * avg_px
            heat_usd += init_c * 0.06
            unprotected += 1
        proj_pct = (heat_usd + max(0.0, float(new_alloc_usd)) * 0.06) / tot_eq
        if proj_pct > 0.035 + 1e-9:
            return False, (
                f"BLOCK_OPEN_HEAT_3_5PCT(현재 {(heat_usd/tot_eq)*100:.2f}%[{unprotected}종목] -> "
                f"진입시 {proj_pct*100:.2f}% > 3.5%)"
            )
        return True, f"PASS_OPEN_HEAT({proj_pct*100:.2f}% <= 3.5%)"

    def _execute_1r_milestone_v52(self, ticker: str, pos: Position, exec_price: float, eff_regime: str) -> dict:
        orig_avg = float(getattr(pos, "avg_price", exec_price) or exec_price)
        cur_shares = float(getattr(pos, "shares", 0.0) or 0.0)
        init_cost = float(getattr(pos, "init_cost_usd", 0.0) or 0.0)
        if init_cost <= 0:
            init_cost = cur_shares * orig_avg
            pos.init_cost_usd = init_cost

        tier_s = str(getattr(pos, "tier", "TIER_2")).upper()
        cat_sc = float(getattr(pos, "catalyst_score", 0.0) or 0.0)
        if cat_sc <= 0 and os.path.exists(os.path.join("paper_logs", "catalyst_scores.json")):
            try:
                import json as _json
                with open(os.path.join("paper_logs", "catalyst_scores.json"), encoding="utf-8") as _cf:
                    _cdata = _json.load(_cf)
                if isinstance(_cdata, dict) and ticker in _cdata:
                    _item = _cdata[ticker]
                    cat_sc = float(_item.get("score", 0.0)) if isinstance(_item, dict) else float(_item or 0.0)
                    pos.catalyst_score = cat_sc
                    if cat_sc >= 85.0:
                        tier_s = "TIER_1"
                        pos.tier = "TIER_1"
            except Exception:
                pass

        is_tier1 = (tier_s == "TIER_1") or (tier_s == "A+") or (cat_sc >= 85.0)

        # 1) [V5.3_G] 조기 분할 익절 없이 물량 100% 보존 + 본절(+0.3%) 잠금 활성화
        self._arm_breakeven_if_needed(pos)

        # 2) [V5.3_G] TIER_1 전용 + BULL 레짐 + 미증액 상태 시 +50% 무위험 피라미딩
        rem_shares = float(getattr(pos, "shares", cur_shares))
        already_pyr = bool(getattr(pos, "pyramided", False))
        add_usd = round(init_cost * PYRAMID_1R_ADD_RATIO, 2)
        avail_cash = float(getattr(self.broker, "cash", 0.0) or 0.0) if hasattr(self, "broker") else 0.0

        if is_tier1 and (not already_pyr) and str(eff_regime).upper() != "BEAR" and rem_shares > 0 and avail_cash < add_usd and add_usd > 0:
            if "ensure_cash_from_sgov" in globals() and hasattr(self, "broker"):
                try:
                    ensure_cash_from_sgov(self.broker, self, required_usd=add_usd * 1.005)
                    avail_cash = float(getattr(self.broker, "cash", 0.0) or 0.0)
                except BrokerPersistenceError:
                    raise
                except Exception:
                    pass

        pyr_shares = 0.0
        pyr_cost = 0.0
        if is_tier1 and (not already_pyr) and str(eff_regime).upper() != "BEAR" and rem_shares > 0 and avail_cash >= add_usd > 0:
            requested_pyr_shares = round(add_usd / exec_price, 6)
            if requested_pyr_shares > 0 and hasattr(self, "broker") and hasattr(self.broker, "buy_market"):
                before_add_shares = self._broker_holding_shares(ticker)
                fill_price = self._audit_buy_market(
                    ticker, requested_pyr_shares, reason="PYRAMID_10PCT_TIER1_80PCT"
                )
                if fill_price and fill_price > 0:
                    pyr_shares = self._broker_holding_shares(ticker) - before_add_shares
                    if pyr_shares <= 0:
                        raise BrokerPersistenceError(
                            f"{ticker} milestone add returned a fill price but broker holdings did not increase."
                        )
                    pyr_cost = fill_price * pyr_shares
                    tot_rem = rem_shares + pyr_shares
                    blended_avg = ((rem_shares * orig_avg) + pyr_cost) / tot_rem
                    blended_stop = round(blended_avg * 1.002, 4)
                    pos.shares = round(tot_rem, 6)
                    pos.avg_price = round(blended_avg, 4)
                    pos.stop_price = max(float(pos.stop_price), blended_stop)
                    pos.pyramided = True

        return {
            "is_tier1": is_tier1,
            "trim_ratio": 0.0,
            "trim_shares": 0.0,
            "pyramided": pyr_shares > 0,
            "pyramid_shares": pyr_shares,
            "pyramid_cost": pyr_cost,
            "new_avg_price": float(pos.avg_price),
            "new_stop_price": float(pos.stop_price),
        }

    def _arm_breakeven_if_needed(self, pos: Position) -> None:
        pos.be_armed = True
        be_lock = round(pos.avg_price * 1.003, 4)
        if pos.stop_price < be_lock:
            pos.stop_price = be_lock

    def _commit_engine_state(self):
        if hasattr(self.broker, "save_engine_positions"):
            self.broker.save_engine_positions(self)

    def _broker_holding_shares(self, ticker: str) -> float:
        holdings = getattr(self.broker, "holdings", None)
        if not isinstance(holdings, dict):
            raise BrokerPersistenceError(
                "broker holdings are unavailable after a paper fill; account state is uncertain."
            )
        item = holdings.get(ticker)
        if item is None:
            return 0.0
        try:
            shares = float(item.get("shares", 0.0))
        except (AttributeError, TypeError, ValueError) as exc:
            raise BrokerPersistenceError(
                f"broker holdings quantity for {ticker} is unreadable after a paper fill."
            ) from exc
        if not math.isfinite(shares) or shares < 0:
            raise BrokerPersistenceError(
                f"broker holdings quantity for {ticker} is invalid after a paper fill."
            )
        return shares

    def on_intraday_tick(self, *args, **kwargs):
        try:
            result = self._on_intraday_tick_impl(*args, **kwargs)
        except BrokerPersistenceError:
            raise
        except Exception as exc:
            if getattr(self.broker, "_state_commit_pending", False):
                raise BrokerPersistenceError(
                    "strategy processing failed after a paper fill but before its state commit."
                ) from exc
            self._commit_engine_state()
            raise
        self._commit_engine_state()
        return result

    def _on_intraday_tick_impl(
        self,
        ticker: str,
        current_price: float,
        current_vol: float,
        projected_vol: float,
        vol_sma50: float,
        sma20: float,
        prev_high5: float,
        now: datetime,
    ):
        if ticker == 'SGOV':
            return
        equity = self.broker.get_total_equity()

        # ================= [A] 보유 포지션 장중 V4.1-SEPA 관리 =================
        if ticker in self.positions:
            pos = self.positions[ticker]
            pos.highest_price = max(pos.highest_price, current_price)
            gain_pct = (current_price - pos.avg_price) / pos.avg_price if pos.avg_price > 0 else 0.0

            # 기존 저장 포지션 복원 시 stop_price가 본절 이상이면 be_armed 자동 동기화
            if not pos.be_armed and pos.stop_price >= pos.avg_price * 1.002:
                pos.be_armed = True

            # 1) 초기 손절(-5.5%) 또는 1R 달성 후 본절 잠금(+0.3%) 스톱 체결
            if current_price <= pos.stop_price:
                cause = "본절잠금" if pos.be_armed else "손절"
                reason = self._build_exit_reason(pos, cause)
                fill_price = self._audit_sell_market(ticker, pos.shares, reason=reason, now=now)
                if not fill_price or fill_price <= 0:
                    return
                if current_price <= pos.avg_price:
                    self.risk_mgr.record_stop_out(ticker, now)
                del self.positions[ticker]
                return

            # 2) 돌파 확인 2차 분할 진입 (tranche 1 -> 2, +2% 확인 시 잔여 50% 투입)
            if (
                pos.tranche == 1
                and gain_pct >= 0.02
                and (current_vol >= vol_sma50 * 1.3 or projected_vol >= vol_sma50 * 1.35)
            ):
                add_qty = self.risk_mgr.get_confirmation_shares(equity, pos.shares, current_price, pos.stop_price)
                add_audit_context = {
                    "market_regime": getattr(self.cfg, "market_regime", ""),
                    "current_price": current_price,
                    "pivot_price": pos.pivot_price,
                    "cash_usd": getattr(self.broker, "cash", None),
                    "equity_usd": equity,
                    "open_positions_count": len(self.positions),
                    "max_positions_setting": getattr(self.cfg, "max_positions", None),
                    "initial_position_pct": getattr(self.cfg, "initial_position_pct", None),
                    "target_shares": add_qty,
                    "strategy_source": "execution_engine.position_add",
                }
                if add_qty > 0:
                    self.audit_logger.record(
                        stage="ADD_TRIGGER", event="ADD_TRIGGERED", outcome="TRIGGERED",
                        ticker=ticker, reason_code="GAIN_2PCT_AND_VOLUME_CONFIRMATION",
                        reason_detail=(
                            f"gain_pct={gain_pct:.6f}; current_vol={current_vol}; "
                            f"projected_vol={projected_vol}; volume_sma50={vol_sma50}"
                        ),
                        now=now, dedupe_key=("GAIN_2PCT_AND_VOLUME_CONFIRMATION",),
                        **add_audit_context,
                    )
                    ensure_cash_from_sgov(self.broker, self, required_usd=float(add_qty) * float(current_price) * 1.005)
                    # [V5.3_G] 장중 고점 추격(Squat) 방지 필터 검증 (CLV >= 0.50)
                    _sq_ok, _sq_msg = self._check_squat_filter_v52(ticker, float(current_price), locals().get('sig', None))
                    if not _sq_ok:
                        self.audit_logger.record(
                            stage="ADD_GUARD", event="ADD_BLOCKED", outcome="BLOCKED",
                            ticker=ticker, reason_code="SQUAT_FILTER_BLOCKED",
                            reason_detail=str(_sq_msg), now=now,
                            dedupe_key=("SQUAT_FILTER_BLOCKED", str(_sq_msg)),
                            **add_audit_context,
                        )
                        print(f'[V5.3_G] {ticker} 진입 보류: {_sq_msg}')
                        return None
                    # [V5.3_G] 신규 매수 전 계좌 Open Heat 3.5% 상한 검증
                    _oh_ok, _oh_msg = self._check_open_heat_gate_v52(ticker, (float(add_qty) * float(current_price)))
                    if not _oh_ok:
                        self.audit_logger.record(
                            stage="ADD_GUARD", event="ADD_BLOCKED", outcome="BLOCKED",
                            ticker=ticker, reason_code="OPEN_HEAT_LIMIT_BLOCKED",
                            reason_detail=str(_oh_msg), now=now,
                            dedupe_key=("OPEN_HEAT_LIMIT_BLOCKED", str(_oh_msg)),
                            **add_audit_context,
                        )
                        print(f'[V5.3_G] {ticker} 진입 보류: {_oh_msg}')
                        return None
                    before_add_shares = self._broker_holding_shares(ticker)
                    fill_price = self._audit_buy_market(ticker, add_qty, reason="PYRAMID_CONFIRM_100PCT", now=now)
                    if fill_price > 0:
                        actual_add_shares = (
                            self._broker_holding_shares(ticker) - before_add_shares
                        )
                        if actual_add_shares <= 0:
                            raise BrokerPersistenceError(
                                f"{ticker} add returned a fill price but broker holdings did not increase."
                            )
                        total_cost = (pos.avg_price * pos.shares) + (fill_price * actual_add_shares)
                        pos.shares = round(pos.shares + actual_add_shares, 4)
                        pos.avg_price = total_cost / pos.shares
                        pos.tranche = 2
                        sepa_1r_stop = round(pos.avg_price * 0.94, 4)
                        pos.stop_price = max(pos.stop_price, sepa_1r_stop)
                else:
                    self.audit_logger.record(
                        stage="ADD_SIZING", event="ADD_BLOCKED", outcome="BLOCKED",
                        ticker=ticker, reason_code="ZERO_OR_INVALID_ADD_QUANTITY",
                        reason_detail=(
                            f"equity={equity}; shares={pos.shares}; price={current_price}; "
                            f"stop={pos.stop_price}"
                        ),
                        now=now, dedupe_key=("ZERO_OR_INVALID_ADD_QUANTITY",),
                        **add_audit_context,
                    )
                return

            # [V5.0_RAW] 장중 SPY 20MA 이탈(BEAR) 동기화: 비레거시 1R 미달 포지션 즉시 SGOV 대피
            eff_regime_tick = resolve_effective_v50_regime(getattr(self.cfg, 'market_regime', 'BEAR'), is_exit_check=True)
            if eff_regime_tick == 'BEAR' and not getattr(pos, 'is_legacy_v41', False) and not pos.be_armed:
                fill_price = self._audit_sell_market(ticker, pos.shares, reason='BEAR_HARD_SGOV_EVAC', now=now)
                if fill_price and fill_price > 0:
                    del self.positions[ticker]
                return

            # 3) [V5.3_G] +10.0% 도달 시 조기 매도 없이 본절(+0.3%) 잠금 + TIER_1 전용 +50% 피라미딩
            if not pos.be_armed and gain_pct >= BE_TRIGGER_PCT_V53:
                self._execute_1r_milestone_v52(ticker, pos, current_price, eff_regime_tick)

            # 4) 미너비니 8주 보유 룰: 진입 후 10거래일 이내 +15.0% 이상 급등 시 최소 40거래일 보호
            if not pos.eight_week_hold and pos.days_held <= 10 and gain_pct >= 0.15:
                pos.eight_week_hold = True
                self._arm_breakeven_if_needed(pos)

            # 5) [V5.3_G] 초고수익(+40% 이상 & 거래량 2.5배 폭발) 클라이맥스 시에만 절반 수익 보존
            _c_hit, _c_msg = check_v51_climax_partial_exit(
                pos.avg_price, float(locals().get("open_price", 0.0)), current_price,
                (current_vol / vol_sma50) if vol_sma50 > 0 else 0.0, pos.partial_sold
            )
            if _c_hit:
                _c_qty = round(pos.shares * 0.5, 4) if self.cfg.use_fractional_shares else float(int(pos.shares // 2))
                if _c_qty > 0 and self._audit_sell_market(ticker, _c_qty, reason=_c_msg, now=now) > 0:
                    pos.shares = self._broker_holding_shares(ticker)
                    pos.partial_sold = True
                    pos.stop_price = max(pos.stop_price, round(pos.avg_price * 1.003, 4))

            # 6) 장중 클라이맥스(소진) 급등 매도: +20% 이상 수익권 + 거래량 2.5배 폭발
            vol_ratio = (projected_vol / vol_sma50) if vol_sma50 > 0 else 1.0
            if gain_pct >= 0.25 and vol_ratio >= 2.5 and current_price > prev_high5:
                reason = self._build_exit_reason(pos, "클라이맥스(급등)")
                fill_price = self._audit_sell_market(ticker, pos.shares, reason=reason, now=now)
                if fill_price and fill_price > 0:
                    del self.positions[ticker]
            return

        # ================= [B] 감시 종목 피벗 포인트 돌파 진입 =================
        if ticker in self.watchlist:
            sig = self.watchlist[ticker]
            max_buy_price = sig.pivot_price * (1 + self.cfg.max_chase_pct)
            volume_threshold = vol_sma50 * self.cfg.min_breakout_vol_ratio
            price_pass = sig.pivot_price < current_price <= max_buy_price
            volume_pass = projected_vol >= volume_threshold
            audit_context = {
                "market_regime": getattr(self.cfg, "market_regime", ""),
                "current_price": current_price,
                "open_price": None,
                "pivot_price": sig.pivot_price,
                "max_buy_price": max_buy_price,
                "projected_volume": projected_vol,
                "volume_sma50": vol_sma50,
                "volume_ratio": (projected_vol / vol_sma50) if vol_sma50 > 0 else None,
                "sector": getattr(sig, "sector", "Unknown"),
                "cash_usd": getattr(self.broker, "cash", None),
                "equity_usd": equity,
                "open_positions_count": len(self.positions),
                "max_positions_setting": getattr(self.cfg, "max_positions", None),
                "initial_position_pct": getattr(self.cfg, "initial_position_pct", None),
                "strategy_source": "execution_engine.on_intraday_tick",
            }

            if not price_pass or not volume_pass:
                if current_price <= sig.pivot_price:
                    trigger_reason = "PRICE_NOT_ABOVE_PIVOT"
                elif current_price > max_buy_price:
                    trigger_reason = "PRICE_ABOVE_MAX_CHASE"
                else:
                    trigger_reason = "BREAKOUT_VOLUME_BELOW_THRESHOLD"
                self.audit_logger.record(
                    stage="ENTRY_TRIGGER", event="ENTRY_NOT_TRIGGERED",
                    outcome="NOT_TRIGGERED", ticker=ticker,
                    reason_code=trigger_reason,
                    reason_detail=(
                        f"price_pass={price_pass}; volume_pass={volume_pass}; "
                        f"required_volume={volume_threshold:.4f}"
                    ),
                    now=now, dedupe_key=(trigger_reason,),
                    **audit_context,
                )
                return None

            self.audit_logger.record(
                stage="ENTRY_TRIGGER", event="BREAKOUT_TRIGGERED",
                outcome="TRIGGERED", ticker=ticker,
                reason_code="PRICE_AND_VOLUME_BREAKOUT_PASSED",
                now=now, dedupe_key=("PRICE_AND_VOLUME_BREAKOUT_PASSED",),
                **audit_context,
            )

            guard_ok, guard_message = check_v51_sector_and_earnings_guard(
                ticker, list(self.positions.keys())
            )
            if not guard_ok:
                self.audit_logger.record(
                    stage="ENTRY_GUARD", event="ENTRY_BLOCKED", outcome="BLOCKED",
                    ticker=ticker, reason_code="SECTOR_OR_EARNINGS_GUARD_BLOCKED",
                    reason_detail=str(guard_message), now=now,
                    dedupe_key=("SECTOR_OR_EARNINGS_GUARD_BLOCKED", str(guard_message)),
                    **audit_context,
                )
                return None

            risk_ok = self.risk_mgr.can_enter(ticker, now, len(self.positions))
            if not risk_ok:
                stop_out_day = getattr(self.risk_mgr, "stop_out_dates", {}).get(ticker)
                if len(self.positions) >= self.cfg.max_positions:
                    risk_reason = "MAX_POSITIONS_REACHED"
                elif stop_out_day is not None:
                    risk_reason = "REENTRY_COOLDOWN_ACTIVE"
                else:
                    risk_reason = "RISK_MANAGER_REJECTED"
                self.audit_logger.record(
                    stage="ENTRY_GUARD", event="ENTRY_BLOCKED", outcome="BLOCKED",
                    ticker=ticker, reason_code=risk_reason,
                    reason_detail=(
                        f"open_positions={len(self.positions)}; "
                        f"cfg.max_positions={getattr(self.cfg, 'max_positions', None)}; "
                        f"stop_out_date={stop_out_day}"
                    ),
                    now=now, dedupe_key=(risk_reason,),
                    **audit_context,
                )
                return None

            trial_qty = self.risk_mgr.get_trial_shares(
                equity, current_price, sig.suggested_stop
            )
            if trial_qty <= 0:
                self.audit_logger.record(
                    stage="ENTRY_SIZING", event="ENTRY_BLOCKED", outcome="BLOCKED",
                    ticker=ticker, reason_code="ZERO_OR_INVALID_TRIAL_QUANTITY",
                    reason_detail=(
                        f"equity={equity}; price={current_price}; "
                        f"stop={sig.suggested_stop}; initial_position_pct="
                        f"{getattr(self.cfg, 'initial_position_pct', None)}"
                    ),
                    now=now, dedupe_key=("ZERO_OR_INVALID_TRIAL_QUANTITY",),
                    **audit_context,
                )
                return None

            cash_before_unpark = float(getattr(self.broker, "cash", 0.0) or 0.0)
            required_cash = float(trial_qty) * float(current_price) * 1.005
            ensure_cash_from_sgov(
                self.broker, self, required_usd=required_cash
            )
            cash_after_unpark = float(getattr(self.broker, "cash", 0.0) or 0.0)
            audit_context.update({
                "target_shares": trial_qty,
                "cash_usd": cash_after_unpark,
            })
            self.audit_logger.record(
                stage="ENTRY_FUNDING", event="CASH_CHECK_COMPLETED",
                outcome="PASS" if cash_after_unpark >= required_cash else "WARN",
                ticker=ticker,
                reason_code="SGOV_UNPARK_ATTEMPTED" if cash_after_unpark > cash_before_unpark else "CASH_ALREADY_AVAILABLE",
                reason_detail=(
                    f"cash_before={cash_before_unpark:.4f}; "
                    f"cash_after={cash_after_unpark:.4f}; required={required_cash:.4f}"
                ),
                now=now,
                dedupe_key=("CASH_CHECK_COMPLETED",),
                **audit_context,
            )

            # [V5.3_G] 장중 고점 추격(Squat) 방지 필터 검증 (CLV >= 0.50)
            _sq_ok, _sq_msg = self._check_squat_filter_v52(
                ticker, float(current_price), sig
            )
            if not _sq_ok:
                self.audit_logger.record(
                    stage="ENTRY_GUARD", event="ENTRY_BLOCKED", outcome="BLOCKED",
                    ticker=ticker, reason_code="SQUAT_FILTER_BLOCKED",
                    reason_detail=str(_sq_msg), now=now,
                    dedupe_key=("SQUAT_FILTER_BLOCKED", str(_sq_msg)),
                    **audit_context,
                )
                print(f'[V5.3_G] {ticker} 진입 보류: {_sq_msg}')
                return None

            # [V5.3_G] 신규 매수 전 계좌 Open Heat 3.5% 상한 검증
            _oh_ok, _oh_msg = self._check_open_heat_gate_v52(
                ticker, (float(trial_qty) * float(current_price))
            )
            if not _oh_ok:
                self.audit_logger.record(
                    stage="ENTRY_GUARD", event="ENTRY_BLOCKED", outcome="BLOCKED",
                    ticker=ticker, reason_code="OPEN_HEAT_LIMIT_BLOCKED",
                    reason_detail=str(_oh_msg), now=now,
                    dedupe_key=("OPEN_HEAT_LIMIT_BLOCKED", str(_oh_msg)),
                    **audit_context,
                )
                print(f'[V5.3_G] {ticker} 진입 보류: {_oh_msg}')
                return None

            old_broker_shares = self._broker_holding_shares(ticker)

            decision_id = uuid.uuid4().hex
            client_order_id = uuid.uuid4().hex
            fill_id = uuid.uuid4().hex
            scan_id = getattr(self.audit_logger, "current_scan_id", "")
            run_id = self.audit_logger.run_id
            fill_price = self.broker.buy_market(
                ticker, trial_qty, reason=f"PIVOT_TRIAL_{sig.pattern_type}",
                decision_id=decision_id, client_order_id=client_order_id,
                fill_id=fill_id, run_id=run_id, scan_id=scan_id,
                defer_state_save=True,
            )
            if not (fill_price > 0):
                self.audit_logger.record(
                    stage="ENTRY_EXECUTION", event="ENTRY_ORDER_NOT_FILLED",
                    outcome="BLOCKED", ticker=ticker,
                    reason_code="BROKER_RETURNED_NO_FILL",
                    reason_detail=f"requested_shares={trial_qty}; fill_price={fill_price}",
                    now=now, dedupe_key=("BROKER_RETURNED_NO_FILL",),
                    decision_id=decision_id, client_order_id=client_order_id,
                    scan_id=scan_id,
                    **audit_context,
                )
                return None

            actual_broker_shares = (
                self._broker_holding_shares(ticker) - old_broker_shares
            )
            if actual_broker_shares <= 0:
                raise BrokerPersistenceError(
                    f"{ticker} buy returned a fill price but broker holdings did not increase."
                )

            self.audit_logger.record(
                stage="ENTRY_EXECUTION", event="ENTRY_ORDER_FILLED",
                outcome="FILLED", ticker=ticker,
                reason_code="PAPER_BROKER_BUY_FILLED",
                reason_detail=(
                    f"requested_shares={trial_qty}; actual_broker_shares={actual_broker_shares}; "
                    f"fill_price={fill_price}"
                ),
                now=now,
                filled_shares=actual_broker_shares,
                fill_price_usd=fill_price,
                decision_id=decision_id,
                client_order_id=client_order_id,
                fill_id=fill_id,
                scan_id=scan_id,
                **audit_context,
            )
            if actual_broker_shares is not None and abs(actual_broker_shares - trial_qty) > 0.0001:
                self.audit_logger.record(
                    stage="ENTRY_RECONCILIATION", event="BROKER_ENGINE_QUANTITY_MISMATCH",
                    outcome="WARN", ticker=ticker,
                    reason_code="BROKER_FILLED_QUANTITY_DIFFERS_FROM_REQUEST",
                    reason_detail=(
                        f"requested={trial_qty}; broker_position_delta={actual_broker_shares}; "
                        "The existing engine position-size behavior was not modified."
                    ),
                    now=now, dedupe_key=("BROKER_FILLED_QUANTITY_DIFFERS_FROM_REQUEST",),
                    filled_shares=actual_broker_shares,
                    fill_price_usd=fill_price,
                    **audit_context,
                )

            sepa_stop = round(fill_price * 0.94, 4)
            raw_stop = float(sig.suggested_stop or 0.0)
            init_stop = max(raw_stop, sepa_stop) if 0 < raw_stop < fill_price else sepa_stop
            # Persist the quantity actually recorded by the paper broker.
            # Entry sizing and guards remain unchanged.
            self.positions[ticker] = Position(
                ticker=ticker,
                shares=actual_broker_shares,
                avg_price=fill_price,
                pivot_price=sig.pivot_price,
                stop_price=init_stop,
                entry_date=now,
                days_held=0,
                tranche=1,
                highest_price=fill_price,
            )
            del self.watchlist[ticker]

    def on_market_close_check(self, ticker: str, daily_df: pd.DataFrame, now: datetime):
        try:
            result = self._on_market_close_check_impl(ticker, daily_df, now)
        except BrokerPersistenceError:
            raise
        except Exception as exc:
            if getattr(self.broker, "_state_commit_pending", False):
                raise BrokerPersistenceError(
                    "closing-check processing failed after a paper fill but before its state commit."
                ) from exc
            self._commit_engine_state()
            raise
        self._commit_engine_state()
        return result

    def _on_market_close_check_impl(self, ticker: str, daily_df: pd.DataFrame, now: datetime):
        if ticker == 'SGOV':
            return
        if ticker not in self.positions or len(daily_df) < 25:
            return

        pos = self.positions[ticker]
        today_str = now.strftime("%Y-%m-%d")
        if pos.last_counted_date != today_str:
            pos.days_held += 1
            pos.last_counted_date = today_str

        curr = daily_df.iloc[-1]
        prev = daily_df.iloc[-2]
        sma20 = float(daily_df["Close"].rolling(20).mean().iloc[-1])
        sma50 = float(daily_df["Close"].rolling(50).mean().iloc[-1]) if len(daily_df) >= 50 else sma20
        vol_sma50 = float(daily_df["Volume"].rolling(50).mean().iloc[-1]) if len(daily_df) >= 50 else float(daily_df["Volume"].mean())

        c_px = float(curr["Close"])
        o_px = float(curr["Open"])
        h_px = float(curr["High"])
        l_px = float(curr["Low"])
        vol = float(curr["Volume"])
        prev_c = float(prev["Close"])

        pos.highest_price = max(pos.highest_price, h_px, c_px)
        gain_pct = (c_px - pos.avg_price) / pos.avg_price if pos.avg_price > 0 else 0.0
        high_gain_pct = (h_px - pos.avg_price) / pos.avg_price if pos.avg_price > 0 else 0.0

        eff_regime_eod = resolve_effective_v50_regime(getattr(self.cfg, 'market_regime', 'BEAR'), is_exit_check=True)
        low20_px = float(daily_df["Low"].shift(1).rolling(20).min().iloc[-1]) if len(daily_df) >= 21 else 0.0

        # [V5.3_G] 1. 일중 고점 기준 +10.0% 도달 시 본절(+0.3%) 잠금 + TIER_1 전용 +50% 피라미딩
        if not pos.be_armed and high_gain_pct >= BE_TRIGGER_PCT_V53:
            _trigger_px_10 = round(pos.avg_price * (1.0 + BE_TRIGGER_PCT_V53), 4)
            self._execute_1r_milestone_v52(ticker, pos, _trigger_px_10, eff_regime_eod)
        if not pos.eight_week_hold and pos.days_held <= 10 and high_gain_pct >= 0.15:
            pos.eight_week_hold = True
            self._arm_breakeven_if_needed(pos)

        # [V5.3_G-14_50MA_COMP_H08_P80] 2. 이원화 추세 청산 (+15% 이상 50MA / +15% 미만 LOW20)
        if gain_pct >= 0.15:
            if pos.days_held >= 15 and sma50 > 0 and c_px < sma50:
                reason = self._build_exit_reason(pos, "50일선추세이탈(+15%이상)")
                fill_price = self._audit_sell_market(ticker, pos.shares, reason=reason, now=now)
                if fill_price and fill_price > 0:
                    del self.positions[ticker]
                return
        else:
            if pos.days_held >= 5 and low20_px > 0 and c_px < low20_px:
                reason = self._build_exit_reason(pos, "터틀20일저점이탈")
                fill_price = self._audit_sell_market(ticker, pos.shares, reason=reason, now=now)
                if fill_price and fill_price > 0:
                    del self.positions[ticker]
                return

        # [V5.3_G] 3. 시장 국면 조건부 방어 청산
        #   - SPY < 20MA (BEAR): 본절 미확보(not be_armed) 포지션만 즉시 SGOV 대피
        #   - SPY < 50MA (본격 하락장): 본절 확보(be_armed) 주도주도 개별 20MA 종가 이탈 시 수익 보존 청산
        if eff_regime_eod == 'BEAR' and not getattr(pos, 'is_legacy_v41', False):
            if not pos.be_armed:
                fill_price = self._audit_sell_market(ticker, pos.shares, reason='BEAR_HARD_SGOV_EVAC', now=now)
                if fill_price and fill_price > 0:
                    del self.positions[ticker]
                return
            if _is_spy_below_50ma_v53(default_bear=False) and sma20 > 0 and c_px < sma20:
                fill_price = self._audit_sell_market(ticker, pos.shares, reason='SPY_BELOW_50MA_BE_20MA_EXIT', now=now)
                if fill_price and fill_price > 0:
                    del self.positions[ticker]
                return
