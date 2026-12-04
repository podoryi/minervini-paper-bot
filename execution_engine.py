from v50_strategy_core import check_v51_sector_and_earnings_guard, check_v51_climax_partial_exit
from v50_strategy_core import V50_CFG, evaluate_v50_exit_action, resolve_effective_v50_regime, ensure_cash_from_sgov
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List
import pandas as pd

from config import TradingConfig
from screener import ScreenerSignal
from risk_manager import RiskManager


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
                self._arm_breakeven_if_needed(pos)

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
            self._arm_breakeven_if_needed(pos)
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