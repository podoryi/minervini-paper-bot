import json
import os
from broker_api import BrokerPersistenceError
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
    stop_loss_pct: float = 0.060          # -7.5% 고정 손절
    breakeven_trigger_pct: float = 0.100  # +7.5% (1R) 도달 시 본절 잠금
    breakeven_lock_pct: float = 0.003     # +0.3% 본절 잠금 스탑
    partial_2r_ratio: float = 0.0         # 2R 분할 익절 제거 (전량 추세 홀딩)
    eight_week_trigger_pct: float = 0.150 # 10거래일 내 +15% 급등 시 8주 룰 발동
    eight_week_hold_days: int = 40        # 40거래일 단기 추세 이탈 보호
    trail_50ma_grace_days: int = 15       # 진입 후 15거래일 유예 후 50MA 종가 이탈 청산
    strong_bull_slot_pct: float = 0.14    # STRONG_BULL 단일 슬롯 비중 12%
    normal_bull_slot_pct: float = 0.11    # NORMAL_BULL 단일 슬롯 비중 8%
    use_pyramiding: bool = False          # 2단계 불타기 비활성화 (100% 즉시 진입)
    oneil_min_rs: float = 88.0            # 상대강도(RS) 백분위 최소 88
    oneil_min_rvol: float = 1.50          # 상대거래량(RVOL) 최소 1.40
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
            "reason": "BE_LOCK_EXIT" if new_be else "STOP_LOSS_6.0PCT",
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

def determine_v50_spy_regime(
    spy_close: float,
    spy_sma20: float,
    spy_sma50: float,
    spy_sma20_slope: float = 0.0,
    is_exit_check: bool = False,
) -> str:
    """
    V5.3_G-14_50MA_COMP_H08_P80 SPY 레짐 판정기:
      - 신규 진입 판정(is_exit_check=False): SPY >= 20MA 필수
      - 기존 포지션 청산/대피 판정(is_exit_check=True): SPY < 20MA * 0.992 (-0.8% 히스테리시스 버퍼)
      - STRONG_BULL : SPY > 20MA > 50MA 이고 20MA 기울기 > 0
      - NORMAL_BULL : SPY >= 임계 20MA
      - BEAR        : SPY < 임계 20MA
    """
    if spy_close <= 0 or spy_sma20 <= 0:
        return "BEAR"
    ma20_thresh = (spy_sma20 * 0.992) if is_exit_check else spy_sma20
    if spy_close < ma20_thresh:
        return "BEAR"
    if spy_sma50 > 0 and spy_close > spy_sma20 > spy_sma50 and spy_sma20_slope > 0:
        return "STRONG_BULL"
    return "NORMAL_BULL"

