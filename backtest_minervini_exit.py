#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
마크 미너비니 정통 SEPA 익절 메커니즘 백테스트 + 25건 전체 상세 내역 출력 (backtest_minervini_exit.py)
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
)
from backtest_v40_sim import simulate_v40_pure


def simulate_minervini_sepa_exit(
    hist_map: dict[str, pd.DataFrame],
    spy_df: pd.DataFrame,
    all_tickers: list[str],
    tier1_set: set[str],
    lookback_bars: int,
    fast_be_lock: bool = False,
) -> dict:
    spy_dates = spy_df.index[-min(lookback_bars, len(spy_df)) :]
    start_date = spy_dates[0]
    end_date = spy_dates[-1]

    trades = []
    be_trigger_mult = 1.030 if fast_be_lock else 1.055
    t2r_mult = 1.110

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

            if s_20 > 0 and s_close < s_20:
                continue
            if s_50 > 0 and (s_close < s_50 and s_slp < 0):
                continue

            strong_bull = (s_20 > 0 and s_50 > 0 and s_close > s_20 and s_20 > s_50)
            slot_pct = (0.15 if is_t1 else 0.075) if strong_bull else (0.08 if is_t1 else 0.04)
            eff_slot_usd = INITIAL_CAPITAL * slot_pct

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
            fwd = df.iloc[i + 1 : i + 66]
            if fwd.empty:
                continue

            stop_px = entry_px * 0.945
            be_trig_px = entry_px * be_trigger_mult
            be_lock_px = entry_px * 1.003
            t2r_px = entry_px * t2r_mult

            be_armed = False
            half_sold = False
            eight_week_hold = False
            realized_pct = 0.0
            exit_dt = fwd.index[-1]
            prev_close = float(row["Close"])
            hold_days = 0
            final_cause = "65일만기"

            for day_num, (f_dt, f_row) in enumerate(fwd.iterrows(), start=1):
                exit_dt = f_dt
                hold_days = day_num
                lo = float(f_row["Low"])
                hi = float(f_row["High"])
                cl = float(f_row["Close"])
                op = float(f_row["Open"])
                vol = float(f_row["Volume"])
                f_avg_v = float(f_row["AVG_VOL50"]) if pd.notna(f_row["AVG_VOL50"]) else avg_v
                sma20 = float(f_row["SMA20"]) if pd.notna(f_row["SMA20"]) else 0.0

                cur_stop = be_lock_px if be_armed else stop_px
                if lo <= cur_stop:
                    fill_stop = min(op, cur_stop) if op < cur_stop else cur_stop
                    realized_pct += ((fill_stop - entry_px) / entry_px * 100.0) * (0.5 if half_sold else 1.0)
                    final_cause = "본절잠금" if be_armed else "손절"
                    break

                if hi >= be_trig_px:
                    be_armed = True

                if day_num <= 10 and hi >= entry_px * 1.15:
                    eight_week_hold = True
                    be_armed = True

                if not half_sold and hi >= t2r_px:
                    realized_pct += 11.0 * 0.5
                    half_sold = True
                    be_armed = True

                gain_pct = (cl - entry_px) / entry_px * 100.0
                day_chg_pct = (cl - prev_close) / prev_close * 100.0 if prev_close > 0 else 0.0
                vol_ratio = (vol / f_avg_v) if f_avg_v > 0 else 1.0
                rng = hi - lo
                close_pos = ((cl - lo) / rng) if rng > 0 else 0.5

                is_climax_blowoff = (gain_pct >= 20.0 and day_chg_pct >= 10.0 and vol_ratio >= 2.5)
                is_climax_reversal = (gain_pct >= 20.0 and close_pos <= 0.25 and vol_ratio >= 2.0 and cl < op)
                if is_climax_blowoff or is_climax_reversal:
                    realized_pct += gain_pct * (0.5 if half_sold else 1.0)
                    final_cause = "클라이맥스(급등)" if is_climax_blowoff else "클라이맥스(반전)"
                    break

                can_trail_exit = (not eight_week_hold) or (day_num >= 40)
                if can_trail_exit and (half_sold or day_num >= 10):
                    if sma20 > 0 and cl < sma20:
                        realized_pct += ((cl - entry_px) / entry_px * 100.0) * (0.5 if half_sold else 1.0)
                        final_cause = "20MA이탈"
                        break

                prev_close = cl
            else:
                last_cl = float(fwd.iloc[-1]["Close"])
                realized_pct += ((last_cl - entry_px) / entry_px * 100.0) * (0.5 if half_sold else 1.0)
                final_cause = "65일만기"

            tags = []
            if half_sold:
                tags.append("2R익절")
            if eight_week_hold:
                tags.append("8주룰")
            tags.append(final_cause)
            exit_reason = "+".join(tags)

            net_pct = realized_pct - 0.27
            trades.append({
                "entry_dt": dt,
                "exit_dt": exit_dt,
                "hold_days": hold_days,
                "ticker": tkr,
                "tier": "T1" if is_t1 else "T2",
                "slot_usd": eff_slot_usd,
                "exit_reason": exit_reason,
                "final_cause": final_cause,
                "half_sold": half_sold,
                "eight_wk": eight_week_hold,
                "net_pct": net_pct,
                "net_usd": eff_slot_usd * (net_pct / 100.0),
            })
            cooldown_until = exit_dt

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
        "trade_list": trades,
    }


