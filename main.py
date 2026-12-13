from v50_strategy_core import determine_v50_spy_regime, auto_park_sgov_if_bear, should_defer_sgov_parking, get_v51_effective_slot_pct
from decision_audit import DecisionAuditLogger
import uuid

def _load_local_dotenv() -> None:
    import os as _os
    _env_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), ".env")
    if not _os.path.exists(_env_path):
        return
    try:
        with open(_env_path, "r", encoding="utf-8-sig") as _ef:
            for _raw in _ef:
                _line = _raw.strip()
                if not _line or _line.startswith("#") or "=" not in _line:
                    continue
                _k, _v = _line.split("=", 1)
                _k = _k.strip()
                _v = _v.strip().strip('"').strip("'")
                if _k and _k not in _os.environ:
                    _os.environ[_k] = _v
        if not _os.environ.get("GEMINI_API_KEY") and _os.environ.get("GOOGLE_API_KEY"):
            _os.environ["GEMINI_API_KEY"] = _os.environ["GOOGLE_API_KEY"]
    except Exception:
        pass


_load_local_dotenv()


def _get_position_ohlcv_kiwoom_first(ticker: str, count: int = 60):
    """?? ??? ????? ???: ?? REST API ?? ?? ? ?? ? yfinance ??"""
    try:
        kw = KiwoomUSClient()
        if getattr(kw, "is_configured", False):
            df_kw = kw.get_daily_ohlcv(ticker, count=count)
            if df_kw is not None and not df_kw.empty:
                return df_kw
    except Exception as e:
        print(f"[WARN] {ticker} ???? ?? ?? ?? ??, yfinance ??: {e}")
    return None

from brokers.kiwoom_client import KiwoomUSClient
import os
import pickle
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import FinanceDataReader as fdr
import pandas as pd
import yfinance as yf

from config import TradingConfig
from screener import MinerviniScreener
from risk_manager import RiskManager
from execution_engine import ExecutionEngine
from broker_api import MockUSBroker, BrokerPersistenceError
from startup_guard import acquire_instance_lock, verify_startup_state, StartupStateError
from process_health import ProcessHealthMonitor

CACHE_DIR = "data_cache"
US_TZ = ZoneInfo("America/New_York")
KR_TZ = ZoneInfo("Asia/Seoul")

# 가상매매 초기 자본금: $1,350.00
INITIAL_CASH_USD = 1_350.0

# 미국 증시 휴장일 및 조기 폐장일 (13:00 ET 마감)
US_HOLIDAYS = {"2026-11-26", "2026-12-25"}
EARLY_CLOSE_DATES = {"2026-11-27", "2026-12-24"}

EXCLUDE_NAME_KEYWORDS = (
    "preferred", "pref", "depositary", "fund", "trust", "etf", "etn",
    "notes", "debenture", "bond", "warrant", "right", "unit",
    "acquisition", "income", "municipal", "portfolio", "%"
)


