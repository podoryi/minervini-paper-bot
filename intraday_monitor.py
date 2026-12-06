from v50_strategy_core import check_v51_sector_and_earnings_guard, get_v51_effective_slot_pct
from v50_strategy_core import determine_v50_spy_regime

# === [V3.1 CATALYST-ONLY FILTER & CLI] ===
V41_SEPA_RULES = {
    "stop_mult": 0.940,            # 초기 손절 -5.5% (1R)
    "be_trigger_mult": 1.100,      # 1R(+5.5%) 도달 시 본절 잠금 발동
    "be_lock_mult": 1.003,         # 본절 잠금 가격 (+0.3%, 왕복 수수료·슬리피지 보전)
    "t2r_mult": 1.110,             # 2R(+11.0%) 도달 시 50% 강세 분할 익절
    "eight_week_trig_mult": 1.150, # 진입 후 10거래일 내 +15.0% 급등 시 8주 보유 룰 발동
    "eight_week_trig_days": 10,
    "eight_week_min_days": 40,     # 최소 40거래일(8주) 추세 보유
    "climax_min_gain_pct": 20.0,   # +20% 이상 수익권에서 클라이맥스 매도 감시
    "trail_ma_days": 20,           # 20MA 종가 이탈 트레일링
    "max_hold_days": 65,           # 최대 보유 상한 65거래일
}


