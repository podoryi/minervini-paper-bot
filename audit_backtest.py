#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minervini V4.1-SEPA 사후 성과 검증기 (audit_backtest.py)
- signals_audit.csv 의 ENGINE_A_BREAKOUT 신호를 기준으로
  [TIER_1 핵심촉매군(100% 슬롯)] vs [TIER_2 보조촉매군(50% 슬롯)] vs [NOISE·피인수 차단군]의
  신호 포착가 대비 1거래일 후(1D), 5거래일 후(5D) 실제 수익률 및 레짐 슬롯 기대손익($)을 비교합니다.
"""

import argparse
import csv
import json
import os
import sys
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
MANUAL_NOTES_JSON = os.path.join(LOG_DIR, "catalyst_notes.json")
WATCHLIST_JSON = os.path.join(LOG_DIR, "active_watchlist.json")
REGIME_JSON = os.path.join(LOG_DIR, "market_regime.json")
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


def load_tiered_catalysts() -> tuple[dict, dict]:
    """catalyst_scores.json 및 수동 오버라이드에서 TIER_1과 TIER_2 매핑 로드"""
    t1_map = {}
    t2_map = {}
    if os.path.exists(CATALYST_JSON):
        try:
            with open(CATALYST_JSON, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            scores_map = data.get("scores", {}) if isinstance(data, dict) else {}
            for k, v in scores_map.items():
                if not isinstance(v, dict):
                    continue
                tkr = str(k).upper().strip()
                tier = str(v.get("tier", "")).upper()
                arch = v.get("minervini_archetype") or v.get("event_tag", "")
                desc = f"[{v.get('score', 0):.0f}점 | {arch}] {v.get('headline', '')}"
                if tier == "TIER_1":
                    t1_map[tkr] = {"catalyst": desc}
                elif tier == "TIER_2":
                    t2_map[tkr] = {"catalyst": desc}
        except Exception:
            pass

    if os.path.exists(MANUAL_NOTES_JSON):
        try:
            with open(MANUAL_NOTES_JSON, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if not isinstance(v, dict):
                        continue
                    tkr = str(k).upper().strip()
                    if v.get("ban"):
                        t1_map.pop(tkr, None)
                        t2_map.pop(tkr, None)
                    elif v.get("catalyst"):
                        t2_map.pop(tkr, None)
                        t1_map[tkr] = {"catalyst": f"[수동TIER_1] {v.get('catalyst')}"}
        except Exception:
            pass
    return t1_map, t2_map


def load_watchlist_pivots() -> dict:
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


def detect_audit_regime(raw_rows: list) -> dict:
    sc = s20 = s50 = None
    slp = 0.0
    for r in reversed(raw_rows):
        if to_float(r.get("spy_close")) is not None:
            sc = to_float(r.get("spy_close"))
            s20 = to_float(r.get("spy_sma20"))
            s50 = to_float(r.get("spy_sma50"))
            slp = to_float(r.get("spy_sma20_slope3d"), 0.0)
            break

    if sc is not None and s20 is not None and s20 > 0:
        if sc < s20 or (s50 is not None and s50 > 0 and sc < s50 and slp < 0):
            code = "BEAR"
        elif s50 is not None and s50 > 0 and sc > s20 and s20 > s50:
            code = "STRONG_BULL"
        else:
            code = "NORMAL_BULL"
    else:
        code = "BEAR"
        if os.path.exists(REGIME_JSON):
            try:
                with open(REGIME_JSON, "r", encoding="utf-8-sig") as f:
                    rj = json.load(f)
                rc = str(rj.get("regime", "BEAR")).upper()
                code = "STRONG_BULL" if rc in ("STRONG_BULL", "BULL") else ("NORMAL_BULL" if rc in ("NORMAL_BULL", "CAUTION") else "BEAR")
            except Exception:
                pass

    if code == "STRONG_BULL":
        return {"code": "STRONG_BULL", "label": "강세장 정배열 (TIER_1 $189.00 / TIER_2 $189.00)", "t1_slot": 189.00, "t2_slot": 189.00}
    if code == "NORMAL_BULL":
        return {"code": "NORMAL_BULL", "label": "일반 상승장 (TIER_1 $148.50 / TIER_2 $148.50)", "t1_slot": 148.50, "t2_slot": 148.50}
    return {"code": "BEAR", "label": "하락·약세장 (신규매수 차단 100% SGOV | 가상슬롯 TIER_1 $148.50 / TIER_2 $148.50)", "t1_slot": 148.50, "t2_slot": 148.50}


def load_dedup_breakout_signals(target_session: str = "") -> tuple[list, list]:
    if not os.path.exists(AUDIT_CSV):
        return [], []

    all_rows = []
    seen = {}
    wl_pivots = load_watchlist_pivots()
    with open(AUDIT_CSV, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            all_rows.append(row)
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
                px = to_float(row.get("price"))
                piv = to_float(row.get("pivot")) or wl_pivots.get(tkr)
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
    return sorted(seen.values(), key=lambda x: (x["session_date"], x["ticker"])), all_rows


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


def summarize_group(rows: list, slot_usd: float) -> dict:
    live_vals = [r["live_ret_pct"] for r in rows if r["live_ret_pct"] is not None]
    r1_vals = [r["ret_1d_pct"] for r in rows if r["ret_1d_pct"] is not None]
    r5_vals = [r["ret_5d_pct"] for r in rows if r["ret_5d_pct"] is not None]
    stop_vals = [r["stop_hit_5d"] for r in rows if r["stop_hit_5d"] is not None]

    def _avg(arr):
        return f"{sum(arr)/len(arr):+.2f}%" if arr else "대기(미도래)"

    def _win(arr):
        if not arr:
            return "-"
        w = sum(1 for v in arr if v > 0)
        return f"{w}/{len(arr)} ({w/len(arr)*100:.0f}%)"

    def _usd_sum(arr):
        if not arr or slot_usd <= 0:
            return "$0.00"
        tot = sum(slot_usd * (v / 100.0) for v in arr)
        return f"${tot:+.2f}"

    stop_txt = "-"
    if stop_vals:
        hits = sum(1 for v in stop_vals if v)
        stop_txt = f"{hits}/{len(stop_vals)} ({hits/len(stop_vals)*100:.0f}%)"

    return {
        "count": len(rows),
        "live_avg": _avg(live_vals),
        "r1_avg": _avg(r1_vals),
        "r1_win": _win(r1_vals),
        "r1_usd": _usd_sum(r1_vals),
        "r5_avg": _avg(r5_vals),
        "r5_win": _win(r5_vals),
        "r5_usd": _usd_sum(r5_vals),
        "stop_rate": stop_txt,
    }


def build_backtest_report(target_session: str = "") -> tuple[str, list]:
    t1_map, t2_map = load_tiered_catalysts()
    wl_tickers = set(load_watchlist_pivots().keys())
    raw_signals, all_audit_rows = load_dedup_breakout_signals(target_session)

    if not raw_signals:
        return "[안내] signals_audit.csv에 분석할 ENGINE_A_BREAKOUT 기록이 없습니다.", []

    reg = detect_audit_regime(all_audit_rows)
    results = fetch_forward_metrics(raw_signals)
    for r in results:
        tkr = r["ticker"]
        if tkr in t1_map:
            r["group"] = "TIER_1"
            r["slot_usd"] = reg["t1_slot"]
            r["catalyst_reason"] = t1_map[tkr].get("catalyst", "")
        elif tkr in t2_map:
            r["group"] = "TIER_2"
            r["slot_usd"] = reg["t2_slot"]
            r["catalyst_reason"] = t2_map[tkr].get("catalyst", "")
        else:
            r["group"] = "EXCLUDED_NOISE"
            r["slot_usd"] = 0.0
            r["catalyst_reason"] = "NOISE·피인수 차단군" if (not wl_tickers or tkr in wl_tickers) else "비등록 일반 돌파"

    t1_rows = [r for r in results if r["group"] == "TIER_1"]
    t2_rows = [r for r in results if r["group"] == "TIER_2"]
    ex_rows = [r for r in results if r["group"] == "EXCLUDED_NOISE"]

    t1_sum = summarize_group(t1_rows, reg["t1_slot"])
    t2_sum = summarize_group(t2_rows, reg["t2_slot"])
    ex_sum = summarize_group(ex_rows, reg["t1_slot"])

    sep = "=" * 102
    lines = []
    lines.append(sep)
    lines.append(" [Minervini V4.1-SEPA 촉매 등급별(TIER_1 / TIER_2 / NOISE차단) 사후 수익률 검증 리포트]")
    lines.append(f" 생성 시각: {datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S KST')} | 표본 세션: {target_session or '전체 누적'}")
    lines.append(f" 레짐 기준: {reg['label']}")
    lines.append(sep)

    lines.append("\n[1] V4.1-SEPA 촉매 등급별 핵심 성과 비교 요약 (신호 포착가 및 배정 슬롯 기준)")
    lines.append(
        f" {'구분 (배정슬롯)':<26} | {'종목':>4} | {'당일등락':>10} | {'1D 평균':>10} | {'1D 승률':>10} | {'1D슬롯손익':>10} | {'5D 평균':>10} | {'-5.5%손절':>9}"
    )
    lines.append("-" * 102)
    t1_label = f"TIER_1 핵심촉매 (${reg['t1_slot']:.2f})"
    t2_label = f"TIER_2 보조촉매 (${reg['t2_slot']:.2f})"
    lines.append(
        f" {t1_label:<25} | {t1_sum['count']:>3}건 | {t1_sum['live_avg']:>10} | "
        f"{t1_sum['r1_avg']:>10} | {t1_sum['r1_win']:>10} | {t1_sum['r1_usd']:>10} | {t1_sum['r5_avg']:>10} | {t1_sum['stop_rate']:>9}"
    )
    lines.append(
        f" {t2_label:<25} | {t2_sum['count']:>3}건 | {t2_sum['live_avg']:>10} | "
        f"{t2_sum['r1_avg']:>10} | {t2_sum['r1_win']:>10} | {t2_sum['r1_usd']:>10} | {t2_sum['r5_avg']:>10} | {t2_sum['stop_rate']:>9}"
    )
    lines.append(
        f" {'NOISE·피인수 차단 ($0.00)':<24} | {ex_sum['count']:>3}건 | {ex_sum['live_avg']:>10} | "
        f"{ex_sum['r1_avg']:>10} | {ex_sum['r1_win']:>10} | {'(차단방어)':>10} | {ex_sum['r5_avg']:>10} | {ex_sum['stop_rate']:>9}"
    )

    def _fmt_pct(v, wait_label="대기"):
        return f"{v:+6.2f}%" if v is not None else f"{wait_label:>7}"

    lines.append(f"\n[2] 승인 촉매군 (TIER_1 ${reg['t1_slot']:.2f} / TIER_2 ${reg['t2_slot']:.2f}) 종목별 상세 추적")
    lines.append(f" {'세션일':<10} | {'등급':<6} | {'티커':<6} | {'기준피벗':>8} | {'당일종가':>8} | {'당일등락':>7} | {'1D수익':>7} | {'5D수익':>7} | 촉매 재료")
    lines.append("-" * 102)
    approved_rows = t1_rows + t2_rows
    if not approved_rows:
        lines.append(" - 해당 세션에 포착된 TIER_1 / TIER_2 돌파 종목이 없습니다.")
    for r in approved_rows:
        px_s = f"${r['signal_price']:.2f}" if r["signal_price"] else "-"
        c0_s = f"${r['t0_close']:.2f}" if r["t0_close"] else "-"
        lines.append(
            f" {r['session_date']:<10} | {r['group']:<6} | {r['ticker']:<6} | {px_s:>8} | {c0_s:>8} | "
            f"{_fmt_pct(r['live_ret_pct'], '-'):>7} | {_fmt_pct(r['ret_1d_pct'], 'D+1전'):>7} | "
            f"{_fmt_pct(r['ret_5d_pct'], 'D+5전'):>7} | {r['catalyst_reason']}"
        )

    lines.append("\n[3] 차단된 NOISE · 피인수(M&A) 돌파군 종목별 상세 추적")
    lines.append(f" {'세션일':<10} | {'티커':<6} | {'기준피벗':>8} | {'당일종가':>8} | {'당일등락':>7} | {'1D수익':>7} | {'5D수익':>7} | 차단 상태")
    lines.append("-" * 102)
    for r in ex_rows:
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
    parser = argparse.ArgumentParser(description="V4.1-SEPA 촉매 등급별 1D/5D 사후 수익률 비교")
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
            "session_date", "group", "slot_usd", "ticker", "signal_price", "t0_close",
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