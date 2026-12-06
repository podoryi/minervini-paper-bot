#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minervini V4.1-SEPA 일일 장 마감 & 누적 성과 리포트 (daily_review.py)
- paper_logs/catalyst_scores.json : V4.1-SEPA TIER_1(100% 슬롯) / TIER_2(50% 슬롯) / NOISE·피인수 차단
- paper_logs/active_watchlist.json: 전체 스크리닝 후보 대비 차단 종목 수 산출
- paper_logs/signals_audit.csv    : SPY 레짐 게이트 및 돌파·추격금지·거래량미달 차단 집계
- paper_logs/paper_trades.csv     : V4.1-SEPA 청산 사유(2R익절·8주룰·클라이맥스·20MA이탈·본절잠금·손절) 분해
- paper_logs/paper_state.json     : 현금(SGOV) 잔고, 보유 포지션 목표가(1R/2R/8주룰) 요약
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
PAPER_TRADES_CSV = os.path.join(LOG_DIR, "paper_trades.csv")
JOURNAL_CSV = os.path.join(LOG_DIR, "trades_journal.csv")
STATE_JSON = os.path.join(LOG_DIR, "paper_state.json")
REGIME_JSON = os.path.join(LOG_DIR, "market_regime.json")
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
    s = (ts_str or "").strip()
    if len(s) >= 16:
        try:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
            if dt.hour < 12:
                return (dt.date() - timedelta(days=1)).strftime("%Y-%m-%d")
            return dt.date().strftime("%Y-%m-%d")
        except ValueError:
            pass
    if len(s) >= 10:
        return s[:10]
    return (fallback_date or "").strip()


def read_csv_rows(path: str) -> list:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def load_all_trades() -> list:
    """paper_trades.csv(실전/모의 엔진 원장)와 trades_journal.csv(구형 원장) 통합 로드"""
    rows = []
    if os.path.exists(PAPER_TRADES_CSV):
        for r in read_csv_rows(PAPER_TRADES_CSV):
            et_ts = (r.get("et_time") or "").strip()
            kst_ts = (r.get("kst_time") or "").strip()
            sess = et_ts[:10] if len(et_ts) >= 10 else to_us_session_date(kst_ts)
            rows.append({
                "_session": sess,
                "timestamp_kst": kst_ts,
                "action": str(r.get("action", "")).upper().strip(),
                "ticker": str(r.get("ticker", "")).upper().strip(),
                "engine": "Engine_A_Breakout",
                "shares": r.get("shares", ""),
                "exec_price": r.get("fill_price_usd", ""),
                "amount_usd": r.get("amount_usd", ""),
                "net_pnl_usd": r.get("pnl_usd", ""),
                "net_pnl_pct": r.get("pnl_pct", ""),
                "hold_days": r.get("hold_days", "-"),
                "pivot_slippage_pct": "",
                "note": (r.get("reason") or "").strip(),
            })

    if not rows and os.path.exists(JOURNAL_CSV):
        for r in read_csv_rows(JOURNAL_CSV):
            sess = to_us_session_date(r.get("timestamp_kst", ""), r.get("date_kst", ""))
            item = dict(r)
            item["_session"] = sess
            item["action"] = str(r.get("action", "")).upper().strip()
            item["ticker"] = str(r.get("ticker", "")).upper().strip()
            rows.append(item)
    return rows


