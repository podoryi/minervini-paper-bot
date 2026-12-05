from v50_strategy_core import check_v51_sector_and_earnings_guard, check_v51_climax_partial_exit
from v50_strategy_core import V50_CFG, evaluate_v50_exit_action, resolve_effective_v50_regime, ensure_cash_from_sgov
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List
import pandas as pd

from config import TradingConfig
from screener import ScreenerSignal
from risk_manager import RiskManager

# ==============================================================================
# [V5.2_PRO UPGRADE] Open Heat 2.5% 상한 · TIER_1 30% 익절 · 1R 무위험 피라미딩
# ==============================================================================
OPEN_HEAT_MAX_PCT = 0.025       # 계좌 총자산 대비 미보호(1R 미달) 합산 손절 위험 상한 2.5%
INITIAL_STOP_RISK_PCT = 0.055   # 초기 손절폭 5.5%
TIER1_1R_TRIM_RATIO = 0.30      # TIER_1 / A+ / 고촉매(85점+) 1R 도달 시 30%만 1차 익절
DEFAULT_1R_TRIM_RATIO = 0.50    # 일반 TIER_2 1R 도달 시 50% 1차 익절
PYRAMID_1R_ADD_RATIO = 0.50     # 1R 본절 잠금 직후 무위험 추가 증액 비율 (+50%)


