import json
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import yfinance as yf

DEFAULT_WATCHLIST = [
    "NTSK", "ZS", "TENB", "S", "KNSA", "AXGN", "FROG", "CROX", "HAE",
    "REGN", "TBBB", "TGTX", "CBRL", "HNGE", "AVPT", "APLE", "RVTY", "PCTY", "NAVN", "DHT"
]

def get_intraday_u_weight() -> tuple[bool, float]:
    """미국 동부(America/New_York) 기준 장중 여부와 U자형 누적 거래량 비중 반환"""
    now_ny = datetime.now(ZoneInfo("America/New_York"))
    if now_ny.weekday() >= 5:
        return False, 1.0

    mins = (now_ny.hour * 60 + now_ny.minute) - (9 * 60 + 30)
    if mins <= 0 or mins >= 390:
        return False, 1.0

    # 미국 주식 U자형 일중 누적 거래량 분포 구간 보간 (총 390분)
    if mins <= 60:
        w = max(0.05, 0.28 * (mins / 60.0))
    elif mins <= 150:
        w = 0.28 + 0.22 * ((mins - 60) / 90.0)
    elif mins <= 300:
        w = 0.50 + 0.23 * ((mins - 150) / 150.0)
    else:
        w = 0.73 + 0.27 * ((mins - 300) / 90.0)
    return True, round(w, 4)

def format_rvol(raw_rvol: float, is_intraday: bool, u_weight: float) -> str:
    if not is_intraday or u_weight >= 0.99:
        return f"`{raw_rvol:.2f}x`"
    proj = raw_rvol / u_weight
    fire = " 🔥" if proj >= 1.30 else ""
    return f"`{raw_rvol:.2f}x` (예상 `{proj:.2f}x`{fire})"