def v41_evaluate_sepa_exit(
    pos: dict,
    cur_price: float,
    day_high: float,
    day_low: float,
    day_open: float,
    cur_vol: float,
    avg_vol50: float,
    sma20: float,
    prev_close: float,
    hold_days: int,
    is_eod: bool = False,
) -> dict:
    """
    마크 미너비니 정통 SEPA 익절 판정기 (V4.1-SEPA):
      - 반환값: {"action": "HOLD" | "PARTIAL_2R" | "EXIT_ALL", "reason": str, "target_px": float}
    """
    entry_px = float(pos.get("entry_price") or pos.get("entry_px") or 0.0)
    if entry_px <= 0 or cur_price <= 0:
        return {"action": "HOLD", "reason": "", "target_px": 0.0}

    be_armed = bool(pos.get("be_armed", False))
    half_sold = bool(pos.get("half_sold", False))
    eight_week_hold = bool(pos.get("eight_week_hold", False))

    hi = max(float(day_high or cur_price), cur_price)
    lo = min(float(day_low or cur_price), cur_price)
    op = float(day_open or cur_price)

    # 1) 손절(-5.5%) 또는 1R(+5.5%) 달성 후 본절 잠금(+0.3%) 스톱 체크
    cur_stop = entry_px * (1.003 if be_armed else 0.940)
    if lo <= cur_stop or cur_price <= cur_stop:
        cause = "본절잠금(+0.3%)" if be_armed else "손절(-5.5%)"
        tags = (["2R익절"] if half_sold else []) + (["8주룰"] if eight_week_hold else []) + [cause]
        return {"action": "EXIT_ALL", "reason": "+".join(tags), "target_px": cur_stop}

    # 2) 1R(+5.5%) 도달 시 본절 잠금 활성화
    if not be_armed and hi >= entry_px * 1.100:
        pos["be_armed"] = True
        be_armed = True

    # 3) 미너비니 8주 보유 룰: 진입 10거래일 내 +15% 이상 급등 시 최소 40거래일 보유
    if not eight_week_hold and hold_days <= 10 and hi >= entry_px * 1.150:
        pos["eight_week_hold"] = True
        pos["be_armed"] = True
        eight_week_hold = True
        be_armed = True

    # 4) 2R(+11.0%) 강세 속 50% 분할 익절
    if not half_sold and hi >= entry_px * 1.110:
        pos["half_sold"] = True
        pos["be_armed"] = True
        return {"action": "PARTIAL_2R", "reason": "2R익절(+11.0% 절반청산+본절잠금)", "target_px": entry_px * 1.110}

    # 5) 클라이맥스(소진) 고점 매도: +20% 이상 수익권에서 거래량 폭발 급등 또는 대량거래 반전 음봉
    gain_pct = (cur_price - entry_px) / entry_px * 100.0
    day_chg_pct = ((cur_price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0
    vol_ratio = (cur_vol / avg_vol50) if avg_vol50 > 0 else 1.0
    rng = hi - lo
    close_pos = ((cur_price - lo) / rng) if rng > 0 else 0.5

    is_climax_blowoff = (gain_pct >= 20.0 and day_chg_pct >= 10.0 and vol_ratio >= 2.5)
    is_climax_reversal = (is_eod and gain_pct >= 20.0 and close_pos <= 0.25 and vol_ratio >= 2.0 and cur_price < op)
    if is_climax_blowoff or is_climax_reversal:
        cause = "클라이맥스(급등)" if is_climax_blowoff else "클라이맥스(반전)"
        tags = (["2R익절"] if half_sold else []) + (["8주룰"] if eight_week_hold else []) + [cause]
        return {"action": "EXIT_ALL", "reason": "+".join(tags), "target_px": cur_price}

    # 6) 장 마감(EOD) 20MA 종가 이탈 트레일링 (8주 보유 룰 발동 종목은 40거래일 이전 단기 흔들림 무시)
    if is_eod:
        can_trail_exit = (not eight_week_hold) or (hold_days >= 40)
        if can_trail_exit and (half_sold or hold_days >= 10) and sma20 > 0 and cur_price < sma20:
            tags = (["2R익절"] if half_sold else []) + (["8주룰"] if eight_week_hold else []) + ["20MA이탈"]
            return {"action": "EXIT_ALL", "reason": "+".join(tags), "target_px": cur_price}
        if hold_days >= 65:
            tags = (["2R익절"] if half_sold else []) + (["8주룰"] if eight_week_hold else []) + ["65일만기"]
            return {"action": "EXIT_ALL", "reason": "+".join(tags), "target_px": cur_price}

    return {"action": "HOLD", "reason": "", "target_px": 0.0}


def _v40_get_spy_regime(force_refresh: bool = False) -> dict:
    """
    SPY 일봉 기준 V4.1-SEPA 시장 레짐 판별:
      - STRONG_BULL (SPY > 20MA > 50MA): TIER_1 15%($202.50), TIER_2 7.5%($101.25), 20MA 트레일링 / 8주룰
      - NORMAL_BULL (SPY >= 20MA):       TIER_1 8%($108.00),  TIER_2 4%($54.00),   20MA 트레일링 / 8주룰
      - BEAR        (SPY < 20MA):        신규 진입 0건 전면 차단 (100% SGOV 방어)
    """
    import time as _tm
    cache = getattr(_v40_get_spy_regime, "_cache", None)
    now_ts = _tm.time()
    if not force_refresh and cache and (now_ts - cache["ts"] < 300):
        return cache["data"]

    default_res = {
        "regime": "BEAR",
        "label": "하락·약세장 (SPY < 20MA -> 100% SGOV 방어)",
        "spy_close": 0.0,
        "sma20": 0.0,
        "sma50": 0.0,
        "t1_pct": 0.08,
        "t2_pct": 0.04,
        "t1_mult": 1.0,
        "t2_mult": 0.5,
        "trail_ma_days": 20,
        "max_hold_days": 65,
        "be_trigger_mult": 1.100,
        "t2r_mult": 1.110,
    }
    try:
        import yfinance as _yf
        import pandas as _pd
        df = _yf.Ticker("SPY").history(period="4mo", interval="1d", auto_adjust=False)
        if df is not None and len(df) >= 50:
            if isinstance(df.columns, _pd.MultiIndex):
                df.columns = [c[0] for c in df.columns]
            closes = df["Close"].dropna().astype(float)
            s_close = float(closes.iloc[-1])
            s_20 = float(closes.rolling(20).mean().iloc[-1])
            s_50 = float(closes.rolling(50).mean().iloc[-1])
            s_20_prev3 = float(closes.rolling(20).mean().iloc[-4])
            s_slp = s_20 - s_20_prev3

            if s_close < s_20 or (s_close < s_50 and s_slp < 0):
                res = dict(default_res, spy_close=s_close, sma20=s_20, sma50=s_50)
            elif s_close > s_20 and s_20 > s_50:
                res = {
                    "regime": "STRONG_BULL",
                    "label": "강세장 정배열 (SPY > 20MA > 50MA -> 슬롯 14% + +10% 본절잠금 / TIER_1 +80% 피라미딩)",
                    "spy_close": s_close,
                    "sma20": s_20,
                    "sma50": s_50,
                    "t1_pct": 0.14,
                    "t2_pct": 0.14,
                    "t1_mult": 1.875,
                    "t2_mult": 0.9375,
                    "trail_ma_days": 20,
                    "max_hold_days": 65,
                    "be_trigger_mult": 1.100,
                    "t2r_mult": 1.110,
                }
            else:
                res = {
                    "regime": "NORMAL_BULL",
                    "label": "일반 상승장 (SPY >= 20MA -> 슬롯 11% + +10% 본절잠금 / TIER_1 +80% 피라미딩)",
                    "spy_close": s_close,
                    "sma20": s_20,
                    "sma50": s_50,
                    "t1_pct": 0.11,
                    "t2_pct": 0.11,
                    "t1_mult": 1.0,
                    "t2_mult": 0.5,
                    "trail_ma_days": 20,
                    "max_hold_days": 65,
                    "be_trigger_mult": 1.100,
                    "t2r_mult": 1.110,
                }
            _v40_get_spy_regime._cache = {"ts": now_ts, "data": res}
            return res
    except Exception:
        pass
    return default_res


def _v31_init_catalyst_filter():
    import builtins as _bi
    import json as _cj
    import os as _co
    import sys as _cs
    from datetime import datetime as _cdt, timedelta as _ctd, timezone as _ctz

    _bi.v40_get_spy_regime = _v40_get_spy_regime
    _bi.v41_get_spy_regime = _v40_get_spy_regime
    _bi.v41_evaluate_sepa_exit = v41_evaluate_sepa_exit
    _bi.V41_SEPA_RULES = V41_SEPA_RULES

    _KST = _ctz(_ctd(hours=9))
    _NOTES_PATH = _co.path.join("paper_logs", "catalyst_notes.json")

    def _load_notes() -> dict:
        if not _co.path.exists(_NOTES_PATH):
            return {}
        try:
            with open(_NOTES_PATH, "r", encoding="utf-8-sig") as _f:
                d = _cj.load(_f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_notes(notes: dict) -> None:
        _co.makedirs("paper_logs", exist_ok=True)
        with open(_NOTES_PATH, "w", encoding="utf-8") as _f:
            _cj.dump(notes, _f, ensure_ascii=False, indent=2)

    argv = _cs.argv[1:]
    if "--catalyst" in argv or "--clear-catalyst" in argv or "--ban-catalyst" in argv or "--list-catalysts" in argv:
        notes = _load_notes()
        if "--catalyst" in argv:
            i = argv.index("--catalyst")
            if i + 2 >= len(argv):
                print('사용법: python intraday_monitor.py --catalyst TICKER "수동 확정 호재 사유"')
                _cs.exit(1)
            tkr = argv[i + 1].strip().upper()
            reason = argv[i + 2].strip()
            notes[tkr] = {"catalyst": reason, "ban": False, "updated_kst": _cdt.now(_KST).strftime("%Y-%m-%d %H:%M:%S")}
            _save_notes(notes)
            print(f"[수동 Tier1 고정 완료] {tkr} -> {reason}")
        elif "--ban-catalyst" in argv:
            i = argv.index("--ban-catalyst")
            if i + 1 >= len(argv):
                print("사용법: python intraday_monitor.py --ban-catalyst TICKER")
                _cs.exit(1)
            tkr = argv[i + 1].strip().upper()
            notes[tkr] = {"catalyst": "수동 차단", "ban": True, "updated_kst": _cdt.now(_KST).strftime("%Y-%m-%d %H:%M:%S")}
            _save_notes(notes)
            print(f"[수동 차단 등록 완료] {tkr}")
        elif "--clear-catalyst" in argv:
            i = argv.index("--clear-catalyst")
            if i + 1 >= len(argv):
                print("사용법: python intraday_monitor.py --clear-catalyst TICKER")
                _cs.exit(1)
            tkr = argv[i + 1].strip().upper()
            notes.pop(tkr, None)
            _save_notes(notes)
            print(f"[수동 설정 해제 완료] {tkr} (자동 재료 강도 평가로 복귀)")

        reg = _v40_get_spy_regime(force_refresh=True)
        t1_usd = round(1350.0 * reg["t1_pct"], 2)
        t2_usd = round(1350.0 * reg["t2_pct"], 2)

        import catalyst_scorer as _csc
        scores = _csc.evaluate_all_candidates(use_live_yf=True, force_refresh=True)
        t1_list = sorted([v for v in scores.values() if v.get("tier") == "TIER_1"], key=lambda x: -x["score"])
        t2_list = sorted([v for v in scores.values() if v.get("tier") == "TIER_2"], key=lambda x: -x["score"])

        print(f"\n=== [V4.1-SEPA 시장 레짐: {reg['label']}] ===")
        if reg["spy_close"] > 0:
            print(f"    SPY: ${reg['spy_close']:.2f} | 20MA: ${reg['sma20']:.2f} | 50MA: ${reg['sma50']:.2f}")
        print("    SEPA 익절: 손절 -5.5% | 1R(+5.5%) 본절잠금(+0.3%) | 2R(+11.0%) 절반익절 | 8주룰(10일내+15%->40일) | 클라이맥스(+20%+) | 20MA 트레일링")
        print(f"=== [V4.1-SEPA 감시 목록: TIER_1(${t1_usd:.2f}, {reg['t1_pct']*100:.1f}%) + TIER_2(${t2_usd:.2f}, {reg['t2_pct']*100:.1f}%)] ===")
        for r in t1_list:
            print(f" - [TIER_1 | ${t1_usd:>6.2f}] {r['ticker']:<6} | {r['summary']}")
        for r in t2_list:
            print(f" - [TIER_2 | ${t2_usd:>6.2f}] {r['ticker']:<6} | {r['summary']}")
        if not t1_list and not t2_list:
            print(" - 감시 통과 종목 없음 (NOISE/피인수 전량 차단)")
        _cs.exit(0)

    _orig_json_load = _cj.load
    _announced = {"done": False}
    _in_eval = {"active": False}

    def _apply_v41_item_params(item: dict, mult: float, tier_tag: str, reg: dict) -> None:
        item["slot_scale"] = mult
        item["catalyst_tier"] = tier_tag
        item["market_regime"] = reg["regime"]
        item["trail_ma_days"] = 20
        item["max_hold_days"] = 65
        item["be_trigger_mult"] = 1.100
        item["t2r_mult"] = 1.110
        item["eight_week_rule"] = True
        item["climax_exit_rule"] = True
        if abs(mult - 1.0) > 1e-6:
            for k in list(item.keys()):
                lk = k.lower()
                v = item.get(k)
                if isinstance(v, (int, float)) and v > 0:
                    if any(tok in lk for tok in ("share", "qty", "alloc", "budget", "slot_usd", "order_usd", "invest", "size_usd")):
                        item[k] = round(float(v) * mult, 4)

    def _filtered_json_load(fp, *args, **kwargs):
        data = _orig_json_load(fp, *args, **kwargs)
        fname = str(getattr(fp, "name", "") or "").replace("\\", "/")
        if not fname.endswith("active_watchlist.json") or _in_eval["active"]:
            return data

        _in_eval["active"] = True
        try:
            import catalyst_scorer as _csc
            scores = _csc.evaluate_all_candidates(use_live_yf=True, force_refresh=False)
        except Exception:
            scores = {}
        finally:
            _in_eval["active"] = False

        if not scores:
            return data

        reg = _v40_get_spy_regime(force_refresh=False)
        t1_usd = round(1350.0 * reg["t1_pct"], 2)
        t2_usd = round(1350.0 * reg["t2_pct"], 2)

        total_cnt = 0
        t1_tickers = []
        t2_tickers = []
        if isinstance(data, list):
            total_cnt = len(data)
            filtered = []
            for item in data:
                if isinstance(item, dict):
                    t = str(item.get("ticker", item.get("symbol", ""))).upper()
                    sc = scores.get(t, {})
                    tier = sc.get("tier")
                    if tier == "TIER_1":
                        _apply_v41_item_params(item, reg["t1_mult"], "TIER_1", reg)
                        item["catalyst_headline"] = f"[TIER_1 ${t1_usd:.0f}|SEPA-2R/8W/20MA] {_enrich_v51_summary_sector(locals().get('t') or locals().get('ticker') or locals().get('sym', ''), sc.get('summary', ''))} | {sc.get('headline', '')}"
                        filtered.append(item)
                        t1_tickers.append(t)
                    elif tier == "TIER_2":
                        _apply_v41_item_params(item, reg["t2_mult"], "TIER_2", reg)
                        item["catalyst_headline"] = f"[TIER_2 ${t2_usd:.0f}|SEPA-2R/8W/20MA] {_enrich_v51_summary_sector(locals().get('t') or locals().get('ticker') or locals().get('sym', ''), sc.get('summary', ''))} | {sc.get('headline', '')}"
                        filtered.append(item)
                        t2_tickers.append(t)
            data = filtered

        if not _announced["done"]:
            _announced["done"] = True
            skipped_cnt = max(0, total_cnt - len(t1_tickers) - len(t2_tickers))
            print(f"[V4.1-SEPA 레짐 판정] {reg['label']}")
            print("[V4.1-SEPA 익절 규칙] 손절 -5.5% | 1R(+5.5%) 본절잠금(+0.3%) | 2R(+11.0%) 절반익절 | 8주룰(40일) | 클라이맥스 매도 | 20MA 트레일링")
            print(
                f"[V4.1-SEPA 차등 감시] 전체 {total_cnt}종목 중 TIER_1(${t1_usd:.2f}) {len(t1_tickers)}종목 + "
                f"TIER_2(${t2_usd:.2f}) {len(t2_tickers)}종목 감시 (NOISE/피인수 {skipped_cnt}종목 차단)"
            )
            for t in t1_tickers:
                sc = scores.get(t, {})
                print(f"   * [TIER_1 | ${t1_usd:>6.2f}] {t:<6} | {_enrich_v51_summary_sector(locals().get('t') or locals().get('ticker') or locals().get('sym', ''), sc.get('summary', ''))}")
            for t in t2_tickers:
                sc = scores.get(t, {})
                print(f"   * [TIER_2 | ${t2_usd:>6.2f}] {t:<6} | {_enrich_v51_summary_sector(locals().get('t') or locals().get('ticker') or locals().get('sym', ''), sc.get('summary', ''))}")
        return data

    _cj.load = _filtered_json_load

_v31_init_catalyst_filter()
# === [END V3.1 CATALYST-ONLY FILTER] ===

# === [V3.2 TIME-ADJUSTED RVOL +40% & MAX CHASE +2.5% GUARD] ===
V32_MIN_TIME_ADJ_RVOL = 1.40   # 시간대 환산 거래량 +40% 이상 필수
V32_MAX_PIVOT_CHASE_PCT = 2.50 # 피벗 대비 +2.5% 초과 추격 매수 금지


def _v32_ny_now():
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    try:
        from zoneinfo import ZoneInfo as _ZI
        return _dt.now(_ZI("America/New_York"))
    except Exception:
        # Windows tzdata 미설치 시 미국 동부 표준시/서머타임 자동 계산 폴백
        utc_now = _dt.now(_tz.utc)
        yr = utc_now.year
        # 3월 둘째 일요일 07:00 UTC ~ 11월 첫째 일요일 06:00 UTC
        mar1 = _dt(yr, 3, 1, tzinfo=_tz.utc)
        dst_start = mar1 + _td(days=(6 - mar1.weekday()) % 7 + 7, hours=7)
        nov1 = _dt(yr, 11, 1, tzinfo=_tz.utc)
        dst_end = nov1 + _td(days=(6 - nov1.weekday()) % 7, hours=6)
        offset = -4 if (dst_start <= utc_now < dst_end) else -5
        return utc_now.astimezone(_tz(_td(hours=offset)))


def v32_calc_time_adjusted_rvol(cur_vol: float, avg_vol_50d: float, now_ny=None) -> tuple[float, float]:
    """
    정규장(09:30~16:00 NY, 390분) 경과 비율로 보정한 시간대 환산 RVOL 계산.
    반환값: (time_adjusted_rvol, elapsed_pct_of_day)
    """
    if not avg_vol_50d or avg_vol_50d <= 0 or not cur_vol or cur_vol <= 0:
        return 0.0, 0.0
    if now_ny is None:
        now_ny = _v32_ny_now()
    open_ny = now_ny.replace(hour=9, minute=30, second=0, microsecond=0)
    close_ny = now_ny.replace(hour=16, minute=0, second=0, microsecond=0)
    if now_ny <= open_ny:
        elapsed_min = 15.0
    elif now_ny >= close_ny:
        elapsed_min = 390.0
    else:
        elapsed_min = max(15.0, (now_ny - open_ny).total_seconds() / 60.0)
    time_frac = min(elapsed_min / 390.0, 1.0)
    expected_vol = float(avg_vol_50d) * time_frac
    if expected_vol <= 0:
        return 0.0, time_frac * 100.0
    return float(cur_vol) / expected_vol, time_frac * 100.0


def v32_evaluate_breakout_gate(
    ticker: str,
    price: float,
    pivot: float,
    cur_vol: float = 0.0,
    avg_vol_50d: float = 0.0,
    precomputed_rvol: float = 0.0,
    now_ny=None,
) -> tuple[bool, str, str]:
    try:
        from earnings_guard import is_earnings_blackout
        _eb_blk, _eb_rsn = is_earnings_blackout(ticker, window_days=2)
        if _eb_blk:
            print(f'[BLOCK_EARNINGS_GATE] {ticker}: {_eb_rsn}')
            return False, f'BLOCK_EARNINGS: {_eb_rsn}'
    except Exception:
        pass
    """
    돌파 진입 품질 최종 판정:
      1) 피벗 대비 +2.5% 초과 추격 금지
      2) 시간대 환산 거래량 +40% (1.40x) 이상 필수
    """
    tkr = str(ticker or "").upper().strip()
    px = float(price or 0.0)
    piv = float(pivot or 0.0)
    if piv > 0 and px > 0:
        ext_pct = (px - piv) / piv * 100.0
        max_px = piv * (1.0 + V32_MAX_PIVOT_CHASE_PCT / 100.0)
        if ext_pct > V32_MAX_PIVOT_CHASE_PCT + 1e-9:
            return (
                False,
                "BLOCKED_CHASE_OVER_2.5PCT",
                f"{tkr} 추격금지 차단: 현재가 ${px:.2f} (피벗 ${piv:.2f} 대비 +{ext_pct:.2f}% > 상한 +2.50% [${max_px:.2f}])",
            )
        _v51_sig_ok, _v51_sig_msg = _check_v51_intraday_guard(ticker, locals().get('broker'), locals().get('engine'), locals().get('state'))
        if not _v51_sig_ok and 'block_reason' in locals() and not locals()['block_reason']:
            block_reason = f'섹터/어닝차단:{_v51_sig_msg}'
    else:
        ext_pct = 0.0

    if cur_vol > 0 and avg_vol_50d > 0:
        t_rvol, el_pct = v32_calc_time_adjusted_rvol(cur_vol, avg_vol_50d, now_ny=now_ny)
    else:
        t_rvol = float(precomputed_rvol or 0.0)
        el_pct = 100.0

    if t_rvol > 0 and t_rvol < V32_MIN_TIME_ADJ_RVOL - 1e-9:
        rvol_pct = (t_rvol - 1.0) * 100.0
        return (
            False,
            "BLOCKED_LOW_RVOL_40PCT",
            f"{tkr} 거래량미달 차단: 시간대환산 RVOL {t_rvol:.2f}x ({rvol_pct:+.1f}%, 장경과 {el_pct:.0f}%) < 기준 1.40x (+40.0%)",
        )

    rvol_pct = (t_rvol - 1.0) * 100.0 if t_rvol > 0 else 0.0
    return (
        True,
        "ALLOWED_V32_QUALITY",
        f"{tkr} 품질통과: 피벗대비 +{ext_pct:.2f}% (<=+2.5%) | 시간대환산 RVOL {t_rvol:.2f}x ({rvol_pct:+.1f}% >= +40%)",
    )


def _v32_install_audit_hook():
    import csv as _vcsv
    _orig_dict_writer = _vcsv.DictWriter

    class _V32GuardedDictWriter(_orig_dict_writer):
        def writerow(self, rowdict):
            if isinstance(rowdict, dict) and str(rowdict.get("signal_type", "")) == "ENGINE_A_BREAKOUT":
                try:
                    tkr = rowdict.get("ticker", "")
                    px = float(rowdict.get("price") or rowdict.get("close") or 0.0)
                    piv = float(rowdict.get("pivot_price") or rowdict.get("pivot") or 0.0)
                    rvol_val = float(rowdict.get("rvol") or rowdict.get("volume_ratio") or 0.0)
                    ok, code, msg = v32_evaluate_breakout_gate(tkr, px, piv, precomputed_rvol=rvol_val)
                    if not ok and str(rowdict.get("audit_status", "")).startswith("ALLOWED"):
                        rowdict["audit_status"] = code
                        prev_tag = str(rowdict.get("gate_tag", "") or "")
                        rowdict["gate_tag"] = f"{prev_tag}[{code}]".strip()
                        print(f"[V3.2 진입 품질 필터 차단] {msg}")
                except Exception:
                    pass
            return super().writerow(rowdict)

    _vcsv.DictWriter = _V32GuardedDictWriter


_v32_install_audit_hook()
# === [END V3.2 RVOL & CHASE GUARD] ===

import glob
import json
import math
import os
import subprocess
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from brokers.kiwoom_client import KiwoomUSClient

# --- [PATCH] SPY 20일 이동평균선(SMA20) 필터 상태 ---
# === V3_STRATEGY_AUDIT_PATCH_START ===
import builtins as _v3_builtins
import csv as _v3_csv
import os as _v3_os
import re as _v3_re
import time as _v3_time
from datetime import datetime as _v3_dt, timezone as _v3_tz, timedelta as _v3_td


import re as _v51_re
from v50_strategy_core import (
    check_v51_sector_and_earnings_guard as _v51_entry_guard,
    get_ticker_sector_and_earnings_days as _v51_get_meta,
    get_v51_effective_slot_pct as _v51_slot_pct,
)

def _enrich_v51_summary_sector(ticker: str, summary: str) -> str:
    if not summary:
        return summary
    sec, d_earn = _v51_get_meta(ticker)
    out = str(summary)
    if sec and sec != "Unknown":
        out = _v51_re.sub(r"섹터\s*:\s*(Unknown|None|N/A|기타)", f"섹터:{sec}", out)
    if d_earn is not None and 0 <= d_earn <= 3 and "어닝차단" not in out:
        out += f" [어닝차단:D-{d_earn}]"
    return out

def _collect_v51_held_tickers(*objs) -> list[str]:
    held = []
    for obj in objs:
        if obj is None:
            continue
        if isinstance(obj, dict):
            held.extend(list(obj.keys()))
            continue
        for attr in ("holdings", "positions"):
            mapping = getattr(obj, attr, None)
            if isinstance(mapping, dict):
                held.extend(list(mapping.keys()))
    return list(dict.fromkeys(str(t).upper().strip() for t in held if t and str(t).upper().strip() != "SGOV"))

def _check_v51_intraday_guard(ticker: str, *state_objs) -> tuple[bool, str]:
    tkr = str(ticker).upper().strip()
    if tkr in ("SGOV", "SPY"):
        return (True, "OK")
    held = _collect_v51_held_tickers(*state_objs)
    return _v51_entry_guard(tkr, held)


_v3_orig_print = _v3_builtins.print
_V3_KST = _v3_tz(_v3_td(hours=9))
_V3_AUDIT_PATH = _v3_os.path.join("paper_logs", "signals_audit.csv")
_V3_AUDIT_HEADERS = [
    "timestamp_kst", "date_kst", "signal_type", "ticker", "audit_status",
    "gate_tag", "price", "pivot", "gap_pct", "rvol",
    "spy_close", "spy_sma5", "spy_sma20", "spy_sma20_slope3d",
    "spy_sma50", "spy_rsi2", "splg_close", "raw_message"
]
_V3_LOGGED_KEYS = set()
_V3_GATE_STATE = {
    "last_ts": 0.0,
    "allow_engine_a": False,
    "gate_status": "INIT",
    "gate_tag": "[게이트확인중]",
    "spy_close": 0.0,
    "spy_prev": 0.0,
    "spy_sma5": 0.0,
    "spy_sma20": 0.0,
    "spy_sma20_slope3d": 0.0,
    "spy_sma50": 0.0,
    "spy_rsi2": 50.0,
    "splg_close": 0.0,
}

_V3_NON_TICKERS = {
    "SPY", "QQQ", "IWM", "DIA", "VIX", "SMA", "EMA", "RSI", "RVOL", "VCP",
    "PEAD", "BULL", "BEAR", "ALLOW", "BLOCK", "WARN", "KST", "EST", "EDT",
    "USD", "KRW", "ETF", "MA", "RS", "EPS", "API", "CSV", "JSON", "OK",
    "ERR", "INFO", "ATR", "HIGH", "LOW", "OPEN", "CLOSE", "VOL", "BUY",
    "SELL", "HOLD", "STOP", "TP", "BE", "SPLG", "SGOV", "INIT", "ALERT"
}

def _v3_load_existing_audit_keys():
    if not _v3_os.path.exists(_V3_AUDIT_PATH):
        return
    try:
        with open(_V3_AUDIT_PATH, "r", encoding="utf-8-sig", newline="") as _f:
            _rd = _v3_csv.DictReader(_f)
            for _row in _rd:
                _k = (
                    _row.get("date_kst", ""),
                    _row.get("signal_type", ""),
                    _row.get("ticker", ""),
                    _row.get("audit_status", ""),
                )
                _V3_LOGGED_KEYS.add(_k)
    except Exception:
        pass

def _v3_append_audit(signal_type, ticker, audit_status, gate_tag, price="", pivot="", gap_pct="", rvol="", raw_msg=""):
    # [V3.2.1 IGNORE WATCHLIST CARD PRINT]
    if '주($' in str(raw_msg) and '피벗 $' in str(raw_msg):
        return
    try:
        _now = _v3_dt.now(_V3_KST)
        _date_str = _now.strftime("%Y-%m-%d")
        _ts_str = _now.strftime("%Y-%m-%d %H:%M:%S")
        _dedup_key = (_date_str, str(signal_type), str(ticker), str(audit_status))
        if _dedup_key in _V3_LOGGED_KEYS:
            return
        _V3_LOGGED_KEYS.add(_dedup_key)

        _v3_os.makedirs(_v3_os.path.dirname(_V3_AUDIT_PATH), exist_ok=True)
        _file_exists = _v3_os.path.exists(_V3_AUDIT_PATH) and _v3_os.path.getsize(_V3_AUDIT_PATH) > 0
        _st = _V3_GATE_STATE
        with open(_V3_AUDIT_PATH, "a", encoding="utf-8-sig", newline="") as _f:
            _wr = _v3_csv.writer(_f)
            if not _file_exists:
                _wr.writerow(_V3_AUDIT_HEADERS)
            _wr.writerow([
                _ts_str,
                _date_str,
                signal_type,
                ticker,
                audit_status,
                gate_tag,
                price,
                pivot,
                gap_pct,
                rvol,
                f"{_st['spy_close']:.2f}" if _st["spy_close"] else "",
                f"{_st['spy_sma5']:.2f}" if _st["spy_sma5"] else "",
                f"{_st['spy_sma20']:.2f}" if _st["spy_sma20"] else "",
                f"{_st['spy_sma20_slope3d']:+.2f}" if _st["spy_sma20"] else "",
                f"{_st['spy_sma50']:.2f}" if _st["spy_sma50"] else "",
                f"{_st['spy_rsi2']:.2f}" if _st["spy_close"] else "",
                f"{_st['splg_close']:.2f}" if _st["splg_close"] else "",
                str(raw_msg).replace("\n", " ").strip()[:300],
            ])
    except Exception:
        pass

def _v3_refresh_market_gate(force=False):
    _now_ts = _v3_time.time()
    if not force and (_now_ts - _V3_GATE_STATE["last_ts"]) < 600:
        return _V3_GATE_STATE
    try:
        import yfinance as _v3_yf
        _spy_df = _v3_yf.download("SPY", period="6mo", interval="1d", progress=False, auto_adjust=False)
        if _spy_df is None or _spy_df.empty or len(_spy_df) < 50:
            return _V3_GATE_STATE
        _close_s = _spy_df["Close"]
        if hasattr(_close_s, "columns"):
            _close_s = _close_s.iloc[:, 0]
        _close_s = _close_s.dropna()

        _c1 = float(_close_s.iloc[-1])
        _c0 = float(_close_s.iloc[-2])
        _sma5 = float(_close_s.tail(5).mean())
        _sma20 = float(_close_s.tail(20).mean())
        _sma20_prev3 = float(_close_s.iloc[-23:-3].mean()) if len(_close_s) >= 23 else _sma20
        _slope20 = _sma20 - _sma20_prev3
        _sma50 = float(_close_s.tail(50).mean())

        _delta = _close_s.diff()
        _gain = _delta.clip(lower=0).ewm(alpha=1.0 / 2.0, adjust=False).mean()
        _loss = (-_delta.clip(upper=0)).ewm(alpha=1.0 / 2.0, adjust=False).mean()
        _rs = _gain.iloc[-1] / _loss.iloc[-1] if float(_loss.iloc[-1]) != 0 else 100.0
        _rsi2 = float(100.0 - (100.0 / (1.0 + _rs)))

        _splg_px = round(_c1 / 8.5, 2)
        try:
            _splg_df = _v3_yf.download("SPYM", period="5d", interval="1d", progress=False, auto_adjust=False)
            if _splg_df is not None and not _splg_df.empty:
                _sc = _splg_df["Close"]
                if hasattr(_sc, "columns"):
                    _sc = _sc.iloc[:, 0]
                if not _sc.dropna().empty:
                    _splg_px = float(_sc.dropna().iloc[-1])
        except Exception:
            pass

        _ok20 = _c1 >= _sma20
        _ok50 = _c1 >= _sma50
        _ok_slp = _slope20 > 0.0
        _allow_a = _ok20 and (_ok50 or _ok_slp)

        if _allow_a:
            _g_status = "ALLOW"
            _g_tag = "[정상가동:SPY이중게이트통과]"
        elif _ok20:
            _g_status = "BLOCK_FAKE_BOUNCE"
            _g_tag = "[가짜반등차단:50MA하회·20MA하락]"
        else:
            _g_status = "BLOCK_BEAR_20MA"
            _g_tag = "[지수약세차단:SPY20MA이탈-관망권장]"

        _V3_GATE_STATE.update({
            "last_ts": _now_ts,
            "allow_engine_a": _allow_a,
            "gate_status": _g_status,
            "gate_tag": _g_tag,
            "spy_close": _c1,
            "spy_prev": _c0,
            "spy_sma5": _sma5,
            "regime": determine_v50_spy_regime(_c1, _sma20, _sma50, _slope20),
            "spy_sma20": _sma20,
            "spy_sma20_slope3d": _slope20,
            "spy_sma50": _sma50,
            "spy_rsi2": _rsi2,
            "splg_close": _splg_px,
        })

        if force:
            _slp_arr = "↑" if _slope20 > 0 else "↓"
            _v3_orig_print("\n=== [V3.0 마켓 게이트 & Engine B(SPLG) 실시간 상태 점검] ===")
            _v3_orig_print(
                f"SPY: ${_c1:.2f} | 5MA: ${_sma5:.2f} | 20MA: ${_sma20:.2f}({_slp_arr}{_slope20:+.2f}) | "
                f"50MA: ${_sma50:.2f} | RSI(2): {_rsi2:.2f}"
            )
            _v3_orig_print(f" -> Engine A (개별주 VCP 돌파): {_g_status} {_g_tag}")
            _v3_append_audit(
                "MARKET_GATE_SNAPSHOT", "SPY", _g_status, _g_tag,
                price=f"{_c1:.2f}", raw_msg=f"SPY={_c1:.2f}, 20MA={_sma20:.2f}, 50MA={_sma50:.2f}, RSI2={_rsi2:.2f}"
            )

            if not _ok20 and _rsi2 < 10.0 and _c1 < _c0:
                _splg_str = f"${_splg_px:.2f} (약 {max(1, round(337.5 / _splg_px))}주)" if _splg_px > 0 else "~$337.50 (25%)"
                _eb_msg = (
                    f"[Engine B 반등신호] SPY 20MA(${_sma20:.2f}) 하회 + RSI(2)={_rsi2:.2f} (<10) 과매도! "
                    f"장마감(05:50 KST) 기준 SPLG {_splg_str} 진입 검토 | 청산: SPY 5MA(${_sma5:.2f}) 회복 / 손절 -2.5% / 최대 5일"
                )
                _v3_orig_print(f" -> { _eb_msg }")
                _v3_append_audit(
                    "ENGINE_B_SPLG_RSI2", "SPLG", "ALERT_SPLG_ENTRY", "[EngineB:과매도반등조건충족]",
                    price=f"{_splg_px:.2f}" if _splg_px > 0 else "", raw_msg=_eb_msg
                )
            elif not _ok20:
                _v3_orig_print(
                    f" -> Engine B (SPLG 반등 대기): SPY 20MA 하회 중 | 현재 RSI(2)={_rsi2:.2f} (10.0 미만 및 음봉 시 알림 발송)"
                )
            else:
                _v3_orig_print(" -> Engine B (SPLG 반등 비활성): SPY 20MA 상회 구간 (Engine A 전담)")
    except Exception as _e:
        if force:
            _v3_orig_print(f"[V3.0 게이트 조회 경고] {_e}")
    return _V3_GATE_STATE

def _v3_extract_fields(msg):
    _tkr = "UNKNOWN"
    for _m in _v3_re.finditer(r"\b([A-Z]{1,5})\b", msg):
        _cand = _m.group(1)
        if _cand not in _V3_NON_TICKERS:
            _tkr = _cand
            break
    _px_m = _v3_re.search(r"(?:현재가|가격|price|px|체결가)?\s*[:=]?\s*\$([0-9]+(?:\.[0-9]+)?)", msg, _v3_re.I)
    _pv_m = _v3_re.search(r"(?:피벗|pivot|돌파가)\s*[:=]?\s*\$?([0-9]+(?:\.[0-9]+)?)", msg, _v3_re.I)
    _gp_m = _v3_re.search(r"([+-]?[0-9]+(?:\.[0-9]+)?)\s*%", msg)
    _rv_m = _v3_re.search(r"(?:RVOL|거래량배수|거래량)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)", msg, _v3_re.I)
    return (
        _tkr,
        _px_m.group(1) if _px_m else "",
        _pv_m.group(1) if _pv_m else "",
        _gp_m.group(1) if _gp_m else "",
        _rv_m.group(1) if _rv_m else "",
    )

def _v3_print(*args, **kwargs):
    _sep = kwargs.get("sep", " ")
    _msg = _sep.join(str(_a) for _a in args)

    import re as _v3_re_mod
    # 자기 자신의 V3 요약 출력 및 정보성 카드·헤더 줄은 패스스루
    _stripped = _msg.lstrip()
    if (
        "[V3.0" in _msg
        or "[Engine B" in _msg
        or "signals_audit.csv" in _msg
        or "[INIT]" in _msg
        or "[어닝제외]" in _msg
        or _stripped.startswith(("=== 감시종목", "요약:", "촉매:", "주문사이징", "펀더멘털", "촉매헤드라인:"))
        or _v3_re_mod.match(r"^\[\d{2}\]\s+[A-Z]", _stripped)
        or _v3_re_mod.match(r"^\[\d{2}:\d{2}:\d{2}\s+KST\s*\|", _stripped)
    ):
        _v3_orig_print(*args, **kwargs)
        return

    _is_signal = any(
        _kw in _msg
        for _kw in ("★ [진입 신호 카드]", "★ [진입가능]", "☆ [거래대기]", "· [돌파임박]", "BREAKOUT", "PIVOT")
    )
    if _is_signal:
        _st = _v3_refresh_market_gate(force=False)
        # 기존 1차 패치 단일 게이트 태그가 있다면 V3 이중 게이트 태그로 정규화
        _clean_msg = _msg.replace("[지수약세:SPY20MA이탈-관망권장]", "").strip()

        _now_kst = _v3_dt.now(_V3_KST)
        _is_first_15m = (_now_kst.hour == 23 and 30 <= _now_kst.minute < 45)
        _extra_tags = [_st["gate_tag"]]

        if not _st["allow_engine_a"]:
            _a_status = f"BLOCKED_{_st['gate_status']}"
        elif _is_first_15m:
            _a_status = "WARN_FIRST_15M"
            _extra_tags.append("[장초반15분관찰]")
        else:
            _a_status = "ALLOWED"

        _tkr, _px, _pv, _gp, _rv = _v3_extract_fields(_clean_msg)
        _BAD_TKRS = {"UNKNOWN", "SEPA", "TIER", "RSI", "VCP", "FDA", "SPY", "EMA", "SMA", "MA", "KST", "ET", "BEAR", "BULL", "CAUTION", "NOISE"}
        if not _tkr or _tkr in _BAD_TKRS or not _v3_re_mod.fullmatch(r"[A-Z]{1,5}(?:-[A-Z])?", _tkr):
            _v3_orig_print(*args, **kwargs)
            return
        _final_msg = f"{_clean_msg} {' '.join(_extra_tags)}"
        _v3_append_audit(
            "ENGINE_A_BREAKOUT", _tkr, _a_status, " ".join(_extra_tags),
            price=_px, pivot=_pv, gap_pct=_gp, rvol=_rv, raw_msg=_final_msg
        )
        _v3_orig_print(_final_msg, **{k: v for k, v in kwargs.items() if k != "sep"})
        return

    _v3_orig_print(*args, **kwargs)

_v3_load_existing_audit_keys()
_v3_builtins.print = _v3_print
_v3_refresh_market_gate(force=True)
# === V3_STRATEGY_AUDIT_PATCH_END ===
_SPY_20MA_WARN_TAG = ''

def _init_spy_20ma_filter() -> str:
    global _SPY_20MA_WARN_TAG
    try:
        import yfinance as _yf
        _hist = _yf.Ticker('SPY').history(period='3mo', interval='1d')
        if _hist is None or _hist.empty or 'Close' not in _hist.columns:
            _hist = _yf.download('SPY', period='3mo', interval='1d', progress=False)
        _closes = _hist['Close'].dropna()
        if hasattr(_closes, 'columns'):
            _closes = _closes.iloc[:, 0].dropna()
        if len(_closes) >= 20:
            _last_c = float(_closes.iloc[-1])
            _sma20 = float(_closes.tail(20).mean())
            if _last_c < _sma20:
                _SPY_20MA_WARN_TAG = ' [지수약세:SPY20MA이탈-관망권장]'
                print(f'[지수필터] SPY ${_last_c:.2f} < 20MA ${_sma20:.2f} -> 약세 구간 경고 태그 활성화')
            else:
                _SPY_20MA_WARN_TAG = ''
                print(f'[지수필터] SPY ${_last_c:.2f} >= 20MA ${_sma20:.2f} -> 단기 추세 양호 (정상)')
        else:
            print('[지수필터] SPY 20일선 계산 데이터 부족 -> 경고 태그 미적용')
    except Exception as _e:
        _SPY_20MA_WARN_TAG = ''
        print(f'[지수필터] SPY 조회 예외 발생({_e}) -> 기본 모드로 계속 진행')
    return _SPY_20MA_WARN_TAG


US_TZ = ZoneInfo("America/New_York")
KST_TZ = ZoneInfo("Asia/Seoul")
ALERT_LOG_PATH = "paper_logs/intraday_breakouts.txt"
VOL_MULTIPLIER_REQ = 1.50  # 진입 기준: 50일 평균 거래량 대비 150% 이상
ALLOC_PCT = 0.11           # 기본 상승장(NormalBull) 슬롯 비중 11%
STOP_LOSS_PCT = 0.060      # V5.3_G-14_50MA_COMP_H08_P80 고정 손절 -6.0%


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
    """paper_logs 내 계좌 JSON에서 현금 + 보유종목(SGOV 포함) 총 평가자산을 계산해 반환"""
    equity = default_equity
    for p in sorted(glob.glob("paper_logs/*.json")):
        if "watchlist" in p or "breakout" in p or "regime" in p:
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in ("equity", "total_equity", "account_value", "nav"):
                    if k in data and isinstance(data[k], (int, float)) and data[k] > 0:
                        return float(data[k])
                if "cash" in data and isinstance(data["cash"], (int, float)):
                    tot = float(data["cash"])
                    holdings = data.get("holdings") or {}
                    last_px = data.get("last_prices") or {}
                    if isinstance(holdings, dict):
                        for tkr, info in holdings.items():
                            if isinstance(info, dict):
                                sh = float(info.get("shares") or 0.0)
                                px = float(last_px.get(tkr) or info.get("avg_price") or 0.0)
                                tot += sh * px
                    if tot > 0:
                        return round(tot, 2)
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
        pct = {"BULL": 0.14, "CAUTION": 0.11, "BEAR": 0.00}.get(regime, 0.00)

    globals()["ALLOC_PCT"] = pct
    return regime, pct


def _get_v41_slot_pct(meta: dict | None, regime: str, fallback_pct: float | None = None) -> tuple[str, float]:
    """V4.1-SEPA 촉매 등급(TIER_1 / TIER_2) 및 레짐별 차등 슬롯 비중 반환"""
    m = meta if isinstance(meta, dict) else {}
    tier = str(m.get("catalyst_tier") or "").upper().strip()
    if not tier:
        blob = f"{m.get('catalyst_eval_summary', '')} {m.get('catalyst_headline', '')}".upper()
        if "TIER_2" in blob:
            tier = "TIER_2"
        elif "NOISE" in blob:
            tier = "NOISE"
        else:
            tier = "TIER_1"

    reg_u = str(regime).upper()
    if tier == "NOISE" or reg_u == "BEAR":
        return tier, 0.0
    slot_pct = 0.14 if reg_u == "BULL" else 0.11
    return tier, slot_pct


def calc_position_sizing(
    price: float,
    equity: float,
    suggested_stop: float | None = None,
    alloc_pct: float | None = None,
) -> tuple[float, float, float]:
    """레짐 연동 비중 기준 (소수점 4자리 매수주수, 실투자금, VCP suggested_stop 또는 -5.5%(1R) 손절가) 반환"""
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
    reg_u = str(regime).upper()
    active_pct = 0.14 if reg_u == "BULL" else (0.11 if reg_u == "CAUTION" else 0.00)
    slot_usd = equity * active_pct
    pyr_usd = slot_usd * 0.80
    print(
        f"\n=== 감시종목 {len(items)}개 펀더멘털 & 촉매 카드 "
        f"(계좌 ${equity:,.2f} | 레짐 {regime} | V5.3_G 슬롯 {active_pct*100:.0f}%=${slot_usd:,.2f} · TIER_1 +10%시 +${pyr_usd:,.2f} | 소수점 4자리) ===\n"
    )
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        ticker = item.get("ticker", "-")
        pivot = float(item.get("pivot_price") or 0.0)
        raw_stop = item.get("suggested_stop") or item.get("stop_price")
        _, item_pct = _get_v41_slot_pct(item, regime, use_pct)
        shares, invested, stop_px = calc_position_sizing(pivot, equity, raw_stop, item_pct)
        stop_pct = ((stop_px - pivot) / pivot * 100.0) if pivot > 0 else -STOP_LOSS_PCT * 100.0
        badge, summary, headline = _get_meta_fields(item)
        print(
            f"[{idx:02d}] {ticker:<5} | 피벗 ${pivot:7.2f} (손절 ${stop_px:7.2f}, {stop_pct:+.1f}%) "
            f"| {badge} | 매수 {shares:.4f}주(${invested:.2f})"
        )
        summary = _enrich_v51_summary_sector(locals().get('t') or locals().get('ticker') or locals().get('sym', ''), summary)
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
                        _, item_pct = _get_v41_slot_pct(meta, regime, alloc_pct)
                        shares, invested, stop_px = calc_position_sizing(price, equity, raw_stop, item_pct)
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
                            chase_tag = " [추격금지:+2.5%초과]" if diff_pct > 2.5 else (" [추격주의:+1.8~2.5%]" if diff_pct > 1.8 else "")
                            if _SPY_20MA_WARN_TAG and _SPY_20MA_WARN_TAG not in chase_tag: chase_tag = f'{chase_tag}{_SPY_20MA_WARN_TAG}'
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
                f"예상거래량 {evp:4.0f}% | SEPA슬롯: {sh}주(${inv:.2f}) | 손절(-5.5%): ${stp:.2f}"
            )
        for t, p, pv, dp, v, rvp, evp in sorted(price_only, key=lambda x: x[6], reverse=True):
            print(f"  ☆ [거래대기] {t:<5} ${p:7.2f} / 피벗 ${pv:7.2f} ({dp:+.2f}%) | 예상거래량 {evp:4.0f}% (현재 {rvp:3.0f}%, {v:,}주)")
        for t, p, pv, dp, evp in sorted(near_pivots, key=lambda x: x[3], reverse=True):
            print(f"  · [돌파임박] {t:<5} ${p:7.2f} / 피벗 ${pv:7.2f} ({dp:+.2f}%) | 예상거래량 {evp:4.0f}%")

        from zoneinfo import ZoneInfo
        us_now = datetime.now(ZoneInfo("America/New_York"))
        us_min = us_now.hour * 60 + us_now.minute
        close_min = (13 * 60 + 2) if is_early else (16 * 60 + 2)
        if us_now.weekday() >= 5 or us_min >= close_min:
            print(f"[{now_kst} KST | ET {us_now.strftime('%H:%M')}] 미국 정규장 폐장 확인 -> 장중 감시를 종료하고 일일 마감 리포트로 전환합니다.")
            break

        time.sleep(interval_sec)


if __name__ == "__main__":
    _init_spy_20ma_filter()
    run_monitor(interval_sec=60)
