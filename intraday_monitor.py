import glob
import json
import math
import os
import subprocess
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from brokers.kiwoom_client import KiwoomUSClient

US_TZ = ZoneInfo("America/New_York")
KST_TZ = ZoneInfo("Asia/Seoul")
ALERT_LOG_PATH = "paper_logs/intraday_breakouts.txt"
VOL_MULTIPLIER_REQ = 1.50  # 진입 기준: 50일 평균 거래량 대비 150% 이상
ALLOC_PCT = 0.10           # 종목당 계좌 비중 10%
STOP_LOSS_PCT = 0.07       # 손절 기준 -7%


def load_dotenv_local(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def load_account_equity(default_equity: float = 1350.0) -> float:
    """paper_logs 내 계좌 JSON에서 현재 총자산을 읽어 반환"""
    equity = default_equity
    for p in sorted(glob.glob("paper_logs/*.json")):
        if "watchlist" in p or "breakout" in p:
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in ("equity", "total_equity", "account_value", "nav", "cash"):
                    if k in data and isinstance(data[k], (int, float)) and data[k] > 0:
                        return float(data[k])
        except Exception:
            pass
    return equity


def sync_regime_alloc_pct() -> tuple[str, float]:
    """market_regime.json -> active_watchlist.json -> paper_logs CSV 순으로 레짐을 읽어 config.py 비중과 동기화"""
    import csv as _csv

    regime = ""
    # 1순위: main.py / daily_batch.py가 직전 판정한 market_regime.json
    reg_path = os.path.join("paper_logs", "market_regime.json")
    if os.path.exists(reg_path):
        try:
            with open(reg_path, "r", encoding="utf-8-sig") as f:
                raw_r = json.load(f)
            if isinstance(raw_r, dict):
                val = str(raw_r.get("regime") or "").strip().upper()
                if val in ("BULL", "CAUTION", "BEAR"):
                    regime = val
        except Exception:
            pass

    # 2순위: active_watchlist.json (dict 구조인 경우)
    if not regime:
        for wl_path in ("active_watchlist.json", os.path.join("paper_logs", "active_watchlist.json")):
            if os.path.exists(wl_path):
                try:
                    with open(wl_path, "r", encoding="utf-8-sig") as f:
                        raw = json.load(f)
                    if isinstance(raw, dict):
                        val = str(raw.get("regime") or raw.get("market_regime") or "").strip().upper()
                        if val in ("BULL", "CAUTION", "BEAR"):
                            regime = val
                            break
                except Exception:
                    pass

    # 3순위: paper_logs 내 CSV 히스토리 최신 행
    if not regime:
        for csv_name in ("watchlist_history.csv", "equity_history.csv"):
            csv_path = os.path.join("paper_logs", csv_name)
            if os.path.exists(csv_path):
                try:
                    with open(csv_path, "r", encoding="utf-8-sig") as f:
                        rows = list(_csv.DictReader(f))
                    for row in reversed(rows):
                        val = str(row.get("regime") or "").strip().upper()
                        if val in ("BULL", "CAUTION", "BEAR"):
                            regime = val
                            break
                except Exception:
                    pass
            if regime:
                break

    try:
        from config import TradingConfig
        cfg = TradingConfig()
        if regime:
            cfg.market_regime = regime
        else:
            regime = cfg.market_regime
        pct = float(cfg.initial_position_pct)
    except Exception:
        regime = regime or "BEAR"
        pct = {"BULL": 0.16, "CAUTION": 0.11, "BEAR": 0.08}.get(regime, 0.08)

    globals()["ALLOC_PCT"] = pct
    return regime, pct


def calc_position_sizing(
    price: float,
    equity: float,
    suggested_stop: float | None = None,
    alloc_pct: float | None = None,
) -> tuple[float, float, float]:
    """레짐 연동 비중 기준 (소수점 4자리 매수주수, 실투자금, VCP suggested_stop 또는 -7% 손절가) 반환"""
    use_pct = float(alloc_pct) if alloc_pct is not None else float(ALLOC_PCT)
    alloc = equity * use_pct
    shares = math.floor((alloc / price) * 10000) / 10000.0 if price > 0 else 0.0
    invested = round(shares * price, 2)
    if suggested_stop is not None and 0 < float(suggested_stop) < price:
        stop_price = round(float(suggested_stop), 2)
    else:
        stop_price = round(price * (1.0 - STOP_LOSS_PCT), 2)
    return shares, invested, stop_price


def _build_wl_lookup(watchlist) -> dict[str, dict]:
    if isinstance(watchlist, dict):
        return {k: v for k, v in watchlist.items() if isinstance(v, dict)}
    if isinstance(watchlist, list):
        return {
            item["ticker"]: item
            for item in watchlist
            if isinstance(item, dict) and item.get("ticker")
        }
    return {}


_EARNINGS_CACHE_MEM: dict[str, list[str]] = {}
_EARNINGS_CACHE_MTIME: float = -1.0
_EARNINGS_REMOTE_CHECKED: set[str] = set()


def _get_days_to_earnings(meta: dict) -> int | None:
    """메타데이터 -> 요약문 태그 -> earnings_dates_cache.json -> get_earnings_dates() 순으로 어닝 잔여일 조회"""
    global _EARNINGS_CACHE_MEM, _EARNINGS_CACHE_MTIME
    import re as _re
    from datetime import date as _date, datetime as _dt, timezone as _tz

    val = meta.get("days_to_earnings")
    if val is not None and str(val).strip() != "":
        try:
            return int(float(val))
        except (ValueError, TypeError):
            pass

    for key in ("fund_summary", "summary", "llm_note", "note"):
        txt = str(meta.get(key) or "")
        m = _re.search(r"어닝\s*D-(\d+)", txt)
        if m:
            d_parsed = int(m.group(1))
            meta["days_to_earnings"] = d_parsed
            return d_parsed

    tkr = str(meta.get("ticker") or "").strip().upper()
    if not tkr:
        return None

    try:
        from zoneinfo import ZoneInfo as _ZoneInfo
        today_d = _dt.now(_ZoneInfo("America/New_York")).date()
    except Exception:
        today_d = _dt.now(_tz.utc).date()

    cache_path = os.path.join("paper_logs", "earnings_dates_cache.json")
    if os.path.exists(cache_path):
        try:
            mt = os.path.getmtime(cache_path)
            if mt != _EARNINGS_CACHE_MTIME:
                with open(cache_path, "r", encoding="utf-8-sig") as cf:
                    raw_c = json.load(cf)
                if isinstance(raw_c, dict):
                    _EARNINGS_CACHE_MEM = {
                        str(k).upper(): list(v) for k, v in raw_c.items() if isinstance(v, list)
                    }
                _EARNINGS_CACHE_MTIME = mt
        except Exception:
            pass

    def _pick_nearest(date_strs: list[str]) -> int | None:
        diffs = []
        for ds in date_strs:
            try:
                d_val = _dt.strptime(ds[:10], "%Y-%m-%d").date()
                diff = (d_val - today_d).days
                if diff >= 0:
                    diffs.append(diff)
            except Exception:
                continue
        return min(diffs) if diffs else None

    d_cached = _pick_nearest(_EARNINGS_CACHE_MEM.get(tkr, []))
    if d_cached is not None:
        meta["days_to_earnings"] = d_cached
        return d_cached

    if tkr not in _EARNINGS_REMOTE_CHECKED:
        _EARNINGS_REMOTE_CHECKED.add(tkr)
        try:
            ed_df = yf.Ticker(tkr).get_earnings_dates(limit=12)
            if ed_df is not None and not ed_df.empty:
                merged = set(_EARNINGS_CACHE_MEM.get(tkr, []))
                for idx_dt in ed_df.index:
                    d_obj = idx_dt.date() if hasattr(idx_dt, "date") else idx_dt
                    if isinstance(d_obj, _date):
                        merged.add(d_obj.strftime("%Y-%m-%d"))
                sorted_dates = sorted(merged)
                _EARNINGS_CACHE_MEM[tkr] = sorted_dates
                os.makedirs("paper_logs", exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as cf:
                    json.dump(_EARNINGS_CACHE_MEM, cf, ensure_ascii=False, indent=2)
                _EARNINGS_CACHE_MTIME = os.path.getmtime(cache_path)
                d_remote = _pick_nearest(sorted_dates)
                if d_remote is not None:
                    meta["days_to_earnings"] = d_remote
                    return d_remote
        except Exception:
            pass

    return None


def _get_meta_fields(meta: dict) -> tuple[str, str, str]:
    rs_raw = meta.get("rs_score")
    if rs_raw is None or str(rs_raw).strip() == "":
        rs_raw = meta.get("rs_rating") or meta.get("rs")
    if rs_raw is not None and str(rs_raw).strip() != "":
        try:
            rs_f = float(rs_raw)
            rs = str(int(rs_f)) if rs_f.is_integer() else f"{rs_f:.1f}"
        except (ValueError, TypeError):
            rs = str(rs_raw)
    else:
        rs = "-"
    grade = meta.get("fund_grade") or meta.get("grade") or "-"
    score = meta.get("priority_score") or meta.get("score") or "-"
    d_earn = _get_days_to_earnings(meta)
    earn_tag = ""
    if d_earn is not None and 0 <= d_earn <= 3:
        earn_tag = f" | [어닝D-{d_earn} 진입제외]"
    elif d_earn is not None and 4 <= d_earn <= 7:
        earn_tag = f" | [어닝D-{d_earn} 주의]"
    badge = f"RS {rs} | {grade} ({score}점){earn_tag}"
    summary = (
        meta.get("fund_summary")
        or meta.get("summary")
        or meta.get("reason")
        or "펀더멘털 요약 없음"
    )
    headline = (
        meta.get("catalyst_headline")
        or meta.get("headline")
        or meta.get("news_headline")
        or "최근 촉매 헤드라인 없음"
    )
    return badge, str(summary), str(headline)


def _print_watchlist_cards(
    watchlist,
    equity: float,
    regime: str = "BEAR",
    alloc_pct: float | None = None,
) -> None:
    use_pct = float(alloc_pct) if alloc_pct is not None else float(ALLOC_PCT)
    items = (
        list(watchlist.values())
        if isinstance(watchlist, dict)
        else (watchlist if isinstance(watchlist, list) else [])
    )
    print(
        f"\n=== 감시종목 {len(items)}개 펀더멘털 & 촉매 카드 "
        f"(계좌 ${equity:,.2f} | 레짐 {regime} {use_pct*100:.0f}% [${equity*use_pct:,.2f}] | 소수점 4자리) ===\n"
    )
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        ticker = item.get("ticker", "-")
        pivot = float(item.get("pivot_price") or 0.0)
        raw_stop = item.get("suggested_stop") or item.get("stop_price")
        shares, invested, stop_px = calc_position_sizing(pivot, equity, raw_stop, use_pct)
        stop_pct = ((stop_px - pivot) / pivot * 100.0) if pivot > 0 else -STOP_LOSS_PCT * 100.0
        badge, summary, headline = _get_meta_fields(item)
        print(
            f"[{idx:02d}] {ticker:<5} | 피벗 ${pivot:7.2f} (손절 ${stop_px:7.2f}, {stop_pct:+.1f}%) "
            f"| {badge} | 매수 {shares:.4f}주(${invested:.2f})"
        )
        print(f"     요약: {summary}")
        print(f"     촉매: {headline}\n")


def show_silent_toast(title: str, message: str) -> None:
    """소리 없이 Windows 우측 하단 배너 알림 표시"""
    ps_script = f"""
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml('<toast><audio silent="true"/><visual><binding template="ToastGeneric"><text>{title}</text><text>{message}</text></binding></visual></toast>')
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("Minervini Bot").Show($toast)
    """
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", ps_script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def append_breakout_log(line: str) -> None:
    os.makedirs(os.path.dirname(ALERT_LOG_PATH), exist_ok=True)
    with open(ALERT_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def get_elapsed_session_ratio() -> tuple[float, bool]:
    """미국 정규장 경과 비율 계산 (일반 390분, 조기폐장 210분)"""
    now_us = datetime.now(US_TZ)
    is_early = (now_us.month == 11 and now_us.weekday() == 4 and 23 <= now_us.day <= 29) or (
        now_us.month in (7, 12) and now_us.day in (3, 24)
    )
    session_len = 210.0 if is_early else 390.0
    open_min = 9 * 60 + 30
    curr_min = now_us.hour * 60 + now_us.minute
    elapsed = max(curr_min - open_min, 5)
    return min(elapsed / session_len, 1.0), is_early


def run_monitor(interval_sec: int = 60) -> None:
    load_dotenv_local()
    kw = KiwoomUSClient()

    with open("paper_logs/active_watchlist.json", "r", encoding="utf-8") as f:
        raw = json.load(f)
    watchlist = raw if isinstance(raw, list) else next((v for v in raw.values() if isinstance(v, list)), [])

    avg_vol_cache: dict[str, float] = {}
    for item in watchlist:
        t = item.get("ticker")
        v_preset = float(item.get("avg_volume") or item.get("vol_ma50") or 0)
        if t and v_preset > 0:
            avg_vol_cache[t] = v_preset

    entry_alerted: set[str] = set()
    price_alerted: set[str] = set()
    equity = load_account_equity()
    print(f"[INIT] 감시 {len(watchlist)}종목 | 계좌자산: ${equity:,.2f} (10%: ${equity*ALLOC_PCT:,.2f}) | 거래량기준: {int(VOL_MULTIPLIER_REQ*100)}%")
    regime, alloc_pct = sync_regime_alloc_pct()
    _print_watchlist_cards(watchlist, equity, regime, alloc_pct)
    wl_lookup = _build_wl_lookup(watchlist)

    while True:
        now_kst = datetime.now(KST_TZ).strftime("%Y-%m-%d %H:%M:%S")
        short_time = now_kst.split(" ")[1]
        elapsed_ratio, is_early = get_elapsed_session_ratio()
        equity = load_account_equity(equity)

        ready_entries = []
        price_only = []
        near_pivots = []

        for item in watchlist:
            ticker = item.get("ticker")
            pivot = float(item.get("pivot_price") or item.get("pivot") or 0)
            if not ticker or pivot <= 0:
                continue

            try:
                need_hist = ticker not in avg_vol_cache
                df = kw.get_daily_ohlcv(ticker, count=60 if need_hist else 2)
                if df is None or df.empty:
                    continue

                if need_hist and len(df) >= 2:
                    avg_vol_cache[ticker] = float(df.iloc[:-1]["Volume"].tail(50).mean())

                c = df.iloc[-1]
                price = float(c["Close"])
                vol = int(c["Volume"])
                avg_vol = avg_vol_cache.get(ticker, 0.0)

                diff_pct = (price / pivot - 1.0) * 100.0
                raw_vol_pct = (vol / avg_vol * 100.0) if avg_vol > 0 else 0.0
                est_vol_pct = (raw_vol_pct / elapsed_ratio) if elapsed_ratio > 0 else raw_vol_pct

                if price >= pivot:
                    if est_vol_pct >= VOL_MULTIPLIER_REQ * 100.0:
                        meta = wl_lookup.get(ticker, {})
                        raw_stop = meta.get("suggested_stop") or meta.get("stop_price")
                        d_earn = _get_days_to_earnings(meta)
                        if d_earn is not None and 0 <= d_earn <= 3:
                            if ticker not in entry_alerted:
                                entry_alerted.add(ticker)
                                print(f"[{now_kst} KST] [어닝제외] {ticker} 피벗 돌파했으나 어닝 D-{d_earn} 임박으로 진입 보류")
                            continue
                        shares, invested, stop_px = calc_position_sizing(price, equity, raw_stop, alloc_pct)
                        ready_entries.append((ticker, price, pivot, diff_pct, vol, raw_vol_pct, est_vol_pct, shares, invested, stop_px))
                        if ticker not in entry_alerted:
                            entry_alerted.add(ticker)
                            stop_pct = ((stop_px - price) / price * 100.0) if price > 0 else -STOP_LOSS_PCT * 100.0
                            badge, summary, headline = _get_meta_fields(meta)
                            msg = (
                                f"{ticker} ${price:.2f} ({diff_pct:+.2f}%) | 예상거래량 {est_vol_pct:.0f}% | "
                                f"매수 {shares:.4f}주(${invested:.2f}) | 손절 ${stop_px:.2f}({stop_pct:+.1f}%)"
                            )
                            print("=" * 76)
                            print(f"★ [진입 신호 카드] {ticker} | 현재가 ${price:.2f} ({diff_pct:+.2f}%) | 예상거래량 {est_vol_pct:.0f}%")
                            print(f"   주문사이징 : 매수 {shares:.4f}주 (${invested:.2f}) | VCP 손절가 ${stop_px:.2f} ({stop_pct:+.1f}%)")
                            print(f"   펀더멘털   : {badge} | {summary}")
                            print(f"   촉매헤드라인: {headline}")
                            print("=" * 76)
                            chase_tag = " [추격금지:+5%초과]" if diff_pct > 5.0 else (" [추격주의:+3~5%]" if diff_pct > 3.0 else "")
                            show_silent_toast(f"★ [진입 신호] 피벗+거래량 충족{chase_tag}", f"{msg} | {headline[:55]}")
                            append_breakout_log(f"[{now_kst} KST] ★ [진입가능]{chase_tag} {msg} | 촉매: {headline}")
                    else:
                        price_only.append((ticker, price, pivot, diff_pct, vol, raw_vol_pct, est_vol_pct))
                        if ticker not in price_alerted and ticker not in entry_alerted:
                            price_alerted.add(ticker)
                            msg = f"{ticker} 가격만 돌파 ${price:.2f} ({diff_pct:+.2f}%) | 예상거래량 {est_vol_pct:.0f}% (대기)"
                            append_breakout_log(f"[{now_kst} KST] ☆ [가격돌파] {msg}")
                elif diff_pct >= -1.5:
                    near_pivots.append((ticker, price, pivot, diff_pct, est_vol_pct))
            except Exception as e:
                print(f"[{short_time}] {ticker} 조회 오류: {e}")

        session_tag = "조기폐장" if is_early else "정규장"
        print(f"\n[{short_time} KST | {session_tag} {elapsed_ratio*100:.0f}% 경과] 진입가능 {len(ready_entries)} | 거래대기 {len(price_only)} | 임박 {len(near_pivots)}")
        for t, p, pv, dp, v, rvp, evp, sh, inv, stp in sorted(ready_entries, key=lambda x: x[6], reverse=True):
            print(
                f"  ★ [진입가능] {t:<5} ${p:7.2f} / 피벗 ${pv:7.2f} ({dp:+.2f}%) | "
                f"예상거래량 {evp:4.0f}% | 10%매수: {sh}주(${inv:.2f}) | 손절(-7%): ${stp:.2f}"
            )
        for t, p, pv, dp, v, rvp, evp in sorted(price_only, key=lambda x: x[6], reverse=True):
            print(f"  ☆ [거래대기] {t:<5} ${p:7.2f} / 피벗 ${pv:7.2f} ({dp:+.2f}%) | 예상거래량 {evp:4.0f}% (현재 {rvp:3.0f}%, {v:,}주)")
        for t, p, pv, dp, evp in sorted(near_pivots, key=lambda x: x[3], reverse=True):
            print(f"  · [돌파임박] {t:<5} ${p:7.2f} / 피벗 ${pv:7.2f} ({dp:+.2f}%) | 예상거래량 {evp:4.0f}%")

        time.sleep(interval_sec)


if __name__ == "__main__":
    run_monitor(interval_sec=60)