def detect_v41_regime_info(state_regime: str, day_audits: list) -> dict:
    """SPY 지표 및 market_regime.json 기반으로 V4.1-SEPA 레짐과 차등 슬롯($) 산출"""
    raw_reg = (state_regime or "BEAR").upper()
    if os.path.exists(REGIME_JSON):
        try:
            with open(REGIME_JSON, "r", encoding="utf-8-sig") as f:
                rj = json.load(f)
            if isinstance(rj, dict) and rj.get("regime"):
                raw_reg = str(rj["regime"]).upper()
        except Exception:
            pass

    spy_rows = [r for r in day_audits if to_float(r.get("spy_close")) is not None]
    last_spy = spy_rows[-1] if spy_rows else {}
    sc = to_float(last_spy.get("spy_close"))
    s20 = to_float(last_spy.get("spy_sma20"))
    s50 = to_float(last_spy.get("spy_sma50"))
    slp = to_float(last_spy.get("spy_sma20_slope3d"), 0.0)

    if sc is not None and s20 is not None and s20 > 0:
        if sc < s20 or (s50 is not None and s50 > 0 and sc < s50 and slp < 0):
            reg_code = "BEAR"
        elif s50 is not None and s50 > 0 and sc > s20 and s20 > s50:
            reg_code = "STRONG_BULL"
        else:
            reg_code = "NORMAL_BULL"
    else:
        if raw_reg in ("STRONG_BULL", "BULL"):
            reg_code = "STRONG_BULL"
        elif raw_reg in ("NORMAL_BULL", "CAUTION"):
            reg_code = "NORMAL_BULL"
        else:
            reg_code = "BEAR"

    if reg_code == "STRONG_BULL":
        return {
            "code": "STRONG_BULL",
            "title": "강세장 정배열 (SPY > 20MA > 50MA)",
            "t1_pct": 15.0,
            "t2_pct": 7.5,
            "t1_usd": 189.00,
            "t2_usd": 189.00,
            "active_desc": "TIER_1 15.0%($189.00) / TIER_2 7.5%($189.00) 정상 가동",
        }
    if reg_code == "NORMAL_BULL":
        return {
            "code": "NORMAL_BULL",
            "title": "일반 상승장 (SPY >= 20MA)",
            "t1_pct": 8.0,
            "t2_pct": 4.0,
            "t1_usd": 148.50,
            "t2_usd": 148.50,
            "active_desc": "TIER_1 11.0%($148.50) / TIER_2 11.0%($148.50) 축소 가동",
        }
    return {
        "code": "BEAR",
        "title": "하락·약세장 (SPY < 20MA -> 100% SGOV 방어)",
        "t1_pct": 8.0,
        "t2_pct": 4.0,
        "t1_usd": 148.50,
        "t2_usd": 148.50,
        "active_desc": "신규 매수 0건 전면 차단 (대기 기준 슬롯: TIER_1 $148.50 / TIER_2 $148.50)",
    }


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


def load_catalyst_and_watchlist() -> tuple[dict, dict, dict, int]:
    """
    catalyst_scores.json 및 active_watchlist.json 로드.
    반환: (tier1_dict, tier2_dict, wl_meta_by_ticker, total_watchlist_count)
    """
    t1_notes = {}
    t2_notes = {}
    if os.path.exists(CATALYST_JSON):
        try:
            with open(CATALYST_JSON, "r", encoding="utf-8-sig") as f:
                raw = json.load(f)
            scores_map = raw.get("scores", {}) if isinstance(raw, dict) else {}
            for k, v in scores_map.items():
                if not isinstance(v, dict):
                    continue
                tkr = str(k).upper().strip()
                tier = str(v.get("tier", "")).upper()
                arch = v.get("minervini_archetype") or v.get("event_tag", "")
                head = v.get("headline", "")
                desc = f"[{v.get('score', 0):.0f}점 | {arch}] {head}"
                if tier == "TIER_1":
                    t1_notes[tkr] = {"catalyst": desc, "score": float(v.get("score", 0) or 0)}
                elif tier == "TIER_2":
                    t2_notes[tkr] = {"catalyst": desc, "score": float(v.get("score", 0) or 0)}
        except Exception:
            t1_notes, t2_notes = {}, {}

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
                        t1_notes.pop(tkr, None)
                        t2_notes.pop(tkr, None)
                    elif v.get("catalyst"):
                        t2_notes.pop(tkr, None)
                        t1_notes[tkr] = {"catalyst": f"[수동TIER_1] {v.get('catalyst')}", "score": 100.0}
        except Exception:
            pass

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

    return t1_notes, t2_notes, wl_meta, total_wl


