import csv
import json
import os
from datetime import datetime

STATE_PATH = os.path.join("paper_logs", "paper_state.json")
CATALYST_PATH = os.path.join("paper_logs", "catalyst_scores.json")
TRADES_PATH = os.path.join("paper_logs", "paper_trades.csv")
BRIEF_OUT_PATH = os.path.join("paper_logs", "daily_brief_latest.txt")

SAFE_CASH_TICKERS = {"SGOV", "BIL", "SHV"}
MAX_OPEN_HEAT_PCT = 3.50
ONE_R_TARGET_PCT = 6.00


def _load_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _load_catalyst_scores() -> dict[str, float]:
    raw = _load_json(CATALYST_PATH, {})
    scores: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict):
                sc = float(v.get("score", 0.0) or 0.0)
            elif isinstance(v, (int, float)):
                sc = float(v)
            else:
                sc = 0.0
            scores[str(k).upper()] = sc
    return scores


def _load_recent_trades(limit: int = 3) -> list[dict]:
    if not os.path.exists(TRADES_PATH):
        return []
    try:
        with open(TRADES_PATH, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        return rows[-limit:] if rows else []
    except Exception:
        return []


def build_daily_brief() -> str:
    state = _load_json(STATE_PATH, None)
    if not isinstance(state, dict):
        return "[알림] paper_logs/paper_state.json 파일이 아직 생성되지 않았습니다."

    init_cash = float(state.get("initial_cash", 1350.0) or 1350.0)
    cash = float(state.get("cash", 0.0) or 0.0)
    holdings = state.get("holdings", {}) or {}
    last_prices = state.get("last_prices", {}) or {}
    updated_kst = str(state.get("updated_kst", datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    cat_scores = _load_catalyst_scores()

    sgov_val = 0.0
    sgov_shares = 0.0
    equity_rows = []
    equity_val = 0.0
    open_heat_usd = 0.0

    for tkr_raw, info in holdings.items():
        if not isinstance(info, dict):
            continue
        tkr = str(tkr_raw).upper()
        shares = float(info.get("shares", 0.0) or 0.0)
        if shares <= 0:
            continue
        avg_px = float(info.get("avg_price", 0.0) or 0.0)
        cur_px = float(last_prices.get(tkr, avg_px) or avg_px)
        stop_px = float(info.get("stop_price", avg_px * 0.945) or (avg_px * 0.945))
        mkt_val = shares * cur_px

        if tkr in SAFE_CASH_TICKERS:
            sgov_val += mkt_val
            sgov_shares += shares
            continue

        equity_val += mkt_val
        cost_val = shares * avg_px
        pnl_usd = mkt_val - cost_val
        pnl_pct = ((cur_px / avg_px) - 1.0) * 100.0 if avg_px > 0 else 0.0
        be_armed = bool(info.get("be_armed", False)) or (stop_px >= avg_px * 0.999)
        pyramided = bool(info.get("pyramided", False))
        eight_wk = bool(info.get("eight_week_hold", False))

        if not be_armed and stop_px < avg_px:
            open_heat_usd += shares * (avg_px - stop_px)

        sc = cat_scores.get(tkr, 0.0)
        tier_lbl = "TIER_1" if sc >= 85.0 else "일반"
        r_prog = min(999.0, max(-999.0, (pnl_pct / ONE_R_TARGET_PCT) * 100.0))

        tags = [tier_lbl]
        if be_armed:
            tags.append("BE잠금")
        if pyramided:
            tags.append("피라미딩")
        if eight_wk:
            tags.append("8주보유")

        equity_rows.append({
            "ticker": tkr,
            "shares": shares,
            "avg_px": avg_px,
            "cur_px": cur_px,
            "stop_px": stop_px,
            "mkt_val": mkt_val,
            "pnl_usd": pnl_usd,
            "pnl_pct": pnl_pct,
            "r_prog": r_prog,
            "be_armed": be_armed,
            "tags": "/".join(tags),
        })

    tot_equity = cash + sgov_val + equity_val
    tot_pnl_usd = tot_equity - init_cash
    tot_pnl_pct = ((tot_equity / init_cash) - 1.0) * 100.0 if init_cash > 0 else 0.0

    heat_pct = (open_heat_usd / tot_equity * 100.0) if tot_equity > 0 else 0.0
    rem_heat_pct = max(0.0, MAX_OPEN_HEAT_PCT - heat_pct)
    est_new_slots = int(rem_heat_pct // 0.84)  # 14% 슬롯 × 6.0% 초기손절 = 0.84% 리스크 기준

    lines = [
        "=" * 94,
        f" [Minervini V5.3_G-14_50MA_COMP_H08_P80 일일 브리핑] 기준시각: {updated_kst} KST",
        "=" * 94,
        f" 1. 총 평가자산 : ${tot_equity:,.2f} (초기원금 대비 {tot_pnl_usd:>+7.2f}$ / {tot_pnl_pct:>+6.2f}%)",
        f"    - 자산 구성 : 주식 ${equity_val:,.2f} ({equity_val/tot_equity*100 if tot_equity else 0:.1f}%) | "
        f"SGOV ${sgov_val:,.2f} ({sgov_shares:.4f}주) | 예수금 ${cash:,.2f}",
        f" 2. Open Heat   : {heat_pct:.2f}% / {MAX_OPEN_HEAT_PCT:.2f}% "
        f"(잔여 여유 {rem_heat_pct:.2f}% -> 14% 슬롯 신규 최대 {est_new_slots}종목 가능)",
    ]

    if not equity_rows:
        lines.append(" 3. 보유 주식   : 0종목 (전액 SGOV·현금 대기 중 — 상승장 돌파 신호 대기)")
    else:
        lines.append(f" 3. 보유 주식 ({len(equity_rows)}종목):")
        for r in sorted(equity_rows, key=lambda x: x["pnl_pct"], reverse=True):
            stop_txt = f"BE ${r['stop_px']:.2f}" if r["be_armed"] else f"손절 ${r['stop_px']:.2f}"
            lines.append(
                f"    * {r['ticker']:<6} | {r['shares']:>6.2f}주 | "
                f"${r['avg_px']:>7.2f} -> ${r['cur_px']:>7.2f} ({r['pnl_pct']:>+6.2f}%, {r['pnl_usd']:>+6.2f}$) | "
                f"{stop_txt} | 1R진행 {r['r_prog']:>5.0f}% [{r['tags']}]"
            )

    recent_trades = _load_recent_trades(limit=3)
    if recent_trades:
        lines.append(" 4. 최근 체결 내역 (최근 최대 3건):")
        for tr in recent_trades:
            low_map = {str(k).strip().lower(): str(v).strip() for k, v in tr.items() if k is not None and v is not None and str(v).strip() != ""}
            dt_s = next((v for k, v in low_map.items() if any(w in k for w in ("time", "date", "kst", "dt"))), "-")
            side = next((v for k, v in low_map.items() if any(w in k for w in ("side", "action", "type"))), "-")
            t_sym = next((v for k, v in low_map.items() if any(w in k for w in ("ticker", "symbol", "code"))), "-")
            px_raw = next((v for k, v in low_map.items() if any(w in k for w in ("price", "px"))), "")
            sh_raw = next((v for k, v in low_map.items() if any(w in k for w in ("share", "qty", "quantity"))), "")
            rsn = next((v for k, v in low_map.items() if any(w in k for w in ("reason", "note", "tag", "strategy"))), "")
            px_txt = f"@ ${float(px_raw):.2f}" if px_raw.replace(".", "", 1).isdigit() else (f"@ ${px_raw}" if px_raw else "")
            sh_txt = f"({float(sh_raw):.4f}주)" if sh_raw.replace(".", "", 1).isdigit() else ""
            lines.append(f"    - [{dt_s}] {side} {t_sym} {sh_txt} {px_txt} {rsn}".replace("  ", " ").strip())

    lines.append("=" * 94)
    return "\n".join(lines)


if __name__ == "__main__":
    report = build_daily_brief()
    print(report)
    os.makedirs(os.path.dirname(BRIEF_OUT_PATH), exist_ok=True)
    with open(BRIEF_OUT_PATH, "w", encoding="utf-8") as f:
        f.write(report + "\n")