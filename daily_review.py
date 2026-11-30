#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minervini V3.2 일일 장 마감 복기 및 누적 성과 리포트 (daily_review.py)
- paper_logs/catalyst_notes.json  : V3.1 호재(Catalyst) 압축 감시 종목 목록
- paper_logs/active_watchlist.json: 전체 스크리닝 후보 대비 일반 돌파 제외 수 산출
- paper_logs/signals_audit.csv    : 시황 게이트, V3.2 거래량 미달(+40%)·추격 금지(+2.5%) 차단 집계
- paper_logs/trades_journal.csv   : 당일 체결 내역, 누적 승률, 순손익($/%), 엔진별 성과 분해
- paper_logs/paper_state.json     : 현재 현금 잔고 및 보유 포지션 요약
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

KST = timezone(timedelta(hours=9))
LOG_DIR = "paper_logs"
AUDIT_CSV = os.path.join(LOG_DIR, "signals_audit.csv")
JOURNAL_CSV = os.path.join(LOG_DIR, "trades_journal.csv")
STATE_JSON = os.path.join(LOG_DIR, "paper_state.json")
CATALYST_JSON = os.path.join(LOG_DIR, "catalyst_scores.json")
MANUAL_NOTES_JSON = os.path.join(LOG_DIR, "catalyst_notes.json")
WATCHLIST_JSON = os.path.join(LOG_DIR, "active_watchlist.json")
INITIAL_CAPITAL = 1350.0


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
    """
    KST 타임스탬프를 미국장 개장일(US Session Date)로 정규화.
    예: 2026-12-01 01:40:00 KST -> 2026-11-30 미장 세션에 귀속
    """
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


def read_csv_rows(path: str) -> list:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_account_state() -> dict:
    if not os.path.exists(STATE_JSON):
        return {"cash": INITIAL_CAPITAL, "regime": "BEAR", "positions": {}}
    try:
        with open(STATE_JSON, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"cash": INITIAL_CAPITAL, "regime": "BEAR", "positions": {}}
        cash = float(data.get("cash", INITIAL_CAPITAL) or 0.0)
        regime = str(data.get("regime", "BEAR") or "BEAR").upper()
        raw_pos = data.get("positions", {})
        pos_map = {}
        if isinstance(raw_pos, dict):
            for tkr, info in raw_pos.items():
                if isinstance(info, dict):
                    sh = float(info.get("shares", info.get("qty", 0)) or 0.0)
                    if sh > 1e-6:
                        pos_map[str(tkr).upper()] = info
        return {"cash": cash, "regime": regime, "positions": pos_map}
    except Exception:
        return {"cash": INITIAL_CAPITAL, "regime": "BEAR", "positions": {}}