def load_watchlist_meta() -> list[dict]:
    wl_path = Path("paper_logs/active_watchlist.json")
    if wl_path.exists():
        raw = json.loads(wl_path.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else raw.get("watchlist", raw.get("signals", []))
        if items:
            return [it if isinstance(it, dict) else {"ticker": str(it)} for it in items]
    return [{"ticker": t} for t in DEFAULT_WATCHLIST]

def load_holdings() -> list[dict]:
    h_path = Path("paper_logs/toss_holdings.json")
    if h_path.exists():
        raw = json.loads(h_path.read_text(encoding="utf-8"))
        return raw.get("holdings", [])
    return []

def write_summary(md_text: str) -> None:
    print(md_text)
    out_path = Path("paper_logs/cloud_audit.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md_text, encoding="utf-8")

def run_scan() -> None:
    now_kst = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M KST")
    is_intraday, u_weight = get_intraday_u_weight()
    session_tag = f"장중 진행 중 · U자형 누적비중 `{u_weight*100:.0f}%`" if is_intraday else "정규장 마감 확정"

    meta_list = load_watchlist_meta()
    tickers = [m["ticker"].upper() for m in meta_list if m.get("ticker")]
    meta_map = {m["ticker"].upper(): m for m in meta_list if m.get("ticker")}
    holdings = load_holdings()
    hold_tickers = [h["ticker"].upper() for h in holdings if h.get("ticker")]

    all_syms = list(dict.fromkeys(["SPY"] + tickers + hold_tickers))
    df = yf.download(all_syms, period="1y", interval="1d", group_by="ticker", progress=False, auto_adjust=False)

    spy = df["SPY"].dropna(subset=["Close"])
    spy_px = float(spy["Close"].iloc[-1])
    spy_150 = float(spy["Close"].rolling(150, min_periods=120).mean().iloc[-1])
    is_bull = spy_px >= spy_150

    lines = [
        f"### WEINSTEIN_W 클라우드 매매 리포트 ({now_kst} · {session_tag})",
        f"- **시장 레짐:** `{'BULL (강세장 · 돌파 매수 활성)' if is_bull else 'BEAR (하락장 · 100% SGOV 현금 파킹)'}`",
        f"- **SPY 기준선:** 현재가 `${spy_px:.2f}` / `150MA` `${spy_150:.2f}` (괴리 `{(spy_px/spy_150 - 1)*100:+.2f}%`)",
        ""
    ]

    # [파트 1] 보유 종목 매도(청산) 점검 리스트
    lines.append("#### 🔴 매도(청산) 점검 리스트")
    if not holdings:
        lines.append("- 보유 종목 0건 (100% SGOV 현금 파킹 중)")
    else:
        for h in holdings:
            tkr = h.get("ticker", "").upper()
            avg_px = float(h.get("avg_price", 0.0))
            sub = df[tkr].dropna(subset=["Close"])
            c = float(sub["Close"].iloc[-1])
            ma150 = float(sub["Close"].rolling(150, min_periods=120).mean().iloc[-1])
            pnl = (c / avg_px - 1) * 100 if avg_px > 0 else 0.0
            status = "🚨 매도(손절/150MA이탈)" if (pnl <= -8.0 or c < ma150) else "✅ 보유유지"
            lines.append(f"- **{tkr}**: 현재 `${c:.2f}` (평단 `${avg_px:.2f}`, `{pnl:+.2f}%` / 150MA `${ma150:.2f}`) → {status}")
    lines.append("")

    # [파트 2] 감시 워치리스트 TOP 10 현재가 · 피벗가 · 손절가 표 (레짐 무관 항상 기록)
    lines.append("#### 📋 감시 워치리스트 TOP 10 현황 (피벗 · 손절 기준선)")
    lines.append("| 순위 | 티커 | 현재가($) | 피벗가($) | 피벗 대비 | 손절가(-8%) | RVOL (U자형 예상) | 어닝 일정 |")
    lines.append("| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")

    for idx, tkr in enumerate(tickers[:10], start=1):
        try:
            sub = df[tkr].dropna(subset=["Close", "High", "Volume"])
            c = float(sub["Close"].iloc[-1])
            vol = float(sub["Volume"].iloc[-1])
            avg_vol = float(sub["Volume"].iloc[:-1].tail(50).mean())
            rvol = vol / avg_vol if avg_vol > 0 else 0.0
            rvol_str = format_rvol(rvol, is_intraday, u_weight)

            m = meta_map.get(tkr, {})
            piv = float(m.get("pivot_price") or sub["High"].iloc[:-1].tail(50).max())
            stop_px = float(m.get("suggested_stop") or round(piv * 0.92, 2))
            gap = (c / piv - 1) * 100 if piv > 0 else 0.0

            f_sum = m.get("fund_summary", "")
            earn = f_sum.split("어닝")[1].split("]")[0] if "어닝" in f_sum else "-"
            lines.append(f"| {idx} | **{tkr}** | `${c:.2f}` | `${piv:.2f}` | `{gap:+.2f}%` | `${stop_px:.2f}` | {rvol_str} | {earn} |")
        except Exception:
            lines.append(f"| {idx} | **{tkr}** | - | - | - | - | - | 조회오류 |")
    lines.append("")

    # [파트 3] 신규 돌파 매수 후보 리스트 (실제 확정 RVOL >= 1.30x 기준 유지)
    lines.append("#### 🟢 신규 매수 후보 리스트")
    if not is_bull:
        lines.append("> **매수 보류:** `SPY < 150MA` 하락장 방어 구간이므로 신규 매수를 전면 차단합니다.")
    else:
        buy_cnt = 0
        for tkr in tickers:
            if tkr in hold_tickers:
                continue
            sub = df[tkr].dropna(subset=["Close", "High", "Volume"])
            c = float(sub["Close"].iloc[-1])
            ma150 = float(sub["Close"].rolling(150, min_periods=120).mean().iloc[-1])
            piv50 = float(sub["High"].iloc[:-1].tail(50).max())
            rvol = float(sub["Volume"].iloc[-1]) / float(sub["Volume"].iloc[:-1].tail(50).mean())
            if c >= piv50 and c > ma150 and rvol >= 1.30:
                lines.append(f"- **매수 돌파 {tkr}**: 현재 `${c:.2f}` >= 50일피벗 `${piv50:.2f}` (확정 RVOL `{rvol:.2f}x`, 손절 `${c*0.92:.2f}`)")
                buy_cnt += 1
        if buy_cnt == 0:
            lines.append("- 확정 조건(50일 피벗 돌파 + 확정 RVOL >= 1.30) 충족 종목 없음")

    write_summary("\n".join(lines))

if __name__ == "__main__":
    run_scan()
