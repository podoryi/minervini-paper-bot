#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cloud_weinstein_alert.py (Buy + Sell Integrated Edition)
- GitHub Actions 단독 실행용 WEINSTEIN_W 매수/매도 통합 스캐너
- 1) 보유 종목(paper_logs/toss_holdings.json)의 150MA 이탈 및 -8.0% 손절 여부 점검 -> 매도 리스트 출력
- 2) SPY >= 150MA(BULL) 시 50일 신고가 + RVOL >= 1.30 돌파 점검 -> 매수 리스트 출력
"""

import os
import json
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import yfinance as yf

DEFAULT_WATCHLIST = [
    "NTSK", "SGRY", "ZS", "TENB", "S", "KNSA", "AXGN", "FROG", "CROX", "HAE",
    "REGN", "TBBB", "TGTX", "CBRL", "HNGE", "AVPT", "APLE", "RVTY", "PCTY", "NAVN", "DHT"
]

def load_watchlist() -> list[str]:
    wl_path = Path("paper_logs/active_watchlist.json")
    if wl_path.exists():
        raw = json.loads(wl_path.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else raw.get("watchlist", raw.get("signals", []))
        loaded = [it.get("ticker", it) if isinstance(it, dict) else it for it in items]
        if loaded:
            return loaded
    return DEFAULT_WATCHLIST

def load_holdings() -> list[dict]:
    h_path = Path("paper_logs/toss_holdings.json")
    if h_path.exists():
        raw = json.loads(h_path.read_text(encoding="utf-8"))
        return raw.get("holdings", [])
    return []

def write_summary(md_text: str) -> None:
    print(md_text)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write(md_text + "\n")

    audit_path = Path("paper_logs/cloud_audit.md")
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    prev = audit_path.read_text(encoding="utf-8") if audit_path.exists() else "# WEINSTEIN_W Cloud Scan Log\n\n"
    audit_path.write_text(prev + md_text + "\n---\n\n", encoding="utf-8")

def main() -> None:
    now_kst = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M KST")
    tickers = load_watchlist()
    holdings = load_holdings()
    hold_tickers = [h["ticker"].upper() for h in holdings if h.get("ticker")]

    all_syms = list(dict.fromkeys(["SPY"] + tickers + hold_tickers))
    df = yf.download(all_syms, period="1y", interval="1d", group_by="ticker", progress=False, auto_adjust=False)

    spy = df["SPY"].dropna(subset=["Close"])
    spy_px = float(spy["Close"].iloc[-1])
    spy_150 = float(spy["Close"].rolling(150, min_periods=120).mean().iloc[-1])
    is_bull = spy_px >= spy_150

    lines = [
        f"### WEINSTEIN_W 클라우드 매매 리포트 ({now_kst})",
        f"- **시장 레짐:** `{'BULL (강세장 · 돌파 매수 활성)' if is_bull else 'BEAR (하락장 · 100% SGOV 현금 파킹)'}`",
        f"- **SPY 기준선:** 현재가 `${spy_px:.2f}` / `150MA` `${spy_150:.2f}` (괴리 `{(spy_px/spy_150 - 1)*100:+.2f}%`)",
        ""
    ]

    # [파트 1] 보유 종목 매도(청산) 점검 리스트
    sell_rows = []
    keep_rows = []
    for h in holdings:
        tkr = h.get("ticker", "").upper()
        avg_px = float(h.get("avg_price", 0.0))
        shares = float(h.get("shares", 0.0))
        if not tkr or tkr not in all_syms:
            continue
        try:
            sub = df[tkr].dropna(subset=["Close", "Low"])
            c = float(sub["Close"].iloc[-1])
            lo = float(sub["Low"].iloc[-1])
            ma150 = float(sub["Close"].rolling(150, min_periods=120).mean().iloc[-1])
            stop_px = avg_px * 0.92
            pnl_pct = ((c / avg_px) - 1.0) * 100.0 if avg_px > 0 else 0.0

            if avg_px > 0 and lo <= stop_px:
                sell_rows.append(f"| **{tkr}** | `{shares}`주 | `${avg_px:.2f}` | `${c:.2f}` | `-8.0% 손절가(${stop_px:.2f}) 터치` | **전량 즉시 매도** |")
            elif c < ma150:
                sell_rows.append(f"| **{tkr}** | `{shares}`주 | `${avg_px:.2f}` | `${c:.2f}` | `150MA(${ma150:.2f}) 하향 이탈` | **전량 청산 매도** |")
            else:
                keep_rows.append(f"`{tkr}`(현재 `${c:.2f}` / `150MA` `${ma150:.2f}` / 손익 `{pnl_pct:+.1f}%`)")
        except Exception:
            continue

    lines.append("#### 🔴 매도(청산) 점검 리스트")
    if sell_rows:
        lines.extend([
            "| 티커 | 보유수량 | 매수평단 | 현재가 | 매도 사유 | 실행 액션 |",
            "| :---: | :---: | :---: | :---: | :--- | :---: |",
            *sell_rows,
            ""
        ])
    else:
        status_txt = "보유 종목 0건 (100% SGOV 현금 파킹 중)" if not holdings else f"청산 신호 0건 — 정상 홀딩 중: {', '.join(keep_rows)}"
        lines.append(f"- {status_txt}\n")

    # [파트 2] 신규 매수 후보 리스트
    lines.append("#### 🟢 신규 매수 후보 리스트")
    if not is_bull:
        lines.append("> **매수 보류:** `SPY < 150MA` 하락장 방어 구간이므로 신규 매수를 전면 차단합니다.\n")
        write_summary("\n".join(lines))
        return

    breakouts = []
    near_pivots = []
    for idx, tkr in enumerate(tickers):
        if tkr in hold_tickers:
            continue
        try:
            sub = df[tkr].dropna(subset=["Close", "High", "Volume"])
            if len(sub) < 120:
                continue
            c = float(sub["Close"].iloc[-1])
            h_px = float(sub["High"].iloc[-1])
            ma150 = float(sub["Close"].rolling(150, min_periods=120).mean().iloc[-1])
            piv50 = float(sub["High"].iloc[:-1].tail(50).max())
            vol = float(sub["Volume"].iloc[-1])
            v50 = float(sub["Volume"].iloc[:-1].tail(50).mean())
            rvol = (vol / v50) if v50 > 0 else 0.0
            gap_pct = (c / piv50 - 1.0) * 100.0

            if c > ma150 and h_px >= piv50 and rvol >= 1.30:
                alloc = "$297 (22%)" if idx < 10 else "$148 (11%)"
                stop_px = c * 0.92
                breakouts.append(f"| **{tkr}** | `${c:.2f}` | `${piv50:.2f}` | `{rvol:.2f}x` | `{alloc}` | `${stop_px:.2f}` |")
            elif c > ma150 and gap_pct >= -3.0:
                near_pivots.append(f"`{tkr}`({gap_pct:+.1f}%)")
        except Exception:
            continue

    if breakouts:
        lines.extend([
            "| 티커 | 현재가 | 50일 피벗 | RVOL | 배정 슬롯 | `-8.0%` 손절가 |",
            "| :---: | :---: | :---: | :---: | :---: | :---: |",
            *breakouts,
            ""
        ])
    else:
        lines.append("- **신규 돌파 매수:** `0건` (조건 충족 종목 없음)")
        if near_pivots:
            lines.append(f"- **피벗 3% 이내 근접 감시:** {', '.join(near_pivots[:8])}")

    write_summary("\n".join(lines))

if __name__ == "__main__":
    main()