import argparse
import json
import os
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
except Exception:
    ET_TZ = timezone(timedelta(hours=-5))

LOG_DIR = "paper_logs"
CACHE_PATH = os.path.join(LOG_DIR, "earnings_cache.json")
CACHE_TTL_SEC = 6 * 3600  # 6시간 캐시 (장중 1분봉 호출 지연 방지)

# 주요 미국 증시 휴장일 (주말 외 추가 휴장일)
US_MARKET_HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03",
    "2026-05-25", "2026-06-19", "2026-07-03", "2026-09-07",
    "2026-11-26", "2026-12-25",
    "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26",
    "2027-05-31", "2027-06-18", "2027-07-05", "2027-09-06",
    "2027-11-25", "2027-12-24",
}

_MEM_CACHE: dict | None = None


def get_et_reference_session_date() -> date:
    """미국 동부시간(ET) 기준 현재 또는 직전/당일 거래 기준일 산출"""
    now_et = datetime.now(ET_TZ)
    d = now_et.date()
    # 주말이면 다가오는 월요일 거래일을 기준일로 설정
    while d.weekday() >= 5 or d.isoformat() in US_MARKET_HOLIDAYS:
        d += timedelta(days=1)
    return d


def trading_days_between(start_d: date, end_d: date) -> int:
    """start_d(거래일)로부터 end_d까지 남은 거래일 수 (0=당일 D-0, 1=D-1, 2=D-2)"""
    if end_d < start_d:
        return -1
    if end_d == start_d:
        return 0
    cnt = 0
    cur = start_d
    while cur < end_d:
        cur += timedelta(days=1)
        if cur.weekday() < 5 and cur.isoformat() not in US_MARKET_HOLIDAYS:
            cnt += 1
    return cnt


def _load_disk_cache() -> dict:
    global _MEM_CACHE
    now_ts = datetime.now(timezone.utc).timestamp()
    if _MEM_CACHE is not None and (now_ts - _MEM_CACHE.get("_ts", 0)) < CACHE_TTL_SEC:
        return _MEM_CACHE
    if os.path.exists(CACHE_PATH):
        try:
            with open(CACHE_PATH, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            if isinstance(data, dict) and (now_ts - data.get("_ts", 0)) < CACHE_TTL_SEC:
                _MEM_CACHE = data
                return data
        except Exception:
            pass
    return {"_ts": 0, "nasdaq_window": {}, "tickers": {}}


def _save_disk_cache(cache_obj: dict):
    global _MEM_CACHE
    os.makedirs(LOG_DIR, exist_ok=True)
    cache_obj["_ts"] = datetime.now(timezone.utc).timestamp()
    _MEM_CACHE = cache_obj
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache_obj, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _fetch_nasdaq_upcoming_map(days_ahead: int = 8) -> dict[str, dict]:
    """NASDAQ 공식 실적 캘린더 API에서 향후 days_ahead일간의 전체 실적 발표 일정 일괄 수집"""
    base_d = get_et_reference_session_date()
    found: dict[str, dict] = {}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.nasdaq.com",
        "Referer": "https://www.nasdaq.com/",
    }
    for offset in range(days_ahead + 1):
        target_d = base_d + timedelta(days=offset)
        if target_d.weekday() >= 5:
            continue
        ds = target_d.isoformat()
        url = f"https://api.nasdaq.com/api/calendar/earnings?date={ds}"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=5) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
            rows = ((payload.get("data") or {}).get("rows")) or []
            for r in rows:
                sym = str(r.get("symbol") or "").strip().upper()
                if not sym:
                    continue
                raw_t = str(r.get("time") or "").lower()
                if "pre" in raw_t:
                    sess = "장전(BMO)"
                elif "after" in raw_t:
                    sess = "장후(AMC)"
                else:
                    sess = "시간미정"
                found[sym] = {
                    "date": ds,
                    "session": sess,
                    "eps_est": str(r.get("epsForecast") or "-"),
                    "source": "NASDAQ_CALENDAR",
                }
        except Exception:
            continue
    return found


def _fetch_single_ticker_fallback(ticker: str) -> dict | None:
    """개별 종목 보조 조회 (Yahoo Search timestamp 및 yfinance calendar)"""
    tkr = ticker.strip().upper()
    # 1) Yahoo Search API timestamp
    try:
        q = urllib.parse.quote(tkr)
        url = f"https://query2.finance.yahoo.com/v1/finance/search?q={q}&quotesCount=3&newsCount=0"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        for item in data.get("quotes") or []:
            if str(item.get("symbol") or "").strip().upper() == tkr:
                ts_val = item.get("earningsTimestamp") or item.get("earningsTimestampStart")
                if ts_val:
                    ed = datetime.fromtimestamp(int(ts_val), tz=ET_TZ).date()
                    return {"date": ed.isoformat(), "session": "예정", "eps_est": "-", "source": "YAHOO_SEARCH"}
    except Exception:
        pass

    # 2) yfinance calendar fallback
    try:
        import yfinance as yf
        cal = yf.Ticker(tkr).calendar
        if isinstance(cal, dict) and cal.get("Earnings Date"):
            ed_raw = cal["Earnings Date"][0]
            ed_str = ed_raw.isoformat()[:10] if hasattr(ed_raw, "isoformat") else str(ed_raw)[:10]
            return {"date": ed_str, "session": "예정", "eps_est": "-", "source": "YFINANCE_CAL"}
    except Exception:
        pass

    return None


