import sys

# === V3_JOURNAL_PATCH_START ===
import atexit as _jrn_atexit
import csv as _jrn_csv
import glob as _jrn_glob
import json as _jrn_json
import os as _jrn_os
import sys as _jrn_sys
from datetime import datetime as _jrn_dt, timezone as _jrn_tz, timedelta as _jrn_td

_JRN_KST = _jrn_tz(_jrn_td(hours=9))
_JRN_CSV_PATH = _jrn_os.path.join("paper_logs", "trades_journal.csv")
_JRN_META_PATH = _jrn_os.path.join("paper_logs", "position_meta.json")
_JRN_AUDIT_PATH = _jrn_os.path.join("paper_logs", "signals_audit.csv")
_JRN_ROUNDTRIP_COST_RATE = 0.0027  # 토스증권 왕복 수수료(0.20%) + 제세금(0.02%) + 슬리피지(0.05%)

_JRN_HEADERS = [
    "trade_id", "timestamp_kst", "date_kst", "action", "engine", "ticker",
    "regime", "shares", "exec_price", "amount_usd", "pivot_price",
    "pivot_slippage_pct", "avg_entry_price", "gross_pnl_pct",
    "est_cost_pct", "net_pnl_pct", "net_pnl_usd", "hold_days", "note"
]

def _jrn_extract_cli_extras():
    extras = {"engine": "", "pivot": None, "note": ""}
    cleaned = [_jrn_sys.argv[0]]
    i = 1
    while i < len(_jrn_sys.argv):
        arg = _jrn_sys.argv[i]
        if arg in ("--engine", "-e") and i + 1 < len(_jrn_sys.argv):
            extras["engine"] = _jrn_sys.argv[i + 1].strip()
            i += 2
            continue
        if arg.startswith("--engine="):
            extras["engine"] = arg.split("=", 1)[1].strip()
            i += 1
            continue
        if arg in ("--pivot", "-p") and i + 1 < len(_jrn_sys.argv):
            try:
                extras["pivot"] = float(_jrn_sys.argv[i + 1])
            except ValueError:
                pass
            i += 2
            continue
        if arg.startswith("--pivot="):
            try:
                extras["pivot"] = float(arg.split("=", 1)[1])
            except ValueError:
                pass
            i += 1
            continue
        if arg in ("--note", "-n") and i + 1 < len(_jrn_sys.argv):
            extras["note"] = _jrn_sys.argv[i + 1].strip()
            i += 2
            continue
        if arg.startswith("--note="):
            extras["note"] = arg.split("=", 1)[1].strip()
            i += 1
            continue
        cleaned.append(arg)
        i += 1
    _jrn_sys.argv[:] = cleaned
    return extras

def _v3_load_account_snapshot() -> dict:
    import glob as _g
    import json as _j
    import os as _o

    best_data = None
    best_path = ""
    candidates = []
    for fixed in ("paper_state.json", "paper_account.json", "account_state.json", "state.json", "positions.json"):
        fp = _o.path.join("paper_logs", fixed)
        if _o.path.exists(fp):
            candidates.append(fp)
    for fp in sorted(_g.glob(_o.path.join("paper_logs", "*.json"))):
        if _o.path.basename(fp) in ("position_meta.json", "active_watchlist.json", "earnings_dates_cache.json", "market_regime.json"):
            continue
        if fp not in candidates:
            candidates.append(fp)

    for fp in candidates:
        try:
            with open(fp, "r", encoding="utf-8-sig") as _f:
                obj = _j.load(_f)
            if isinstance(obj, dict) and any(k in obj for k in ("cash", "positions", "holdings", "open_positions", "equity", "initial_cash")):
                best_data = obj
                best_path = fp
                break
            if isinstance(obj, list) and best_data is None:
                best_data = {"positions": obj}
                best_path = fp
        except Exception:
            continue

    if not best_data:
        return {"cash": 0.0, "regime": "BEAR", "positions": {}, "path": ""}

    cash = float(best_data.get("cash", best_data.get("available_cash", 0.0)) or 0.0)
    regime = str(best_data.get("regime", best_data.get("market_regime", "BEAR")) or "BEAR").upper()
    raw_pos = None
    for pk in ("positions", "holdings", "open_positions", "portfolio"):
        if pk in best_data:
            raw_pos = best_data[pk]
            break

    pos_map = {}
    if isinstance(raw_pos, dict):
        for tkr, info in raw_pos.items():
            if isinstance(info, (int, float)) and float(info) > 1e-6:
                pos_map[str(tkr).upper()] = {"ticker": str(tkr).upper(), "shares": float(info), "avg_price": 0.0}
                continue
            if not isinstance(info, dict):
                continue
            sh = float(info.get("shares", info.get("qty", info.get("quantity", 0))) or 0.0)
            if sh > 1e-6:
                item = dict(info)
                item["ticker"] = str(tkr).upper()
                item["shares"] = sh
                avg_px = float(info.get("avg_price", info.get("entry_price", info.get("avg_cost", info.get("buy_price", info.get("avg_entry", info.get("price", 0)))))) or 0.0)
                if avg_px <= 0 and info.get("cost_basis"):
                    avg_px = float(info["cost_basis"]) / sh
                item["avg_price"] = avg_px
                pos_map[str(tkr).upper()] = item
    elif isinstance(raw_pos, list):
        for info in raw_pos:
            if not isinstance(info, dict):
                continue
            tkr = str(info.get("ticker", info.get("symbol", "")) or "").upper()
            sh = float(info.get("shares", info.get("qty", info.get("quantity", 0))) or 0.0)
            if tkr and sh > 1e-6:
                item = dict(info)
                item["ticker"] = tkr
                item["shares"] = sh
                avg_px = float(info.get("avg_price", info.get("entry_price", info.get("avg_cost", info.get("buy_price", info.get("avg_entry", info.get("price", 0)))))) or 0.0)
                if avg_px <= 0 and info.get("cost_basis"):
                    avg_px = float(info["cost_basis"]) / sh
                item["avg_price"] = avg_px
                pos_map[tkr] = item

    return {"cash": cash, "regime": regime, "positions": pos_map, "path": best_path}

