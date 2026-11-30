#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minervini V3.2 사후 성과 검증기 (audit_backtest.py)
- signals_audit.csv 의 ENGINE_A_BREAKOUT 신호를 기준으로
  [호재 등록군(catalyst_notes.json)] vs [일반 돌파 제외군]의
  신호 포착가 대비 1거래일 후(1D), 5거래일 후(5D) 실제 수익률을 비교합니다.
"""

import argparse
import csv
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

try:
    import yfinance as yf
except ImportError:
    print("[오류] yfinance 패키지가 설치되어 있지 않습니다. 'pip install yfinance' 후 다시 실행해 주세요.")
    sys.exit(1)

KST = timezone(timedelta(hours=9))
LOG_DIR = "paper_logs"
AUDIT_CSV = os.path.join(LOG_DIR, "signals_audit.csv")
CATALYST_JSON = os.path.join(LOG_DIR, "catalyst_scores.json")
WATCHLIST_JSON = os.path.join(LOG_DIR, "active_watchlist.json")
STOP_LOSS_PCT = -5.5


def to_float(val, default=None):
    if val is None:
        return default
    s = str(val).strip().replace("%", "").replace("$", "").replace(",", "")
    if not s:
        return default
    try:
        return float(s)
    except ValueError:
        return default


def to_us_session_date(ts_str: str, fallback_date: str = "") -> str:
    s = (ts_str or "").strip()
    if len(s) >= 16:
        try:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
            if dt.hour < 12:
                return (dt.date() - timedelta(days=1)).strftime("%Y-%m-%d")
            return dt.date().strftime("%Y-%m-%d")
        except ValueError:
            pass
    return (fallback_date or "").strip()


def load_catalyst_tickers() -> dict:
    if not os.path.exists(CATALYST_JSON):
        return {}
    try:
        with open(CATALYST_JSON, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        scores_map = data.get("scores", {}) if isinstance(data, dict) else {}
        out = {}
        for k, v in scores_map.items():
            if isinstance(v, dict) and v.get("tier") == "TIER_1":
                arch = v.get("minervini_archetype") or v.get("event_tag", "")
                out[str(k).upper().strip()] = {
                    "catalyst": f"[{v.get('score', 0):.0f}점 | {arch}] {v.get('headline', '')}"
                }
        return out
    except Exception:
        pass
    return {}


def load_watchlist_pivots() -> dict:
    """active_watchlist.json에서 티커별 실제 pivot_price 매핑 로드"""
    if not os.path.exists(WATCHLIST_JSON):
        return {}
    try:
        with open(WATCHLIST_JSON, "r", encoding="utf-8-sig") as f:
            wl = json.load(f)
        out = {}
        items = wl if isinstance(wl, list) else (
            wl.get("watchlist") or wl.get("tickers") or wl.get("candidates") or []
            if isinstance(wl, dict) else []
        )
        if isinstance(wl, dict) and not items:
            items = [dict(v, ticker=k) if isinstance(v, dict) else {"ticker": k} for k, v in wl.items()]
        for x in items:
            if isinstance(x, str):
                out[x.upper().strip()] = None
            elif isinstance(x, dict):
                t = str(x.get("ticker", x.get("symbol", ""))).upper().strip()
                if t:
                    out[t] = to_float(x.get("pivot_price"))
        return out
    except Exception:
        return {}


def load_dedup_breakout_signals(target_session: str = "") -> list:
    """
    signals_audit.csv에서 ENGINE_A_BREAKOUT 신호를 로드하고,
    동일 (티커, 미국장 세션일) 기준 최초 포착 1건으로 중복 제거합니다.
    """
    if not os.path.exists(AUDIT_CSV):
        return []

    seen = {}
    with open(AUDIT_CSV, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if str(row.get("signal_type", "")).strip() != "ENGINE_A_BREAKOUT":
                continue
            tkr = str(row.get("ticker", "")).upper().strip()
            if not tkr or tkr in ("UNKNOWN", "NONE", "N/A", "NAN"):
                continue
            sess = to_us_session_date(row.get("timestamp_kst", ""), row.get("date_kst", ""))
            if not sess:
                continue
            if target_session and sess != target_session:
                continue

            key = (tkr, sess)
            if key not in seen:
                wl_pivots = load_watchlist_pivots()
                px = to_float(row.get("price"))
                piv = to_float(row.get("pivot")) or wl_pivots.get(tkr)
                # 과거 로그에 8% 슬롯 투자금액($107.98~$108.00)이 주가로 잘못 기록된 경우 실제 피벗가로 보정
                if px and (107.90 <= px <= 108.05) and piv:
                    px = piv
                rvol = to_float(row.get("rvol"))
                seen[key] = {
                    "ticker": tkr,
                    "session_date": sess,
                    "first_ts_kst": row.get("timestamp_kst", ""),
                    "signal_price": px if (px and px > 0) else (piv if (piv and piv > 0) else None),
                    "pivot_price": piv,
                    "rvol": rvol,
                    "audit_status": row.get("audit_status", ""),
                }
    return sorted(seen.values(), key=lambda x: (x["session_date"], x["ticker"]))


def fetch_forward_metrics(signals: list) -> list:
    if not signals:
        return []

    min_date_str = min(s["session_date"] for s in signals)
    start_dt = datetime.strptime(min_date_str, "%Y-%m-%d") - timedelta(days=5)
    start_str = start_dt.strftime("%Y-%m-%d")
    end_str = (datetime.now(KST).date() + timedelta(days=2)).strftime("%Y-%m-%d")

    tickers = sorted({s["ticker"] for s in signals})
    hist_cache = {}
    print(f"[데이터 수집] 야후 파이낸스(yfinance) {len(tickers)}종목 일봉 조회 중 ({start_str} ~ {end_str})...")

    for tkr in tickers:
        try:
            df = yf.Ticker(tkr).history(start=start_str, end=end_str, interval="1d", auto_adjust=False)
            if df is not None and not df.empty:
                rows = []
                for idx, r in df.iterrows():
                    d_str = idx.strftime("%Y-%m-%d")
                    rows.append({
                        "date": d_str,
                        "open": float(r["Open"]),
                        "high": float(r["High"]),
                        "low": float(r["Low"]),
                        "close": float(r["Close"]),
                    })
                hist_cache[tkr] = rows
            else:
                hist_cache[tkr] = []
        except Exception:
            hist_cache[tkr] = []

    enriched = []
    for sig in signals:
        tkr = sig["ticker"]
        sess = sig["session_date"]
        bars = hist_cache.get(tkr, [])

        t0_idx = None
        for i, b in enumerate(bars):
            if b["date"] >= sess:
                t0_idx = i
                break

        res = dict(sig)
        res["t0_close"] = None
        res["live_ret_pct"] = None
        res["ret_1d_pct"] = None
        res["ret_5d_pct"] = None
        res["max_5d_pct"] = None
        res["min_5d_pct"] = None
        res["stop_hit_5d"] = None
        res["fwd_days_avail"] = 0

        if t0_idx is not None and t0_idx < len(bars):
            t0_bar = bars[t0_idx]
            res["t0_close"] = t0_bar["close"]
            entry_px = res["signal_price"] or t0_bar["close"]
            res["signal_price"] = entry_px

            if entry_px and entry_px > 0:
                res["live_ret_pct"] = (t0_bar["close"] - entry_px) / entry_px * 100.0
                fwd_bars = bars[t0_idx + 1 :]
                res["fwd_days_avail"] = len(fwd_bars)

                if len(fwd_bars) >= 1:
                    c1 = fwd_bars[0]["close"]
                    res["ret_1d_pct"] = (c1 - entry_px) / entry_px * 100.0

                if len(fwd_bars) >= 5:
                    c5 = fwd_bars[4]["close"]
                    res["ret_5d_pct"] = (c5 - entry_px) / entry_px * 100.0

                if len(fwd_bars) >= 1:
                    window = fwd_bars[:5]
                    max_hi = max(b["high"] for b in window)
                    min_lo = min(b["low"] for b in window)
                    res["max_5d_pct"] = (max_hi - entry_px) / entry_px * 100.0
                    res["min_5d_pct"] = (min_lo - entry_px) / entry_px * 100.0
                    res["stop_hit_5d"] = res["min_5d_pct"] <= STOP_LOSS_PCT

        enriched.append(res)
    return enriched


def summarize_group(rows: list) -> dict:
    live_vals = [r["live_ret_pct"] for r in rows if r["live_ret_pct"] is not None]
    r1_vals = [r["ret_1d_pct"] for r in rows if r["ret_1d_pct"] is not None]
    r5_vals = [r["ret_5d_pct"] for r in rows if r["ret_5d_pct"] is not None]
    max5_vals = [r["max_5d_pct"] for r in rows if r["max_5d_pct"] is not None]
    stop_vals = [r["stop_hit_5d"] for r in rows if r["stop_hit_5d"] is not None]

    def _avg(arr):
        return f"{sum(arr)/len(arr):+.2f}%" if arr else "대기(미도래)"

    def _win(arr):
        if not arr:
            return "-"
        w = sum(1 for v in arr if v > 0)
        return f"{w}/{len(arr)} ({w/len(arr)*100:.0f}%)"

    stop_txt = "-"
    if stop_vals:
        hits = sum(1 for v in stop_vals if v)
        stop_txt = f"{hits}/{len(stop_vals)} ({hits/len(stop_vals)*100:.0f}%)"

    return {
        "count": len(rows),
        "live_avg": _avg(live_vals),
        "r1_avg": _avg(r1_vals),
        "r1_win": _win(r1_vals),
        "r5_avg": _avg(r5_vals),
        "r5_win": _win(r5_vals),
        "max5_avg": _avg(max5_vals),
        "stop_rate": stop_txt,
    }


def build_backtest_report(target_session: str = "") -> tuple[str, list]:
    cat_notes = load_catalyst_tickers()
    wl_tickers = set(load_watchlist_pivots().keys())
    raw_signals = load_dedup_breakout_signals(target_session)

    if not raw_signals:
        return "[안내] signals_audit.csv에 분석할 ENGINE_A_BREAKOUT 기록이 없습니다.", []

    results = fetch_forward_metrics(raw_signals)
    for r in results:
        tkr = r["ticker"]
        if tkr in cat_notes:
            r["group"] = "CATALYST"
            r["catalyst_reason"] = cat_notes[tkr].get("catalyst", "")
        else:
            r["group"] = "EXCLUDED_GENERAL"
            r["catalyst_reason"] = "일반 돌파 제외군" if (not wl_tickers or tkr in wl_tickers) else "비등록 일반 돌파"

    cat_rows = [r for r in results if r["group"] == "CATALYST"]
    gen_rows = [r for r in results if r["group"] == "EXCLUDED_GENERAL"]

    cat_sum = summarize_group(cat_rows)
    gen_sum = summarize_group(gen_rows)

    sep = "=" * 88
    lines = []
    lines.append(sep)
    lines.append(" [Minervini V3.2 호재 등록군 vs 일반 돌파 제외군 사후 수익률 자동 비교 리포트]")
    lines.append(f" 생성 시각: {datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S KST')} | 표본 세션: {target_session or '전체 누적'}")
    lines.append(sep)

    lines.append("\n[1] 그룹별 핵심 성과 비교 요약 (신호 포착가 기준)")
    lines.append(
        f" {'구분':<22} | {'종목수':>4} | {'당일등락':>10} | {'1D 평균':>10} | {'1D 승률':>10} | {'5D 평균':>10} | {'5D 승률':>10} | {'-5.5%손절':>10}"
    )
    lines.append("-" * 88)
    lines.append(
        f" {'호재 등록군(Catalyst)':<20} | {cat_sum['count']:>4}건 | {cat_sum['live_avg']:>10} | "
        f"{cat_sum['r1_avg']:>10} | {cat_sum['r1_win']:>10} | {cat_sum['r5_avg']:>10} | {cat_sum['r5_win']:>10} | {cat_sum['stop_rate']:>10}"
    )
    lines.append(
        f" {'일반 돌파 제외군':<21} | {gen_sum['count']:>4}건 | {gen_sum['live_avg']:>10} | "
        f"{gen_sum['r1_avg']:>10} | {gen_sum['r1_win']:>10} | {gen_sum['r5_avg']:>10} | {gen_sum['r5_win']:>10} | {gen_sum['stop_rate']:>10}"
    )

    def _fmt_pct(v, wait_label="대기"):
        return f"{v:+6.2f}%" if v is not None else f"{wait_label:>7}"

    lines.append("\n[2] 호재 등록군 (Catalyst) 종목별 상세 추적")
    lines.append(f" {'세션일':<10} | {'티커':<6} | {'기준피벗':>8} | {'당일종가':>8} | {'당일등락':>7} | {'1D수익':>7} | {'5D수익':>7} | 호재 재료")
    lines.append("-" * 88)
    for r in cat_rows:
        px_s = f"${r['signal_price']:.2f}" if r["signal_price"] else "-"
        c0_s = f"${r['t0_close']:.2f}" if r["t0_close"] else "-"
        lines.append(
            f" {r['session_date']:<10} | {r['ticker']:<6} | {px_s:>8} | {c0_s:>8} | "
            f"{_fmt_pct(r['live_ret_pct'], '-'):>7} | {_fmt_pct(r['ret_1d_pct'], 'D+1전'):>7} | "
            f"{_fmt_pct(r['ret_5d_pct'], 'D+5전'):>7} | {r['catalyst_reason']}"
        )

    lines.append("\n[3] 제외된 일반 돌파군 (Non-Catalyst) 종목별 상세 추적")
    lines.append(f" {'세션일':<10} | {'티커':<6} | {'기준피벗':>8} | {'당일종가':>8} | {'당일등락':>7} | {'1D수익':>7} | {'5D수익':>7} | 차단 상태")
    lines.append("-" * 88)
    for r in gen_rows:
        px_s = f"${r['signal_price']:.2f}" if r["signal_price"] else "-"
        c0_s = f"${r['t0_close']:.2f}" if r["t0_close"] else "-"
        lines.append(
            f" {r['session_date']:<10} | {r['ticker']:<6} | {px_s:>8} | {c0_s:>8} | "
            f"{_fmt_pct(r['live_ret_pct'], '-'):>7} | {_fmt_pct(r['ret_1d_pct'], 'D+1전'):>7} | "
            f"{_fmt_pct(r['ret_5d_pct'], 'D+5전'):>7} | {r['audit_status']}"
        )

    lines.append(sep)
    return "\n".join(lines), results


def main():
    parser = argparse.ArgumentParser(description="호재 등록군 vs 일반 돌파 제외군 1D/5D 수익률 비교")
    parser.add_argument("--date", type=str, default="", help="특정 미국장 세션일 필터 (YYYY-MM-DD)")
    parser.add_argument("--save", action="store_true", help="리포트(.txt) 및 상세 결과(.csv) 저장")
    args = parser.parse_args()

    report_text, results = build_backtest_report(args.date)
    print(report_text)

    if args.save and results:
        today_str = datetime.now(KST).strftime("%Y-%m-%d")
        rev_dir = os.path.join(LOG_DIR, "reviews")
        os.makedirs(rev_dir, exist_ok=True)
        txt_path = os.path.join(rev_dir, f"audit_backtest_{today_str}.txt")
        with open(txt_path, "w", encoding="utf-8") as f:
            f.write(report_text + "\n")

        csv_path = os.path.join(LOG_DIR, "audit_backtest_results.csv")
        fieldnames = [
            "session_date", "group", "ticker", "signal_price", "t0_close",
            "live_ret_pct", "ret_1d_pct", "ret_5d_pct", "max_5d_pct", "min_5d_pct",
            "stop_hit_5d", "rvol", "audit_status", "catalyst_reason",
        ]
        with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for r in results:
                writer.writerow(r)
        print(f"\n[저장 완료] 리포트: {txt_path} | CSV: {csv_path}")


if __name__ == "__main__":
    main()