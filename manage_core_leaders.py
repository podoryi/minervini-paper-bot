import argparse
import copy
import json
import os
import shutil
from datetime import datetime

LOG_DIR = "paper_logs"
PIN_PATH = os.path.join(LOG_DIR, "core_leaders.json")
CAT_PATH = os.path.join(LOG_DIR, "catalyst_scores.json")
WL_PATH = os.path.join(LOG_DIR, "active_watchlist.json")
HARD_STOP_PCT = 0.060  # V5.3_G-14_50MA_COMP_H08_P80 고정 손절 -6.0%


def now_ts() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def backup_files(ts: str):
    os.makedirs(LOG_DIR, exist_ok=True)
    for p in (PIN_PATH, CAT_PATH, WL_PATH):
        if os.path.exists(p):
            shutil.copy2(p, f"{p}.bak_{ts}")


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def save_json(path: str, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def fetch_stock_meta(ticker: str) -> dict:
    """yfinance에서 종목명, 섹터, 최근 5거래일 피벗가 자동 조회"""
    meta = {"name": ticker, "sector": "Leading Sector", "pivot": 0.0, "last_close": 0.0}
    try:
        import yfinance as yf
        tk = yf.Ticker(ticker)
        hist = tk.history(period="1mo", interval="1d")
        if hist is not None and len(hist) >= 6:
            meta["pivot"] = round(float(hist["High"].iloc[-6:-1].max()), 2)
            meta["last_close"] = round(float(hist["Close"].iloc[-1]), 2)
        elif hist is not None and len(hist) >= 1:
            meta["pivot"] = round(float(hist["High"].max()), 2)
            meta["last_close"] = round(float(hist["Close"].iloc[-1]), 2)
        info = getattr(tk, "info", {}) or {}
        meta["name"] = str(info.get("shortName") or info.get("longName") or ticker)
        meta["sector"] = str(info.get("sector") or info.get("industry") or "Leading Sector")
    except Exception as e:
        print(f"[WARN] {ticker} 자동 시세/메타 조회 일부 생략: {e}")
    return meta


def load_leaders() -> list[dict]:
    raw = load_json(PIN_PATH, {"leaders": []})
    if isinstance(raw, dict):
        return list(raw.get("leaders", []))
    if isinstance(raw, list):
        return list(raw)
    return []


def sync_all_files(leaders: list[dict], removed_tickers: set[str] | None = None):
    ts = now_ts()
    backup_files(ts)
    removed_tickers = {t.upper() for t in (removed_tickers or set())}

    # 1) core_leaders.json 저장
    save_json(PIN_PATH, {"updated_at": ts, "leaders": leaders})

    # 2) catalyst_scores.json 동기화
    cat_raw = load_json(CAT_PATH, {})
    if not isinstance(cat_raw, dict):
        cat_raw = {}
    target_map = cat_raw.get("scores") if isinstance(cat_raw.get("scores"), dict) else cat_raw

    for rem in removed_tickers:
        if rem in target_map and isinstance(target_map[rem], dict) and target_map[rem].get("pinned"):
            del target_map[rem]

    for item in leaders:
        tkr = item["ticker"].upper()
        tier = str(item.get("tier", "TIER_1")).upper()
        target_map[tkr] = {
            "tier": tier,
            "score": int(item.get("rs_score", 95)),
            "reason": item.get("catalyst", "핵심 주도주 영구 감시"),
            "pinned": True,
            "updated_at": ts,
        }
    save_json(CAT_PATH, cat_raw)

    # 3) active_watchlist.json 즉시 병합 (장중 즉시 감시 반영)
    wl_raw = load_json(WL_PATH, [])
    leader_map = {x["ticker"].upper(): x for x in leaders}

    def build_wl_entry(tmpl: dict, item: dict) -> dict:
        ent = copy.deepcopy(tmpl) if isinstance(tmpl, dict) else {}
        ent["ticker"] = item["ticker"]
        if "symbol" in ent:
            ent["symbol"] = item["ticker"]
        ent["name"] = item.get("name", item["ticker"])
        ent["pivot_price"] = item["pivot_price"]
        if "pivot" in ent or "pivot_price" not in tmpl:
            ent["pivot"] = item["pivot_price"]
        ent["suggested_stop"] = item["suggested_stop"]
        if "stop_price" in ent:
            ent["stop_price"] = item["suggested_stop"]
        ent["rs_score"] = int(item.get("rs_score", 95))
        ent["pattern_type"] = item.get("pattern_type", "CORE_LEADER_PIN_VCP")
        ent["contractions"] = item.get("contractions", [8.0, 4.0, 2.0])
        ent["tier"] = str(item.get("tier", "TIER_1")).upper()
        ent["pinned_core_leader"] = True
        return ent

    if isinstance(wl_raw, list):
        tmpl = wl_raw[0] if wl_raw else {}
        filtered = [
            x for x in wl_raw
            if isinstance(x, dict)
            and str(x.get("ticker") or x.get("symbol") or "").upper() not in removed_tickers
            and str(x.get("ticker") or x.get("symbol") or "").upper() not in leader_map
        ]
        pinned_entries = [build_wl_entry(tmpl, item) for item in leaders]
        wl_raw = pinned_entries + filtered
        save_json(WL_PATH, wl_raw)
    elif isinstance(wl_raw, dict):
        list_key = next((k for k in ("watchlist", "signals", "items") if isinstance(wl_raw.get(k), list)), None)
        if list_key:
            arr = wl_raw[list_key]
            tmpl = arr[0] if arr else {}
            filtered = [
                x for x in arr
                if isinstance(x, dict)
                and str(x.get("ticker") or x.get("symbol") or "").upper() not in removed_tickers
                and str(x.get("ticker") or x.get("symbol") or "").upper() not in leader_map
            ]
            wl_raw[list_key] = [build_wl_entry(tmpl, item) for item in leaders] + filtered
            save_json(WL_PATH, wl_raw)

    print(f"[완료] core_leaders.json · catalyst_scores.json · active_watchlist.json 동기화 완료 (백업 태그: .bak_{ts})")


def cmd_list(_args):
    leaders = load_leaders()
    cat_raw = load_json(CAT_PATH, {})
    cat_map = cat_raw.get("scores") if isinstance(cat_raw.get("scores"), dict) else (cat_raw if isinstance(cat_raw, dict) else {})

    print("=" * 116)
    print(f" [영구 감시 핵심 주도주 현황] 총 {len(leaders)}종목 (paper_logs/core_leaders.json)")
    print("=" * 116)
    if not leaders:
        print(" * 등록된 영구 감시 주도주가 없습니다.")
        print("=" * 116)
        return

    print(f"{'순번':<4} {'티커':<6} {'등급':<7} {'피벗돌파가':>10} {'손절(-6%)':>10} {'RS':>4} {'섹터':<20} {'촉매 / 선정 사유'}")
    print("-" * 116)
    for idx, x in enumerate(leaders, 1):
        tkr = x.get("ticker", "-")
        c_tier = (cat_map.get(tkr) or {}).get("tier") or x.get("tier", "TIER_1")
        piv = float(x.get("pivot_price", 0.0) or 0.0)
        stp = float(x.get("suggested_stop", 0.0) or 0.0)
        rs = int(x.get("rs_score", 95))
        sec = str(x.get("sector", "-"))[:19]
        cat = str(x.get("catalyst", "-"))[:46]
        print(f" {idx:<3} {tkr:<6} {c_tier:<7} ${piv:>9.2f} ${stp:>9.2f} {rs:>4} {sec:<20} {cat}")
    print("=" * 116)


def make_leader_record(ticker: str, pivot: float | None, tier: str, sector: str | None, catalyst: str | None, name: str | None, rs: int) -> dict:
    tkr = ticker.strip().upper()
    need_fetch = (pivot is None or pivot <= 0) or (not name) or (not sector)
    meta = fetch_stock_meta(tkr) if need_fetch else {"name": name, "sector": sector, "pivot": pivot}

    final_piv = round(float(pivot if (pivot and pivot > 0) else meta["pivot"]), 2)
    if final_piv <= 0:
        raise ValueError(f"{tkr}의 피벗 가격을 산출할 수 없습니다. --pivot 옵션으로 직접 지정해 주세요.")
    final_stop = round(final_piv * (1.0 - HARD_STOP_PCT), 2)

    return {
        "ticker": tkr,
        "name": name or meta["name"],
        "sector": sector or meta["sector"],
        "pivot_price": final_piv,
        "suggested_stop": final_stop,
        "rs_score": int(rs),
        "pattern_type": "CORE_LEADER_PIN_VCP",
        "contractions": [8.5, 4.2, 2.0],
        "tier": tier.strip().upper(),
        "catalyst": catalyst or f"{tkr} 핵심 주도주 상시 감시 (피벗 ${final_piv:.2f})",
    }


def cmd_add(args):
    leaders = load_leaders()
    rec = make_leader_record(args.ticker, args.pivot, args.tier, args.sector, args.catalyst, args.name, args.rs)
    tkr = rec["ticker"]

    replaced = False
    for i, item in enumerate(leaders):
        if item.get("ticker", "").upper() == tkr:
            leaders[i] = rec
            replaced = True
            break
    if not replaced:
        leaders.insert(0, rec)

    sync_all_files(leaders)
    action_lbl = "업데이트" if replaced else "신규 추가"
    print(f"[ADD] {tkr} ({rec['name']}) {action_lbl} 완료 | 피벗: ${rec['pivot_price']:.2f} | 손절: ${rec['suggested_stop']:.2f} | 등급: {rec['tier']}")
    cmd_list(args)


def cmd_replace(args):
    leaders = load_leaders()
    old_tkr = args.old_ticker.strip().upper()
    new_rec = make_leader_record(args.new_ticker, args.pivot, args.tier, args.sector, args.catalyst, args.name, args.rs)
    new_tkr = new_rec["ticker"]

    new_leaders = []
    found_old = False
    for item in leaders:
        cur = item.get("ticker", "").upper()
        if cur == old_tkr:
            new_leaders.append(new_rec)
            found_old = True
        elif cur == new_tkr:
            continue
        else:
            new_leaders.append(item)

    if not found_old:
        print(f"[안내] 기존 목록에 {old_tkr}가 없어 {new_tkr}를 최상단에 신규 추가합니다.")
        new_leaders.insert(0, new_rec)

    sync_all_files(new_leaders, removed_tickers={old_tkr})
    print(f"[REPLACE] {old_tkr} -> {new_tkr} 교체 완료 | 피벗: ${new_rec['pivot_price']:.2f} | 손절: ${new_rec['suggested_stop']:.2f} | 등급: {new_rec['tier']}")
    cmd_list(args)


def cmd_remove(args):
    leaders = load_leaders()
    tkr = args.ticker.strip().upper()
    new_leaders = [x for x in leaders if x.get("ticker", "").upper() != tkr]
    if len(new_leaders) == len(leaders):
        print(f"[안내] {tkr}는 현재 영구 감시 목록에 없습니다.")
        return
    sync_all_files(new_leaders, removed_tickers={tkr})
    print(f"[REMOVE] {tkr} 영구 감시 해제 완료")
    cmd_list(args)


def cmd_refresh(args):
    leaders = load_leaders()
    if not leaders:
        print("[안내] 갱신할 주도주가 없습니다.")
        return
    for item in leaders:
        tkr = item["ticker"].upper()
        meta = fetch_stock_meta(tkr)
        if meta["pivot"] > 0:
            item["pivot_price"] = meta["pivot"]
            item["suggested_stop"] = round(meta["pivot"] * (1.0 - HARD_STOP_PCT), 2)
    sync_all_files(leaders)
    print("[REFRESH] 전체 영구 핀 종목의 최신 5거래일 피벗 및 -6.0% 손절가 갱신 완료")
    cmd_list(args)


def main():
    p = argparse.ArgumentParser(description="Minervini Bot 영구 감시 주도주(core_leaders.json) 관리 CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="현재 등록된 영구 감시 주도주 목록 출력")
    p_list.set_defaults(func=cmd_list)

    p_add = sub.add_parser("add", help="새로운 주도주 추가 또는 기존 종목 정보 업데이트")
    p_add.add_argument("ticker", help="종목 티커 (예: NVDA)")
    p_add.add_argument("--pivot", type=float, default=None, help="피벗 돌파가 (미입력 시 최근 5거래일 최고가 자동 계산)")
    p_add.add_argument("--tier", default="TIER_1", choices=["TIER_1", "TIER_2"], help="촉매 등급 (기본: TIER_1)")
    p_add.add_argument("--sector", default=None, help="섹터명")
    p_add.add_argument("--catalyst", default=None, help="촉매 및 선정 사유")
    p_add.add_argument("--name", default=None, help="종목명")
    p_add.add_argument("--rs", type=int, default=95, help="상대강도 RS 점수 (기본: 95)")
    p_add.set_defaults(func=cmd_add)

    p_rep = sub.add_parser("replace", help="기존 종목을 새 주도주로 교체")
    p_rep.add_argument("old_ticker", help="제거할 기존 티커 (예: PLTR)")
    p_rep.add_argument("new_ticker", help="새로 넣을 티커 (예: NVDA)")
    p_rep.add_argument("--pivot", type=float, default=None, help="새 종목 피벗 돌파가 (미입력 시 자동 계산)")
    p_rep.add_argument("--tier", default="TIER_1", choices=["TIER_1", "TIER_2"], help="촉매 등급 (기본: TIER_1)")
    p_rep.add_argument("--sector", default=None, help="섹터명")
    p_rep.add_argument("--catalyst", default=None, help="촉매 및 선정 사유")
    p_rep.add_argument("--name", default=None, help="종목명")
    p_rep.add_argument("--rs", type=int, default=95, help="상대강도 RS 점수 (기본: 95)")
    p_rep.set_defaults(func=cmd_replace)

    p_rem = sub.add_parser("remove", help="영구 감시 목록에서 종목 제거")
    p_rem.add_argument("ticker", help="제거할 티커")
    p_rem.set_defaults(func=cmd_remove)

    p_ref = sub.add_parser("refresh-pivots", help="등록된 모든 주도주의 5일 피벗·손절가 일괄 최신화")
    p_ref.set_defaults(func=cmd_refresh)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()