def _jrn_read_state():
    return _v3_load_account_snapshot()

def _jrn_load_meta():
    if not _jrn_os.path.exists(_JRN_META_PATH):
        return {}
    try:
        with open(_JRN_META_PATH, "r", encoding="utf-8-sig") as f:
            data = _jrn_json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _jrn_save_meta(meta):
    try:
        _jrn_os.makedirs(_jrn_os.path.dirname(_JRN_META_PATH), exist_ok=True)
        with open(_JRN_META_PATH, "w", encoding="utf-8") as f:
            _jrn_json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

def _jrn_classify_engine(ticker, explicit_engine=""):
    if explicit_engine:
        low = explicit_engine.strip().lower()
        if low in ("engine_a_breakout", "engine_a", "a") or "breakout" in low or "vcp" in low:
            return "Engine_A_Breakout"
        if low in ("engine_b_splg", "engine_b", "b") or "splg" in low or "spym" in low or "rsi" in low:
            return "Engine_B_SPLG"
        if low in ("engine_c_sgov", "engine_c", "c") or "sgov" in low or "cash" in low:
            return "Engine_C_SGOV"
        return explicit_engine.strip()
    t = str(ticker).upper()
    if t in ("SPLG", "SPYM"):
        return "Engine_B_SPLG"
    if t == "SGOV":
        return "Engine_C_SGOV"
    return "Engine_A_Breakout"
        return explicit_engine
    t = str(ticker).upper()
    if t in ("SPLG", "SPYM"):
        return "Engine_B_SPLG"
    if t == "SGOV":
        return "Engine_C_SGOV"
    return "Engine_A_Breakout"

def _jrn_lookup_pivot(ticker, explicit_pivot=None):
    if explicit_pivot is not None and explicit_pivot > 0:
        return float(explicit_pivot)
    t = str(ticker).upper()
    # 1) signals_audit.csv 최신 기록에서 피벗 탐색
    if _jrn_os.path.exists(_JRN_AUDIT_PATH):
        try:
            with open(_JRN_AUDIT_PATH, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(_jrn_csv.DictReader(f))
            for row in reversed(rows):
                if str(row.get("ticker", "")).upper() == t and row.get("pivot"):
                    pv = float(row["pivot"])
                    if pv > 0:
                        return pv
        except Exception:
            pass
    # 2) paper_logs 또는 루트의 후보/워치리스트 JSON에서 피벗 탐색
    for pattern in (_jrn_os.path.join("paper_logs", "*.json"), "*.json"):
        for fp in sorted(_jrn_glob.glob(pattern), reverse=True):
            bn = _jrn_os.path.basename(fp).lower()
            if any(k in bn for k in ("state", "meta", "positions")):
                continue
            try:
                with open(fp, "r", encoding="utf-8-sig") as f:
                    obj = _jrn_json.load(f)
                items = obj if isinstance(obj, list) else (obj.get("candidates") or obj.get("watchlist") or obj.get("signals") or [])
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict) and str(it.get("ticker", "")).upper() == t:
                            for pk in ("pivot", "pivot_price", "buy_point", "entry_pivot"):
                                if it.get(pk):
                                    pv = float(it[pk])
                                    if pv > 0:
                                        return pv
            except Exception:
                continue
    return None

