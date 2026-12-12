import json
import time
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import pandas as pd
import yfinance as yf

SLOT_BUDGET_USD = 450.0  # 총 운용 원금 $1,350 / 3슬롯 기준

DEFAULT_WATCHLIST = [
    "NTSK", "ZS", "TENB", "S", "KNSA", "AXGN", "FROG", "CROX", "HAE",
    "REGN", "TBBB", "TGTX", "CBRL", "HNGE", "AVPT", "APLE", "RVTY", "PCTY", "NAVN", "DHT"
]

def get_intraday_u_weight() -> tuple[bool, float]:
    now_ny = datetime.now(ZoneInfo("America/New_York"))
    if now_ny.weekday() >= 5:
        return False, 1.0

    mins = (now_ny.hour * 60 + now_ny.minute) - (9 * 60 + 30)
    if mins <= 0 or mins >= 390:
        return False, 1.0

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

def fetch_market_data(symbols: list[str]) -> dict[str, pd.DataFrame]:
    data_map: dict[str, pd.DataFrame] = {}
    bulk = yf.download(
        symbols, period="1y", interval="1d",
        group_by="ticker", progress=False, auto_adjust=False
    )

    for sym in symbols:
        try:
            sub = bulk[sym] if isinstance(bulk.columns, pd.MultiIndex) else bulk
            sub = sub.dropna(subset=["Close"])
            if len(sub) >= 5:
                data_map[sym] = sub
        except Exception:
            pass

    missing = [s for s in symbols if s not in data_map]
    for sym in missing:
        for _ in range(2):
            try:
                time.sleep(1.5)
                hist = yf.Ticker(sym).history(period="1y", interval="1d", auto_adjust=False)
                hist = hist.dropna(subset=["Close"])
                if len(hist) >= 5:
                    data_map[sym] = hist
                    break
            except Exception:
                continue

    return data_map

def load_watchlist_meta() -> list[dict]:
    wl_path = Path("paper_logs/active_watchlist.json")
    if wl_path.exists():
        raw = json.loads(wl_path.read_text(encoding="utf-8-sig"))
        items = raw if isinstance(raw, list) else raw.get("watchlist", raw.get("signals", []))
        if items:
            return [it if isinstance(it, dict) else {"ticker": str(it)} for it in items]
    return [{"ticker": t} for t in DEFAULT_WATCHLIST]


def calc_spy_regime_streak(spy_df):
    c = spy_df["Close"].dropna()
    m = c.rolling(150, min_periods=120).mean().dropna()
    common = c.index.intersection(m.index)
    if len(common) == 0:
        return "데이터 부족"
    c_vals = c.loc[common].tolist()
    m_vals = m.loc[common].tolist()
    is_bull = c_vals[-1] >= m_vals[-1]
    streak = 0
    for cv, mv in zip(reversed(c_vals), reversed(m_vals)):
        if (cv >= mv) == is_bull:
            streak += 1
        else:
            break
    if is_bull:
        if streak == 1:
            return "BULL 전환 1일차 — 1슬롯($450) 선발대만 진입 허용"
        return f"BULL 안착 {streak}일차 — 전 슬롯(최대 3슬롯 · $1,350) 개방"
    return f"BEAR 연속 {streak}일차 — 신규 매수 전면 차단 (100% SGOV)"

def load_holdings() -> list[dict]:
    h_path = Path("paper_logs/toss_holdings.json")
    if h_path.exists():
        raw = json.loads(h_path.read_text(encoding="utf-8-sig"))
        return raw.get("holdings", [])
    return []

