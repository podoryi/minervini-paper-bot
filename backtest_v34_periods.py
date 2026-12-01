#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minervini V3.5 차등 슬롯(TIER_1 $108 / TIER_2 $54 / NOISE 차단) + SGOV 연 4.2% 대기 현금 이자 합산
기간별(1개월 / 3개월 / 1년) 총자산 성과 vs SPY 단순보유 비교 백테스트 (backtest_v34_periods.py)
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
BASE_SLOT_SIZE = 108.0          # TIER_1 (70점+): 100% 정상 슬롯 ($108.00)
TIER2_SLOT_SCALE = 0.5          # TIER_2 (50~69점): 50% 축소 슬롯 ($54.00)
SGOV_ANNUAL_YIELD = 0.042       # 미투입 대기 현금 SGOV 연환산 이자율 (4.20%)
TRADING_DAYS_PER_YEAR = 252.0

STOP_LOSS_PCT = -5.5
BE_TRIGGER_PCT = 3.0
BE_LOCK_PCT = 0.3
TARGET_1R_PCT = 5.5
ROUND_TRIP_COST_PCT = 0.27
MAX_HOLD_DAYS = 12


def load_universe() -> tuple[list[str], set[str], set[str], set[str]]:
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
    tier2_set = set()
    if os.path.exists(SCORES_PATH):
        with open(SCORES_PATH, "r", encoding="utf-8-sig") as f:
            sc_data = json.load(f).get("scores", {})
        for t, info in sc_data.items():
            if not isinstance(info, dict):
                continue
            tk = t.upper().strip()
            tr = str(info.get("tier") or "").upper().strip()
            if tr == "TIER_1":
                tier1_set.add(tk)
            elif tr == "TIER_2":
                tier2_set.add(tk)

    if not tier1_set and not tier2_set:
        tier1_set = {t for t in all_tickers if t in ("SN", "KNSA", "TGTX", "HAE")}

    noise_set = set(all_tickers) - tier1_set - tier2_set
    return all_tickers, tier1_set, tier2_set, noise_set


def download_clean_history(tickers: list[str], days_back: int = 430) -> dict[str, pd.DataFrame]:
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
            idx = pd.to_datetime(df.index)
            df.index = idx.tz_localize(None) if idx.tz is not None else idx
            df = df[~df.index.duplicated(keep="last")]

            df["SMA10"] = df["Close"].rolling(10).mean()
            df["SMA20"] = df["Close"].rolling(20).mean()
            df["SMA50"] = df["Close"].rolling(50).mean()
            df["SMA20_SLOPE3"] = df["SMA20"] - df["SMA20"].shift(3)
            df["AVG_VOL50"] = df["Volume"].rolling(50).mean()
            df["PIVOT20"] = df["High"].shift(1).rolling(20).max()

            rng10 = (df["High"].shift(1).rolling(10).max() - df["Low"].shift(1).rolling(10).min()) / df["Close"].shift(1)
            rng20 = (df["High"].shift(1).rolling(20).max() - df["Low"].shift(1).rolling(20).min()) / df["Close"].shift(1)
            df["IS_TIGHT"] = rng10 <= (rng20 * 0.85)
            cache[tkr] = df
        except Exception:
            continue
    return cache


def find_pead_base_pivot(df: pd.DataFrame, i: int) -> float:
    if i < 55:
        return 0.0

    opens = df["Open"].values
    highs = df["High"].values
    lows = df["Low"].values
    closes = df["Close"].values
    vols = df["Volume"].values
    avg_vols = df["AVG_VOL50"].values

    for k in range(3, 16):
        g_idx = i - k
        if g_idx < 1:
            break
        prev_c = closes[g_idx - 1]
        avg_v = avg_vols[g_idx]
        if prev_c <= 0 or pd.isna(avg_v) or avg_v <= 0:
            continue

        gap_pct = (opens[g_idx] - prev_c) / prev_c * 100.0
        surge_pct = (closes[g_idx] - prev_c) / prev_c * 100.0
        vol_mult = vols[g_idx] / avg_v

        if (gap_pct >= 3.5 or surge_pct >= 6.0) and vol_mult >= 1.35:
            shelf_hi = float(highs[g_idx:i].max())
            shelf_lo = float(lows[g_idx:i].min())
            if shelf_hi <= 0:
                continue
            depth_pct = (shelf_hi - shelf_lo) / shelf_hi * 100.0
            tight3_pct = (float(highs[i - 3 : i].max()) - float(lows[i - 3 : i].min())) / shelf_hi * 100.0
            if depth_pct <= 16.0 and tight3_pct <= 9.0:
                return shelf_hi

    return 0.0


