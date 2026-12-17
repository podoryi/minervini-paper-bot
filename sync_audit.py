import sys
import io
import json
import os
import urllib.request
from datetime import datetime
import numpy as np
import pandas as pd
import yfinance as yf

MAX_SLOTS = 3
MAX_SLOTS_PER_SECTOR = 2
STOP_LOSS_PCT = -0.08
BREAKEVEN_TRIGGER = 0.15
SUPER_TREND_TRIGGER = 0.30
PROFIT_LOCK_1_TRIG = 0.50
PROFIT_LOCK_1_FLOOR = 0.20
RVOL_REQ = 1.20
MIN_ATR10_PCT = 0.0085
MIN_RANGE20_PCT = 0.035
PILOT_PROFIT_UNLOCK = 0.03
SWAP_MIN_HELD_DAYS = 10
SWAP_MAX_GAIN_PCT = 0.03

WATCHLIST_FILE = "active_watchlist.json"
POSITIONS_FILE = "positions_state.json"
IPO_WATCHLIST_FILE = "ipo_watchlist.json"


def _check_sma_4_6_10(df):
    """WEINSTEIN_W Frontier v1.4: Close > SMA4 > SMA6 > SMA10 ??? ??"""
    try:
        if df is None or len(df) < 10:
            return False, 0.0, 0.0, 0.0
        cl = df["Close"].dropna()
        if len(cl) < 10:
            return False, 0.0, 0.0, 0.0
        c_val = float(cl.iloc[-1])
        s4 = float(cl.rolling(4).mean().iloc[-1])
        s6 = float(cl.rolling(6).mean().iloc[-1])
        s10 = float(cl.rolling(10).mean().iloc[-1])
        return (c_val > s4 > s6 > s10), s4, s6, s10
    except Exception:
        return False, 0.0, 0.0, 0.0

def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)

def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

def resolve_sector_map(watchlist, positions):
    smap = {item["ticker"]: item.get("sector", "Unknown") for item in watchlist}
    for t, p in positions.items():
        if p.get("sector") and p["sector"] != "Unknown":
            smap[t] = p["sector"]

    missing = [t for t in list(positions.keys()) + [x["ticker"] for x in watchlist] if smap.get(t, "Unknown") == "Unknown"]
    if missing:
        try:
            url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            html = urllib.request.urlopen(req, timeout=10).read().decode("utf-8")
            df = pd.read_html(io.StringIO(html))[0]
            df["Symbol"] = df["Symbol"].astype(str).str.replace(".", "-", regex=False).str.strip()
            wiki_map = dict(zip(df["Symbol"], df["GICS Sector"].astype(str).str.strip()))
            for t in missing:
                if t in wiki_map:
                    smap[t] = wiki_map[t]
        except Exception:
            pass
    return smap

def count_sector_slots(positions, sector_map, target_sector, exclude_ticker=None):
    return sum(
        1 for pt, pinfo in positions.items()
        if pt != exclude_ticker and (pinfo.get("sector") or sector_map.get(pt, "Unknown")) == target_sector
    )