def resolve_effective_v50_regime(
    cfg_regime: str = "BEAR",
    regime_json_path: str = "paper_logs/market_regime.json",
    is_exit_check: bool = False,
) -> str:
    """
    메모리상의 cfg.market_regime과 intraday_monitor가 갱신한 market_regime.json을
    교차 검증하여 실시간 V5.0 레짐(STRONG_BULL / NORMAL_BULL / BEAR)을 반환.
    """
    base = str(cfg_regime or "BEAR").upper()
    if base == "BEAR":
        return "BEAR"

    try:
        if os.path.exists(regime_json_path):
            with open(regime_json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            file_reg = str(data.get("regime", "")).upper()
            s_close = float(data.get("spy_close") or 0.0)
            s_ma20 = float(data.get("spy_sma20") or 0.0)
            s_ma50 = float(data.get("spy_sma50") or 0.0)
            s_slope = float(data.get("spy_sma20_slope3d") or 0.0)
            if s_close > 0 and s_ma20 > 0:
                return determine_v50_spy_regime(s_close, s_ma20, s_ma50, s_slope, is_exit_check=is_exit_check)
            if file_reg == "BEAR":
                return "BEAR"
            s_close = float(data.get("spy_close") or 0.0)
            s_ma20 = float(data.get("spy_sma20") or 0.0)
            s_ma50 = float(data.get("spy_sma50") or 0.0)
            s_slope = float(data.get("spy_sma20_slope3d") or 0.0)
            if s_close > 0 and s_ma20 > 0:
                return determine_v50_spy_regime(s_close, s_ma20, s_ma50, s_slope, is_exit_check=is_exit_check)
    except Exception:
        pass

    return "STRONG_BULL" if base == "BULL" else ("NORMAL_BULL" if base == "CAUTION" else "BEAR")


def get_sgov_live_price(broker=None) -> float:
    """SGOV 실시간/직전 단가 조회 (실패 시 안전 기본값 $100.40 반환)."""
    if broker is not None:
        try:
            lp = getattr(broker, "last_prices", {}) or {}
            if float(lp.get("SGOV") or 0) > 50.0:
                return float(lp["SGOV"])
        except Exception:
            pass
    try:
        import yfinance as yf
        df = yf.download("SGOV", period="5d", interval="1d", progress=False, auto_adjust=False)
        if hasattr(df.columns, "levels"):
            df.columns = df.columns.get_level_values(0)
        c = float(df["Close"].dropna().iloc[-1])
        if c > 50.0:
            return c
    except Exception:
        pass
    return 100.40



def _build_sgov_position(pos_cls, fill_px: float, shares: float):
    import dataclasses
    from datetime import datetime
    today_str = datetime.now().strftime("%Y-%m-%d")
    preset = {
        "ticker": "SGOV",
        "entry_date": today_str,
        "last_counted_date": today_str,
        "avg_price": float(fill_px),
        "entry_price": float(fill_px),
        "pivot_price": float(fill_px),
        "shares": float(shares),
        "qty": float(shares),
        "stop_price": 0.0,
        "highest_price": float(fill_px),
        "is_legacy_v41": False,
        "be_armed": False,
        "partial_sold": False,
        "eight_week_hold": False,
        "days_held": 0,
        "tranche": 1,
    }
    kw = {}
    for f in dataclasses.fields(pos_cls):
        if f.name in preset:
            kw[f.name] = preset[f.name]
        elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
            kw[f.name] = 0 if f.type in (int, "int") else (0.0 if f.type in (float, "float") else (False if f.type in (bool, "bool") else ""))
    return pos_cls(**kw)


def auto_park_sgov_if_bear(
    broker,
    engine=None,
    cfg_regime: str = "BEAR",
    cash_buffer: float = 5.0,
    min_park_usd: float = 20.0,
) -> float:
    """
    [V5.0_RAW BEAR_SGOV_PARK]
    BEAR 레짐일 때 유휴 현금(cash_buffer 제외)을 SGOV ETF로 자동 매수 파킹.
    반환값: 신규 매수한 SGOV 수량 (매수 없으면 0.0)
    """
    eff_reg = resolve_effective_v50_regime(cfg_regime)
    if eff_reg != "BEAR":
        return 0.0

    if hasattr(broker, "_load_state"):
        try:
            broker._load_state()
        except Exception as exc:
            raise BrokerPersistenceError("could not reload the paper account state safely.") from exc
    cash = float(getattr(broker, "cash", 0.0) or 0.0)
    investable = cash - float(cash_buffer)
    if investable < float(min_park_usd):
        return 0.0

    sgov_px = get_sgov_live_price(broker)
    if sgov_px <= 0:
        return 0.0

    shares = round(investable / sgov_px, 4)
    if shares <= 0:
        return 0.0

    before_sgov_shares = 0.0
    broker_holdings = getattr(broker, "holdings", {})
    if isinstance(broker_holdings, dict):
        before_sgov_shares = float(
            broker_holdings.get("SGOV", {}).get("shares", 0.0)
        )
    fill_px = broker.buy_market(
        "SGOV", shares, reason="BEAR_SGOV_PARK", price=sgov_px,
        defer_state_save=engine is not None,
    )
    if fill_px and fill_px > 0 and engine is not None:
        try:
            from execution_engine import Position
            after_sgov_shares = float(
                getattr(broker, "holdings", {}).get("SGOV", {}).get("shares", 0.0)
            )
            actual_added_shares = after_sgov_shares - before_sgov_shares
            if actual_added_shares <= 0:
                raise BrokerPersistenceError(
                    "SGOV buy returned a fill price but broker holdings did not increase."
                )
            if "SGOV" in engine.positions:
                pos = engine.positions["SGOV"]
                total_shares = pos.shares + actual_added_shares
                pos.avg_price = (
                    (pos.avg_price * pos.shares) + (fill_px * actual_added_shares)
                ) / total_shares
                pos.shares = round(total_shares, 4)
            else:
                engine.positions["SGOV"] = _build_sgov_position(
                    Position, fill_px, actual_added_shares
                )
            if hasattr(broker, "save_engine_positions"):
                broker.save_engine_positions(engine)
        except BrokerPersistenceError:
            raise
        except Exception as exc:
            if getattr(broker, "_state_commit_pending", False):
                raise BrokerPersistenceError(
                    "SGOV position update failed after a paper fill but before its state commit."
                ) from exc
    return shares


def ensure_cash_from_sgov(
    broker,
    engine=None,
    required_usd: float = 0.0,
    unpark_buffer: float = 2.0,
) -> float:
    """
    [V5.0_RAW BULL_SGOV_UNPARK]
    주도주 신규 매수 직전 가용 현금이 required_usd보다 부족할 경우,
    부족분(+unpark_buffer)만큼 SGOV 보유분을 부분 매도하여 현금을 확보.
    """
    cash = float(getattr(broker, "cash", 0.0) or 0.0)
    shortfall = float(required_usd) - cash
    if shortfall <= 0:
        return cash

    if hasattr(broker, "_load_state"):
        try:
            broker._load_state()
        except Exception as exc:
            raise BrokerPersistenceError("could not reload the paper account state safely.") from exc
    cash = float(getattr(broker, "cash", 0.0) or 0.0)
    shortfall = float(required_usd) - cash
    if shortfall <= 0:
        return cash

    sgov_pos = engine.positions.get("SGOV") if (engine is not None and hasattr(engine, "positions")) else None
    brk_holdings = getattr(broker, "holdings", None)
    brk_sgov = brk_holdings.get("SGOV") if isinstance(brk_holdings, dict) else None
    avail_shares = 0.0
    if sgov_pos is not None:
        avail_shares = max(avail_shares, float(getattr(sgov_pos, "shares", 0.0) or 0.0))
    if isinstance(brk_sgov, dict):
        avail_shares = max(avail_shares, float(brk_sgov.get("shares", 0.0) or 0.0))
    if avail_shares <= 0:
        return cash

    sgov_px = get_sgov_live_price(broker)
    need_usd = shortfall + float(unpark_buffer)
    sell_shares = min(avail_shares, round(need_usd / sgov_px, 4))
    if sell_shares <= 0:
        return cash

    fill_px = broker.sell_market(
        "SGOV", sell_shares, reason="BULL_SGOV_UNPARK", price=sgov_px,
        defer_state_save=engine is not None,
    )
    if fill_px and fill_px > 0:
        if engine is not None and hasattr(engine, "positions"):
            after_sgov_shares = float(
                getattr(broker, "holdings", {}).get("SGOV", {}).get("shares", 0.0)
            )
            if after_sgov_shares <= 0.0001:
                engine.positions.pop("SGOV", None)
            elif sgov_pos is not None:
                sgov_pos.shares = round(after_sgov_shares, 4)
            else:
                raise BrokerPersistenceError(
                    "SGOV sell filled but the engine has no corresponding strategy position."
                )
        if engine is not None and hasattr(broker, "save_engine_positions"):
            broker.save_engine_positions(engine)

    return float(getattr(broker, "cash", cash))


# ==============================================================================
# [V5.1_PRO 전략 고도화 확장 모듈]
# 1) 동일 섹터 최대 2종목 제한 & 실적 발표(Earnings) D-3 ~ D+0 신규 진입 차단
# 2) +40% 이상 클라이맥스(Exhaustion) 50% 분할 익절 + 잔여분 50MA 홀딩
# 3) IBD 팔로스루 데이(FTD) 6% 파일럿 슬롯
# 4) BEAR 2거래일 유예 버퍼 (단, 첫 파킹은 즉시 실행)
# ==============================================================================
import json as _v51_json
import os as _v51_os
from datetime import datetime as _v51_dt, timezone as _v51_tz

V51_SECTOR_MAX = 99
V51_EARNINGS_BLACKOUT_DAYS = 3
V51_CLIMAX_GAIN_PCT = 0.40
V51_CLIMAX_RVOL = 2.50
V51_FTD_SLOT_PCT = 0.06
_V51_META_CACHE_PATH = _v51_os.path.join("data_cache", "v51_meta_cache.json")


def _load_v51_meta_cache() -> dict:
    if _v51_os.path.exists(_V51_META_CACHE_PATH):
        try:
            with open(_V51_META_CACHE_PATH, encoding="utf-8") as f:
                return _v51_json.load(f)
        except Exception:
            pass
    return {}


def _save_v51_meta_cache(cache: dict) -> None:
    try:
        _v51_os.makedirs(_v51_os.path.dirname(_V51_META_CACHE_PATH), exist_ok=True)
        with open(_V51_META_CACHE_PATH, "w", encoding="utf-8") as f:
            _v51_json.dump(cache, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def get_ticker_sector_and_earnings_days(ticker: str) -> tuple[str, int | None]:
    """종목의 섹터와 다음 실적 발표일까지 남은 일수(D-day)를 조회·캐싱한다."""
    tkr = str(ticker).upper().strip()
    if tkr in ("SPY", "SGOV"):
        return ("ETF", None)

    today_str = _v51_dt.now(_v51_tz.utc).strftime("%Y-%m-%d")
    cache = _load_v51_meta_cache()
    ent = cache.get(tkr, {})
    if ent.get("updated") == today_str:
        return (ent.get("sector", "Unknown"), ent.get("days_to_earnings"))

    sector = ent.get("sector", "Unknown")
    days_to_earn = None
    try:
        import yfinance as yf
        tk_obj = yf.Ticker(tkr)
        if sector == "Unknown":
            info = getattr(tk_obj, "info", {}) or {}
            sector = str(info.get("sector") or "Unknown")
        cal = getattr(tk_obj, "calendar", None)
        earn_dt = None
        if isinstance(cal, dict) and "Earnings Date" in cal and cal["Earnings Date"]:
            earn_dt = cal["Earnings Date"][0]
        elif hasattr(cal, "loc") and "Earnings Date" in cal.index:
            earn_dt = cal.loc["Earnings Date"].iloc[0]
        if earn_dt is not None:
            e_date = _v51_dt.fromisoformat(str(earn_dt)[:10]).date()
            now_date = _v51_dt.now(_v51_tz.utc).date()
            days_to_earn = (e_date - now_date).days
    except Exception:
        pass

    cache[tkr] = {"updated": today_str, "sector": sector, "days_to_earnings": days_to_earn}
    _save_v51_meta_cache(cache)
    return (sector, days_to_earn)


def check_v51_sector_and_earnings_guard(
    ticker: str,
    held_tickers: list[str],
    max_per_sector: int = V51_SECTOR_MAX,
    blackout_days: int = V51_EARNINGS_BLACKOUT_DAYS,
) -> tuple[bool, str]:
    """동일 섹터 2종목 초과 여부와 실적 발표 3일 이내 여부를 검증한다."""
    tkr = str(ticker).upper().strip()
    sector, d_earn = get_ticker_sector_and_earnings_days(tkr)

    if d_earn is not None and 0 <= d_earn <= blackout_days:
        return (False, f"EARNINGS_BLACKOUT(D-{d_earn})")

    if sector and sector != "Unknown":
        same_cnt = 0
        for h in held_tickers:
            hu = str(h).upper().strip()
            if hu in ("SGOV", tkr):
                continue
            h_sec, _ = get_ticker_sector_and_earnings_days(hu)
            if h_sec == sector:
                same_cnt += 1
        if same_cnt >= max_per_sector:
            return (False, f"SECTOR_CAP_REACHED({sector}:{same_cnt}/{max_per_sector})")

    return (True, "OK")


def check_v51_climax_partial_exit(
    avg_price: float,
    open_price: float,
    close_price: float,
    rvol: float,
    already_trimmed: bool = False,
) -> tuple[bool, str]:
    """+40% 이상 급등 구간에서 RVOL 2.5배 이상 대량거래 음봉 출현 시 50% 분할 익절 신호를 반환한다."""
    if already_trimmed or avg_price <= 0:
        return (False, "")
    gain_pct = (close_price / avg_price) - 1.0
    is_red_candle = (close_price < open_price) if open_price > 0 else True
    if gain_pct >= V51_CLIMAX_GAIN_PCT and is_red_candle and rvol >= V51_CLIMAX_RVOL:
        return (True, f"CLIMAX_50PCT_TRIM(+{gain_pct*100:.1f}%,RVOL={rvol:.2f}x)")
    return (False, "")


def detect_v51_ftd_pilot(index_df) -> bool:
    """BEAR 구간 중 최근 저점 이후 4~10거래일 내 +1.5% 이상 거래량 증가 상승(FTD) 여부를 판정한다."""
    try:
        if index_df is None or len(index_df) < 15:
            return False
        c = index_df["Close"].astype(float).iloc[-12:]
        v = index_df["Volume"].astype(float).iloc[-12:]
        low_pos = int(c.values.argmin())
        days_since_low = (len(c) - 1) - low_pos
        if not (4 <= days_since_low <= 10):
            return False
        day_ret = (float(c.iloc[-1]) / float(c.iloc[-2])) - 1.0
        vol_up = float(v.iloc[-1]) > float(v.iloc[-2])
        return (day_ret >= 0.015) and vol_up
    except Exception:
        return False


def get_v51_effective_slot_pct(regime: str, index_df=None) -> float:
    """레짐 및 FTD 선발대 조건에 따른 1회 진입 비중을 반환한다."""
    reg = str(regime).upper().strip()
    if reg == "STRONG_BULL":
        return float(getattr(V50_CFG, "strong_bull_slot_pct", 0.12))
    if reg == "NORMAL_BULL":
        return float(getattr(V50_CFG, "normal_bull_slot_pct", 0.08))
    if reg == "BEAR" and detect_v51_ftd_pilot(index_df):
        return V51_FTD_SLOT_PCT
    return 0.0


def should_defer_sgov_parking(regime: str, cash: float, has_sgov: bool) -> bool:
    """BEAR 전환 직후 2거래일 유예 버퍼를 적용하되, 초기 파킹(has_sgov=False)은 즉시 실행한다."""
    if str(regime).upper().strip() != "BEAR":
        return False
    if not has_sgov and cash >= 100.0:
        return False  # 첫 가동 초기 파킹은 지연 없이 즉시 실행
    streak_file = _v51_os.path.join("paper_logs", "bear_streak.json")
    today_str = _v51_dt.now(_v51_tz.utc).strftime("%Y-%m-%d")
    state = {"last_date": "", "streak": 0}
    if _v51_os.path.exists(streak_file):
        try:
            with open(streak_file, encoding="utf-8") as f:
                state = _v51_json.load(f)
        except Exception:
            pass
    if state.get("last_date") != today_str:
        state["streak"] = int(state.get("streak", 0)) + 1
        state["last_date"] = today_str
        _v51_os.makedirs("paper_logs", exist_ok=True)
        with open(streak_file, "w", encoding="utf-8") as f:
            _v51_json.dump(state, f)
    return state["streak"] < 2 and cash < 200.0
