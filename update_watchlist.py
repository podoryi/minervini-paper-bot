import io
import json
import urllib.request
from datetime import datetime
import numpy as np
import pandas as pd
import yfinance as yf

TOP_N_WATCHLIST = 20
VCP_CONTRACTION_MAX = 0.95
MAX_EXT_FROM_150MA = 1.85   # Frontier v1 확정 상한 (+85% 이내)
PIVOT_LOOKBACK = 50
OUTPUT_FILE = "active_watchlist.json"

def fetch_sp500_tickers_and_sectors():
    url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    html = urllib.request.urlopen(req, timeout=15).read().decode("utf-8")
    tables = pd.read_html(io.StringIO(html))
    df = tables[0].copy()
    df["Symbol"] = df["Symbol"].astype(str).str.replace(".", "-", regex=False).str.strip()
    sector_map = dict(zip(df["Symbol"], df["GICS Sector"].astype(str).str.strip()))
    tickers = sorted(list(set(df["Symbol"].tolist())))
    return tickers, sector_map

def build_weekly_watchlist():
    tickers, sector_map = fetch_sp500_tickers_and_sectors()
    print(f"[Frontier v1.1 Watchlist] S&P 500 {len(tickers)}종목 + GICS 섹터 데이터 스캔 중...")
    raw = yf.download(tickers, period="1y", auto_adjust=True, progress=False, group_by="ticker", threads=True)

    candidates = []
    avail = set(raw.columns.get_level_values(0))

    for t in tickers:
        if t not in avail:
            continue
        df = raw[t].dropna()
        if len(df) < 160:
            continue

        c = df["Close"]
        h = df["High"]
        l = df["Low"]
        v = df["Volume"]

        close_last = float(c.iloc[-1])
        ma50_last = float(c.rolling(50).mean().iloc[-1])
        ma150_last = float(c.rolling(150).mean().iloc[-1])
        pivot_50 = float(h.rolling(PIVOT_LOOKBACK).max().iloc[-1])
        high_252 = float(h.rolling(252, min_periods=150).max().iloc[-1])
        vol20_last = float(v.rolling(20).mean().iloc[-1])

        daily_range_pct = (h - l) / c.replace(0, np.nan)
        atr10 = float(daily_range_pct.rolling(10).mean().iloc[-1])
        atr50 = float(daily_range_pct.rolling(50).mean().iloc[-1])
        vcp_ratio = atr10 / atr50 if atr50 > 0 else np.nan

        if len(c) < 127:
            continue
        ret_63 = (close_last / float(c.iloc[-64])) - 1
        ret_126 = (close_last / float(c.iloc[-127])) - 1
        rs_score = (0.6 * ret_63) + (0.4 * ret_126)

        trend_ok = (close_last > ma50_last > ma150_last) and (close_last >= high_252 * 0.75)
        vcp_ok = np.isfinite(vcp_ratio) and (vcp_ratio <= VCP_CONTRACTION_MAX)
        ext_ok = close_last <= (ma150_last * MAX_EXT_FROM_150MA)

        if trend_ok and vcp_ok and ext_ok:
            candidates.append({
                "ticker": t,
                "sector": sector_map.get(t, "Unknown"),
                "rs_score": round(rs_score * 100, 2),
                "close": round(close_last, 2),
                "pivot_50d": round(pivot_50, 2),
                "dist_to_pivot_pct": round(((close_last / pivot_50) - 1) * 100, 2),
                "vcp_ratio": round(vcp_ratio, 3),
                "ext_150ma_pct": round(((close_last / ma150_last) - 1) * 100, 1),
                "vol20": int(vol20_last)
            })

    candidates.sort(key=lambda x: x["rs_score"], reverse=True)
    top20 = candidates[:TOP_N_WATCHLIST]
    for idx, item in enumerate(top20, start=1):
        item["rank"] = idx
        item["is_top3_swap_eligible"] = (idx <= 3)

    payload = {
        "strategy": "WEINSTEIN_W_FRONTIER_V1_1",
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "params": {
            "max_ext_150ma": MAX_EXT_FROM_150MA,
            "vcp_max": VCP_CONTRACTION_MAX,
            "top_n": TOP_N_WATCHLIST,
            "max_slots_per_sector": 2
        },
        "watchlist": top20
    }

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    print(f"[완료] {OUTPUT_FILE} 갱신 완료 (총 {len(top20)}종목 / Top 3: {[(x['ticker'], x['sector']) for x in top20[:3]]})")

if __name__ == "__main__":
    build_weekly_watchlist()