def scan_ipo_primary_base(ipo_tickers, is_bull):
    print(" [IPO / Primary Base 전용 보조 모니터] (상장 15~159일 · 20일 고점 돌파 + RVOL >= 1.50x · 메인 슬롯 미간섭)")
    if not ipo_tickers:
        print("  * ipo_watchlist.json에 등록된 감시 티커 없음")
        return

    for t in ipo_tickers:
        try:
            raw = yf.download(t, period="1y", auto_adjust=True, progress=False)
            if raw is None or raw.empty:
                print(f"  * {t:6s} | 데이터 조회 불가 (티커 확인 필요)")
                continue
            if isinstance(raw.columns, pd.MultiIndex):
                raw.columns = raw.columns.get_level_values(0)
            df = raw[["Open", "High", "Low", "Close", "Volume"]].dropna()
            n_days = len(df)

            if n_days < 15:
                print(f"  * {t:6s} | 상장 {n_days:3d}일 차 -> 대기 (최소 15거래일 베이스 형성 필요)")
                continue
            if n_days >= 160:
                print(f"  * {t:6s} | 상장 {n_days:3d}일 차 -> IPO 구간 졸업 (정규 S&P 500 150MA 트랙 전환 대상)")
                continue

            c_px = float(df["Close"].iloc[-1])
            h_px = float(df["High"].iloc[-1])
            l_px = float(df["Low"].iloc[-1])
            o_px = float(df["Open"].iloc[-1])

            lookback = min(20, n_days - 1)
            piv_20 = float(df["High"].iloc[-(lookback + 1):-1].max())
            ipo_high = float(df["High"].max())
            ipo_low = float(df["Low"].min())

            vol_last = float(df["Volume"].iloc[-1])
            vol_avg = float(df["Volume"].iloc[-(lookback + 1):-1].mean())
            rvol = vol_last / vol_avg if vol_avg > 0 else 0.0

            dist_piv = ((c_px / piv_20) - 1) * 100
            dd_from_high = ((c_px / ipo_high) - 1) * 100
            breakout_ok = (h_px > piv_20) and (c_px >= piv_20) and (c_px > o_px) and (rvol >= 1.50)

            if breakout_ok:
                regime_note = "즉시 검토 가능" if is_bull else "신호 발생 (단, 시장 BEAR 주의)"
                sig_str = f"★ PRIMARY BASE 돌파! ({regime_note})"
            else:
                sig_str = f"베이스 형성 중 (피벗까지 {dist_piv:+.2f}%)"

            print(
                f"  * {t:6s} | 상장 {n_days:3d}일 | 현재가 ${c_px:7.2f} | 20일피벗 ${piv_20:7.2f} ({dist_piv:+6.2f}%) "
                f"| 고점대비 {dd_from_high:+6.1f}% | RVOL {rvol:4.2f}x -> {sig_str}"
            )
        except Exception as e:
            print(f"  * {t:6s} | 조회 오류: {e}")

