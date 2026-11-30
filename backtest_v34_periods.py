#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minervini V3.4 필터 적용 기간별(1개월 / 3개월 / 1년) 백테스트 검증기 (backtest_v34_periods.py)
- V3.4 TIER_1 재료 필터 + V3.0 SPY 이중 게이트 + V3.2 RVOL(+40%)·추격(+2.5%) 제한 + V3.1 순본절(+3.0%->+0.3%) 규칙을
  최근 1개월(21거래일), 3개월(63거래일), 1년(252거래일) 일봉 데이터에 적용해 필터 미적용 대조군과 비교합니다.
"""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

try:
    import pandas as pd
    import yfinance as yf
except ImportError:
    print("[오류] pandas 또는 yfinance가 설치되어 있지 않습니다.")
    sys.exit(1)

KST = timezone(timedelta(hours=9))
WL_PATH = os.path.join("paper_logs", "active_watchlist.json")
SCORES_PATH = os.path.join("paper_logs", "catalyst_scores.json")

INITIAL_CAPITAL = 1350.0
SLOT_SIZE = 108.0
STOP_LOSS_PCT = -5.5
BE_TRIGGER_PCT = 3.0
BE_LOCK_PCT = 0.3
TARGET_1R_PCT = 5.5
ROUND_TRIP_COST_PCT = 0.27
MAX_HOLD_DAYS = 12


def load_universe() -> tuple[list[str], set[str], set[str]]:
    if not os.path.exists(WL_PATH):
        raise FileNotFoundError(f"{WL_PATH} 파일이 없습니다.")
    with open(WL_PATH, "r", encoding="utf-8-sig") as f:
        wl = json.load(f)

    all_tickers = []
    for item in wl:
        if isinstance(item, dict):
            t = str(item.get("ticker", item.get("symbol", ""))).upper().strip()
            if t:
                all_tickers.append(t)
    all_tickers = sorted(set(all_tickers))

    tier1_set = set()
    if os.path.exists(SCORES_PATH):
        with open(SCORES_PATH, "r", encoding="utf-8-sig") as f:
            sc_data = json.load(f).get("scores", {})
        for t, info in sc_data.items():
            if isinstance(info, dict) and info.get("tier") == "TIER_1":
                tier1_set.add(t.upper().strip())

    if not tier1_set:
        tier1_set = {t for t in all_tickers if t in ("SN", "KNSA", "TGTX", "HAE")}

    noise_set = set(all_tickers) - tier1_set
    return all_tickers, tier1_set, noise_set


def download_clean_history(tickers: list[str], days_back: int = 420) -> dict[str, pd.DataFrame]:
    start_dt = (datetime.now(KST).date() - timedelta(days=days_back)).strftime("%Y-%m-%d")
    end_dt = (datetime.now(KST).date() + timedelta(days=2)).strftime("%Y-%m-%d")

    cache = {}
    for tkr in tickers:
        try:
            df = yf.Ticker(tkr).history(start=start_dt, end=end_dt, interval="1d", auto_adjust=False)
            if df is None or df.empty:
                continue
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = [c[0] for c in df.columns]
            df = df[["Open", "High", "Low", "Close", "Volume"]].dropna().copy()
            df.index = pd.to_datetime(df.index).tz_localize(None)
            df["SMA10"] = df["Close"].rolling(10).mean()
            df["SMA20"] = df["Close"].rolling(20).mean()
            df["SMA50"] = df["Close"].rolling(50).mean()
            df["SMA20_SLOPE3"] = df["SMA20"] - df["SMA20"].shift(3)
            df["AVG_VOL50"] = df["Volume"].rolling(50).mean()
            df["PIVOT20"] = df["High"].shift(1).rolling(20).max()
            # VCP 응축 근사: 직전 10일 고저 변동폭이 20일 변동폭보다 축소
            rng10 = (df["High"].shift(1).rolling(10).max() - df["Low"].shift(1).rolling(10).min()) / df["Close"].shift(1)
            rng20 = (df["High"].shift(1).rolling(20).max() - df["Low"].shift(1).rolling(20).min()) / df["Close"].shift(1)
            df["IS_TIGHT"] = rng10 <= (rng20 * 0.85)
            cache[tkr] = df
        except Exception:
            continue
    return cache


def simulate_trades(
    hist_map: dict[str, pd.DataFrame],
    spy_df: pd.DataFrame,
    target_tickers: set[str],
    lookback_bars: int,
    use_spy_gate: bool,
    min_rvol: float,
    max_chase_pct: float,
) -> dict:
    spy_dates = spy_df.index[-lookback_bars:]
    if len(spy_dates) == 0:
        return {"trades": 0, "win_rate": 0.0, "pf": 0.0, "avg_ret": 0.0, "tot_usd": 0.0, "cum_pct": 0.0, "mdd_pct": 0.0}

    start_date = spy_dates[0]
    end_date = spy_dates[-1]

    trades = []
    for tkr in sorted(target_tickers):
        df = hist_map.get(tkr)
        if df is None or df.empty:
            continue

        sub_idx = df.index[(df.index >= start_date) & (df.index <= end_date)]
        cooldown_until = None

        for dt in sub_idx:
            if cooldown_until is not None and dt <= cooldown_until:
                continue

            row = df.loc[dt]
            piv = float(row["PIVOT20"]) if pd.notna(row["PIVOT20"]) else 0.0
            avg_v = float(row["AVG_VOL50"]) if pd.notna(row["AVG_VOL50"]) else 0.0
            sma50 = float(row["SMA50"]) if pd.notna(row["SMA50"]) else 0.0
            if piv <= 0 or avg_v <= 0 or sma50 <= 0:
                continue

            # 기본 상승 추세(Stage 2 근사): 종가 > 50MA 및 단기 응축(IS_TIGHT)
            if float(row["Close"]) <= sma50 or not bool(row["IS_TIGHT"]):
                continue

            # 돌파 조건: 고가가 20일 피벗 돌파 & 종가가 피벗 상회
            if float(row["High"]) <= piv or float(row["Close"]) < piv:
                continue

            # 거래량 배수(RVOL) 필터
            rvol = float(row["Volume"]) / avg_v
            if rvol < min_rvol:
                continue

            # 장중 체결 현실화: 시가(Open)가 피벗 대비 +max_chase_pct% 이내에서 출발해야 피벗 돌파 시 체결 가능
            open_ext_pct = (float(row["Open"]) - piv) / piv * 100.0
            if open_ext_pct > max_chase_pct:
                continue

            # V3.0 SPY 이중 마켓 게이트
            if use_spy_gate and dt in spy_df.index:
                srow = spy_df.loc[dt]
                s_close = float(srow["Close"])
                s_20 = float(srow["SMA20"]) if pd.notna(srow["SMA20"]) else 0.0
                s_50 = float(srow["SMA50"]) if pd.notna(srow["SMA50"]) else 0.0
                s_slp = float(srow["SMA20_SLOPE3"]) if pd.notna(srow["SMA20_SLOPE3"]) else 0.0
                if s_20 > 0 and s_close < s_20:
                    continue
                if s_50 > 0 and (s_close < s_50 and s_slp < 0):
                    continue

            # 진입 체결가: 피벗가와 당일 시가 중 높은 가격 (추격 상한 내 체결)
            entry_px = max(piv, float(row["Open"]))
            if (entry_px - piv) / piv * 100.0 > max_chase_pct:
                entry_px = piv * (1.0 + max_chase_pct / 100.0)

            # 향후 최대 MAX_HOLD_DAYS 거래일 동안 V3.1 청산 규칙 시뮬레이션
            pos_loc = df.index.get_loc(dt)
            fwd = df.iloc[pos_loc + 1 : pos_loc + 1 + MAX_HOLD_DAYS]
            if fwd.empty:
                continue

            stop_px = entry_px * (1.0 + STOP_LOSS_PCT / 100.0)
            be_trig_px = entry_px * (1.0 + BE_TRIGGER_PCT / 100.0)
            be_lock_px = entry_px * (1.0 + BE_LOCK_PCT / 100.0)
            t1r_px = entry_px * (1.0 + TARGET_1R_PCT / 100.0)

            be_armed = False
            half_sold = False
            realized_pct = 0.0
            exit_dt = fwd.index[-1]

            for f_dt, f_row in fwd.iterrows():
                exit_dt = f_dt
                lo = float(f_row["Low"])
                hi = float(f_row["High"])
                cl = float(f_row["Close"])
                op = float(f_row["Open"])
                s10 = float(f_row["SMA10"]) if pd.notna(f_row["SMA10"]) else 0.0

                cur_stop = be_lock_px if be_armed else stop_px

                # 1) 손절 또는 순본절 터치 확인
                if lo <= cur_stop:
                    fill_stop = min(op, cur_stop) if op < cur_stop else cur_stop
                    rem_weight = 0.5 if half_sold else 1.0
                    realized_pct += ((fill_stop - entry_px) / entry_px * 100.0) * rem_weight
                    break

                # 2) +3.0% 도달 시 순본절(+0.3%) 무장
                if hi >= be_trig_px:
                    be_armed = True

                # 3) +5.5%(1R) 도달 시 절반 분할 익절
                if not half_sold and hi >= t1r_px:
                    realized_pct += TARGET_1R_PCT * 0.5
                    half_sold = True

                # 4) 절반 익절 후 10일선 종가 이탈 시 잔여 물량 추세 청산
                if half_sold and s10 > 0 and cl < s10:
                    realized_pct += ((cl - entry_px) / entry_px * 100.0) * 0.5
                    break
            else:
                last_cl = float(fwd.iloc[-1]["Close"])
                rem_weight = 0.5 if half_sold else 1.0
                realized_pct += ((last_cl - entry_px) / entry_px * 100.0) * rem_weight

            net_pct = realized_pct - ROUND_TRIP_COST_PCT
            net_usd = SLOT_SIZE * (net_pct / 100.0)
            trades.append({"entry_dt": dt, "exit_dt": exit_dt, "ticker": tkr, "net_pct": net_pct, "net_usd": net_usd})
            cooldown_until = exit_dt

    if not trades:
        return {"trades": 0, "win_rate": 0.0, "pf": 0.0, "avg_ret": 0.0, "tot_usd": 0.0, "cum_pct": 0.0, "mdd_pct": 0.0}

    trades.sort(key=lambda x: x["exit_dt"])
    wins = [t["net_usd"] for t in trades if t["net_usd"] > 0]
    losses = [t["net_usd"] for t in trades if t["net_usd"] <= 0]
    win_rate = len(wins) / len(trades) * 100.0
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.9 if gross_win > 0 else 0.0)
    avg_ret = sum(t["net_pct"] for t in trades) / len(trades)
    tot_usd = sum(t["net_usd"] for t in trades)
    cum_pct = (tot_usd / INITIAL_CAPITAL) * 100.0

    # 자산 곡선 기반 최대 낙폭(MDD) 계산
    eq = INITIAL_CAPITAL
    peak = INITIAL_CAPITAL
    max_dd = 0.0
    for t in trades:
        eq += t["net_usd"]
        if eq > peak:
            peak = eq
        dd = (eq - peak) / peak * 100.0
        if dd < max_dd:
            max_dd = dd

    return {
        "trades": len(trades),
        "win_rate": win_rate,
        "pf": pf,
        "avg_ret": avg_ret,
        "tot_usd": tot_usd,
        "cum_pct": cum_pct,
        "mdd_pct": max_dd,
    }


def main():
    all_tickers, tier1_set, noise_set = load_universe()
    print(f"[백테스트 준비] 전체 후보 {len(all_tickers)}종목 | V3.4 TIER_1: {sorted(tier1_set)} | NOISE 제외군: {len(noise_set)}종목")
    print("[데이터 수집] SPY 및 후보 20종목 최근 1년+ 일봉 다운로드 중...")

    hist_map = download_clean_history(["SPY"] + all_tickers, days_back=430)
    spy_df = hist_map.get("SPY")
    if spy_df is None or spy_df.empty:
        print("[오류] SPY 일봉 데이터를 불러오지 못했습니다.")
        sys.exit(1)

    periods = [
        ("최근 1개월 (21거래일)", 21),
        ("최근 3개월 (63거래일)", 63),
        ("최근 1년 (252거래일)", 252),
    ]

    sep = "=" * 96
    print("\n" + sep)
    print(" [Minervini V3.4 필터 적용 기간별(1개월 · 3개월 · 1년) 시뮬레이션 성과 비교]")
    print(f" 기준 시드: ${INITIAL_CAPITAL:,.2f} (1슬롯 ${SLOT_SIZE:,.2f}) | 손절 -5.5% | 본절잠금 +3.0%->+0.3% | 1R +5.5% | 비용 0.27%")
    print(sep)

    for p_label, bars in periods:
        d_start = spy_df.index[-min(bars, len(spy_df))].strftime("%Y-%m-%d")
        d_end = spy_df.index[-1].strftime("%Y-%m-%d")

        # 1) V3.4 풀스택 적용군 (TIER_1 4종목 + SPY 게이트 + RVOL >= 1.40x + 추격 <= +2.5%)
        res_v34 = simulate_trades(
            hist_map, spy_df, tier1_set, bars,
            use_spy_gate=True, min_rvol=1.40, max_chase_pct=2.5,
        )
        # 2) 필터 미적용 대조군 (전체 20종목 + 게이트 OFF + RVOL >= 1.20x + 추격 <= +5.0%)
        res_raw = simulate_trades(
            hist_map, spy_df, set(all_tickers), bars,
            use_spy_gate=False, min_rvol=1.20, max_chase_pct=5.0,
        )
        # 3) 제외된 NOISE 16종목군 (필터가 걸러낸 종목들의 실제 성적)
        res_noise = simulate_trades(
            hist_map, spy_df, noise_set, bars,
            use_spy_gate=False, min_rvol=1.20, max_chase_pct=5.0,
        )

        print(f"\n▶ {p_label}  [{d_start} ~ {d_end}]")
        print(f" {'전략 구분':<28} | {'진입수':>5} | {'승률':>7} | {'PF':>5} | {'건당평균':>8} | {'누적손익($)':>10} | {'계좌수익률':>9} | {'MDD':>7}")
        print("-" * 96)
        for name, r in [
            ("① V3.4 필터 적용 (TIER_1 4종목)", res_v34),
            ("② 필터 미적용 (전체 20종목)", res_raw),
            ("③ V3.4 제외군 (NOISE 16종목)", res_noise),
        ]:
            pf_str = "INF" if r["pf"] >= 90 else f"{r['pf']:.2f}"
            print(
                f" {name:<26} | {r['trades']:>4}건 | {r['win_rate']:>6.1f}% | {pf_str:>5} | "
                f"{r['avg_ret']:>+7.2f}% | ${r['tot_usd']:>+9.2f} | {r['cum_pct']:>+8.2f}% | {r['mdd_pct']:>6.2f}%"
            )

    print("\n" + sep)


if __name__ == "__main__":
    main()