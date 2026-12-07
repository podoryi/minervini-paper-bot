#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cloud_weinstein_alert.py (Telegram-Free Edition)
- GitHub Actions 단독 실행용 WEINSTEIN_W 스캐너 & 마감 종가 점검기
- 결과를 GitHub Actions Summary 및 paper_logs/cloud_audit.md에 자동 기록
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
    all_syms = ["SPY"] + tickers

    df = yf.download(all_syms, period="1y", interval="1d", group_by="ticker", progress=False, auto_adjust=False)

    spy = df["SPY"].dropna(subset=["Close"])
    spy_px = float(spy["Close"].iloc[-1])
    spy_150 = float(spy["Close"].rolling(150, min_periods=120).mean().iloc[-1])
    is_bull = spy_px >= spy_150

    lines = [
        f"### WEINSTEIN_W 클라우드 점검 ({now_kst})",
        f"- **시장 레짐:** `{'BULL (강세장 · 돌파 매수 활성)' if is_bull else 'BEAR (하락장 · 100% SGOV 현금 파킹)'}`",
        f"- **SPY 기준선:** 현재가 `${spy_px:.2f}` / `150MA` `${spy_150:.2f}` (괴리 `{(spy_px/spy_150 - 1)*100:+.2f}%`)",
        ""
    ]

    if not is_bull:
        lines.append("> **실행 지침:** `SPY < 150MA` 구간이므로 신규 매수를 전면 차단하고 **100% SGOV 현금 파킹**을 유지합니다.")
        write_summary("\n".join(lines))
        return

    breakouts = []
    near_pivots = []
    for idx, tkr in enumerate(tickers):
        try:
            sub = df[tkr].dropna(subset=["Close", "High", "Volume"])
            if len(sub) < 120:
                continue
            c = float(sub["Close"].iloc[-1])
            h = float(sub["High"].iloc[-1])
            ma150 = float(sub["Close"].rolling(150, min_periods=120).mean().iloc[-1])
            piv50 = float(sub["High"].iloc[:-1].tail(50).max())
            vol = float(sub["Volume"].iloc[-1])
            v50 = float(sub["Volume"].iloc[:-1].tail(50).mean())
            rvol = (vol / v50) if v50 > 0 else 0.0
            gap_pct = (c / piv50 - 1.0) * 100.0

            if c > ma150 and h >= piv50 and rvol >= 1.30:
                alloc = "$297 (22%)" if idx < 10 else "$148 (11%)"
                stop_px = c * 0.92
                breakouts.append(f"| **{tkr}** | `${c:.2f}` | `${piv50:.2f}` | `{rvol:.2f}x` | `{alloc}` | `${stop_px:.2f}` |")
            elif c > ma150 and gap_pct >= -3.0:
                near_pivots.append(f"`{tkr}`({gap_pct:+.1f}%)")
        except Exception:
            continue

    if breakouts:
        lines.extend([
            "#### 🚀 돌파 매수 신호 포착",
            "| 티커 | 현재가 | 50일 피벗 | RVOL | 배정 슬롯 | `-8.0%` 손절가 |",
            "| :---: | :---: | :---: | :---: | :---: | :---: |",
            *breakouts,
            ""
        ])
    else:
        lines.append("- **돌파 매수 신호:** `0건` (50일 신고가 + RVOL 1.30 이상 충족 종목 없음)")
        if near_pivots:
            lines.append(f"- **피벗 3% 이내 근접 감시군:** {', '.join(near_pivots[:8])}")

    write_summary("\n".join(lines))

if __name__ == "__main__":
    main()