def run_daily_audit():
    wl_data = load_json(WATCHLIST_FILE, {"watchlist": []})
    watchlist = wl_data.get("watchlist", [])
    pos_state = load_json(POSITIONS_FILE, {"bull_streak": 0, "positions": {}})
    positions = pos_state.get("positions", {})
    ipo_data = load_json(IPO_WATCHLIST_FILE, {"tickers": ["ANT"]})
    ipo_tickers = [x.strip().upper() for x in ipo_data.get("tickers", []) if x.strip()]

    sector_map = resolve_sector_map(watchlist, positions)
    for t, p in positions.items():
        if not p.get("sector") or p["sector"] == "Unknown":
            p["sector"] = sector_map.get(t, "Unknown")

    wl_tickers = [x["ticker"] for x in watchlist]
    held_tickers = list(positions.keys())
    all_symbols = sorted(list(set(["SPY", "SGOV"] + wl_tickers + held_tickers)))

    raw = yf.download(all_symbols, period="1y", auto_adjust=True, progress=False, group_by="ticker", threads=True)
    avail = set(raw.columns.get_level_values(0))

    spy = raw["SPY"].dropna()
    spy_close = float(spy["Close"].iloc[-1])
    spy_ma50 = float(spy["Close"].rolling(50).mean().iloc[-1])
    spy_ma150 = float(spy["Close"].rolling(150).mean().iloc[-1])

    is_bull = spy_close >= spy_ma150
    is_strong_bull = is_bull and (spy_ma50 > spy_ma150)

    if is_bull:
        bull_streak = int(pos_state.get("bull_streak", 0)) + 1
        regime_str = "STRONG_BULL (SPY >= 150MA & 50MA > 150MA)" if is_strong_bull else f"EARLY_BULL (Day {bull_streak})"
    else:
        bull_streak = 0
        regime_str = "BEAR (SPY < 150MA -> SGOV 전액 파킹)"

    if not is_bull:
        allowed_slots = 0
    elif is_strong_bull:
        allowed_slots = MAX_SLOTS
    else:
        has_pilot = any(
            ((float(raw[t]["Close"].dropna().iloc[-1]) / p["entry_px"]) - 1 >= PILOT_PROFIT_UNLOCK) or p.get("be_locked", False)
            for t, p in positions.items() if t in avail
        )
        base_slots = 1 if bull_streak == 1 else 2
        allowed_slots = MAX_SLOTS if (len(positions) > 0 and has_pilot) else base_slots

    print("=" * 96)
    print(f" [WEINSTEIN_W Frontier v1.4 일일 감사] {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 96)
    print(f" - 시장 레짐 : {regime_str}")
    print(f" - SPY 지표  : Close ${spy_close:,.2f} | 50MA ${spy_ma50:,.2f} | 150MA ${spy_ma150:,.2f}")
    print(f" - 허용 슬롯 : {len(positions)} / {allowed_slots} 슬롯 사용 중 (최대 {MAX_SLOTS}슬롯 · 동일 섹터 최대 {MAX_SLOTS_PER_SECTOR}슬롯)")
    print("-" * 96)

    laggards_for_swap = []

    if positions:
        print(" [보유 포지션 상태 및 트레일링/스톱/섹터 점검]")
        for t, p in positions.items():
            if t not in avail:
                continue
            df = raw[t].dropna()
            c_px = float(df["Close"].iloc[-1])
            h_px = float(df["High"].iloc[-1])
            ma20 = float(df["Close"].rolling(20).mean().iloc[-1])
            ma50 = float(df["Close"].rolling(50).mean().iloc[-1])

            entry_px = float(p["entry_px"])
            peak_px = max(float(p.get("peak_px", entry_px)), h_px)
            held_days = int(p.get("held_days", 0)) + 1
            cur_ret = (c_px / entry_px) - 1
            peak_ret = (peak_px / entry_px) - 1
            sec_name = p.get("sector", "Unknown")

            be_locked = bool(p.get("be_locked", False)) or (peak_ret >= BREAKEVEN_TRIGGER)
            super_trend = bool(p.get("super_trend", False)) or (peak_ret >= SUPER_TREND_TRIGGER)
            lock1 = bool(p.get("lock1", False)) or (peak_ret >= PROFIT_LOCK_1_TRIG)

            stop_px = float(p.get("stop_px", entry_px * (1 + STOP_LOSS_PCT)))
            if be_locked:
                stop_px = max(stop_px, entry_px * 1.003)
            if lock1:
                stop_px = max(stop_px, entry_px * (1 + PROFIT_LOCK_1_FLOOR))

            trail_mode = "50MA (슈퍼추세 승격)" if super_trend else ("20MA (기본 트레일링)" if be_locked else "초기 손절 대기")
            trail_px = ma50 if super_trend else ma20

            p.update({
                "sector": sec_name,
                "peak_px": round(peak_px, 4),
                "held_days": held_days,
                "be_locked": be_locked,
                "super_trend": super_trend,
                "lock1": lock1,
                "stop_px": round(stop_px, 4)
            })

            status_tag = "HOLD"
            if not is_bull:
                status_tag = "SELL (BEAR 전환 시가 청산)"
            elif c_px <= stop_px:
                status_tag = f"SELL (스톱선 ${stop_px:.2f} 이탈)"
            elif be_locked and c_px < trail_px:
                status_tag = f"SELL ({'50MA' if super_trend else '20MA'} ${trail_px:.2f} 이탈)"

            if not be_locked and held_days >= SWAP_MIN_HELD_DAYS and cur_ret < SWAP_MAX_GAIN_PCT:
                laggards_for_swap.append((cur_ret, t, held_days, sec_name))

            print(f"  * {t:5s} [{sec_name[:14]:14s}] | 수익 {cur_ret*100:+6.2f}% (고점 {peak_ret*100:+6.2f}%) | 보유 {held_days:2d}일 | 스톱 ${stop_px:7.2f} | {trail_mode} -> [{status_tag}]")
    else:
        print(" [보유 포지션 없음] 현재 100% SGOV 파킹 대기 중 (섹터 점유: 0)")

    print("-" * 96)
    print(" [워치리스트 돌파 신호 · M&A 데드존 검증 · 섹터 2슬롯 한도 · Top 3 교체 스캔]")
    breakout_signals = []
    for item in watchlist:
        t = item["ticker"]
        if t in positions or t not in avail:
            continue
        df = raw[t].dropna()
        c_px = float(df["Close"].iloc[-1])
        h_px = float(df["High"].iloc[-1])
        piv_px = float(df["High"].rolling(50).max().shift(1).iloc[-1])
        vol_last = float(df["Volume"].iloc[-1])
        vol20 = float(df["Volume"].rolling(20).mean().iloc[-1])
        rvol = vol_last / vol20 if vol20 > 0 else 0.0

        daily_range = (df["High"] - df["Low"]) / df["Close"].replace(0, np.nan)
        atr10_prev = float(daily_range.rolling(10).mean().shift(1).iloc[-1])
        range20_prev = float((df["High"].rolling(20).max().shift(1).iloc[-1] / df["Low"].rolling(20).min().shift(1).iloc[-1]) - 1)
        sec_name = item.get("sector") or sector_map.get(t, "Unknown")

        sma_ok, sma4, sma6, sma10 = _check_sma_4_6_10(df)
        is_breakout = (h_px > piv_px) and (c_px >= piv_px) and (c_px <= piv_px * 1.05) and (rvol >= RVOL_REQ) and sma_ok
        if is_breakout:
            is_deadzone = (atr10_prev < MIN_ATR10_PCT) or (range20_prev < MIN_RANGE20_PCT)
            breakout_signals.append((item["rank"], t, sec_name, c_px, piv_px, rvol, item.get("is_top3_swap_eligible", False), is_deadzone))

    if not is_bull:
        print("  * 시장 BEAR 상태: 신규 매수 및 교체 전면 중단")
    elif not breakout_signals:
        print("  * 금일 50일 피벗 + RVOL >= 1.20x + SMA4>6>10 충족 신규 돌파 종목 없음")
    else:
        for rank, t, sec_name, c_px, piv_px, rvol, is_top3, is_deadzone in breakout_signals:
            if is_deadzone:
                print(f"  * [#{rank:2d}] {t:5s} [{sec_name[:14]:14s}] | 종가 ${c_px:7.2f} -> BLOCKED (M&A 초저변동성 데드존 의심)")
                continue
            cur_sec_cnt = count_sector_slots(positions, sector_map, sec_name)
            if len(positions) < allowed_slots:
                if cur_sec_cnt >= MAX_SLOTS_PER_SECTOR:
                    action = f"BLOCKED (동일 섹터 '{sec_name}' 이미 {cur_sec_cnt}/{MAX_SLOTS_PER_SECTOR}슬롯 점유)"
                else:
                    denom = max(2 - len(positions), allowed_slots - len(positions))
                    alloc_pct = 100.0 / denom
                    cash_avail = float(sys.argv[1]) if len(sys.argv) > 1 else 1350.0
                    bud = cash_avail / denom
                    px = float(locals().get('close_px', locals().get('c', locals().get('cur_px', 0.0))) or 0.0)
                    if px > 0:
                        whole_sh = int(bud // px)
                        frac_sh = bud / px
                        rem_sh = max(0.0, frac_sh - whole_sh)
                        qty_str = f" | ${bud:,.0f} -> \uc628\uc8fc {whole_sh}\uc8fc + \uc18c\uc218\uc810 {rem_sh:.4f}\uc8fc (\ucd1d {frac_sh:.4f}\uc8fc)"
                    else:
                        qty_str = f" | \uad8c\uc7a5\uae08\uc561 ${bud:,.0f}"
                    action = f"\uc2e0\uaddc \ub9e4\uc218 \uac00\ub2a5 (\uc139\ud130 {cur_sec_cnt+1}/{MAX_SLOTS_PER_SECTOR}\uc2ac\ub86f \u00b7 v1.4 \uad8c\uc7a5(SMA4>6>10): \uac00\uc6a9\ud604\uae08 {alloc_pct:.1f}%{qty_str})"
            else:
                action = "슬롯 만석 대기"
                if allowed_slots == MAX_SLOTS and is_top3 and laggards_for_swap:
                    valid_swaps = [
                        (lret, lt, ldays, lsec) for lret, lt, ldays, lsec in laggards_for_swap
                        if count_sector_slots(positions, sector_map, sec_name, exclude_ticker=lt) < MAX_SLOTS_PER_SECTOR
                    ]
                    if valid_swaps:
                        valid_swaps.sort()
                        lag_ret, lag_t, lag_days, _ = valid_swaps[0]
                        action = f"★ SWAP 교체 발동! 정체종목 {lag_t}({lag_ret*100:+.1f}%, {lag_days}일) 매도 -> {t}({sec_name}) 편입"
                    else:
                        action = f"SWAP 보류 (교체 후 '{sec_name}' 2슬롯 상한 초과)"
            print(f"  * [#{rank:2d}] {t:5s} [{sec_name[:14]:14s}] | 종가 ${c_px:7.2f} (피벗 ${piv_px:7.2f}) | RVOL {rvol:.2f}x -> {action}")

    print("-" * 96)
    scan_ipo_primary_base(ipo_tickers, is_bull)

    pos_state["bull_streak"] = bull_streak
    pos_state["positions"] = positions
    save_json(POSITIONS_FILE, pos_state)
    print("=" * 96)

if __name__ == "__main__":
    run_daily_audit()