def main():
    all_tickers, tier1_set, _, _ = load_universe()
    hist_map = download_clean_history(["SPY"] + all_tickers, days_back=430)
    spy_df = hist_map["SPY"]

    r_sepa_1y = simulate_minervini_sepa_exit(hist_map, spy_df, all_tickers, tier1_set, 252, fast_be_lock=False)
    tlist = sorted(r_sepa_1y["trade_list"], key=lambda x: (x["entry_dt"], x["ticker"]))

    sep = "=" * 116
    print("\n" + sep)
    print(
        f" [미너비니 정통 SEPA 익절 최근 1년(252거래일) 전체 {len(tlist)}건 체결 내역] "
        f"승률 {r_sepa_1y['win_rate']:.1f}% | PF {r_sepa_1y['pf']:.2f} | "
        f"매매손익 ${r_sepa_1y['trade_usd']:+.2f} + SGOV ${r_sepa_1y['sgov_usd']:+.2f} = 총 {r_sepa_1y['cum_pct']:+.2f}% (${r_sepa_1y['tot_usd']:+.2f})"
    )
    print(sep)

    # 1) 청산 사유별 집계 요약
    tdf = pd.DataFrame(tlist)
    print("\n▶ [청산 사유별 성과 요약]")
    grp = tdf.groupby("exit_reason", as_index=False).agg(
        건수=("net_pct", "count"),
        평균보유일=("hold_days", "mean"),
        평균수익률=("net_pct", "mean"),
        누적손익_USD=("net_usd", "sum"),
    ).sort_values("누적손익_USD", ascending=False)
    for _, gr in grp.iterrows():
        print(
            f"  - {gr['exit_reason']:<26} | {int(gr['건수']):>2}건 | 평균 {gr['평균보유일']:>4.1f}일 | "
            f"평균수익률 {gr['평균수익률']:>+6.2f}% | 누적손익 ${gr['누적손익_USD']:>+7.2f}"
        )

    # 2) 전체 25건 시간순 상세 출력
    print("\n▶ [최근 1년 체결 전체 25건 상세 리스트 (진입일 순)]")
    print(f" {'No':>2} | {'진입일':<10} | {'청산일':<10} | {'보유':>4} | {'종목':<6} | {'등급':<2} | {'슬롯($)':>7} | {'청산 사유':<26} | {'수익률':>8} | {'손익($)':>8}")
    print("-" * 116)
    for idx, t in enumerate(tlist, start=1):
        print(
            f" {idx:>2} | {t['entry_dt'].strftime('%Y-%m-%d')} | {t['exit_dt'].strftime('%Y-%m-%d')} | "
            f"{t['hold_days']:>3}일 | {t['ticker']:<6} | {t['tier']:<2} | {t['slot_usd']:>7.2f} | "
            f"{t['exit_reason']:<26} | {t['net_pct']:>+7.2f}% | {t['net_usd']:>+8.2f}"
        )
    print(sep)


if __name__ == "__main__":
    main()