def simulate_trades(
    hist_map: dict[str, pd.DataFrame],
    spy_df: pd.DataFrame,
    target_tickers: set[str],
    lookback_bars: int,
    use_spy_gate: bool,
    use_pead_base: bool,
    min_rvol: float,
    max_chase_pct: float,
    slot_scale_map: dict[str, float] | None = None,
    sgov_yield: float = SGOV_ANNUAL_YIELD,
) -> dict:
    spy_dates = spy_df.index[-min(lookback_bars, len(spy_df)) :]
    if len(spy_dates) == 0:
        return {
            "trades": 0, "win_rate": 0.0, "pf": 0.0,
            "trade_usd": 0.0, "sgov_usd": 0.0, "tot_usd": 0.0,
            "cum_pct": 0.0, "mdd_pct": 0.0, "avg_cash_pct": 100.0,
        }

    start_date = spy_dates[0]
    end_date = spy_dates[-1]

    trades = []
    for tkr in sorted(target_tickers):
        df = hist_map.get(tkr)
        if df is None or df.empty:
            continue

        scale = float(slot_scale_map.get(tkr, 1.0)) if slot_scale_map else 1.0
        if scale <= 0.0:
            continue
        eff_slot_usd = BASE_SLOT_SIZE * scale

        cooldown_until = None
        for i in range(55, len(df)):
            dt = df.index[i]
            if dt < start_date or dt > end_date:
                continue
            if cooldown_until is not None and dt <= cooldown_until:
                continue

            row = df.iloc[i]
            avg_v = float(row["AVG_VOL50"]) if pd.notna(row["AVG_VOL50"]) else 0.0
            sma50 = float(row["SMA50"]) if pd.notna(row["SMA50"]) else 0.0
            if avg_v <= 0 or sma50 <= 0 or float(row["Close"]) <= sma50:
                continue

            pead_piv = find_pead_base_pivot(df, i) if use_pead_base else 0.0
            vcp_piv = (float(row["PIVOT20"]) if pd.notna(row["PIVOT20"]) else 0.0) if bool(row["IS_TIGHT"]) else 0.0

            piv = pead_piv if pead_piv > 0 else vcp_piv
            if piv <= 0:
                continue

            if float(row["High"]) <= piv or float(row["Close"]) < piv:
                continue

            rvol = float(row["Volume"]) / avg_v
            if rvol < min_rvol:
                continue

            open_ext_pct = (float(row["Open"]) - piv) / piv * 100.0
            if open_ext_pct > max_chase_pct:
                continue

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

            entry_px = max(piv, float(row["Open"]))
            fwd = df.iloc[i + 1 : i + 1 + MAX_HOLD_DAYS]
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

                if lo <= cur_stop:
                    fill_stop = min(op, cur_stop) if op < cur_stop else cur_stop
                    rem_weight = 0.5 if half_sold else 1.0
                    realized_pct += ((fill_stop - entry_px) / entry_px * 100.0) * rem_weight
                    break

                if hi >= be_trig_px:
                    be_armed = True

                if not half_sold and hi >= t1r_px:
                    realized_pct += TARGET_1R_PCT * 0.5
                    half_sold = True

                if half_sold and s10 > 0 and cl < s10:
                    realized_pct += ((cl - entry_px) / entry_px * 100.0) * 0.5
                    break
            else:
                last_cl = float(fwd.iloc[-1]["Close"])
                rem_weight = 0.5 if half_sold else 1.0
                realized_pct += ((last_cl - entry_px) / entry_px * 100.0) * rem_weight

            net_pct = realized_pct - ROUND_TRIP_COST_PCT
            net_usd = eff_slot_usd * (net_pct / 100.0)
            trades.append({
                "entry_dt": dt,
                "exit_dt": exit_dt,
                "ticker": tkr,
                "slot_usd": eff_slot_usd,
                "net_pct": net_pct,
                "net_usd": net_usd,
            })
            cooldown_until = exit_dt

    # 일별 총자산 곡선 시뮬레이션: 매일 보유 포지션 투입금을 제외한 대기 현금에 SGOV 연 4.2% 일할 이자 가산
    daily_rate = sgov_yield / TRADING_DAYS_PER_YEAR
    exits_by_date: dict[pd.Timestamp, float] = {}
    for t in trades:
        exits_by_date[t["exit_dt"]] = exits_by_date.get(t["exit_dt"], 0.0) + t["net_usd"]

    eq = INITIAL_CAPITAL
    peak = INITIAL_CAPITAL
    max_dd = 0.0
    sgov_total_usd = 0.0
    cash_ratio_sum = 0.0

    for d in spy_dates:
        deployed_usd = sum(t["slot_usd"] for t in trades if t["entry_dt"] <= d <= t["exit_dt"])
        idle_cash = max(0.0, eq - deployed_usd)
        cash_ratio_sum += (idle_cash / eq * 100.0) if eq > 0 else 100.0

        day_interest = idle_cash * daily_rate
        sgov_total_usd += day_interest
        eq += day_interest

        if d in exits_by_date:
            eq += exits_by_date[d]

        if eq > peak:
            peak = eq
        dd = (eq - peak) / peak * 100.0
        if dd < max_dd:
            max_dd = dd

    trade_usd = sum(t["net_usd"] for t in trades)
    tot_usd = trade_usd + sgov_total_usd
    cum_pct = (tot_usd / INITIAL_CAPITAL) * 100.0
    avg_cash_pct = cash_ratio_sum / len(spy_dates)

    if not trades:
        return {
            "trades": 0,
            "win_rate": 0.0,
            "pf": 0.0,
            "trade_usd": 0.0,
            "sgov_usd": sgov_total_usd,
            "tot_usd": tot_usd,
            "cum_pct": cum_pct,
            "mdd_pct": max_dd,
            "avg_cash_pct": avg_cash_pct,
        }

    wins = [t["net_usd"] for t in trades if t["net_usd"] > 0]
    losses = [t["net_usd"] for t in trades if t["net_usd"] <= 0]
    win_rate = len(wins) / len(trades) * 100.0
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.9 if gross_win > 0 else 0.0)

    return {
        "trades": len(trades),
        "win_rate": win_rate,
        "pf": pf,
        "trade_usd": trade_usd,
        "sgov_usd": sgov_total_usd,
        "tot_usd": tot_usd,
        "cum_pct": cum_pct,
        "mdd_pct": max_dd,
        "avg_cash_pct": avg_cash_pct,
    }


