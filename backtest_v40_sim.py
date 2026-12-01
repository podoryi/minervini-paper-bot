#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minervini V4.0-Pure 이중 레짐 시뮬레이터 (backtest_v40_sim.py)
- 강세장(SPY > 20MA > 50MA 정배열): TIER_1 슬롯 15%($202.50), TIER_2 7.5%($101.25), 잔여 50% 20MA/25일 추세 추종
- 일반 상승장(SPY >= 20MA): TIER_1 슬롯 8%($108.00), TIER_2 4%($54.00), 잔여 50% 10MA/12일 관리
- 하락장(SPY < 20MA): 신규 매수 0건 전면 차단 + 100% SGOV(연 4.2%) 대기 이자로 플러스 수익 방어
"""

import sys
import pandas as pd

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from backtest_v34_periods import (
    INITIAL_CAPITAL,
    SGOV_ANNUAL_YIELD,
    TRADING_DAYS_PER_YEAR,
    calc_spy_benchmark,
    download_clean_history,
    find_pead_base_pivot,
    load_universe,
    simulate_trades,
)


def simulate_v40_pure(
    hist_map: dict[str, pd.DataFrame],
    spy_df: pd.DataFrame,
    all_tickers: list[str],
    tier1_set: set[str],
    lookback_bars: int,
) -> dict:
    spy_dates = spy_df.index[-min(lookback_bars, len(spy_df)) :]
    start_date = spy_dates[0]
    end_date = spy_dates[-1]

    trades = []

    for tkr in sorted(all_tickers):
        df = hist_map.get(tkr)
        if df is None or df.empty:
            continue

        is_t1 = tkr in tier1_set
        cooldown_until = None

        for i in range(55, len(df)):
            dt = df.index[i]
            if dt < start_date or dt > end_date or dt not in spy_df.index:
                continue
            if cooldown_until is not None and dt <= cooldown_until:
                continue

            srow = spy_df.loc[dt]
            s_close = float(srow["Close"])
            s_20 = float(srow["SMA20"]) if pd.notna(srow["SMA20"]) else 0.0
            s_50 = float(srow["SMA50"]) if pd.notna(srow["SMA50"]) else 0.0
            s_slp = float(srow["SMA20_SLOPE3"]) if pd.notna(srow["SMA20_SLOPE3"]) else 0.0

            # 하락장(SPY < 20MA) 신규 돌파 전면 차단 -> 100% SGOV 이자 방어
            if s_20 > 0 and s_close < s_20:
                continue
            if s_50 > 0 and (s_close < s_50 and s_slp < 0):
                continue

            # 강세장 정배열 판별 (SPY > 20MA > 50MA)
            strong_bull = (s_20 > 0 and s_50 > 0 and s_close > s_20 and s_20 > s_50)
            slot_pct = (0.15 if is_t1 else 0.075) if strong_bull else (0.08 if is_t1 else 0.04)
            eff_slot_usd = INITIAL_CAPITAL * slot_pct
            max_hold = 25 if strong_bull else 12

            row = df.iloc[i]
            avg_v = float(row["AVG_VOL50"]) if pd.notna(row["AVG_VOL50"]) else 0.0
            sma50 = float(row["SMA50"]) if pd.notna(row["SMA50"]) else 0.0
            if avg_v <= 0 or sma50 <= 0 or float(row["Close"]) <= sma50:
                continue

            pead_piv = find_pead_base_pivot(df, i)
            vcp_piv = (float(row["PIVOT20"]) if pd.notna(row["PIVOT20"]) else 0.0) if bool(row["IS_TIGHT"]) else 0.0
            piv = pead_piv if pead_piv > 0 else vcp_piv
            if piv <= 0 or float(row["High"]) <= piv or float(row["Close"]) < piv:
                continue

            if (float(row["Volume"]) / avg_v) < 1.40:
                continue
            if ((float(row["Open"]) - piv) / piv * 100.0) > 2.5:
                continue

            entry_px = max(piv, float(row["Open"]))
            fwd = df.iloc[i + 1 : i + 1 + max_hold]
            if fwd.empty:
                continue

            stop_px = entry_px * 0.945
            be_trig_px = entry_px * 1.030
            be_lock_px = entry_px * 1.003
            t1r_px = entry_px * 1.055

            be_armed = False
            half_sold = False
            realized_pct = 0.0
            exit_dt = fwd.index[-1]

            for f_dt, f_row in fwd.iterrows():
                exit_dt = f_dt
                lo, hi, cl, op = float(f_row["Low"]), float(f_row["High"]), float(f_row["Close"]), float(f_row["Open"])
                ma_col = "SMA20" if strong_bull else "SMA10"
                trail_ma = float(f_row[ma_col]) if pd.notna(f_row[ma_col]) else 0.0

                cur_stop = be_lock_px if be_armed else stop_px
                if lo <= cur_stop:
                    fill_stop = min(op, cur_stop) if op < cur_stop else cur_stop
                    realized_pct += ((fill_stop - entry_px) / entry_px * 100.0) * (0.5 if half_sold else 1.0)
                    break

                if hi >= be_trig_px:
                    be_armed = True

                if not half_sold and hi >= t1r_px:
                    realized_pct += 5.5 * 0.5
                    half_sold = True

                if half_sold and trail_ma > 0 and cl < trail_ma:
                    realized_pct += ((cl - entry_px) / entry_px * 100.0) * 0.5
                    break
            else:
                last_cl = float(fwd.iloc[-1]["Close"])
                realized_pct += ((last_cl - entry_px) / entry_px * 100.0) * (0.5 if half_sold else 1.0)

            net_pct = realized_pct - 0.27
            trades.append({
                "entry_dt": dt,
                "exit_dt": exit_dt,
                "slot_usd": eff_slot_usd,
                "net_usd": eff_slot_usd * (net_pct / 100.0),
            })
            cooldown_until = exit_dt

    # 일별 총자산 + 대기 현금 SGOV 연 4.2% 이자 합산
    daily_rate = SGOV_ANNUAL_YIELD / TRADING_DAYS_PER_YEAR
    exits_by_date: dict[pd.Timestamp, float] = {}
    for t in trades:
        exits_by_date[t["exit_dt"]] = exits_by_date.get(t["exit_dt"], 0.0) + t["net_usd"]

    eq = INITIAL_CAPITAL
    peak = INITIAL_CAPITAL
    max_dd = 0.0
    sgov_usd = 0.0

    for d in spy_dates:
        deployed = sum(t["slot_usd"] for t in trades if t["entry_dt"] <= d <= t["exit_dt"])
        idle = max(0.0, eq - deployed)
        interest = idle * daily_rate
        sgov_usd += interest
        eq += interest
        if d in exits_by_date:
            eq += exits_by_date[d]
        if eq > peak:
            peak = eq
        dd = (eq - peak) / peak * 100.0
        if dd < max_dd:
            max_dd = dd

    trade_usd = sum(t["net_usd"] for t in trades)
    tot_usd = trade_usd + sgov_usd
    wins = [t["net_usd"] for t in trades if t["net_usd"] > 0]
    losses = [t["net_usd"] for t in trades if t["net_usd"] <= 0]
    pf = (sum(wins) / abs(sum(losses))) if losses else (99.9 if wins else 0.0)

    return {
        "trades": len(trades),
        "win_rate": (len(wins) / len(trades) * 100.0) if trades else 0.0,
        "pf": pf,
        "trade_usd": trade_usd,
        "sgov_usd": sgov_usd,
        "tot_usd": tot_usd,
        "cum_pct": (tot_usd / INITIAL_CAPITAL) * 100.0,
        "mdd_pct": max_dd,
    }


def main():
    all_tickers, tier1_set, _, _ = load_universe()
    hist_map = download_clean_history(["SPY"] + all_tickers, days_back=430)
    spy_df = hist_map["SPY"]
    scale_v35 = {t: (1.0 if t in tier1_set else 0.5) for t in all_tickers}

    sep = "=" * 114
    print("\n" + sep)
    print(" [현행 V3.5 vs 최적 V4.0-Pure(강세장 슬롯15%+20MA추세 / 하락장 100% SGOV방어) vs SPY 비교]")
    print(sep)

    for label, bars in [("최근 1개월 (21일)", 21), ("최근 3개월 (63일)", 63), ("최근 1년 (252일)", 252)]:
        r35 = simulate_trades(hist_map, spy_df, set(all_tickers), bars, True, True, 1.40, 2.5, scale_v35)
        r40p = simulate_v40_pure(hist_map, spy_df, all_tickers, tier1_set, bars)
        r_spy = calc_spy_benchmark(spy_df, bars)

        print(f"\n▶ {label}")
        print(f" {'전략 구분':<36} | {'진입':>4} | {'승률':>6} | {'PF':>5} | {'매매손익($)':>10} | {'SGOV이자':>8} | {'총자산손익':>10} | {'총수익률':>8} | {'총MDD':>7}")
        print("-" * 114)
        for name, r in [
            ("① 현행 V3.5 ($108/$54 + SGOV)", r35),
            ("② 최적 V4.0-Pure (강세장가속+SGOV방어)", r40p),
            ("③ 벤치마크: SPY 단순보유 ($1,350)", r_spy),
        ]:
            pf_s = "INF" if r["pf"] >= 90 else f"{r['pf']:.2f}"
            print(
                f" {name:<34} | {r['trades']:>3}건 | {r['win_rate']:>5.1f}% | {pf_s:>5} | "
                f"${r['trade_usd']:>+9.2f} | ${r['sgov_usd']:>+7.2f} | ${r['tot_usd']:>+9.2f} | "
                f"{r['cum_pct']:>+7.2f}% | {r['mdd_pct']:>6.2f}%"
            )
    print("\n" + sep)


if __name__ == "__main__":
    main()