def build_report(target_session: str = "") -> tuple[str, str]:
    audit_rows = read_csv_rows(AUDIT_CSV)
    trade_rows = load_all_trades()
    state = load_account_state()
    t1_notes, t2_notes, wl_meta, total_wl = load_catalyst_and_watchlist()

    for r in audit_rows:
        r["_session"] = to_us_session_date(r.get("timestamp_kst", ""), r.get("date_kst", ""))

    if not target_session:
        all_sessions = sorted(
            {r["_session"] for r in audit_rows if r["_session"]}
            | {r["_session"] for r in trade_rows if r["_session"]}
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
    day_trades = [r for r in trade_rows if r["_session"] == target_session]
    reg_info = detect_v41_regime_info(state["regime"], day_audits)

    lines = []
    sep = "=" * 84
    lines.append(sep)
    lines.append(f" [Minervini V4.1-SEPA 일일 장 마감 & 누적 성과 리포트]  세션 기준일: {target_session} (US)")
    lines.append(f" 생성 시각: {datetime.now(KST).strftime('%Y-%m-%d %H:%M:%S KST')}")
    lines.append(sep)

    # [1] 계좌 및 포지션 스냅샷
    cash = state["cash"]
    pos_map = state.get("positions") or state.get("holdings") or {}
    last_prices = state.get("last_prices") or {}
    if not pos_map or not last_prices:
        _ps_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "paper_logs", "paper_state.json")
        if os.path.exists(_ps_path):
            try:
                with open(_ps_path, "r", encoding="utf-8") as _f:
                    _raw_ps = json.load(_f)
                if not pos_map:
                    pos_map = _raw_ps.get("holdings") or _raw_ps.get("positions") or {}
                if not last_prices:
                    last_prices = _raw_ps.get("last_prices") or {}
            except Exception:
                pass
    cost_basis = sum(
        float(p.get("shares", p.get("qty", 0)) or 0.0)
        * float(p.get("avg_price", p.get("entry_price", 0)) or 0.0)
        for p in pos_map.values()
    )
    invested = sum(
        float(p.get("shares", p.get("qty", 0)) or 0.0)
        * float(
            last_prices.get(tkr)
            or p.get("current_price")
            or p.get("avg_price", p.get("entry_price", 0))
            or 0.0
        )
        for tkr, p in pos_map.items()
    )
    unrealized_pnl = invested - cost_basis
    unrealized_pct = (unrealized_pnl / cost_basis * 100.0) if cost_basis > 0 else 0.0
    est_total = cash + invested
    cash_pct = (cash / est_total * 100.0) if est_total > 0 else 100.0
    lines.append("\n[1] 계좌 및 V4.1-SEPA 레짐별 슬롯 배분 현황 (paper_state.json)")
    lines.append(
        f" - 현금(SGOV 대기): ${cash:,.2f} ({cash_pct:.1f}%) | 평가투자금: ${invested:,.2f} (매입 ${cost_basis:,.2f}, {unrealized_pnl:+,.2f}$ / {unrealized_pct:+.2f}%) | 추정총액: ${est_total:,.2f}"
    )
    lines.append(f" - V4.1-SEPA 레짐 : {reg_info['title']} | 보유 종목 수: {len(pos_map)}개")
    lines.append(f" - 레짐 배정 슬롯  : {reg_info['active_desc']}")
    lines.append(" - SEPA 익절 규칙  : 초기손절 -5.5% | 1R(+5.5%) 본절잠금(+0.3%) | 2R(+11.0%) 50%익절 | 8주룰(+15%/10일->40일) | 클라이맥스(+20%+) | 20MA트레일링")
    if pos_map:
        for tkr, p in pos_map.items():
            sh = float(p.get("shares", p.get("qty", 0)) or 0.0)
            avg = float(p.get("avg_price", p.get("entry_price", 0)) or 0.0)
            stp = float(p.get("stop_price", avg * 0.945) or (avg * 0.945))
            flags = []
            if p.get("be_armed") or stp >= avg * 1.002:
                flags.append("1R본절잠금ON")
            if p.get("partial_sold"):
                flags.append("2R절반익절완료")
            if p.get("eight_week_hold"):
                flags.append("8주보유룰ON(40일)")
            flag_txt = f" [{' · '.join(flags)}]" if flags else ""
            lines.append(
                f"   * {tkr}: {sh:.4f}주 @ 평단 ${avg:.2f} | 현재손절 ${stp:.2f} | "
                f"1R본절기준 ${avg * 1.055:.2f} | 2R익절가 ${avg * 1.110:.2f} | 8주룰기준 ${avg * 1.150:.2f}{flag_txt}"
            )

    # [2] V4.1-SEPA 차등 촉매 감시 현황 (TIER_1 + TIER_2 vs NOISE/피인수 차단)
    lines.append("\n[2] 미너비니 DNA 차등 촉매 감시 현황 (V4.1-SEPA TIER_1 + TIER_2)")
    t1_cnt = len(t1_notes)
    t2_cnt = len(t2_notes)
    if total_wl > 0:
        matched_in_wl = sum(1 for t in (set(t1_notes) | set(t2_notes)) if t in wl_meta)
        excluded_cnt = max(0, total_wl - matched_in_wl)
        lines.append(
            f" - 감시 압축률: 전체 후보 {total_wl}종목 -> TIER_1(${reg_info['t1_usd']:.2f}) {t1_cnt}종목 + "
            f"TIER_2(${reg_info['t2_usd']:.2f}) {t2_cnt}종목 (NOISE·피인수 {excluded_cnt}종목 차단)"
        )
    else:
        lines.append(
            f" - 현재 감시 종목: TIER_1(${reg_info['t1_usd']:.2f}) {t1_cnt}종목 + TIER_2(${reg_info['t2_usd']:.2f}) {t2_cnt}종목"
        )

    if not t1_notes and not t2_notes:
        lines.append(" - 승인된 촉매 종목 없음 (NOISE·피인수 100% 차단 상태)")
    else:
        for tkr in sorted(t1_notes.keys()):
            reason = t1_notes[tkr].get("catalyst", "")
            meta = wl_meta.get(tkr, {})
            piv = to_float(meta.get("pivot_price"))
            rs = to_float(meta.get("rs_score"))
            meta_txt = ""
            if piv is not None and rs is not None:
                meta_txt = f" [피벗 ${piv:.2f} / 추격상한 ${piv * 1.025:.2f} | RS {rs:.1f}]"
            elif piv is not None:
                meta_txt = f" [피벗 ${piv:.2f} / 추격상한 ${piv * 1.025:.2f}]"
            lines.append(f"   * [TIER_1 | ${reg_info['t1_usd']:>6.2f}] {tkr:<5}{meta_txt} -> {reason}")
        for tkr in sorted(t2_notes.keys()):
            reason = t2_notes[tkr].get("catalyst", "")
            meta = wl_meta.get(tkr, {})
            piv = to_float(meta.get("pivot_price"))
            meta_txt = f" [피벗 ${piv:.2f}]" if piv is not None else ""
            lines.append(f"   * [TIER_2 | ${reg_info['t2_usd']:>6.2f}] {tkr:<5}{meta_txt} -> {reason}")

    # [3] 당일 시황 게이트 및 포착·차단 신호 요약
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

        chase_blocks, rvol_blocks, bear_blocks, other_blocks = [], [], [], []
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

        lines.append(" - [차단 사유별 상세 분해]")
        lines.append(
            f"   * 지수 약세 게이트 차단 (BLOCK_BEAR)        : {len(bear_blocks)}건"
            + (f" ({', '.join(_tkrs(bear_blocks))})" if bear_blocks else "")
        )
        lines.append(
            f"   * 추격 금지 차단 (+2.5% 상한 초과)          : {len(chase_blocks)}건"
            + (f" ({', '.join(_tkrs(chase_blocks))})" if chase_blocks else "")
        )
        lines.append(
            f"   * 거래량 미달 차단 (환산 RVOL < +40%)       : {len(rvol_blocks)}건"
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

    # [4] 당일 체결 내역 (paper_trades.csv / trades_journal.csv)
    lines.append(f"\n[4] 당일 매수·매도 체결 내역 ({target_session})")
    if not day_trades:
        lines.append(" - 당일 체결 기록 없음 (관망 또는 기존 포지션 유지)")
    else:
        for t in day_trades:
            act = t.get("action", "")
            tkr = t.get("ticker", "")
            sh = t.get("shares", "")
            px = t.get("exec_price", "")
            amt = t.get("amount_usd", "")
            reason_note = t.get("note", "")
            if act == "BUY":
                amt_txt = f" (${amt})" if amt else ""
                lines.append(f" - [BUY]  {tkr} {sh}주 @ ${px}{amt_txt} | 사유: {reason_note}")
            else:
                npct = t.get("net_pnl_pct", "")
                nusd = t.get("net_pnl_usd", "")
                lines.append(
                    f" - [SELL] {tkr} {sh}주 @ ${px} | 순수익 {npct}% (${nusd}) | 청산사유: {reason_note}"
                )

    # [5] 누적 실전·모의투자 성과 & V4.1-SEPA 청산 사유별 통계
    lines.append("\n[5] 누적 실전·모의투자 성과 & V4.1-SEPA 청산 사유별 통계")
    buys = [r for r in trade_rows if r.get("action") == "BUY"]
    sells = [r for r in trade_rows if r.get("action") == "SELL"]

    if not sells:
        lines.append(f" - 누적 매수: {len(buys)}건 | 누적 청산(SELL): 0건 (첫 청산 완료 시 SEPA 청산 사유별 승률·손익 자동 산출)")
        lines.append(" - 대기 중인 SEPA 청산 분류: [2R익절(+11%)] · [8주룰(40일)] · [클라이맥스(급등/반전)] · [20MA이탈] · [본절잠금(+0.3%)] · [손절(-5.5%)]")
    else:
        pnl_usds = [to_float(r.get("net_pnl_usd"), 0.0) for r in sells]
        pnl_pcts = [to_float(r.get("net_pnl_pct"), 0.0) for r in sells]

        wins = [x for x in pnl_usds if x > 0]
        losses = [x for x in pnl_usds if x <= 0]
        win_rate = len(wins) / len(sells) * 100.0
        tot_net_usd = sum(pnl_usds)
        cum_ret_pct = (tot_net_usd / INITIAL_CAPITAL) * 100.0
        avg_net_pct = sum(pnl_pcts) / len(pnl_pcts)

        gross_win = sum(wins)
        gross_loss = abs(sum(losses))
        pf_txt = f"{gross_win / gross_loss:.2f}" if gross_loss > 0 else ("INF" if gross_win > 0 else "0.00")

        lines.append(
            f" - 총 청산: {len(sells)}건 ({len(wins)}승 {len(losses)}패) | 누적 승률: {win_rate:.1f}% | Profit Factor: {pf_txt}"
        )
        lines.append(
            f" - 누적 순손익: ${tot_net_usd:+.2f} (초기시드 대비 {cum_ret_pct:+.2f}%) | 건당 평균 순수익률: {avg_net_pct:+.2f}%"
        )

        # V4.1-SEPA 핵심 메커니즘 발동 빈도 집계
        cnt_2r = sum(1 for r in sells if "2R익절" in r.get("note", ""))
        cnt_8w = sum(1 for r in sells if "8주룰" in r.get("note", ""))
        cnt_climax = sum(1 for r in sells if "클라이맥스" in r.get("note", ""))
        cnt_20ma = sum(1 for r in sells if "20MA이탈" in r.get("note", ""))
        cnt_be = sum(1 for r in sells if "본절잠금" in r.get("note", "") or "TRAILING_STOP_WIN" in r.get("note", ""))
        cnt_sl = sum(1 for r in sells if "손절" in r.get("note", "") or "HARD_STOP_LOSS" in r.get("note", ""))

        lines.append(
            f" - [V4.1-SEPA 메커니즘 발동 분포] 2R절반익절: {cnt_2r}건 | 8주보유룰: {cnt_8w}건 | "
            f"클라이맥스: {cnt_climax}건 | 20MA이탈: {cnt_20ma}건 | 본절잠금: {cnt_be}건 | 초기손절: {cnt_sl}건"
        )

        by_reason = defaultdict(list)
        for r in sells:
            by_reason[r.get("note") or "기타청산"].append(r)

        lines.append(" - [청산 사유별 상세 손익 분해]")
        sorted_reasons = sorted(
            by_reason.items(),
            key=lambda kv: sum(to_float(x.get("net_pnl_usd"), 0.0) for x in kv[1]),
            reverse=True,
        )
        for r_name, r_rows in sorted_reasons:
            r_usds = [to_float(x.get("net_pnl_usd"), 0.0) for x in r_rows]
            r_pcts = [to_float(x.get("net_pnl_pct"), 0.0) for x in r_rows]
            r_wins = sum(1 for v in r_usds if v > 0)
            lines.append(
                f"   * {r_name:<28}: {len(r_rows):>2}건 | 승률 {r_wins/len(r_rows)*100:5.1f}% | "
                f"평균 {sum(r_pcts)/len(r_pcts):+6.2f}% | 누적손익 ${sum(r_usds):+7.2f}"
            )

    lines.append(sep)
    return "\n".join(lines), target_session


def main():
    parser = argparse.ArgumentParser(description="Minervini V4.1-SEPA 일일 장 마감 & 누적 성과 리포트")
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