def get_ticker_earnings_info(ticker: str, force_refresh: bool = False) -> dict:
    """특정 종목의 다음 실적 발표일 및 남은 거래일(D-N) 반환"""
    tkr = ticker.strip().upper()
    cache = {"_ts": 0, "nasdaq_window": {}, "tickers": {}} if force_refresh else _load_disk_cache()

    if not cache.get("nasdaq_window"):
        nasdaq_map = _fetch_nasdaq_upcoming_map(days_ahead=8)
        cache["nasdaq_window"] = nasdaq_map
        _save_disk_cache(cache)

    ref_d = get_et_reference_session_date()
    info = cache.get("nasdaq_window", {}).get(tkr)

    if not info:
        cached_t = cache.get("tickers", {}).get(tkr)
        if cached_t is not None:
            info = cached_t if cached_t else None
        else:
            info = _fetch_single_ticker_fallback(tkr)
            cache.setdefault("tickers", {})[tkr] = info if info else {}
            _save_disk_cache(cache)

    if not info or not info.get("date"):
        return {
            "ticker": tkr,
            "earnings_date": "일정없음(D+7 이후)",
            "d_days": None,
            "session": "-",
            "eps_est": "-",
            "blocked": False,
            "status_text": "PASS (향후 1주 내 어닝 없음)",
        }

    try:
        ed = date.fromisoformat(info["date"][:10])
        d_cnt = trading_days_between(ref_d, ed)
    except Exception:
        d_cnt = None

    blocked = (d_cnt is not None and 0 <= d_cnt <= 2)
    d_label = f"D-{d_cnt}" if (d_cnt is not None and d_cnt >= 0) else "발표경과"
    status = f"BLOCK ({d_label} 어닝 임박)" if blocked else f"PASS ({d_label})"

    return {
        "ticker": tkr,
        "earnings_date": info["date"][:10],
        "d_days": d_cnt,
        "session": info.get("session", "-"),
        "eps_est": info.get("eps_est", "-"),
        "blocked": blocked,
        "status_text": status,
    }


def is_earnings_blackout(ticker: str, window_days: int = 2) -> tuple[bool, str]:
    """
    주간 로테이션 및 장중 진입 엔진에서 호출하는 표준 게이트 함수.
    Returns: (is_blocked: bool, reason: str)
    """
    res = get_ticker_earnings_info(ticker)
    d_cnt = res.get("d_days")
    if d_cnt is not None and 0 <= d_cnt <= window_days:
        return True, f"실적발표 D-{d_cnt} ({res['earnings_date']} {res['session']}) 신규매수 차단"
    return False, res["status_text"]


def main():
    parser = argparse.ArgumentParser(description="미국 주식 실적 발표(D-2 ~ D-0) 차단 게이트 점검기")
    parser.add_argument("--tickers", nargs="+", default=["NTSK", "SGRY", "ZS", "TENB", "S"], help="점검할 티커 목록")
    parser.add_argument("--refresh", action="store_true", help="캐시 무시 후 최신 일정 강제 조회")
    args = parser.parse_args()

    ref_d = get_et_reference_session_date()
    print("\n" + "=" * 102)
    print(f" [실적 발표(Earnings) D-2 ~ D-0 차단 게이트 점검 리포트] 기준 미국 거래일: {ref_d.isoformat()} (ET)")
    print("=" * 102)
    print(f"{'티커':<8} {'어닝 예정일':<18} {'발표시점':<12} {'잔여거래일':<10} {'EPS예상':<10} {'게이트 판정'}")
    print("-" * 102)

    for idx, t in enumerate(args.tickers):
        info = get_ticker_earnings_info(t, force_refresh=(args.refresh and idx == 0))
        d_txt = f"D-{info['d_days']}" if (info["d_days"] is not None and info["d_days"] >= 0) else "-"
        print(
            f"{info['ticker']:<8} {info['earnings_date']:<18} {info['session']:<12} "
            f"{d_txt:<10} {info['eps_est']:<10} {info['status_text']}"
        )
    print("=" * 102)


if __name__ == "__main__":
    main()