def get_full_us_universe():
    meta_map = {}
    for market in ["NASDAQ", "NYSE"]:
        ex_code = "NASD" if market == "NASDAQ" else "NYSE"
        try:
            listing = fdr.StockListing(market)
            for _, row in listing.iterrows():
                sym = str(row["Symbol"]).strip().replace(".", "-")
                name = str(row.get("Name", sym))
                name_lower = name.lower()

                if not sym.replace("-", "").isalpha():
                    continue
                if len(sym) > 5 or (len(sym) == 5 and sym[-1] in {"M", "N", "O", "P", "Q", "R", "U", "V", "W", "Z"}):
                    continue
                if any(kw in name_lower for kw in EXCLUDE_NAME_KEYWORDS):
                    continue

                meta_map[sym] = {"name": name, "exchange": ex_code}
        except Exception as e:
            print(f"{market} 목록 로드 경고: {e}")

    if not meta_map:
        fallback = ["NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "TSLA", "AVGO", "PLTR", "LLY", "TGTX"]
        meta_map = {t: {"name": t, "exchange": "NASD"} for t in fallback}

    return sorted(list(meta_map.keys())), meta_map


def load_us_market_data_fast(tickers: list, cfg: TradingConfig, held_tickers: list = None, days: int = 400):
    os.makedirs(CACHE_DIR, exist_ok=True)
    held_tickers = set(held_tickers or [])
    us_today = datetime.now(US_TZ).strftime("%Y%m%d")
    cache_path = os.path.join(CACHE_DIR, f"us_ohlcv_inst_{us_today}.pkl")

    if os.path.exists(cache_path):
        print(f"당일 기관 주도주 캐시 데이터 로드 중 ({cache_path})...")
        with open(cache_path, "rb") as f:
            return pickle.load(f)

    start_date = (datetime.now(US_TZ) - timedelta(days=days)).strftime("%Y-%m-%d")

    spy_raw = yf.download("SPY", start=start_date, progress=False)
    if spy_raw is not None and isinstance(spy_raw.columns, pd.MultiIndex):
        spy_raw.columns = spy_raw.columns.get_level_values(0)
    index_df = spy_raw.dropna(subset=["Close"]).copy() if spy_raw is not None else pd.DataFrame()

    if index_df.empty:
        raise RuntimeError("SPY 벤치마크 데이터 수신 실패. 1분 후 재시도하세요.")

    universe_data = {}
    chunk_size = 150
    total_chunks = (len(tickers) + chunk_size - 1) // chunk_size
    print(f"미국 보통주 {len(tickers)}개 ({total_chunks}개 배치) 분할 수집 및 기관 유동성($50M/일+) 필터링 시작...")

    for idx in range(total_chunks):
        batch = tickers[idx * chunk_size : (idx + 1) * chunk_size]
        for attempt in range(2):
            try:
                raw = yf.download(
                    tickers=batch,
                    start=start_date,
                    group_by="ticker",
                    threads=4,
                    progress=False,
                )
                if raw is None or raw.empty:
                    raise ValueError("Empty batch")

                for t in batch:
                    try:
                        df = raw[t].dropna(subset=["Close"]).copy() if len(batch) > 1 else raw.dropna(subset=["Close"]).copy()
                        if len(df) >= 225:
                            avg_dollar_vol = float((df["Close"] * df["Volume"]).tail(50).mean())
                            is_liquid = float(df["Close"].iloc[-1]) >= cfg.min_price and avg_dollar_vol >= cfg.min_dollar_volume
                            if is_liquid or (t in held_tickers):
                                universe_data[t] = df
                    except Exception:
                        continue
                break
            except Exception:
                if attempt == 0:
                    time.sleep(8)

        if (idx + 1) % 10 == 0 or idx == total_chunks - 1:
            print(f" -> 진행률 {idx + 1}/{total_chunks} 배치 완료 (유효 기관주도주: {len(universe_data)}개)")
        if idx < total_chunks - 1:
            time.sleep(1.5)

    with open(cache_path, "wb") as f:
        pickle.dump((universe_data, index_df), f)

    return universe_data, index_df


def calc_vcp_metrics(df, lookback: int = 55) -> dict:
    """마크 미너비니 VCP 정량 지표(T1-T2-T3 수축 깊이 및 5일 거래량 고갈 VDU) 산출"""
    import numpy as _np
    import pandas as _pd

    if df is None or len(df) < 35:
        return {"pass_vcp": False, "vcp_score": 0, "reason": "INSUFFICIENT_BARS"}

    sub = df.tail(lookback).copy()
    if isinstance(sub.columns, _pd.MultiIndex):
        sub.columns = sub.columns.get_level_values(0)

    n = len(sub)
    splits = [
        sub.iloc[: int(n * 0.45)],
        sub.iloc[int(n * 0.45) : int(n * 0.78)],
        sub.iloc[int(n * 0.78) :],
    ]

    contractions = []
    for seg in splits:
        seg_high = float(seg["High"].max())
        high_pos = int(_np.argmax(seg["High"].values))
        after_high = seg.iloc[high_pos:]
        seg_low = float(after_high["Low"].min()) if len(after_high) > 0 else float(seg["Low"].min())
        depth_pct = round(max(0.0, (seg_high - seg_low) / seg_high * 100.0), 2) if seg_high > 0 else 0.0
        contractions.append(depth_pct)

    t1, t2, t3 = contractions[0], contractions[1], contractions[2]
    strict_cascade = (t1 > t2 > t3) and (t1 >= 6.0)
    right_tight = (t3 <= max(8.0, t1 * 0.55)) and (t3 <= t2 + 1.5)

    vol_50 = float(sub["Volume"].tail(50).mean())
    vol_5 = float(sub["Volume"].tail(5).mean())
    vdu_ratio = round(vol_5 / vol_50, 3) if vol_50 > 0 else 1.0

    recent_5 = sub.tail(5)
    tightness_pct = round(float(((recent_5["High"] - recent_5["Low"]) / recent_5["Close"] * 100.0).mean()), 2)
    handle_pivot = round(float(splits[2]["High"].max()), 2)

    score = 0
    if strict_cascade:
        score += 35
    elif right_tight:
        score += 22

    if t3 <= 5.0:
        score += 25
    elif t3 <= 8.0:
        score += 18
    elif t3 <= 12.0:
        score += 8

    if vdu_ratio <= 0.45:
        score += 25
    elif vdu_ratio <= 0.65:
        score += 18
    elif vdu_ratio <= 0.85:
        score += 10

    if tightness_pct <= 2.5:
        score += 15
    elif tightness_pct <= 3.5:
        score += 8

    if t3 > 12.0:
        passed = False
        reason = f"LOOSE_HANDLE({t3:.1f}%)"
    elif vdu_ratio > 1.15:
        passed = False
        reason = f"NO_VOLUME_DRYUP(VDU={vdu_ratio:.2f})"
    else:
        passed = score >= 45
        reason = "PASS_VCP" if passed else f"LOW_VCP_SCORE({score})"

    return {
        "contractions": contractions,
        "last_depth_pct": t3,
        "vdu_ratio": vdu_ratio,
        "tightness_pct": tightness_pct,
        "handle_pivot": handle_pivot,
        "vcp_score": score,
        "pass_vcp": passed,
        "reason": reason,
    }


def _apply_v42_vcp_filter(signals: list, universe_data: dict) -> list:
    """스크리닝 통과 후보군에 VCP 수축·VDU 지표를 참고용 태그로 부착 (V4.1-SEPA 수익률 보존을 위해 진입 차단 미적용)"""
    for s in signals:
        df = universe_data.get(getattr(s, "ticker", ""))
        m = calc_vcp_metrics(df, lookback=55)
        if m.get("contractions"):
            s.contractions = m["contractions"]
        if hasattr(s, "fund_summary") and "VCP:" not in str(s.fund_summary):
            s.fund_summary = f"{s.fund_summary} | VCP:{m.get('vcp_score', 0)}점(VDU:{m.get('vdu_ratio', 0.0):.2f})"
    return signals



def _load_core_leader_tickers() -> list:
    import json as _json, os as _os
    p = _os.path.join("paper_logs", "core_leaders.json")
    if not _os.path.exists(p):
        return []
    try:
        with open(p, "r", encoding="utf-8-sig") as _f:
            raw = _json.load(_f)
        leaders = raw.get("leaders", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        return [str(x.get("ticker", "")).strip().upper() for x in leaders if isinstance(x, dict) and x.get("ticker")]
    except Exception:
        return []


def _merge_pinned_core_leaders(signals: list, universe_data: dict, hard_stop_pct: float = 0.060) -> list:
    import dataclasses as _dc, json as _json, os as _os, sys as _sys
    p = _os.path.join("paper_logs", "core_leaders.json")
    if not _os.path.exists(p):
        return signals
    try:
        with open(p, "r", encoding="utf-8-sig") as _f:
            raw = _json.load(_f)
        leaders = raw.get("leaders", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    except Exception as _e:
        print(f"[WARN] core_leaders.json 로드 실패: {_e}")
        return signals

    if not leaders:
        return signals

    # 기존 signals 또는 프로젝트 내 모든 로컬 모듈에서 시그널 데이터클래스 자동 탐색
    sig_cls = type(signals[0]) if (signals and _dc.is_dataclass(signals[0])) else None
    if sig_cls is None:
        base_dir = _os.path.abspath(_os.path.dirname(__file__))
        candidates = []
        search_spaces = [list(globals().values())]
        for _mod in list(_sys.modules.values()):
            _mfile = getattr(_mod, "__file__", "") or ""
            if _mfile and _os.path.abspath(_mfile).startswith(base_dir):
                search_spaces.append(list(vars(_mod).values()))
        for _space in search_spaces:
            for _obj in _space:
                if isinstance(_obj, type) and _dc.is_dataclass(_obj):
                    _fnames = {f.name for f in _dc.fields(_obj)}
                    if "ticker" in _fnames and ("pivot_price" in _fnames or "suggested_stop" in _fnames):
                        candidates.append(_obj)
        if candidates:
            candidates.sort(
                key=lambda c: (
                    {"ticker", "pivot_price", "suggested_stop"}.issubset({f.name for f in _dc.fields(c)}),
                    len(_dc.fields(c)),
                ),
                reverse=True,
            )
            sig_cls = candidates[0]

    if sig_cls is None:
        print("[WARN] 시그널 데이터클래스를 찾지 못해 core_leaders 병합을 건너뜁니다.")
        return signals

    existing_map = {str(getattr(s, "ticker", "")).upper(): s for s in signals}
    pinned_tickers = []
    pinned_objs = []

    for item in leaders:
        if not isinstance(item, dict):
            continue
        tkr = str(item.get("ticker", "")).strip().upper()
        if not tkr:
            continue
        pinned_tickers.append(tkr)

        if tkr in existing_map:
            pinned_objs.append(existing_map[tkr])
            continue

        piv = float(item.get("pivot_price", 0.0) or 0.0)
        df = universe_data.get(tkr)
        if df is not None and len(df) >= 6:
            try:
                live_piv = round(float(df["High"].iloc[-6:-1].max()), 2)
                if live_piv > 0:
                    piv = live_piv
            except Exception:
                pass
        stop_px = round(piv * (1.0 - float(hard_stop_pct)), 2) if piv > 0 else float(item.get("suggested_stop", 0.0) or 0.0)

        kwargs = {}
        for f in _dc.fields(sig_cls):
            if f.name == "ticker":
                kwargs[f.name] = tkr
            elif f.name == "name":
                kwargs[f.name] = str(item.get("name", tkr))
            elif f.name == "pattern_type":
                kwargs[f.name] = str(item.get("pattern_type", "CORE_LEADER_PIN"))
            elif f.name == "rs_score":
                kwargs[f.name] = int(item.get("rs_score", 95))
            elif f.name == "pivot_price":
                kwargs[f.name] = piv
            elif f.name == "suggested_stop":
                kwargs[f.name] = stop_px
            elif f.name == "contractions":
                kwargs[f.name] = list(item.get("contractions", [8.0, 4.0, 2.0]))
            elif f.name == "fund_summary":
                kwargs[f.name] = f"CORE_LEADER_PIN | {item.get('sector', 'Leading Sector')} | TIER_1"
            elif f.name == "llm_note":
                kwargs[f.name] = "영구 감시 핀(core_leaders.json) — 돌파 시 SPY 20MA 및 거래량 1.5x 게이트 적용"
            elif f.name == "catalyst_headline":
                kwargs[f.name] = str(item.get("catalyst", "핵심 주도주 영구 감시 목록"))
            elif f.default is not _dc.MISSING:
                kwargs[f.name] = f.default
            elif f.default_factory is not _dc.MISSING:
                kwargs[f.name] = f.default_factory()
            else:
                if f.type in (int, "int"):
                    kwargs[f.name] = 0
                elif f.type in (float, "float"):
                    kwargs[f.name] = 0.0
                elif f.type in (bool, "bool"):
                    kwargs[f.name] = False
                elif f.type in (list, "list"):
                    kwargs[f.name] = []
                elif f.type in (dict, "dict"):
                    kwargs[f.name] = {}
                else:
                    kwargs[f.name] = ""

        pinned_objs.append(sig_cls(**kwargs))

    pinned_set = set(pinned_tickers)
    rest = [s for s in signals if str(getattr(s, "ticker", "")).upper() not in pinned_set]
    merged = pinned_objs + rest
    print(f"[CORE_LEADERS] 영구 감시 핀 {len(pinned_objs)}종목 병합 완료 ({sig_cls.__name__}): {', '.join(pinned_tickers)}")
    return merged

def run_daily_screening(
    screener: MinerviniScreener,
    engine: ExecutionEngine,
    broker: MockUSBroker,
    tickers: list,
    meta_map: dict,
):
    t0 = time.time()
    kr_now = datetime.now(KR_TZ).strftime("%Y-%m-%d %H:%M:%S")
    us_now = datetime.now(US_TZ).strftime("%Y-%m-%d %H:%M:%S")
    print(f"\n[KST {kr_now} | ET {us_now}] 미국장 4대 원칙 + 정량대용지표 주도주 스크리닝 시작...")

    audit = getattr(engine, "audit_logger", None)
    if audit is None:
        audit = DecisionAuditLogger()
        engine.audit_logger = audit
    scan_id = uuid.uuid4().hex
    audit.set_scan_id(scan_id)
    scan_started_at = datetime.now(US_TZ)
    audit.record(
        stage="SCREEN_CONTEXT", event="SCREENING_RUN_STARTED", outcome="STARTED",
        reason_code="DAILY_SCREENING_STARTED",
        reason_detail="Universe data loading and screening cycle started.",
        market_regime=getattr(screener.cfg, "market_regime", ""),
        now=scan_started_at,
    )

    _pinned_tkrs = _load_core_leader_tickers()
    _all_tickers = list(dict.fromkeys(list(tickers) + _pinned_tkrs))
    _force_keep = list(dict.fromkeys(list(engine.positions.keys()) + _pinned_tkrs))
    process_health = getattr(engine, "process_health", None)
    if process_health:
        process_health.heartbeat("SCREENING_DATA_LOADING", force=True)
    universe_data, index_df = load_us_market_data_fast(
        _all_tickers, screener.cfg, held_tickers=_force_keep
    )
    if process_health:
        process_health.heartbeat("SCREENING_DATA_LOADED", force=True)

    for t, df in universe_data.items():
        broker.update_price(t, float(df["Close"].iloc[-1]))

    spy_close = float(index_df["Close"].iloc[-1])
    spy_sma20 = float(index_df["Close"].rolling(20).mean().iloc[-1])
    spy_sma20_prev3 = float(index_df["Close"].iloc[-23:-3].mean()) if len(index_df) >= 23 else spy_sma20
    spy_sma20_slope3d = spy_sma20 - spy_sma20_prev3
    spy_sma50 = float(index_df["Close"].rolling(50).mean().iloc[-1])
    spy_sma200 = float(index_df["Close"].rolling(200).mean().iloc[-1])

    v50_reg = determine_v50_spy_regime(spy_close, spy_sma20, spy_sma50, spy_sma20_slope3d)
    if spy_close < spy_sma200 or v50_reg == "BEAR":
        screener.cfg.market_regime = "BEAR"
    elif v50_reg == "NORMAL_BULL":
        screener.cfg.market_regime = "CAUTION"
    else:
        screener.cfg.market_regime = "BULL"

    print(
        f"SPY 종가: ${spy_close:,.2f} (50일선: ${spy_sma50:,.2f} | 200일선: ${spy_sma200:,.2f}) -> "
        f"[{screener.cfg.market_regime}] 모드 (최대 {screener.cfg.max_positions}종목 | "
        f"기본비중 {screener.cfg.initial_position_pct*100:.0f}% | 손절 {screener.cfg.hard_stop_pct*100:.1f}%)"
    )

    signals = screener.scan_universe(universe_data, index_df, meta_map)
    if process_health:
        process_health.heartbeat("SCREENING_FILTERS_COMPLETE", force=True)
    audit_now = datetime.now(US_TZ)
    audit.record_scan_rows(
        getattr(screener, "last_scan_audit", []),
        regime=screener.cfg.market_regime,
        now=audit_now,
    )

    raw_signal_tickers = {str(s.ticker).upper() for s in signals}
    signals = _apply_v42_vcp_filter(signals, universe_data)
    signals = _merge_pinned_core_leaders(signals, universe_data, screener.cfg.hard_stop_pct)
    merged_signal_tickers = {str(s.ticker).upper() for s in signals}
    for ticker in sorted(merged_signal_tickers - raw_signal_tickers):
        audit.record(
            stage="SCREEN_PINNED", event="CORE_LEADER_ADDED", outcome="PASS",
            ticker=ticker, reason_code="CORE_LEADER_PIN_MERGED",
            market_regime=screener.cfg.market_regime, now=audit_now,
            dedupe_key=("CORE_LEADER_PIN_MERGED",),
        )

    # The existing config exposes a fractional position-allocation value under
    # max_positions, while RiskManager.can_enter compares it to an integer count.
    # Record the resulting semantics without changing the live rule.
    try:
        configured_limit = float(screener.cfg.max_positions)
        if not configured_limit.is_integer():
            effective_count_limit = (
                int(configured_limit) + (1 if configured_limit > int(configured_limit) else 0)
            )
            audit.record(
                stage="CONFIG_AUDIT", event="CONFIG_SEMANTIC_WARNING", outcome="WARN",
                reason_code="NON_INTEGER_MAX_POSITIONS_USED_AS_COUNT",
                reason_detail=(
                    "RiskManager.can_enter compares len(positions) >= cfg.max_positions. "
                    f"Configured value={configured_limit}; effective maximum count under "
                    f"that comparison={effective_count_limit}. No strategy setting was changed."
                ),
                market_regime=screener.cfg.market_regime,
                max_positions_setting=configured_limit,
                open_positions_count=len(engine.positions),
                now=audit_now,
                dedupe_key=("NON_INTEGER_MAX_POSITIONS_USED_AS_COUNT", str(configured_limit)),
            )
    except (TypeError, ValueError):
        audit.record(
            stage="CONFIG_AUDIT", event="CONFIG_SEMANTIC_WARNING", outcome="WARN",
            reason_code="INVALID_MAX_POSITIONS_SETTING",
            reason_detail="cfg.max_positions could not be converted to a numeric value.",
            market_regime=screener.cfg.market_regime,
            now=audit_now, dedupe_key=("INVALID_MAX_POSITIONS_SETTING",),
        )

    engine.load_watchlist(signals)
    for signal in signals:
        ticker = str(signal.ticker).upper()
        if ticker in engine.positions:
            audit.record(
                stage="WATCHLIST", event="WATCHLIST_FILTERED", outcome="BLOCKED",
                ticker=ticker, reason_code="ALREADY_HELD",
                market_regime=screener.cfg.market_regime,
                open_positions_count=len(engine.positions),
                now=audit_now, dedupe_key=("ALREADY_HELD",),
            )
        elif ticker in engine.watchlist:
            audit.record(
                stage="WATCHLIST", event="WATCHLIST_LOADED", outcome="PASS",
                ticker=ticker, reason_code="READY_FOR_INTRADAY_MONITOR",
                market_regime=screener.cfg.market_regime,
                pivot_price=signal.pivot_price,
                current_price=signal.close,
                open_positions_count=len(engine.positions),
                max_positions_setting=screener.cfg.max_positions,
                initial_position_pct=screener.cfg.initial_position_pct,
                now=audit_now, dedupe_key=("READY_FOR_INTRADAY_MONITOR",),
            )
    broker.log_watchlist_snapshot(signals, screener.cfg.market_regime)
    try:
        from dataclasses import asdict as _asdict
        from datetime import datetime as _dt
        import json as _json, os as _os
        _os.makedirs("paper_logs", exist_ok=True)
        with open(_os.path.join("paper_logs", "active_watchlist.json"), "w", encoding="utf-8") as _wf:
            _json.dump([_asdict(s) for s in signals], _wf, ensure_ascii=False, indent=2)
        with open(_os.path.join("paper_logs", "market_regime.json"), "w", encoding="utf-8") as _rf:
            _json.dump({"regime": screener.cfg.market_regime, "updated_at": _dt.now().isoformat()}, _rf, ensure_ascii=False, indent=2)
    except Exception as _e:
        print(f"[WARN] active_watchlist / market_regime 저장 실패: {_e}")

    audit_completed_at = datetime.now(US_TZ)
    audit.record(
        stage="SCREEN_CONTEXT", event="SCREENING_RUN_COMPLETED", outcome="COMPLETE",
        reason_code="DAILY_SCREENING_CONTEXT",
        reason_detail=(
            f"SPY close={spy_close:.4f}; SMA20={spy_sma20:.4f}; "
            f"SMA50={spy_sma50:.4f}; SMA200={spy_sma200:.4f}; "
            f"V50 regime={v50_reg}; universe_rows={len(universe_data)}; "
            f"signals={len(signals)}; elapsed_seconds={time.time() - t0:.2f}"
        ),
        market_regime=screener.cfg.market_regime,
        current_price=spy_close, open_positions_count=len(engine.positions),
        max_positions_setting=screener.cfg.max_positions,
        initial_position_pct=screener.cfg.initial_position_pct,
        now=audit_completed_at,
        scan_started_at_utc=scan_started_at.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds"),
    )

    print(f"\n스크리닝 완료 ({time.time() - t0:.1f}초 소요) | 최종 주도주 돌파 감시 목록: {len(signals)}개")
    print("=" * 78)
    print(" [사람 최종 확인용 TOP 5 핵심 주도주 브리핑]")
    for idx, s in enumerate(signals[:5], start=1):
        print(
            f" {idx}위. {s.ticker} ({s.name}) | {s.pattern_type} | RS:{s.rs_score} | "
            f"피벗:${s.pivot_price:,.2f} (손절:${s.suggested_stop:,.2f}) | 수축:{s.contractions}\n"
            f"      ├ 정량지표: {s.fund_summary}\n"
            f"      ├ LLM판정: {s.llm_note}\n"
            f"      └ 최근뉴스: {s.catalyst_headline[:75]}"
        )
    print("=" * 78)

    if len(signals) > 5:
        print(" [나머지 돌파 감시 후보군]")
        for s in signals[5:]:
            print(
                f" -> {s.ticker} | RS:{s.rs_score} | 피벗:${s.pivot_price:,.2f} | "
                f"{s.fund_summary} | 뉴스:{s.catalyst_headline[:55]}"
            )

    return universe_data


def run_intraday_monitor(engine: ExecutionEngine, broker: MockUSBroker, universe_data: dict):
    auto_park_sgov_if_bear(broker, engine, cfg_regime=getattr(engine.cfg, 'market_regime', 'BEAR'))
    us_now = datetime.now(US_TZ)
    today_str = us_now.strftime("%Y-%m-%d")

    if us_now.weekday() >= 5 or today_str in US_HOLIDAYS:
        return

    is_early = today_str in EARLY_CLOSE_DATES
    minutes_of_day = us_now.hour * 60 + us_now.minute
    market_open_min = 9 * 60 + 30
    market_close_min = (13 * 60) if is_early else (16 * 60)
    session_length = float(market_close_min - market_open_min)

    if not (market_open_min <= minutes_of_day < market_close_min):
        return

    active_tickers = list(dict.fromkeys(list(engine.watchlist.keys()) + list(engine.positions.keys())))
    if not active_tickers:
        return

    elapsed_min = minutes_of_day - market_open_min
    elapsed_ratio = max(elapsed_min / session_length, 0.05)
    live_data = yf.download(tickers=active_tickers, period="1d", interval="1m", group_by="ticker", progress=False)
    if live_data is None or live_data.empty:
        audit = getattr(engine, "audit_logger", None)
        if audit:
            for ticker in engine.watchlist:
                audit.record(
                    stage="INTRADAY_DATA", event="ENTRY_EVALUATION_BLOCKED",
                    outcome="BLOCKED", ticker=ticker,
                    reason_code="LIVE_MARKET_DATA_UNAVAILABLE",
                    market_regime=getattr(engine.cfg, "market_regime", ""),
                    open_positions_count=len(engine.positions),
                    now=us_now, dedupe_key=("LIVE_MARKET_DATA_UNAVAILABLE",),
                )
        return

    # 동일 섹터 최대 2종목 쏠림 제한을 위한 현재 보유 섹터 집계
    sector_counts = {}
    for held_t in engine.positions.keys():
        sig_obj = engine.watchlist.get(held_t)
        sec = getattr(sig_obj, "sector", "Unknown") if sig_obj else "Unknown"
        if sec != "Unknown":
            sector_counts[sec] = sector_counts.get(sec, 0) + 1

    for ticker in active_tickers:
        process_health = getattr(engine, "process_health", None)
        if process_health:
            process_health.heartbeat("INTRADAY_TICK")
        if ticker not in universe_data:
            audit = getattr(engine, "audit_logger", None)
            if audit and ticker in engine.watchlist:
                audit.record(
                    stage="INTRADAY_DATA", event="ENTRY_EVALUATION_BLOCKED",
                    outcome="BLOCKED", ticker=ticker,
                    reason_code="TICKER_MISSING_FROM_DAILY_UNIVERSE_DATA",
                    market_regime=getattr(engine.cfg, "market_regime", ""),
                    open_positions_count=len(engine.positions),
                    now=us_now, dedupe_key=("TICKER_MISSING_FROM_DAILY_UNIVERSE_DATA",),
                )
            continue
        try:
            df_daily = universe_data[ticker]
            vol_sma50 = float(df_daily["Volume"].rolling(50).mean().iloc[-1])
            sma20 = float(df_daily["Close"].rolling(20).mean().iloc[-1])
            prev_high5 = float(df_daily["High"].rolling(5).max().iloc[-1])

            if len(active_tickers) == 1:
                t_live = live_data.copy()
                if isinstance(t_live.columns, pd.MultiIndex):
                    t_live.columns = t_live.columns.get_level_values(0)
                t_live = t_live.dropna(subset=["Close"])
            else:
                t_live = live_data[ticker].dropna(subset=["Close"])

            if t_live.empty:
                audit = getattr(engine, "audit_logger", None)
                if audit and ticker in engine.watchlist:
                    audit.record(
                        stage="INTRADAY_DATA", event="ENTRY_EVALUATION_BLOCKED",
                        outcome="BLOCKED", ticker=ticker,
                        reason_code="NO_VALID_INTRADAY_BARS",
                        market_regime=getattr(engine.cfg, "market_regime", ""),
                        now=us_now, dedupe_key=("NO_VALID_INTRADAY_BARS",),
                    )
                continue

            open_price = float(t_live["Open"].iloc[0])
            curr_price = float(t_live["Close"].iloc[-1])
            curr_vol = float(t_live["Volume"].sum())
            projected_vol = curr_vol / elapsed_ratio

            broker.update_price(ticker, curr_price)

            # 신규 진입 종목 방어: (1) 개장 첫 10분간 시가 위 양봉 필수 (2) 동일 섹터 최대 2종목 제한
            if ticker not in engine.positions:
                if elapsed_min < 10 and curr_price <= open_price:
                    audit = getattr(engine, "audit_logger", None)
                    if audit and ticker in engine.watchlist:
                        audit.record(
                            stage="INTRADAY_GATE", event="ENTRY_EVALUATION_BLOCKED",
                            outcome="BLOCKED", ticker=ticker,
                            reason_code="OPENING_10M_NOT_ABOVE_OPEN",
                            current_price=curr_price, open_price=open_price,
                            market_regime=getattr(engine.cfg, "market_regime", ""),
                            open_positions_count=len(engine.positions),
                            now=us_now, dedupe_key=("OPENING_10M_NOT_ABOVE_OPEN",),
                        )
                    continue
                sig_obj = engine.watchlist.get(ticker)
                sec = getattr(sig_obj, "sector", "Unknown") if sig_obj else "Unknown"
                if sec != "Unknown" and sector_counts.get(sec, 0) >= 2:
                    audit = getattr(engine, "audit_logger", None)
                    if audit and ticker in engine.watchlist:
                        audit.record(
                            stage="INTRADAY_GATE", event="ENTRY_EVALUATION_BLOCKED",
                            outcome="BLOCKED", ticker=ticker,
                            reason_code="SECTOR_CONCENTRATION_LIMIT",
                            reason_detail=f"sector={sec}; held_in_sector={sector_counts.get(sec, 0)}; limit=2",
                            current_price=curr_price, open_price=open_price,
                            sector=sec, sector_open_positions=sector_counts.get(sec, 0),
                            market_regime=getattr(engine.cfg, "market_regime", ""),
                            open_positions_count=len(engine.positions),
                            now=us_now, dedupe_key=("SECTOR_CONCENTRATION_LIMIT", sec),
                        )
                    continue

            before_cnt = len(engine.positions)
            engine.on_intraday_tick(
                ticker=ticker,
                current_price=curr_price,
                current_vol=curr_vol,
                projected_vol=projected_vol,
                vol_sma50=vol_sma50,
                sma20=sma20,
                prev_high5=prev_high5,
                now=us_now,
            )
            if len(engine.positions) > before_cnt and ticker in engine.positions:
                sig_obj = engine.watchlist.get(ticker)
                sec = getattr(sig_obj, "sector", "Unknown") if sig_obj else "Unknown"
                if sec != "Unknown":
                    sector_counts[sec] = sector_counts.get(sec, 0) + 1
        except BrokerPersistenceError:
            raise
        except Exception as _e:
            if getattr(broker, "_state_commit_pending", False):
                raise BrokerPersistenceError(
                    "intraday monitor caught an error while a paper trade state commit was pending."
                ) from _e
            audit = getattr(engine, "audit_logger", None)
            if audit and ticker in engine.watchlist:
                audit.record(
                    stage="INTRADAY_EVALUATION",
                    event="ENTRY_EVALUATION_ERROR",
                    outcome="ERROR",
                    ticker=ticker,
                    reason_code="INTRADAY_MONITOR_EXCEPTION",
                    reason_detail=repr(_e),
                    market_regime=getattr(engine.cfg, "market_regime", ""),
                    open_positions_count=len(engine.positions),
                    now=us_now,
                    dedupe_key=("INTRADAY_MONITOR_EXCEPTION", type(_e).__name__),
                )
            continue

    broker.save_engine_positions(engine)


def run_closing_check(engine: ExecutionEngine, broker: MockUSBroker, regime: str):
    us_now = datetime.now(US_TZ)
    today_str = us_now.strftime("%Y-%m-%d")
    is_early = today_str in EARLY_CLOSE_DATES
    start_date = (us_now - timedelta(days=120)).strftime("%Y-%m-%d")
    pos_tickers = list(engine.positions.keys())

    # 마감 10분 전 기준 경과 시간 비율(일반 380/390, 조기폐장 200/210)로 당일 최종 거래량 보정
    vol_scale = (210.0 / 200.0) if is_early else (390.0 / 380.0)

    if pos_tickers:
        raw = _get_position_ohlcv_kiwoom_first(tickers=pos_tickers, count=60)
        if raw is None or raw.empty:
            raw = yf.download(tickers=pos_tickers, start=start_date, group_by="ticker", progress=False)
        if raw is not None and not raw.empty:
            for ticker in pos_tickers:
                process_health = getattr(engine, "process_health", None)
                if process_health:
                    process_health.heartbeat("CLOSING_POSITION_CHECK")
                try:
                    if len(pos_tickers) == 1:
                        df = raw.copy()
                        if isinstance(df.columns, pd.MultiIndex):
                            df.columns = df.columns.get_level_values(0)
                        df = df.dropna(subset=["Close"])
                    else:
                        df = raw[ticker].dropna(subset=["Close"])

                    if not df.empty and df.index[-1].strftime("%Y-%m-%d") == today_str:
                        df = df.copy()
                        df.iloc[-1, df.columns.get_loc("Volume")] *= vol_scale

                    broker.update_price(ticker, float(df["Close"].iloc[-1]))
                    engine.on_market_close_check(ticker, df, us_now)
                except BrokerPersistenceError:
                    raise
                except Exception as exc:
                    if getattr(broker, "_state_commit_pending", False):
                        raise BrokerPersistenceError(
                            "closing check failed while a paper trade state commit was pending."
                        ) from exc
                    continue

    broker.save_engine_positions(engine)
    broker.log_daily_equity(regime)

    # 장 마감 정산 직후 일일 복기 및 촉매 사후 백테스트 리포트 자동 저장
    try:
        import subprocess, sys
        base_dir = os.path.dirname(os.path.abspath(__file__))
        for script_name in ("daily_review.py", "audit_backtest.py"):
            script_path = os.path.join(base_dir, script_name)
            if os.path.exists(script_path):
                res = subprocess.run(
                    [sys.executable, "-u", script_path, "--save"],
                    cwd=base_dir,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=90,
                )
                if res.returncode == 0:
                    print(f"[마감보고] {script_name} --save 자동 저장 완료 ({today_str})")
                else:
                    print(f"[마감보고 경고] {script_name} 종료코드={res.returncode}: {res.stderr.strip()[:200]}")
    except Exception as e:
        print(f"[마감보고 오류] 자동 리포트 생성 중 예외: {e}")

    auto_park_sgov_if_bear(broker, engine, cfg_regime=regime)

def _enable_windows_keep_awake() -> None:
    """미국장 가동 중 Windows 유휴 시스템 절전 진입 차단 (화면 꺼짐은 허용)"""
    if os.name != "nt":
        return
    try:
        import atexit, ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        atexit.register(lambda: ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS))
        print("[전원관리] Windows 장중 시스템 절전 차단(Keep-Awake) 활성화 완료")
    except Exception as e:
        print(f"[전원관리 경고] 절전 차단 설정 실패: {e}")


if __name__ == "__main__":
    try:
        _instance_lock_handle = acquire_instance_lock("paper_logs/bot.lock")
        verify_startup_state(
            trades_path="paper_logs/paper_trades.csv",
            state_path="paper_logs/paper_state.json",
        )
    except StartupStateError as exc:
        print(f"[PAPER 시작 차단] {exc}")
        raise SystemExit(2)
    except RuntimeError as exc:
        print(f"[PAPER 중복 실행 차단] {exc}")
        raise SystemExit(3)

    _enable_windows_keep_awake()
    cfg = TradingConfig()
    broker = MockUSBroker(initial_cash=INITIAL_CASH_USD)
    screener = MinerviniScreener(cfg)
    risk_mgr = RiskManager(cfg)
    engine = ExecutionEngine(cfg, risk_mgr, broker)

    process_health = ProcessHealthMonitor(run_id=engine.audit_logger.run_id)
    engine.process_health = process_health
    process_health.start()

    try:
        broker.sync_engine_positions(engine)
        target_tickers, meta_map = get_full_us_universe()
        cached_data = run_daily_screening(screener, engine, broker, target_tickers, meta_map)
        process_health.heartbeat("INITIAL_SCREENING_COMPLETE", force=True)

        last_screen_date = datetime.now(US_TZ).strftime("%Y-%m-%d")
        last_close_check_date = None

        print("\n[$1,350.00 가상매매 엔진 가동 중] 모든 기록은 paper_logs/ 폴더에 자동 저장됩니다. (종료: Ctrl + C)")
        while True:
            process_health.heartbeat("MAIN_LOOP")
            us_now = datetime.now(US_TZ)
            today_str = us_now.strftime("%Y-%m-%d")

            if us_now.weekday() >= 5 or today_str in US_HOLIDAYS:
                process_health.heartbeat("MARKET_CLOSED_WAIT")
                time.sleep(60)
                continue

            is_early = today_str in EARLY_CLOSE_DATES

            # 1. 미국 장전 08:30 ET 일일 스크리닝
            if us_now.hour == 8 and us_now.minute >= 30 and last_screen_date != today_str:
                cached_data = run_daily_screening(screener, engine, broker, target_tickers, meta_map)
                last_screen_date = today_str

            # 2. 미국 장 마감 10분 전 청산 체크 및 일별 계좌 스냅샷 기록
            close_check_reached = (
                (is_early and (us_now.hour > 12 or (us_now.hour == 12 and us_now.minute >= 50)))
                or (not is_early and (us_now.hour > 15 or (us_now.hour == 15 and us_now.minute >= 50)))
            )
            if close_check_reached and last_close_check_date != today_str:
                run_closing_check(engine, broker, cfg.market_regime)
                last_close_check_date = today_str

            # 3. 미국 정규장 실시간 틱 감시 (15초 주기)
            run_intraday_monitor(engine, broker, cached_data)
            process_health.heartbeat("MAIN_LOOP_COMPLETE")
            time.sleep(15)
    except KeyboardInterrupt:
        process_health.stop("KEYBOARD_INTERRUPT")
        raise
    except BaseException as exc:
        process_health.fail(exc)
        raise
