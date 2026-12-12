import json
import re
import time
from pathlib import Path
from datetime import datetime, date
from zoneinfo import ZoneInfo
import pandas as pd
import yfinance as yf

WL_PATH = Path("paper_logs/active_watchlist.json")

def get_next_earnings_dday(ticker_obj: yf.Ticker, today_kst: date) -> int | None:
    try:
        cal = ticker_obj.calendar
        next_dt = None
        if isinstance(cal, dict) and "Earnings Date" in cal:
            ed = cal["Earnings Date"]
            if isinstance(ed, (list, tuple)) and len(ed) > 0:
                next_dt = ed[0]
            else:
                next_dt = ed
        elif isinstance(cal, pd.DataFrame) and not cal.empty:
            if "Earnings Date" in cal.index:
                next_dt = cal.loc["Earnings Date"].iloc[0]
            elif "Earnings Date" in cal.columns:
                next_dt = cal["Earnings Date"].iloc[0]

        if next_dt is not None:
            if isinstance(next_dt, pd.Timestamp):
                next_dt = next_dt.date()
            elif isinstance(next_dt, datetime):
                next_dt = next_dt.date()
            elif isinstance(next_dt, str):
                next_dt = datetime.strptime(next_dt[:10], "%Y-%m-%d").date()

            if isinstance(next_dt, date):
                diff = (next_dt - today_kst).days
                if diff >= 0:
                    return diff
    except Exception:
        pass
    return None

def update_watchlist() -> None:
    if not WL_PATH.exists():
        print(f"[ERROR] {WL_PATH} 파일을 찾을 수 없습니다.")
        return

    raw = json.loads(WL_PATH.read_text(encoding="utf-8-sig"))
    is_list = isinstance(raw, list)
    items = raw if is_list else raw.get("watchlist", raw.get("signals", []))
    if not items:
        print("[ERROR] 워치리스트 항목이 비어 있습니다.")
        return

    tickers = [it["ticker"].upper() for it in items if isinstance(it, dict) and it.get("ticker")]
    today_kst = datetime.now(ZoneInfo("Asia/Seoul")).date()
    now_str = datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M KST")

    print(f"[*] {len(tickers)}개 종목 최신 50일 피벗 및 어닝 일정 조회 중...")
    bulk = yf.download(tickers, period="6mo", interval="1d", group_by="ticker", progress=False, auto_adjust=False)

    updated_cnt = 0
    for it in items:
        if not isinstance(it, dict) or not it.get("ticker"):
            continue
        tkr = it["ticker"].upper()
        try:
            sub = bulk[tkr] if isinstance(bulk.columns, pd.MultiIndex) else bulk
            sub = sub.dropna(subset=["High", "Close"])
            if len(sub) < 20:
                time.sleep(1.0)
                sub = yf.Ticker(tkr).history(period="6mo", interval="1d", auto_adjust=False).dropna(subset=["High", "Close"])

            if len(sub) >= 20:
                new_piv = round(float(sub["High"].tail(50).max()), 2)
                new_stop = round(new_piv * 0.92, 2)
                it["pivot_price"] = new_piv
                it["suggested_stop"] = new_stop
                updated_cnt += 1

            time.sleep(0.4)
            dday = get_next_earnings_dday(yf.Ticker(tkr), today_kst)
            if dday is not None:
                f_sum = str(it.get("fund_summary", ""))
                if re.search(r"어닝D-\d+", f_sum):
                    it["fund_summary"] = re.sub(r"어닝D-\d+", f"어닝D-{dday}", f_sum)
                elif f_sum:
                    it["fund_summary"] = f"{f_sum} [어닝D-{dday}]"
                else:
                    it["fund_summary"] = f"[어닝D-{dday}]"

            print(f"  - {tkr:<5} | 피벗: ${it.get('pivot_price', 0):<8.2f} | 손절(-8%): ${it.get('suggested_stop', 0):<8.2f} | {it.get('fund_summary', '')}")
        except Exception as e:
            print(f"  - {tkr:<5} | 조회 오류로 기존 값 유지 ({e})")

    if isinstance(raw, dict):
        raw["updated_at"] = now_str

    WL_PATH.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8-sig")
    print(f"\n[OK] 총 {updated_cnt}/{len(tickers)}개 종목 active_watchlist.json 갱신 완료 ({now_str})")

if __name__ == "__main__":
    update_watchlist()