def _jrn_next_trade_id(date_compact):
    seq = 1
    date_dash = f"{date_compact[:4]}-{date_compact[4:6]}-{date_compact[6:8]}"
    if _jrn_os.path.exists(_JRN_CSV_PATH):
        try:
            with open(_JRN_CSV_PATH, "r", encoding="utf-8-sig", newline="") as f:
                rows = list(_jrn_csv.DictReader(f))
            today_cnt = sum(1 for r in rows if str(r.get("date_kst", "")).strip() == date_dash)
            seq = today_cnt + 1
        except Exception:
            pass
    return f"TRD-{date_compact}-{seq:03d}"

def _jrn_print_summary_if_status():
    if len(_jrn_sys.argv) < 2 or _jrn_sys.argv[1].lower() != "status":
        return
    if not _jrn_os.path.exists(_JRN_CSV_PATH):
        return
    try:
        with open(_jrn_CSV_PATH, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(_jrn_csv.DictReader(f))
        sells = [r for r in rows if str(r.get("action", "")).upper() == "SELL" and r.get("net_pnl_usd")]
        if not sells:
            return
        wins = sum(1 for r in sells if float(r["net_pnl_usd"]) > 0)
        tot_usd = sum(float(r["net_pnl_usd"]) for r in sells)
        avg_pct = sum(float(r["net_pnl_pct"]) for r in sells if r.get("net_pnl_pct")) / len(sells)
        print(f" -> [매매일지 누적] 청산 {len(sells)}건 | 승률 {wins/len(sells)*100:.1f}% | 평균순수익률 {avg_pct:+.2f}% | 누적순손익 ${tot_usd:+.2f}")
    except Exception:
        pass

_JRN_EXTRAS = _jrn_extract_cli_extras()
_JRN_PRE_STATE = _jrn_read_state()
_JRN_ARGV_SNAP = list(_jrn_sys.argv)

def _jrn_finalize_hook():
    if len(_JRN_ARGV_SNAP) < 2:
        return
    cmd = _JRN_ARGV_SNAP[1].lower()
    if cmd == "status":
        _jrn_print_summary_if_status()
        return
    if cmd not in ("buy", "sell"):
        return

    post_state = _jrn_read_state()
    pre_pos = _JRN_PRE_STATE["positions"]
    post_pos = post_state["positions"]

    # 상태 변화가 없으면(인자 오류/--help 등) 기록하지 않음
    if pre_pos == post_pos and abs(post_state["cash"] - _JRN_PRE_STATE["cash"]) < 1e-6:
        return

    all_tkrs = set(pre_pos.keys()) | set(post_pos.keys())
    changed_tkr = ""
    for t in all_tkrs:
        sh0 = float(pre_pos.get(t, {}).get("shares", 0.0))
        sh1 = float(post_pos.get(t, {}).get("shares", 0.0))
        if abs(sh1 - sh0) > 1e-6:
            changed_tkr = t
            break
    if not changed_tkr:
        return

    sh0 = float(pre_pos.get(changed_tkr, {}).get("shares", 0.0))
    sh1 = float(post_pos.get(changed_tkr, {}).get("shares", 0.0))
    delta_sh = abs(sh1 - sh0)
    cash_diff = abs(post_state["cash"] - _JRN_PRE_STATE["cash"])

    # CLI 숫자 인자에서 정확한 체결가 보조 추출
    num_args = []
    for tok in _JRN_ARGV_SNAP[2:]:
        try:
            num_args.append(float(tok))
        except ValueError:
            pass
    exec_px = 0.0
    if len(num_args) >= 2:
        if abs(num_args[0] - delta_sh) < 1e-3:
            exec_px = num_args[1]
        elif abs(num_args[1] - delta_sh) < 1e-3:
            exec_px = num_args[0]
    if exec_px <= 0 and delta_sh > 0:
        exec_px = cash_diff / delta_sh

    now_kst = _jrn_dt.now(_JRN_KST)
    ts_str = now_kst.strftime("%Y-%m-%d %H:%M:%S")
    date_str = now_kst.strftime("%Y-%m-%d")
    trade_id = _jrn_next_trade_id(now_kst.strftime("%Y%m%d"))
    regime = post_state["regime"] or _JRN_PRE_STATE["regime"]
    meta = _jrn_load_meta()
    tkr_meta = meta.get(changed_tkr, {})

    engine = _jrn_classify_engine(changed_tkr, _JRN_EXTRAS["engine"] or tkr_meta.get("engine", ""))
    amount_usd = round(delta_sh * exec_px, 2)
    note = _JRN_EXTRAS["note"]

    if cmd == "buy":
        pivot_px = _jrn_lookup_pivot(changed_tkr, _JRN_EXTRAS["pivot"])
        if pivot_px and pivot_px > 0:
            slip_pct = ((exec_px - pivot_px) / pivot_px) * 100.0
            pv_str = f"{pivot_px:.2f}"
            sl_str = f"{slip_pct:+.2f}"
        else:
            pv_str = ""
            sl_str = ""

        avg_entry = float(post_pos.get(changed_tkr, {}).get("avg_price", exec_px))
        meta[changed_tkr] = {
            "engine": engine,
            "pivot": pivot_px if pivot_px else tkr_meta.get("pivot"),
            "entry_date": tkr_meta.get("entry_date") or date_str,
            "avg_entry_price": avg_entry,
        }
        _jrn_save_meta(meta)

        row = [
            trade_id, ts_str, date_str, "BUY", engine, changed_tkr,
            regime, f"{delta_sh:.4f}", f"{exec_px:.2f}", f"{amount_usd:.2f}",
            pv_str, sl_str, f"{avg_entry:.2f}", "", "", "", "", "", note
        ]
        summary_msg = (
            f"\n[매매일지 기록 완료] {trade_id} | BUY {changed_tkr} ({engine}) | "
            f"{delta_sh:.4f}주 @ ${exec_px:.2f} (${amount_usd:.2f})"
            + (f" | 피벗 ${pv_str} 대비 슬리피지 {sl_str}%" if pv_str else "")
        )
    else:
        avg_entry = float(pre_pos.get(changed_tkr, {}).get("avg_price", tkr_meta.get("avg_entry_price", exec_px)))
        pivot_px = _JRN_EXTRAS["pivot"] or tkr_meta.get("pivot")
        pv_str = f"{float(pivot_px):.2f}" if pivot_px else ""

        gross_usd = (exec_px - avg_entry) * delta_sh
        cost_basis_usd = avg_entry * delta_sh
        est_cost_usd = (cost_basis_usd + amount_usd) * (_JRN_ROUNDTRIP_COST_RATE / 2.0)
        net_usd = gross_usd - est_cost_usd
        gross_pct = (gross_usd / cost_basis_usd * 100.0) if cost_basis_usd > 0 else 0.0
        net_pct = (net_usd / cost_basis_usd * 100.0) if cost_basis_usd > 0 else 0.0

        ent_dt_str = str(pre_pos.get(changed_tkr, {}).get("entry_date") or tkr_meta.get("entry_date") or date_str)[:10]
        try:
            hold_days = max(0, (now_kst.date() - _jrn_dt.strptime(ent_dt_str, "%Y-%m-%d").date()).days)
        except Exception:
            hold_days = 0

        if not note:
            if net_pct >= 5.0:
                note = "1R이상_목표익절"
            elif net_pct >= 0.0:
                note = "순본절(Net-Zero)이상_방어"
            elif net_pct <= -5.0:
                note = "VCP손절(-5.5%)"
            else:
                note = "추세이탈_청산"

        if sh1 <= 1e-6 and changed_tkr in meta:
            del meta[changed_tkr]
            _jrn_save_meta(meta)

        row = [
            trade_id, ts_str, date_str, "SELL", engine, changed_tkr,
            regime, f"{delta_sh:.4f}", f"{exec_px:.2f}", f"{amount_usd:.2f}",
            pv_str, "", f"{avg_entry:.2f}", f"{gross_pct:+.2f}",
            f"{_JRN_ROUNDTRIP_COST_RATE * 100:.2f}", f"{net_pct:+.2f}",
            f"{net_usd:+.2f}", str(hold_days), note
        ]
        summary_msg = (
            f"\n[매매일지 기록 완료] {trade_id} | SELL {changed_tkr} ({engine}) | "
            f"{delta_sh:.4f}주 @ ${exec_px:.2f} | 평단 ${avg_entry:.2f} -> 순수익률 {net_pct:+.2f}% (${net_usd:+.2f}, 보유 {hold_days}일)"
        )

    _jrn_os.makedirs(_jrn_os.path.dirname(_JRN_CSV_PATH), exist_ok=True)
    file_exists = _jrn_os.path.exists(_JRN_CSV_PATH) and _jrn_os.path.getsize(_JRN_CSV_PATH) > 0
    with open(_JRN_CSV_PATH, "a", encoding="utf-8-sig", newline="") as f:
        wr = _jrn_csv.writer(f)
        if not file_exists:
            wr.writerow(_JRN_HEADERS)
        wr.writerow(row)
    print(summary_msg)

_jrn_atexit.register(_jrn_finalize_hook)
# === V3_JOURNAL_PATCH_END ===
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from broker_api import MockUSBroker

# --- [PATCH] 스나이퍼 익절·본절 잠금가 자동 계산 출력 ---
import os
import json
def _print_sniper_levels() -> None:
    _snap = _v3_load_account_snapshot()
    _regime = _snap["regime"]
    _items = list(_snap["positions"].values())
    print()
    print("=== [스나이퍼 익절 · 순본절(+0.3%) 잠금가 가이드] ===")
    if not _items:
        print(f"현재 보유 종목 없음 | 레짐: {_regime} (1종목 한도 8% = $108.00)")
        print(" -> 진입 후 규칙: -5.5% VCP 손절 | +3.0% 도달 시 순본절(+0.3%, 왕복비용 반영) 잠금 | +5.5%(1R) 50% 1차 익절 | 잔여 50% +11.0%(2R) 또는 20MA 이탈 청산")
        return
    hdr = f"{'티커':<6} | {'수량':>7} | {'평균단가':>9} | {'VCP손절(-5.5%)':>14} | {'본절발동(+3.0%)':>14} | {'순본절가(+0.3%)':>14} | {'1차익절(+5.5%)':>14} | {'2차목표(+11%)':>13}"
    print(hdr)
    print("-" * len(hdr))
    for _p in _items:
        _tkr = str(_p.get("ticker", "UNK"))
        _sh = float(_p.get("shares", 0))
        _avg = float(_p.get("avg_price", 0))
        if _avg <= 0:
            continue
        _stop = float(_p.get("stop_price", _p.get("stop", _p.get("suggested_stop", round(_avg * 0.945, 2)))) or round(_avg * 0.945, 2))
        _be_trig = _avg * 1.03
        _be_stop = _avg * 1.003
        _tp1 = _avg * 1.055
        _tp2 = _avg * 1.11
        print(f"{_tkr:<6} | {_sh:>7.4f} | ${_avg:>8.2f} | ${_stop:>13.2f} | ${_be_trig:>13.2f} | ${_be_stop:>13.2f} | ${_tp1:>13.2f} | ${_tp2:>12.2f}")
    print(" * +3.0% 도달 시 감시 손절가를 왕복수수료·슬리피지(~0.27%) 반영 순본절가(+0.3%)로 상향 | +5.5% 도달 시 50% 선익절 후 잔여 20MA 트레일링")

def print_usage() -> None:
    print("사용법:")
    print("  1) 잔고 조회 : python record_trade.py status")
    print("  2) 주수 매수 : python record_trade.py buy SWK 0.9651 111.90 \"돌파 진입\"")
    print("  3) 금액 매수 : python record_trade.py buy-usd SWK 108.00 111.90 \"돌파 진입\"")
    print("  4) 전량/부분 매도 : python record_trade.py sell SWK 0.9651 105.75 \"VCP -5.5% 손절\"")


def main() -> None:
    broker = MockUSBroker()
    if len(sys.argv) < 2 or sys.argv[1].lower() == "status":
        _print_sniper_levels()
        return

    action = sys.argv[1].lower()
    if len(sys.argv) < 5:
        print_usage()
        return

    ticker = sys.argv[2].upper()
    try:
        val1 = float(sys.argv[3])
        price = float(sys.argv[4])
    except ValueError:
        print(f"[입력 오류] 수량/금액({sys.argv[3]})과 단가({sys.argv[4]})에는 숫자만 입력해야 합니다.")
        print_usage()
        return

    if price <= 0 or val1 <= 0:
        print("[입력 오류] 수량/금액과 단가는 0보다 커야 합니다.")
        return

    reason = sys.argv[5] if len(sys.argv) > 5 else ("돌파 진입" if action in ("buy", "buy-usd") else "VCP 손절/익절 청산")

    if action == "buy":
        broker.buy_market(ticker=ticker, shares=val1, price=price, reason=reason)
    elif action == "buy-usd":
        shares = round(val1 / price, 4)
        print(f"[자동 환산] ${val1:.2f} ÷ ${price:.2f} = {shares:.4f}주")
        broker.buy_market(ticker=ticker, shares=shares, price=price, reason=reason)
    elif action == "sell":
        broker.sell_market(ticker=ticker, shares=val1, price=price, reason=reason)
    else:
        print(f"[입력 오류] 지원하지 않는 명령입니다: {action}")
        print_usage()


if __name__ == "__main__":
    main()