def write_summary(md_text: str) -> None:
    print(md_text)
    out_path = Path("paper_logs/cloud_audit.md")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md_text, encoding="utf-8-sig")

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
    data_map = fetch_market_data(all_syms)

    spy = data_map.get("SPY")
    if spy is None or len(spy) < 120:
        write_summary(f"### WEINSTEIN_W 클라우드 매매 리포트 ({now_kst})\n- ⚠️ `SPY` 시세 조회 실패로 스캔을 보류합니다.")
        return

    spy_px = float(spy["Close"].iloc[-1])
    spy_150 = float(spy["Close"].rolling(150, min_periods=120).mean().iloc[-1])
    is_bull = spy_px >= spy_150
    regime_gate = calc_spy_regime_streak(spy)

    lines = [
        f"### WEINSTEIN_W 클라우드 매매 리포트 ({now_kst} · {session_tag})",
        f"- **시장 레짐:** `{'BULL (강세장 · 돌파 매수 활성)' if is_bull else 'BEAR (하락장 · 100% SGOV 현금 파킹)'}`",
        f"- **SPY 기준선:** 현재가 `${spy_px:.2f}` / `150MA` `${spy_150:.2f}` (괴리 `{(spy_px/spy_150 - 1)*100:+.2f}%`)",
        f"- **슬롯 배분 게이트:** `{regime_gate}`",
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
            sub = data_map.get(tkr)
            if sub is None or len(sub) < 120:
                lines.append(f"- **{tkr}**: 시세 재조회 실패 (수동 확인 필요)")
                continue
            c = float(sub["Close"].iloc[-1])
            ma150 = float(sub["Close"].rolling(150, min_periods=120).mean().iloc[-1])
            pnl = (c / avg_px - 1) * 100 if avg_px > 0 else 0.0
            if pnl <= -8.0 or c < ma150:
                status = "🚨 매도(손절/150MA이탈)"
            elif pnl >= 15.0:
                status = f"🔒 보유유지 (수익 +15% 돌파 · 본전 `${avg_px*1.003:.2f}` 손절 상향 권고)"
            else:
                status = "✅ 보유유지"
            lines.append(f"- **{tkr}**: 현재 `${c:.2f}` (평단 `${avg_px:.2f}`, `{pnl:+.2f}%` / 150MA `${ma150:.2f}`) → {status}")
    lines.append("")

    # [파트 2] 감시 워치리스트 TOP 10 현재가 · 피벗가 · $450 소수점 수량 · 손절가 표
    lines.append(f"#### 📋 감시 워치리스트 TOP 10 현황 (피벗 · `${SLOT_BUDGET_USD:.0f}` 소수점 매수 · 손절 기준선)")
    lines.append("| 순위 | 티커 | 현재가($) | 피벗가($) | 피벗 대비 | $450 소수점수량 | 손절가(-8%) | RVOL (U자형 예상) | 어닝 일정 |")
    lines.append("| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |")

    for idx, tkr in enumerate(tickers[:10], start=1):
        try:
            sub = data_map.get(tkr)
            if sub is None:
                raise ValueError("No data after fallback")
            sub = sub.dropna(subset=["Close", "High", "Volume"])
            c = float(sub["Close"].iloc[-1])
            vol = float(sub["Volume"].iloc[-1])
            avg_vol = float(sub["Volume"].iloc[:-1].tail(50).mean())
            rvol = vol / avg_vol if avg_vol > 0 else 0.0
            rvol_str = format_rvol(rvol, is_intraday, u_weight)

            m = meta_map.get(tkr, {})
            piv = float(m.get("pivot_price") or sub["High"].iloc[:-1].tail(50).max())
            frac_shares = SLOT_BUDGET_USD / piv if piv > 0 else 0.0
            stop_px = float(m.get("suggested_stop") or round(piv * 0.92, 2))
            gap = (c / piv - 1) * 100 if piv > 0 else 0.0

            f_sum = m.get("fund_summary", "")
            earn = f_sum.split("어닝")[1].split("]")[0] if "어닝" in f_sum else "-"
            lines.append(f"| {idx} | **{tkr}** | `${c:.2f}` | `${piv:.2f}` | `{gap:+.2f}%` | `{frac_shares:.4f}주` | `${stop_px:.2f}` | {rvol_str} | {earn} |")
        except Exception:
            lines.append(f"| {idx} | **{tkr}** | - | - | - | - | - | - | 조회오류 |")
    lines.append("")

    # [파트 3] 신규 돌파 매수 후보 리스트 (확정 RVOL >= 1.30x + $450 소수점 수량 안내)
    lines.append("#### 🟢 신규 매수 후보 리스트")
    if not is_bull:
        lines.append("> **매수 보류:** `SPY < 150MA` 하락장 방어 구간이므로 신규 매수를 전면 차단합니다.")
    else:
        buy_cnt = 0
        for tkr in tickers:
            if tkr in hold_tickers:
                continue
            sub = data_map.get(tkr)
            if sub is None:
                continue
            sub = sub.dropna(subset=["Close", "High", "Volume"])
            if len(sub) < 120:
                continue
            c = float(sub["Close"].iloc[-1])
            ma150 = float(sub["Close"].rolling(150, min_periods=120).mean().iloc[-1])
            piv50 = float(sub["High"].iloc[:-1].tail(50).max())
            rvol = float(sub["Volume"].iloc[-1]) / float(sub["Volume"].iloc[:-1].tail(50).mean())
            if c >= piv50 and c > ma150 and rvol >= 1.30:
                frac_now = SLOT_BUDGET_USD / c
                lines.append(
                    f"- **매수 돌파 {tkr}**: 현재 `${c:.2f}` >= 50일피벗 `${piv50:.2f}` "
                    f"| **`$450` 소수점 매수: `{frac_now:.4f}주`** (확정 RVOL `{rvol:.2f}x`, 손절 `${c*0.92:.2f}`)"
                )
                buy_cnt += 1
        if buy_cnt == 0:
            lines.append("- 확정 조건(50일 피벗 돌파 + 확정 RVOL >= 1.30) 충족 종목 없음")

    write_summary("\n".join(lines))

if __name__ == "__main__":
    run_scan()