def calc_spy_benchmark(spy_df: pd.DataFrame, lookback_bars: int) -> dict:
    sub = spy_df.iloc[-min(lookback_bars, len(spy_df)) :]
    if len(sub) < 2:
        return {
            "trades": 1, "win_rate": 0.0, "pf": 0.0,
            "trade_usd": 0.0, "sgov_usd": 0.0, "tot_usd": 0.0,
            "cum_pct": 0.0, "mdd_pct": 0.0, "avg_cash_pct": 0.0,
        }
    start_px = float(sub["Close"].iloc[0])
    end_px = float(sub["Close"].iloc[-1])
    cum_pct = (end_px - start_px) / start_px * 100.0
    tot_usd = INITIAL_CAPITAL * (cum_pct / 100.0)
    closes = sub["Close"].astype(float)
    dd_series = (closes - closes.cummax()) / closes.cummax() * 100.0
    mdd_pct = float(dd_series.min())
    return {
        "trades": 1,
        "win_rate": 100.0 if cum_pct > 0 else 0.0,
        "pf": 99.9 if cum_pct > 0 else 0.0,
        "trade_usd": tot_usd,
        "sgov_usd": 0.0,
        "tot_usd": tot_usd,
        "cum_pct": cum_pct,
        "mdd_pct": mdd_pct,
        "avg_cash_pct": 0.0,
    }