def load_catalyst_and_watchlist() -> tuple[dict, dict, int]:
    """
    catalyst_notes.json(등록 호재)과 active_watchlist.json(전체 후보 메타) 로드.
    반환: (notes_dict, wl_meta_by_ticker, total_watchlist_count)
    """
    notes = {}
    if os.path.exists(CATALYST_JSON):
        try:
            with open(CATALYST_JSON, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            scores_map = raw.get("scores", {}) if isinstance(raw, dict) else {}
            for k, v in scores_map.items():
                if isinstance(v, dict) and v.get("tier") == "TIER_1":
                    arch = v.get("minervini_archetype") or v.get("event_tag", "")
                    head = v.get("headline", "")
                    notes[str(k).upper()] = {
                        "catalyst": f"[{v.get('score', 0):.0f}점 | {arch}] {head}"
                    }
        except Exception:
            notes = {}
    if not notes and os.path.exists(MANUAL_NOTES_JSON):
        try:
            with open(MANUAL_NOTES_JSON, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                notes = {str(k).upper(): v for k, v in raw.items() if isinstance(v, dict)}
        except Exception:
            notes = {}

    wl_meta = {}
    total_wl = 0
    if os.path.exists(WATCHLIST_JSON):
        try:
            with open(WATCHLIST_JSON, "r", encoding="utf-8-sig") as f:
                wl = json.load(f)
            items = []
            if isinstance(wl, list):
                items = wl
            elif isinstance(wl, dict):
                list_key = next((k for k in ("watchlist", "tickers", "candidates", "stocks") if isinstance(wl.get(k), list)), None)
                if list_key:
                    items = wl[list_key]
                else:
                    for k, v in wl.items():
                        if isinstance(v, dict):
                            item_copy = dict(v)
                            item_copy.setdefault("ticker", k)
                            items.append(item_copy)
                        elif isinstance(v, str):
                            items.append({"ticker": v})
            total_wl = len(items)
            for item in items:
                if isinstance(item, str):
                    wl_meta[item.upper()] = {"ticker": item.upper()}
                elif isinstance(item, dict):
                    t = str(item.get("ticker", item.get("symbol", ""))).upper().strip()
                    if t:
                        wl_meta[t] = item
        except Exception:
            wl_meta = {}
            total_wl = 0

    return notes, wl_meta, total_wl


def build_report(target_session: str = "") -> tuple[str, str]:
    audit_rows = read_csv_rows(AUDIT_CSV)
    journal_rows = read_csv_rows(JOURNAL_CSV)
    state = load_account_state()
    cat_notes, wl_meta, total_wl = load_catalyst_and_watchlist()

    for r in audit_rows:
        r["_session"] = to_us_session_date(r.get("timestamp_kst", ""), r.get("date_kst", ""))
    for r in journal_rows:
        r["_session"] = to_us_session_date(r.get("timestamp_kst", ""), r.get("date_kst", ""))

    if not target_session:
        all_sessions = sorted(
            {r["_session"] for r in audit_rows if r["_session"]}
            | {r["_session"] for r in journal_rows if r["_session"]}
        )
        if all_sessions:
            target_session = all_sessions[-1]
        else:
            now_kst = datetime.now(KST)
            target_session = (
                (now_kst.date() - timedelta(days=1)).strftime("%Y-%m-%d")
                if now_kst.hour < 12
                else now_kst.date().strftime("%Y-%m-%d")
            )

    day_audits = [r for r in audit_rows if r["_session"] == target_session]
    day_trades = [r for r in journal_rows if r["_session"] == target_session]

    lines = []
    sep = "=" * 76
    lines.append(sep)
    lines.append(f" [Minervini V3.4 일일 장 마감 & 누적 성과 리포트]  세션 기준일: {target_session} (US)")
    lines.append(f" 생성 시각: {datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S KST')}")
    lines.append(sep)

    # [1] 계좌 및 포지션 스냅샷
    cash = state["cash"]
    pos_map = state["positions"]
    invested = sum(
        float(p.get("shares", p.get("qty", 0)) or 0.0)
        * float(p.get("avg_price", p.get("entry_price", 0)) or 0.0)
        for p in pos_map.values()
    )
    est_total = cash + invested
    cash_pct = (cash / est_total * 100.0) if est_total > 0 else 100.0
    lines.append("\n[1] 계좌 및 자산 배분 현황 (paper_state.json)")
    lines.append(
        f" - 현금(SGOV 대기): ${cash:,.2f} ({cash_pct:.1f}%) | 평가투자금: ${invested:,.2f} | 추정총액: ${est_total:,.2f}"
    )
    lines.append(f" - 현재 레짐: {state['regime']} | 보유 종목 수: {len(pos_map)}개")
    if pos_map:
        for tkr, p in pos_map.items():
            sh = float(p.get("shares", p.get("qty", 0)) or 0.0)
            avg = float(p.get("avg_price", p.get("entry_price", 0)) or 0.0)
            lines.append(
                f"   * {tkr}: {sh:.4f}주 @ 평단 ${avg:.2f} | 순본절가(+0.3%): ${avg * 1.003:.2f} | 1차익절(+5.5%): ${avg * 1.055:.2f}"
            )

    # [2] V3.1 호재(Catalyst) 압축 감시 현황
    lines.append("\n[2] 미너비니 DNA 벤치마크 압축 감시 현황 (V3.4 TIER_1 자동 선별)")
    reg_count = len(cat_notes)
    if total_wl > 0:
        matched_in_wl = sum(1 for t in cat_notes if t in wl_meta)
        excluded_cnt = max(0, total_wl - matched_in_wl)
        lines.append(
            f" - 감시 압축률: 전체 후보 {total_wl}종목 중 호재 등록 {reg_count}종목 집중 감시 (일반 기술적 돌파 {excluded_cnt}종목 제외)"
        )
    else:
        lines.append(f" - 현재 호재 등록 감시 종목: {reg_count}종목")

    if not cat_notes:
        lines.append(" - 등록된 호재 종목 없음 (실시간 일반 돌파 알림 100% 차단 상태)")
    else:
        for tkr in sorted(cat_notes.keys()):
            reason = cat_notes[tkr].get("catalyst", "")
            meta = wl_meta.get(tkr, {})
            piv = to_float(meta.get("pivot_price"))
            rs = to_float(meta.get("rs_score"))
            meta_txt = ""
            if piv is not None and rs is not None:
                meta_txt = f" [피벗 ${piv:.2f} / 추격상한 ${piv * 1.025:.2f} | RS {rs:.1f}]"
            elif piv is not None:
                meta_txt = f" [피벗 ${piv:.2f} / 추격상한 ${piv * 1.025:.2f}]"
            lines.append(f"   * {tkr:<5}{meta_txt} -> {reason}")

    # [3] 당일 시황 게이트 및 포착·차단 신호 요약 (V3.0 / V3.2)
    lines.append(f"\n[3] 당일 시황 게이트 및 포착·차단 신호 상세 요약 ({target_session})")
    if not day_audits:
        lines.append(" - 해당 세션에 기록된 signals_audit.csv 로그가 없습니다.")
    else:
        spy_rows = [r for r in day_audits if r.get("spy_close")]
        last_spy = spy_rows[-1] if spy_rows else day_audits[-1]
        spy_c = last_spy.get("spy_close", "-")
        spy_5 = last_spy.get("spy_sma5", "-")
        spy_20 = last_spy.get("spy_sma20", "-")
        spy_slp = last_spy.get("spy_sma20_slope3d", "-")
        spy_50 = last_spy.get("spy_sma50", "-")
        spy_rsi = last_spy.get("spy_rsi2", "-")
        g_stat = last_spy.get("audit_status", "-")
        g_tag = last_spy.get("gate_tag", "")

        lines.append(
            f" - SPY 최종 지표: ${spy_c} | 5MA ${spy_5} | 20MA ${spy_20} ({spy_slp}) | 50MA ${spy_50} | RSI(2) {spy_rsi}"
        )
        lines.append(f" - 마켓 게이트 판정: {g_stat} {g_tag}")

        eng_a = [r for r in day_audits if r.get("signal_type") == "ENGINE_A_BREAKOUT"]
        warn15_rows = [r for r in eng_a if r.get("audit_status") == "WARN_FIRST_15M"]
        allowed_rows = [r for r in eng_a if str(r.get("audit_status", "")).startswith("ALLOWED")]
        blocked_rows = [
            r for r in eng_a
            if str(r.get("audit_status", "")).startswith("BLOCKED")
            or str(r.get("audit_status", "")).startswith("BLOCK_")
        ]
        eng_b_rows = [r for r in day_audits if r.get("signal_type") == "ENGINE_B_SPLG_RSI2"]

        # V3.2 & 레짐 차단 세부 분류
        chase_blocks = []
        rvol_blocks = []
        bear_blocks = []
        other_blocks = []
        for r in blocked_rows:
            st = str(r.get("audit_status", "") or "").upper()
            gt = str(r.get("gate_tag", "") or "").upper()
            matched_v32 = False
            if "CHASE_OVER_2.5PCT" in st or "CHASE_OVER_2.5PCT" in gt:
                chase_blocks.append(r)
                matched_v32 = True
            if "LOW_RVOL_40PCT" in st or "LOW_RVOL_40PCT" in gt:
                rvol_blocks.append(r)
                matched_v32 = True
            if "BLOCK_BEAR" in st or "BLOCK_BEAR" in gt or st in ("BLOCKED", "BLOCKED_REGIME"):
                bear_blocks.append(r)
            elif not matched_v32:
                other_blocks.append(r)

        def _tkrs(rows):
            return sorted({r.get("ticker", "") for r in rows if r.get("ticker")})

        allowed_tkrs = _tkrs(allowed_rows)
        warn15_tkrs = _tkrs(warn15_rows)
        blocked_tkrs = _tkrs(blocked_rows)

        lines.append(
            f" - Engine A (VCP 돌파): 총 {len(eng_a)}건 포착 -> 최종통과 {len(allowed_tkrs)}종목({len(allowed_rows)}건) / "
            f"장초반15분유예 {len(warn15_tkrs)}종목({len(warn15_rows)}건) / 필터차단 {len(blocked_tkrs)}종목({len(blocked_rows)}건)"
        )
        if allowed_tkrs:
            lines.append(f"   * [최종 진입 허용 티커]: {', '.join(allowed_tkrs)}")
        if warn15_tkrs:
            lines.append(f"   * [장초반 15분 관찰 티커]: {', '.join(warn15_tkrs)}")

        # 차단 사유별 상세 분해 (V3.0 레짐 vs V3.2 거래량 미달 vs V3.2 추격 금지)
        lines.append(" - [차단 사유별 상세 분해]")
        lines.append(
            f"   * 지수 약세 게이트 차단 (BLOCK_BEAR)        : {len(bear_blocks)}건"
            + (f" ({', '.join(_tkrs(bear_blocks))})" if bear_blocks else "")
        )
        lines.append(
            f"   * V3.2 추격 금지 차단 (+2.5% 상한 초과)    : {len(chase_blocks)}건"
            + (f" ({', '.join(_tkrs(chase_blocks))})" if chase_blocks else "")
        )
        lines.append(
            f"   * V3.2 거래량 미달 차단 (환산 RVOL < +40%) : {len(rvol_blocks)}건"
            + (f" ({', '.join(_tkrs(rvol_blocks))})" if rvol_blocks else "")
        )
        if other_blocks:
            lines.append(
                f"   * 기타 필터 차단                           : {len(other_blocks)}건 ({', '.join(_tkrs(other_blocks))})"
            )

        lines.append(
            f" - Engine B (SPYM/SPLG RSI<10 반등): 알림 {len(eng_b_rows)}건"
            + (" -> 과매도 반등 진입 조건 충족!" if eng_b_rows else " (대기)")
        )

    # [4] 당일 체결 내역 (trades_journal.csv - Session)
    lines.append(f"\n[4] 당일 매수·매도 체결 내역 ({target_session})")
    if not day_trades:
        lines.append(" - 당일 체결 기록 없음 (관망 또는 기존 포지션 유지)")
    else:
        for t in day_trades:
            act = t.get("action", "")
            tkr = t.get("ticker", "")
            eng = t.get("engine", "")
            sh = t.get("shares", "")
            px = t.get("exec_price", "")
            if act == "BUY":
                slip = t.get("pivot_slippage_pct", "")
                slip_txt = f" | 피벗슬리피지 {slip}%" if slip else ""
                lines.append(f" - [BUY]  {tkr} ({eng}) {sh}주 @ ${px}{slip_txt} | {t.get('note', '')}")
            else:
                npct = t.get("net_pnl_pct", "")
                nusd = t.get("net_pnl_usd", "")
                hdays = t.get("hold_days", "0")
                lines.append(
                    f" - [SELL] {tkr} ({eng}) {sh}주 @ ${px} | 순수익 {npct}% (${nusd}, 보유 {hdays}일) | {t.get('note', '')}"
                )

    # [5] 누적 성과 통계 (trades_journal.csv - All Time)
    lines.append("\n[5] 누적 실전·모의투자 성과 통계 (trades_journal.csv 전체)")
    buys = [r for r in journal_rows if str(r.get("action", "")).upper() == "BUY"]
    sells = [r for r in journal_rows if str(r.get("action", "")).upper() == "SELL"]

    slips = [to_float(r.get("pivot_slippage_pct")) for r in buys if to_float(r.get("pivot_slippage_pct")) is not None]
    avg_slip_txt = f"{sum(slips)/len(slips):+.2f}% (표본 {len(slips)}건)" if slips else "데이터 축적 대기"

    if not sells:
        lines.append(f" - 누적 매수: {len(buys)}건 | 누적 청산(SELL): 0건 (첫 청산 완료 시 승률·손익 자동 산출)")
        lines.append(f" - 평균 진입 피벗 슬리피지: {avg_slip_txt}")
    else:
        pnl_usds = [to_float(r.get("net_pnl_usd"), 0.0) for r in sells]
        pnl_pcts = [to_float(r.get("net_pnl_pct"), 0.0) for r in sells]
        holds = [to_float(r.get("hold_days"), 0.0) for r in sells]

        wins = [x for x in pnl_usds if x > 0]
        losses = [x for x in pnl_usds if x <= 0]
        win_rate = len(wins) / len(sells) * 100.0
        tot_net_usd = sum(pnl_usds)
        cum_ret_pct = (tot_net_usd / INITIAL_CAPITAL) * 100.0
        avg_net_pct = sum(pnl_pcts) / len(pnl_pcts)
        avg_hold = sum(holds) / len(holds)

        gross_win = sum(wins)
        gross_loss = abs(sum(losses))
        pf_txt = f"{gross_win / gross_loss:.2f}" if gross_loss > 0 else ("INF" if gross_win > 0 else "0.00")

        lines.append(
            f" - 총 청산: {len(sells)}건 ({len(wins)}승 {len(losses)}패) | 누적 승률: {win_rate:.1f}% | Profit Factor: {pf_txt}"
        )
        lines.append(
            f" - 누적 순손익: ${tot_net_usd:+.2f} (초기시드 대비 {cum_ret_pct:+.2f}%) | 건당 평균 순수익률: {avg_net_pct:+.2f}%"
        )
        lines.append(f" - 평균 보유일수: {avg_hold:.1f}일 | 평균 진입 피벗 슬리피지: {avg_slip_txt}")

        by_eng = defaultdict(list)
        for r in sells:
            by_eng[r.get("engine") or "UNKNOWN"].append(r)
        lines.append(" - [엔진별 누적 손익 분해]")
        for eng_name in ("Engine_A_Breakout", "Engine_B_SPLG", "Engine_C_SGOV"):
            erows = by_eng.get(eng_name, [])
            if not erows:
                lines.append(f"   * {eng_name:<18}: 0건")
                continue
            e_usds = [to_float(x.get("net_pnl_usd"), 0.0) for x in erows]
            e_wins = sum(1 for v in e_usds if v > 0)
            lines.append(
                f"   * {eng_name:<18}: {len(erows)}건 | 승률 {e_wins/len(erows)*100:.1f}% | 순손익 ${sum(e_usds):+.2f}"
            )

    lines.append(sep)
    return "\n".join(lines), target_session


def main():
    parser = argparse.ArgumentParser(description="Minervini V3.2 일일 장 마감 & 누적 성과 리포트")
    parser.add_argument("--date", type=str, default="", help="조회할 미국장 세션 날짜 (YYYY-MM-DD, 기본값: 최신 세션)")
    parser.add_argument("--save", action="store_true", help="paper_logs/reviews/review_YYYY-MM-DD.txt 파일로 저장")
    args = parser.parse_args()

    report_text, session_date = build_report(args.date)
    print(report_text)

    if args.save:
        out_dir = os.path.join(LOG_DIR, "reviews")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"review_{session_date}.txt")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(report_text + "\n")
        print(f"\n[리포트 저장 완료] {out_path}")


if __name__ == "__main__":
    main()