def calc_open_heat_v52(holdings: dict, total_equity: float) -> tuple[float, float, int]:
    """1R(+5.5%) 본절 잠금(be_armed) 전 포지션들의 합산 손절 위험액($, %)과 종목 수 반환"""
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
    """신규 매수 주문 집행 전 Open Heat 2.5% 상한 초과 여부 판정"""
    cur_usd, cur_pct, cnt = calc_open_heat_v52(holdings, total_equity)
    add_risk_usd = max(0.0, float(new_alloc_usd)) * INITIAL_STOP_RISK_PCT
    proj_pct = (cur_usd + add_risk_usd) / max(1.0, float(total_equity))
    if proj_pct > OPEN_HEAT_MAX_PCT + 1e-9:
        return False, (
            f"BLOCK_OPEN_HEAT_2_5PCT(현재 {cur_pct*100:.2f}%[{cnt}종목] -> "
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
    +5.5%(1R) 최초 도달 시:
      1) TIER_1(촉매 85점+ / A+) 30% 익절 vs 일반 50% 익절
      2) BULL 레짐 & 가용현금 충족 시 초기 투입금의 +50% 1회 무위험 피라미딩
      3) 통합 평단 위(+0.1%)로 본절 스탑 상향 (미증액 시 +0.3% 잠금)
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

    trim_ratio = TIER1_1R_TRIM_RATIO if is_tier1 else DEFAULT_1R_TRIM_RATIO
    trim_shares = round(shares * trim_ratio, 6)
    trim_proceeds = trim_shares * exec_price
    rem_shares = max(0.0, shares - trim_shares)

    pos["be_armed"] = True
    cur_stop = float(pos.get("stop_price", orig_entry * 0.945) or (orig_entry * 0.945))
    base_be_stop = round(orig_entry * 1.003, 4)
    pos["stop_price"] = max(cur_stop, base_be_stop)

    pyramid_shares = 0.0
    pyramid_cost = 0.0
    already_pyramided = bool(pos.get("pyramided", False))
    add_target_usd = round(init_cost * PYRAMID_1R_ADD_RATIO, 2)

    if (not already_pyramided) and is_bull_regime and rem_shares > 0 and available_cash >= add_target_usd > 0:
        pyramid_cost = add_target_usd
        pyramid_shares = round(pyramid_cost / exec_price, 6)
        rem_cost_basis = (rem_shares * orig_entry) + pyramid_cost
        total_rem_shares = rem_shares + pyramid_shares
        blended_avg = rem_cost_basis / total_rem_shares
        blended_be_stop = round(blended_avg * 1.001, 4)

        pos["shares"] = round(total_rem_shares, 6)
        pos["avg_price"] = round(blended_avg, 4)
        pos["stop_price"] = max(pos["stop_price"], blended_be_stop)
        pos["pyramided"] = True
    else:
        pos["shares"] = round(rem_shares, 6)

    return {
        "is_tier1": is_tier1,
        "trim_ratio": trim_ratio,
        "trim_shares": trim_shares,
        "trim_proceeds": round(trim_proceeds, 2),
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
        self.watchlist: Dict[str, ScreenerSignal] = {}
        self.positions: Dict[str, Position] = {}

    def load_watchlist(self, signals: List[ScreenerSignal]):
        self.watchlist = {s.ticker: s for s in signals if s.ticker not in self.positions}

    def _build_exit_reason(self, pos: Position, cause: str) -> str:
        tags = []
        if pos.partial_sold:
            tags.append("2R익절")
        if pos.eight_week_hold:
            tags.append("8주룰")
        tags.append(cause)
        return "+".join(tags)


    # ==========================================================================
    # [V5.2_PRO] Open Heat 2.5% 상한 · TIER_1 30% 익절 · 1R 무위험 피라미딩 메서드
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
            heat_usd += init_c * 0.055
            unprotected += 1
        proj_pct = (heat_usd + max(0.0, float(new_alloc_usd)) * 0.055) / tot_eq
        if proj_pct > 0.025 + 1e-9:
            return False, (
                f"BLOCK_OPEN_HEAT_2_5PCT(현재 {(heat_usd/tot_eq)*100:.2f}%[{unprotected}종목] -> "
                f"진입시 {proj_pct*100:.2f}% > 2.5%)"
            )
        return True, f"PASS_OPEN_HEAT({proj_pct*100:.2f}% <= 2.5%)"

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
        trim_ratio = 0.30 if is_tier1 else 0.50
        trim_shares = round(cur_shares * trim_ratio, 6)

        # 1) 1R 차등 1차 익절 집행 (TIER_1 30% vs 일반 50%)
        if trim_shares > 0 and hasattr(self, "broker") and hasattr(self.broker, "sell_market"):
            trim_tag = f"TAKE_PROFIT_1R_{int(trim_ratio*100)}PCT"
            self.broker.sell_market(ticker, trim_shares, reason=trim_tag)

        # 2) 기본 본절(+0.3%) 잠금 활성화
        self._arm_breakeven_if_needed(pos)

        # 3) BULL 레짐 & 미증액 상태 & 가용현금(SGOV 인출 포함) 충족 시 +50% 무위험 피라미딩
        rem_shares = float(getattr(pos, "shares", max(0.0, cur_shares - trim_shares)))
        already_pyr = bool(getattr(pos, "pyramided", False))
        add_usd = round(init_cost * 0.50, 2)
        avail_cash = float(getattr(self.broker, "cash", 0.0) or 0.0) if hasattr(self, "broker") else 0.0

        if (not already_pyr) and str(eff_regime).upper() != "BEAR" and rem_shares > 0 and avail_cash < add_usd and add_usd > 0:
            if "ensure_cash_from_sgov" in globals() and hasattr(self, "broker"):
                try:
                    ensure_cash_from_sgov(self.broker, self, required_usd=add_usd * 1.005)
                    avail_cash = float(getattr(self.broker, "cash", 0.0) or 0.0)
                except Exception:
                    pass

        pyr_shares = 0.0
        pyr_cost = 0.0
        if (not already_pyr) and str(eff_regime).upper() != "BEAR" and rem_shares > 0 and avail_cash >= add_usd > 0:
            pyr_shares = round(add_usd / exec_price, 6)
            if pyr_shares > 0 and hasattr(self, "broker") and hasattr(self.broker, "buy_market"):
                self.broker.buy_market(ticker, pyr_shares, reason="PYRAMID_1R_RISK_FREE_50PCT")
                pyr_cost = add_usd
                tot_rem = rem_shares + pyr_shares
                blended_avg = ((rem_shares * orig_avg) + pyr_cost) / tot_rem
                blended_stop = round(blended_avg * 1.001, 4)
                pos.avg_price = round(blended_avg, 4)
                pos.stop_price = max(float(pos.stop_price), blended_stop)
                pos.pyramided = True

        return {
            "is_tier1": is_tier1,
            "trim_ratio": trim_ratio,
            "trim_shares": trim_shares,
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

    def on_intraday_tick(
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
                self.broker.sell_market(ticker, pos.shares, reason=reason)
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
                if add_qty > 0:
                    ensure_cash_from_sgov(self.broker, self, required_usd=float(add_qty) * float(current_price) * 1.005)
                    # [V5.2_PRO] 장중 고점 추격(Squat) 방지 필터 검증 (CLV >= 0.50)
                    _sq_ok, _sq_msg = self._check_squat_filter_v52(ticker, float(current_price), locals().get('sig', None))
                    if not _sq_ok:
                        print(f'[V5.2_PRO] {ticker} 진입 보류: {_sq_msg}')
                        return None
                    # [V5.2_PRO] 신규 매수 전 계좌 Open Heat 2.5% 상한 검증
                    _oh_ok, _oh_msg = self._check_open_heat_gate_v52(ticker, (float(add_qty) * float(current_price)))
                    if not _oh_ok:
                        print(f'[V5.2_PRO] {ticker} 진입 보류: {_oh_msg}')
                        return None
                    fill_price = self.broker.buy_market(ticker, add_qty, reason="PYRAMID_CONFIRM_100PCT")
                    if fill_price > 0:
                        total_cost = (pos.avg_price * pos.shares) + (fill_price * add_qty)
                        pos.shares = round(pos.shares + add_qty, 4)
                        pos.avg_price = total_cost / pos.shares
                        pos.tranche = 2
                        sepa_1r_stop = round(pos.avg_price * 0.945, 4)
                        pos.stop_price = max(pos.stop_price, sepa_1r_stop)
                return

            # [V5.0_RAW] 장중 SPY 20MA 이탈(BEAR) 동기화: 비레거시 1R 미달 포지션 즉시 SGOV 대피
            eff_regime_tick = resolve_effective_v50_regime(getattr(self.cfg, 'market_regime', 'BEAR'))
            if eff_regime_tick == 'BEAR' and not getattr(pos, 'is_legacy_v41', False) and not pos.be_armed:
                self.broker.sell_market(ticker, pos.shares, reason='BEAR_HARD_SGOV_EVAC')
                return

            # 3) 1R(+5.5%) 도달 시 본절(+0.3%) 잠금 활성화
            if not pos.be_armed and gain_pct >= V50_CFG.breakeven_trigger_pct:
                self._execute_1r_milestone_v52(ticker, pos, current_price, eff_regime_tick)
            # 4) 미너비니 8주 보유 룰: 진입 후 10거래일 이내 +15.0% 이상 급등 시 최소 40거래일 보유
            if not pos.eight_week_hold and pos.days_held <= 10 and gain_pct >= 0.15:
                pos.eight_week_hold = True
                self._arm_breakeven_if_needed(pos)

            # 4.5) V5.1 +40% 이상 클라이맥스(RVOL 2.5x+) 50% 분할 익절
            _c_hit, _c_msg = check_v51_climax_partial_exit(
                pos.avg_price, float(locals().get("open_price", 0.0)), current_price,
                (current_vol / vol_sma50) if vol_sma50 > 0 else 0.0, pos.partial_sold
            )
            if _c_hit:
                _c_qty = round(pos.shares * 0.5, 4) if self.cfg.use_fractional_shares else float(int(pos.shares // 2))
                if _c_qty > 0 and self.broker.sell_market(ticker, _c_qty, reason=_c_msg) > 0:
                    pos.shares = round(pos.shares - _c_qty, 4)
                    pos.partial_sold = True
                    pos.stop_price = max(pos.stop_price, round(pos.avg_price * 1.003, 4))

            # 5) 2R(+11.0%) 강세 속 50% 분할 익절 + 본절 잠금
            if V50_CFG.partial_2r_ratio > 0 and not pos.partial_sold and gain_pct >= 0.110:
                sell_qty = round(pos.shares * 0.5, 4) if self.cfg.use_fractional_shares else float(int(pos.shares // 2))
                if sell_qty > 0:
                    self.broker.sell_market(ticker, sell_qty, reason="2R익절")
                    pos.shares = round(pos.shares - sell_qty, 4)
                    pos.partial_sold = True
                    self._arm_breakeven_if_needed(pos)
                    if pos.shares <= 0:
                        del self.positions[ticker]
                        return

            # 6) 장중 클라이맥스(소진) 급등 매도: +20% 이상 수익권 + 거래량 2.5배 폭발
            vol_ratio = (projected_vol / vol_sma50) if vol_sma50 > 0 else 1.0
            if gain_pct >= 0.25 and vol_ratio >= 2.5 and current_price > prev_high5:
                reason = self._build_exit_reason(pos, "클라이맥스(급등)")
                self.broker.sell_market(ticker, pos.shares, reason=reason)
                del self.positions[ticker]
            return

        # ================= [B] 감시 종목 피벗 포인트 돌파 진입 =================
        if ticker in self.watchlist:
            sig = self.watchlist[ticker]
            max_buy_price = sig.pivot_price * (1 + self.cfg.max_chase_pct)

            if (
                sig.pivot_price < current_price <= max_buy_price
                and projected_vol >= vol_sma50 * self.cfg.min_breakout_vol_ratio
            ):
                if check_v51_sector_and_earnings_guard(ticker, list(self.positions.keys()))[0] and self.risk_mgr.can_enter(ticker, now, len(self.positions)):
                    trial_qty = self.risk_mgr.get_trial_shares(equity, current_price, sig.suggested_stop)
                    if trial_qty > 0:
                        ensure_cash_from_sgov(self.broker, self, required_usd=float(trial_qty) * float(current_price) * 1.005)
                        # [V5.2_PRO] 장중 고점 추격(Squat) 방지 필터 검증 (CLV >= 0.50)
                        _sq_ok, _sq_msg = self._check_squat_filter_v52(ticker, float(current_price), locals().get('sig', None))
                        if not _sq_ok:
                            print(f'[V5.2_PRO] {ticker} 진입 보류: {_sq_msg}')
                            return None
                        # [V5.2_PRO] 신규 매수 전 계좌 Open Heat 2.5% 상한 검증
                        _oh_ok, _oh_msg = self._check_open_heat_gate_v52(ticker, (float(trial_qty) * float(current_price)))
                        if not _oh_ok:
                            print(f'[V5.2_PRO] {ticker} 진입 보류: {_oh_msg}')
                            return None
                        fill_price = self.broker.buy_market(ticker, trial_qty, reason=f"PIVOT_TRIAL_{sig.pattern_type}")
                        if fill_price > 0:
                            sepa_stop = round(fill_price * 0.945, 4)
                            raw_stop = float(sig.suggested_stop or 0.0)
                            init_stop = max(raw_stop, sepa_stop) if 0 < raw_stop < fill_price else sepa_stop
                            self.positions[ticker] = Position(
                                ticker=ticker,
                                shares=trial_qty,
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

        # 일중 고점 기준 1R 본절잠금 및 8주 보유 룰 동기화
        if not pos.be_armed and high_gain_pct >= V50_CFG.breakeven_trigger_pct:
            _trigger_px_1r = round(pos.avg_price * (1.0 + V50_CFG.breakeven_trigger_pct), 4)
            self._execute_1r_milestone_v52(ticker, pos, _trigger_px_1r, eff_regime_eod)
        if not pos.eight_week_hold and pos.days_held <= 10 and high_gain_pct >= 0.15:
            pos.eight_week_hold = True
            self._arm_breakeven_if_needed(pos)

        # 1. 클라이맥스(소진) 고점 매도: +20% 이상 수익권에서 거래량 폭발 급등 또는 대량거래 반전 음봉
        day_chg_pct = ((c_px - prev_c) / prev_c) if prev_c > 0 else 0.0
        vol_ratio = (vol / vol_sma50) if vol_sma50 > 0 else 1.0
        rng = h_px - l_px
        close_pos = ((c_px - l_px) / rng) if rng > 0 else 0.5

        is_climax_blowoff = (gain_pct >= 0.20 and day_chg_pct >= 0.10 and vol_ratio >= 2.5)
        is_climax_reversal = (gain_pct >= 0.20 and close_pos <= 0.25 and vol_ratio >= 2.0 and c_px < o_px)
        if is_climax_blowoff or is_climax_reversal:
            cause = "클라이맥스(급등)" if is_climax_blowoff else "클라이맥스(반전)"
            reason = self._build_exit_reason(pos, cause)
            self.broker.sell_market(ticker, pos.shares, reason=reason)
            del self.positions[ticker]
            return

        # 2. 20MA 종가 이탈 트레일링 (8주 보유 룰 발동 종목은 40거래일 이전 단기 흔들림 무시)
        can_trail_exit = (not pos.eight_week_hold) or (pos.days_held >= 40)
        # [V5.0_RAW] SPY BEAR 전환 시 신규(비레거시) 1R 미달 포지션 즉시 SGOV 대피 / 1R+는 20MA 타이트 방어
        eff_regime_eod = resolve_effective_v50_regime(getattr(self.cfg, 'market_regime', 'BEAR'))
        if eff_regime_eod == 'BEAR' and not getattr(pos, 'is_legacy_v41', False):
            if not pos.be_armed:
                self.broker.sell_market(ticker, pos.shares, reason='BEAR_HARD_SGOV_EVAC')
                return
            if sma20 > 0 and c_px < sma20:
                self.broker.sell_market(ticker, pos.shares, reason='BEAR_TIGHT_20MA_EXIT')
                return
        # [V5.0_RAW] 무익절 50MA 추세 트레일링 (진입 15거래일 유예 + 8주 룰 보호)
        if can_trail_exit and pos.days_held >= V50_CFG.trail_50ma_grace_days:
            if sma50 > 0 and c_px < sma50:
                reason = self._build_exit_reason(pos, "20MA이탈")
                self.broker.sell_market(ticker, pos.shares, reason=reason)
                del self.positions[ticker]
                return

        # 3. 최대 보유 상한 65거래일 만기 청산
        if pos.days_held >= 65:
            reason = self._build_exit_reason(pos, "65일만기")
            self.broker.sell_market(ticker, pos.shares, reason=reason)
            del self.positions[ticker]