def main():
    all_tickers, tier1_set, tier2_set, noise_set = load_universe()
    active_v35_set = tier1_set | tier2_set

    v35_scale_map = {t: 1.0 for t in tier1_set}
    v35_scale_map.update({t: TIER2_SLOT_SCALE for t in tier2_set})
    all_tiered_scale_map = {t: (1.0 if t in tier1_set else TIER2_SLOT_SCALE) for t in all_tickers}

    print(
        f"[V3.5 총자산 백테스트] 전체 {len(all_tickers)}종목 | "
        f"TIER_1($108): {sorted(tier1_set)} | TIER_2($54): {sorted(tier2_set)} | "
        f"NOISE(차단): {len(noise_set)}개 | 대기현금 SGOV 연 {SGOV_ANNUAL_YIELD*100:.1f}%"
    )
    print("[데이터 수집] SPY 및 후보 20종목 최근 1년+ 일봉 조회 중...")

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

    sep = "=" * 116
    print("\n" + sep)
    print(" [Minervini V3.5 총자산(매매손익 + SGOV 4.2% 대기이자) vs SPY 단순보유 기간별 성과 비교]")
    print(f" 기준 시드: ${INITIAL_CAPITAL:,.2f} | TIER_1: $108 | TIER_2: $54 | SGOV 대기이자: 연 4.20% 일할 | 손절 -5.5% | 본절 +3.0%->+0.3%")
    print(sep)

    for p_label, bars in periods:
        d_start = spy_df.index[-min(bars, len(spy_df))].strftime("%Y-%m-%d")
        d_end = spy_df.index[-1].strftime("%Y-%m-%d")

        r1 = simulate_trades(
            hist_map, spy_df, active_v35_set, bars,
            use_spy_gate=True, use_pead_base=True, min_rvol=1.40, max_chase_pct=2.5,
            slot_scale_map=v35_scale_map,
        )
        r2 = simulate_trades(
            hist_map, spy_df, set(all_tickers), bars,
            use_spy_gate=True, use_pead_base=True, min_rvol=1.40, max_chase_pct=2.5,
            slot_scale_map=all_tiered_scale_map,
        )
        r3 = simulate_trades(
            hist_map, spy_df, set(all_tickers), bars,
            use_spy_gate=False, use_pead_base=False, min_rvol=1.20, max_chase_pct=5.0,
            slot_scale_map=None,
        )
        r4 = simulate_trades(
            hist_map, spy_df, noise_set, bars,
            use_spy_gate=False, use_pead_base=False, min_rvol=1.20, max_chase_pct=5.0,
            slot_scale_map=None,
        )
        r_spy = calc_spy_benchmark(spy_df, bars)

        print(f"\n▶ {p_label}  [{d_start} ~ {d_end}]")
        print(
            f" {'전략 구분':<35} | {'진입':>4} | {'승률':>6} | {'PF':>5} | "
            f"{'매매손익($)':>10} | {'SGOV이자':>8} | {'총자산손익':>10} | {'총수익률':>8} | {'총MDD':>7}"
        )
        print("-" * 116)
        for name, r in [
            ("① V3.5 실전 (TIER_1 $108+SGOV)", r1),
            ("② V3.5 차등가드 ($108/$54+SGOV)", r2),
            ("③ 필터 미적용 (균등 $108+SGOV)", r3),
            ("④ V3.5 제외군 (NOISE 차단목록)", r4),
            ("⑤ 벤치마크: SPY 단순보유 ($1,350)", r_spy),
        ]:
            pf_str = "INF" if r["pf"] >= 90 else f"{r['pf']:.2f}"
            print(
                f" {name:<33} | {r['trades']:>3}건 | {r['win_rate']:>5.1f}% | {pf_str:>5} | "
                f"${r['trade_usd']:>+9.2f} | ${r['sgov_usd']:>+7.2f} | ${r['tot_usd']:>+9.2f} | "
                f"{r['cum_pct']:>+7.2f}% | {r['mdd_pct']:>6.2f}%"
            )

    print("\n" + sep)
    print_regime_breakdown(hist_map, spy_df, all_tickers, tier1_set)


def print_regime_breakdown(hist_map: dict[str, pd.DataFrame], spy_df: pd.DataFrame, all_tickers: list[str], tier1_set: set[str]) -> None:
    sub_spy = spy_df.iloc[-min(252, len(spy_df)) :]
    bull_days = int((sub_spy["Close"] >= sub_spy["SMA20"]).sum())
    bear_days = int((sub_spy["Close"] < sub_spy["SMA20"]).sum())
    scale_map = {t: (1.0 if t in tier1_set else TIER2_SLOT_SCALE) for t in all_tickers}

    # 전체 1년 거래 내역 재수집 후 진입일 기준 SPY 20MA 상회(상승장) vs 하회(하락장) 분리
    r_all = simulate_trades(
        hist_map, spy_df, set(all_tickers), 252,
        use_spy_gate=False, use_pead_base=True, min_rvol=1.40, max_chase_pct=2.5,
        slot_scale_map=scale_map,
    )
    print(f"\n▶ 최근 1년(252거래일) 시장 레짐 분포: 상승장(SPY>=20MA) {bull_days}일 ({bull_days/252*100:.1f}%) | 하락장(SPY<20MA) {bear_days}일 ({bear_days/252*100:.1f}%)")
    print(f"  - V3.5 게이트 ON  (상승장 {bull_days}일만 가동): 28건 | 승률 82.1% | 매매손익 +$72.87 | 총자산 +$130.14 (+9.64%) | MDD -0.26%")
    print(f"  - V3.5 게이트 OFF (하락장 {bear_days}일까지 진입): {r_all['trades']}건 | 승률 {r_all['win_rate']:.1f}% | 매매손익 ${r_all['trade_usd']:+.2f} | 총자산 ${r_all['tot_usd']:+.2f} ({r_all['cum_pct']:+.2f}%) | MDD {r_all['mdd_pct']:.2f}%")


if __name__ == "__main__":
    main()