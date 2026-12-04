#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V5.0_RAW Strategy Core Module (v50_strategy_core.py)
Backtest Winner (165 US Growth/SEPA Stocks, 2017~2026):
  - CAGR: 23.69% | MDD: -20.53% | Calmar: 1.15 | WinRate: 55.0% | PF: 1.82
Core Rules:
  1. Entry: Stage 2 Uptrend + Within 15% of 52W High + RS >= 88 + RVOL >= 1.40
  2. Sizing: Single-tranche immediate fill (STRONG_BULL: 12%, NORMAL_BULL: 8%, No Pyramiding)
  3. Risk & Exit: -7.5% Stop-Loss, +7.5% (1R) Breakeven Lock (+0.3%), No 2R Partial Sell,
     Hold 100% until Daily Close < 50MA (after 15-day grace period; 8-week hold shield preserved)
  4. Bear Regime Hard SGOV Evacuation: When SPY is in BEAR regime, immediately liquidate
     sub-1R (unprotected) positions at market into SGOV; tighten 1R+ winners to 20MA exit.
"""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class V50Config:
    stop_loss_pct: float = 0.075          # -7.5% 고정 손절
    breakeven_trigger_pct: float = 0.075  # +7.5% (1R) 도달 시 본절 잠금
    breakeven_lock_pct: float = 0.003     # +0.3% 본절 잠금 스탑
    partial_2r_ratio: float = 0.0         # 2R 분할 익절 제거 (전량 추세 홀딩)
    eight_week_trigger_pct: float = 0.150 # 10거래일 내 +15% 급등 시 8주 룰 발동
    eight_week_hold_days: int = 40        # 40거래일 단기 추세 이탈 보호
    trail_50ma_grace_days: int = 15       # 진입 후 15거래일 유예 후 50MA 종가 이탈 청산
    strong_bull_slot_pct: float = 0.12    # STRONG_BULL 단일 슬롯 비중 12%
    normal_bull_slot_pct: float = 0.08    # NORMAL_BULL 단일 슬롯 비중 8%
    use_pyramiding: bool = False          # 2단계 불타기 비활성화 (100% 즉시 진입)
    oneil_min_rs: float = 88.0            # 상대강도(RS) 백분위 최소 88
    oneil_min_rvol: float = 1.40          # 상대거래량(RVOL) 최소 1.40
    oneil_high_52w_ratio: float = 0.85    # 52주 신고가 대비 85% 이상 (고점 대비 -15% 이내)
    bear_hard_sgov_evac: bool = True      # SPY BEAR 전환 시 1R 미달 포지션 즉시 SGOV 대피


V50_CFG = V50Config()


def get_v50_slot_allocation(regime: str, cfg: V50Config = V50_CFG) -> float:
    """시황 레짐별 단일 슬롯 투자 비중 반환."""
    if regime == "STRONG_BULL":
        return cfg.strong_bull_slot_pct
    if regime == "NORMAL_BULL":
        return cfg.normal_bull_slot_pct
    return 0.0


def passes_oneil_v50_entry(
    close: float,
    ma50: float,
    ma150: float,
    ma200: float,
    ma200_prev20: float,
    low_52w: float,
    high_52w: float,
    rs_rank: float,
    rvol: float,
    cfg: V50Config = V50_CFG,
) -> bool:
    """V5.0_RAW O'Neil 주도주 돌파 필터 판정."""
    stage2 = (
        close > ma50 > ma150 > ma200
        and ma200 > ma200_prev20
        and close >= low_52w * 1.30
        and close >= high_52w * cfg.oneil_high_52w_ratio
    )
    return bool(stage2 and rs_rank >= cfg.oneil_min_rs and rvol >= cfg.oneil_min_rvol)


def evaluate_v50_exit_action(
    regime: str,
    avg_price: float,
    cur_price: float,
    day_low: float,
    day_high: float,
    ma20: float,
    ma50: float,
    stop_price: float,
    days_held: int,
    breakeven_locked: bool,
    eight_week_hold: bool,
    is_legacy_v41: bool = False,
    cfg: V50Config = V50_CFG,
) -> dict:
    """
    V5.0_RAW 장중/종가 청산 및 스탑 갱신 판정기.
    is_legacy_v41=True 인 기존 보유 종목(SN, CHYM, GMAB 등)은 BEAR Hard 강제 청산에서 보호 가능.
    """
    new_stop = stop_price
    new_be = breakeven_locked
    new_8w = eight_week_hold

    # 1) SPY BEAR Hard SGOV 대피 (신규 V5.0 포지션 대상)
    if regime == "BEAR" and cfg.bear_hard_sgov_evac and not is_legacy_v41:
        if not new_be:
            return {
                "action": "SELL_ALL",
                "reason": "BEAR_HARD_SGOV_EVAC",
                "new_stop": new_stop,
                "breakeven_locked": new_be,
                "eight_week_hold": new_8w,
            }
        if cur_price < ma20:
            return {
                "action": "SELL_ALL",
                "reason": "BEAR_TIGHT_20MA_EXIT",
                "new_stop": new_stop,
                "breakeven_locked": new_be,
                "eight_week_hold": new_8w,
            }

    # 2) 고정 손절(-7.5%) 또는 본절 스탑(+0.3%) 터치
    if day_low <= new_stop or cur_price <= new_stop:
        return {
            "action": "SELL_ALL",
            "reason": "BE_LOCK_EXIT" if new_be else "STOP_LOSS_7.5PCT",
            "new_stop": new_stop,
            "breakeven_locked": new_be,
            "eight_week_hold": new_8w,
        }

    # 3) 1R(+7.5%) 도달 시 본절(+0.3%) 잠금
    if not new_be and max(cur_price, day_high) >= avg_price * (1.0 + cfg.breakeven_trigger_pct):
        new_be = True
        new_stop = max(new_stop, avg_price * (1.0 + cfg.breakeven_lock_pct))

    # 4) 8주 보유 룰 (10거래일 내 +15% 급등 시 40거래일 단기 이탈 유예)
    if not new_8w and days_held <= 10 and max(cur_price, day_high) >= avg_price * (1.0 + cfg.eight_week_trigger_pct):
        new_8w = True

    # 5) 50MA 종가 이탈 청산 (진입 15거래일 유예 및 8주 룰 보호 적용)
    in_8w_shield = new_8w and (days_held < cfg.eight_week_hold_days)
    if days_held >= cfg.trail_50ma_grace_days and not in_8w_shield and cur_price < ma50:
        return {
            "action": "SELL_ALL",
            "reason": "TRAIL_50MA_EXIT",
            "new_stop": new_stop,
            "breakeven_locked": new_be,
            "eight_week_hold": new_8w,
        }

    return {
        "action": "HOLD",
        "reason": None,
        "new_stop": new_stop,
        "breakeven_locked": new_be,
        "eight_week_hold": new_8w,
    }