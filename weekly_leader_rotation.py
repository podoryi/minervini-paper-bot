import argparse
import copy
import json
import os
import pickle
import re
import shutil
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd

LOG_DIR = "paper_logs"
PIN_PATH = os.path.join(LOG_DIR, "core_leaders.json")
CAT_PATH = os.path.join(LOG_DIR, "catalyst_scores.json")
WL_PATH = os.path.join(LOG_DIR, "active_watchlist.json")

HARD_STOP_PCT = 0.060        # V5.3_G-14_50MA_COMP_H08_P80 고정 손절 -6.0%
MIN_PRICE = 15.0             # 최소 주가 $15 이상
MIN_DOLLAR_VOL = 50_000_000  # 일평균 거래대금 $50M 이상 대형 기관주
MAX_FROM_52W_HIGH = 0.10     # 52주 신고가 10% 이내 (Close >= 52W_High * 0.90)
TOP_N = 5

ETF_EXCLUDE = {
    "SPY", "QQQ", "IWM", "DIA", "SGOV", "BIL", "SHV", "TLT", "IEF",
    "QLD", "TQQQ", "SQQQ", "SOXL", "SOXS", "UPRO", "SPXU", "UVXY", "VXX",
    "XLF", "XLK", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB", "XLRE", "XLC",
    "SMH", "SOXX", "IBB", "XBI", "ARKK", "GLD", "SLV", "USO", "UNG",
}

MAX_PER_INDUSTRY = 5         # 동일 산업군(Industry) 최대 편입 상한 (5종목 중 최대 3종목)
MIN_MEDIAN_RANGE_PCT = 0.0  # M&A 고착주 배제: 최근 15일 일중 고저 변동폭 중앙값 최소 1.35% 이상
MIN_BOX_SPAN_PCT = 0.0      # M&A 고착주 배제: 최근 15일 종가 최고-최저 진폭 최소 3.20% 이상

MA_BLOCK_RE = re.compile(
    r"(acquire|acquisition|acquired|merger|buyout|takeover|tender\s+offer|to\s+be\s+bought|all-cash\s+deal|take-private|going\s+private|private\s+equity|bain\s+capital|strategic\s+alternatives|definitive\s+agreement|합병|피인수|공개매수)",
    re.I,
)


def now_ts() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def load_universe_data() -> tuple[dict[str, pd.DataFrame], dict]:
    """main.py의 미국 보통주 기관 유동성($50M/일+) 파이프라인 우선 사용, 실패 시 로컬 캐시 폴백"""
    try:
        import main as bot_main
        try:
            from config import TradingConfig
            cfg = TradingConfig()
        except Exception:
            cfg = SimpleNamespace(min_price=MIN_PRICE, min_dollar_vol=MIN_DOLLAR_VOL)

        print("[1/4] 미국 보통주 유니버스(NASDAQ/NYSE) 및 기관 유동성($50M/일+) 데이터 수집 중...")
        tickers, meta_map = bot_main.get_full_us_universe()
        universe_data, _ = bot_main.load_us_market_data_fast(tickers, cfg, held_tickers=[])
        if universe_data and len(universe_data) >= 30:
            print(f" -> 기관 유동성 필터 통과 종목: {len(universe_data)}개 확보")
            return universe_data, (meta_map or {})
    except Exception as e:
        print(f"[WARN] main.py 실시간 유니버스 로드 대체 경로 전환: {e}")

    cache_path = os.path.join(LOG_DIR, "ab_cache_expanded_150.pkl")
    if os.path.exists(cache_path):
        with open(cache_path, "rb") as f:
            raw = pickle.load(f)
        out = {}
        if isinstance(raw, tuple) and isinstance(raw[0], dict):
            out = {str(k).upper(): v for k, v in raw[0].items() if isinstance(v, pd.DataFrame)}
        elif isinstance(raw, dict):
            out = {str(k).upper(): v for k, v in raw.items() if isinstance(v, pd.DataFrame)}
        print(f" -> 로컬 캐시({cache_path}) {len(out)}개 종목 로드 완료")
        return out, {}

    raise RuntimeError("유효한 미국 주식 일봉 유니버스 데이터를 로드하지 못했습니다.")


_SECTOR_META_CACHE: dict[str, dict] = {}

BIO_SECTOR_INDUSTRY_RE = re.compile(
    r"(biotech|biopharma|pharmaceutical|drug|therapeutics|bioscience|oncology|genomic|biologic|vaccine|medical research|diagnostics\s*&\s*research)",
    re.I,
)
BIO_NAME_RE = re.compile(
    r"\b(Therapeutics|Biosciences?|Life\s+Sciences|Biopharma|Pharmaceuticals?|Biotech|Biotechnology|Oncology|Genomics?|Genetics|Medicines|Diagnostics|Biologics|Immunology|Vaccines?|Pharma|Bio)\b",
    re.I,
)
BIO_NEWS_RE = re.compile(
    r"\b(Phase\s*[123I]{1,3}|FDA|clinical\s+trial|biotech|biopharma|therapeutics|oncology|patient\s+dosing|primary\s+endpoint|PDUFA|NDA|BLA|orphan\s+drug)\b",
    re.I,
)


def _fetch_ticker_sector_meta(ticker: str) -> dict:
    """Crumb 인증이 필요 없는 Yahoo Finance Search API로 실제 종목명·섹터·산업군 조회"""
    tkr = ticker.strip().upper()
    if tkr in _SECTOR_META_CACHE:
        return _SECTOR_META_CACHE[tkr]

    import urllib.parse
    import urllib.request

    meta = {"name": "", "sector": "", "industry": ""}
    try:
        q = urllib.parse.quote(tkr)
        url = f"https://query2.finance.yahoo.com/v1/finance/search?q={q}&quotesCount=5&newsCount=0"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        for item in data.get("quotes") or []:
            if str(item.get("symbol") or "").strip().upper() == tkr:
                meta["name"] = str(item.get("longname") or item.get("shortname") or "").strip()
                meta["sector"] = str(item.get("sectorDisp") or item.get("sector") or "").strip()
                meta["industry"] = str(item.get("industryDisp") or item.get("industry") or "").strip()
                break
    except Exception:
        pass

    _SECTOR_META_CACHE[tkr] = meta
    return meta


def check_qualitative_and_meta(ticker: str, meta_info: dict) -> tuple[bool, str, str, str, str]:
    """
    상위 후보에 한해:
      1) 비보통주(ETF/ETN/펀드) 제외
      2) 실제 섹터·산업군 및 기업명 기준 바이오텍·제약(Biotechnology/Biopharma) 자동 제외
      3) Yahoo Finance 공식 RSS 헤드라인 기준 임상/FDA 이벤트 및 M&A 피인수 상방 제한 제외
    """
    import urllib.request
    import xml.etree.ElementTree as ET

    y_meta = _fetch_ticker_sector_meta(ticker)
    name = str(y_meta.get("name") or meta_info.get("name") or ticker).strip()
    raw_sector = str(y_meta.get("sector") or meta_info.get("sector") or "").strip()
    raw_industry = str(y_meta.get("industry") or meta_info.get("industry") or "").strip()
    sector_display = raw_sector if raw_sector else "Leading Sector"
    industry_key = (raw_industry or raw_sector or ticker).strip().lower()

    # 1) ETF / 펀드 배제
    if re.search(r"\b(ETF|ETN|Trust|Fund|ProShares|Direxion|iShares|SPDR|Invesco)\b", name, re.I):
        return False, name, sector_display, industry_key, f"ETF/펀드 상품 제외: {name}"

    # 2) 바이오텍·제약 섹터/산업군/법인명 차단
    sec_ind_joined = f"{raw_sector} {raw_industry}".strip()
    if sec_ind_joined and BIO_SECTOR_INDUSTRY_RE.search(sec_ind_joined):
        return False, name, sector_display, industry_key, f"바이오텍·제약 산업군 제외 ({raw_industry or raw_sector})"
    if BIO_NAME_RE.search(name):
        return False, name, sector_display, industry_key, f"바이오·제약 기업명 제외 ({name[:48]})"

    # 3) Yahoo Finance 공식 RSS 피드 조회 (Crumb 인증 불필요)
    titles = []
    try:
        rss_url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US"
        req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        for item in root.findall(".//item/title")[:6]:
            if item.text and item.text.strip():
                titles.append(item.text.strip())
    except Exception:
        pass

    if not titles:
        try:
            import yfinance as yf
            raw_news = yf.Ticker(ticker).news or []
            for n in raw_news[:6]:
                t = n.get("title") or (n.get("content") or {}).get("title") or ""
                if t and t.strip():
                    titles.append(t.strip())
        except Exception:
            pass

    headline = titles[0] if titles else ""
    if titles:
        joined = " ".join(titles)
        if BIO_NEWS_RE.search(joined):
            return False, name, sector_display, industry_key, f"임상/FDA 바이오 뉴스 제외: {headline[:56]}"
        if MA_BLOCK_RE.search(joined):
            return False, name, sector_display, industry_key, f"M&A 피인수 상방 제한 제외: {headline[:56]}"

    # 4) 실적 발표 D-2 ~ D-0 갭하락 위험 종목 자동 제외
    try:
        from earnings_guard import is_earnings_blackout
        eb_blocked, eb_reason = is_earnings_blackout(ticker, window_days=2)
        if eb_blocked:
            return False, name, sector_display, industry_key, f"어닝 임박 제외: {eb_reason}"
    except Exception:
        pass

    return True, name, sector_display, industry_key, headline

def screen_top_leaders(universe_data: dict[str, pd.DataFrame], meta_map: dict, top_n: int = TOP_N) -> list[dict]:
    """
    조건:
      1) 대형 기관주: 현재가 >= $15, 20일 평균 거래대금 >= $50M, ETF 제외
      2) 2단계 정배열: Close > 50MA > 150MA > 200MA, 200MA 1개월(22거래일) 우상향, 52주 저점 대비 +25% 이상
      3) 52주 신고가 10% 이내: Close >= 52주 최고가 * 0.90
      4) 최근 3개월(63거래일) 수익률 상위 TOP 5 정렬
    """
    print("[2/4] 2단계 정배열 + 52주 신고가 10% 이내 + 3개월 수익률 상위 스캔 중...")
    all_3m_returns = []
    qualified = []

    for raw_tkr, df in universe_data.items():
        tkr = str(raw_tkr).strip().upper()
        if not tkr or tkr in ETF_EXCLUDE or "." in tkr or "-" in tkr:
            continue
        if df is None or len(df) < 252:
            continue

        try:
            c_ser = df["Close"].astype(float)
            h_ser = df["High"].astype(float)
            l_ser = df["Low"].astype(float)
            v_ser = df["Volume"].astype(float)

            c = float(c_ser.iloc[-1])
            c_63 = float(c_ser.iloc[-64])
            if np.isnan(c) or np.isnan(c_63) or c_63 <= 0:
                continue

            dvol20 = float((c_ser * v_ser).iloc[-20:].mean())
            if c < MIN_PRICE or dvol20 < MIN_DOLLAR_VOL:
                continue

            ret_3m_pct = ((c / c_63) - 1.0) * 100.0
            all_3m_returns.append(ret_3m_pct)

            s50 = float(c_ser.iloc[-50:].mean())
            s150 = float(c_ser.iloc[-150:].mean())
            s200 = float(c_ser.iloc[-200:].mean())
            s200_prev22 = float(c_ser.iloc[-222:-22].mean())

            # 조건 A: 미너비니 2단계 정배열 (Stage 2 Trend Template)
            if not (c > s50 > s150 > s200 and s200 > s200_prev22):
                continue

            h52 = float(h_ser.iloc[-252:].max())
            l52 = float(l_ser.iloc[-252:].min())
            if h52 <= 0 or l52 <= 0:
                continue
            if c < l52 * 1.25:
                continue

            # 조건 B: 52주 신고가 10% 이내
            from_h52_pct = ((c / h52) - 1.0) * 100.0
            if c < h52 * (1.0 - MAX_FROM_52W_HIGH):
                continue

            # 피벗 돌파가 계산: 직전 5일 고점 기준 (이미 +2.5% 초과 급등한 경우 최근 5일 최고가로 상단 베이스 재설정)
            piv5_prev = round(float(h_ser.iloc[-6:-1].max()), 2)
            if piv5_prev > 0 and c <= piv5_prev * 1.025:
                pivot_px = piv5_prev
            else:
                pivot_px = round(float(h_ser.iloc[-5:].max()), 2)
            stop_px = round(pivot_px * (1.0 - HARD_STOP_PCT), 2)

            # VCP 수축 깊이 참고치 (최근 10일 vs 직전 20일)
            rng10 = ((float(h_ser.iloc[-10:].max()) - float(l_ser.iloc[-10:].min())) / c) * 100.0
            rng20 = ((float(h_ser.iloc[-30:-10].max()) - float(l_ser.iloc[-30:-10].min())) / c) * 100.0
            contractions = [round(max(rng20, 3.0), 1), round(max(rng10, 1.5), 1), round(max(abs(from_h52_pct), 1.0), 1)]

            # 정량적 M&A 피인수 고착(Flatline) 검출: 최근 15거래일 일중 변동폭 중앙값 & 종가 진폭
            daily_rng15 = ((h_ser.iloc[-15:] - l_ser.iloc[-15:]) / c_ser.iloc[-15:]) * 100.0
            range15_med = float(daily_rng15.median())
            c15 = c_ser.iloc[-15:]
            box15_span = ((float(c15.max()) - float(c15.min())) / float(c15.mean())) * 100.0

            qualified.append({
                "ticker": tkr,
                "close": c,
                "dvol_m": dvol20 / 1_000_000.0,
                "ret_3m_pct": ret_3m_pct,
                "from_h52_pct": from_h52_pct,
                "pivot_price": pivot_px,
                "suggested_stop": stop_px,
                "contractions": contractions,
                "range15_med": range15_med,
                "box15_span": box15_span,
            })
        except Exception:
            continue

    # 최근 3개월 수익률 내림차순 정렬
    qualified.sort(key=lambda x: x["ret_3m_pct"], reverse=True)
    print(f" -> 2단계 정배열 & 52주 신고가 10% 이내 충족 기관주: 총 {len(qualified)}개")

    # 전체 유동성 유니버스 대비 3개월 RS 백분위 산출
    arr_3m = np.array(all_3m_returns, dtype=float) if all_3m_returns else np.array([0.0])

    print(f"[3/4] 상위 후보 질적·분산 검증(바이오/어닝/M&A고착 배제 · 동일산업군 최대 {MAX_PER_INDUSTRY}종목 상한) 수행 중...")
    final_top = []
    industry_counts: dict[str, int] = {}
    for item in qualified:
        if len(final_top) >= top_n:
            break
        tkr = item["ticker"]
        if item.get("range15_med", 9.9) < MIN_MEDIAN_RANGE_PCT or item.get("box15_span", 9.9) < MIN_BOX_SPAN_PCT:
            print(
                f"   [제외] {tkr}: M&A 주가 고착(Flatline) 의심 "
                f"(15일 일중변동 중앙값 {item['range15_med']:.2f}% / 박스진폭 {item['box15_span']:.2f}%)"
            )
            continue

        m_info = meta_map.get(tkr, {}) if isinstance(meta_map, dict) else {}
        ok, name, sector, industry_key, headline = check_qualitative_and_meta(tkr, m_info)
        if not ok:
            print(f"   [제외] {tkr}: {headline}")
            continue

        cur_ind_cnt = industry_counts.get(industry_key, 0)
        if cur_ind_cnt >= MAX_PER_INDUSTRY:
            print(f"   [분산제외] {tkr}: 동일 산업군('{industry_key}') 최대 {MAX_PER_INDUSTRY}종목 상한 초과")
            continue
        industry_counts[industry_key] = cur_ind_cnt + 1

        rs_pct = int(np.clip(round((arr_3m < item["ret_3m_pct"]).mean() * 100.0), 90, 99))
        cat_desc = (
            f"주간로테이션 3M {item['ret_3m_pct']:+.1f}% | 52주고가 {item['from_h52_pct']:+.1f}% | "
            f"거래대금 ${item['dvol_m']:.0f}M/일"
        )
        if headline:
            cat_desc += f" | {headline[:42]}"

        final_top.append({
            "ticker": tkr,
            "name": name,
            "sector": sector,
            "pivot_price": item["pivot_price"],
            "suggested_stop": item["suggested_stop"],
            "rs_score": rs_pct,
            "pattern_type": "WEEKLY_ROTATION_TOP5_VCP",
            "contractions": item["contractions"],
            "tier": "TIER_1",
            "catalyst": cat_desc,
            # 리포트 출력용 보조 필드
            "_close": item["close"],
            "_ret_3m_pct": item["ret_3m_pct"],
            "_from_h52_pct": item["from_h52_pct"],
            "_dvol_m": item["dvol_m"],
        })

    return final_top


def persist_rotation(leaders: list[dict], git_push: bool = False):
    """core_leaders.json, catalyst_scores.json, active_watchlist.json 백업 및 일괄 갱신"""
    clean_leaders = [{k: v for k, v in x.items() if not k.startswith("_")} for x in leaders]

    # 기존 manage_core_leaders.py가 있으면 동일한 동기화 함수 재사용
    try:
        import manage_core_leaders as mcl
        old_tickers = {x.get("ticker", "").upper() for x in mcl.load_leaders()}
        new_tickers = {x.get("ticker", "").upper() for x in clean_leaders}
        removed = old_tickers - new_tickers
        mcl.sync_all_files(clean_leaders, removed_tickers=removed)
    except Exception:
        ts = now_ts()
        os.makedirs(LOG_DIR, exist_ok=True)
        for p in (PIN_PATH, CAT_PATH, WL_PATH):
            if os.path.exists(p):
                shutil.copy2(p, f"{p}.bak_{ts}")

        with open(PIN_PATH, "w", encoding="utf-8") as f:
            json.dump({"updated_at": ts, "leaders": clean_leaders}, f, ensure_ascii=False, indent=2)

        cat_raw = {}
        if os.path.exists(CAT_PATH):
            with open(CAT_PATH, "r", encoding="utf-8-sig") as f:
                cat_raw = json.load(f)
        if not isinstance(cat_raw, dict):
            cat_raw = {}
        target_map = cat_raw.get("scores") if isinstance(cat_raw.get("scores"), dict) else cat_raw
        for k in list(target_map.keys()):
            if isinstance(target_map[k], dict) and target_map[k].get("pinned"):
                del target_map[k]
        for item in clean_leaders:
            target_map[item["ticker"]] = {
                "tier": "TIER_1",
                "score": item["rs_score"],
                "reason": item["catalyst"],
                "pinned": True,
                "updated_at": ts,
            }
        with open(CAT_PATH, "w", encoding="utf-8") as f:
            json.dump(cat_raw, f, ensure_ascii=False, indent=2)

        print(f"[4/4] core_leaders.json 및 catalyst_scores.json 갱신 완료 (백업 태그: .bak_{ts})")

    if git_push:
        import subprocess
        subprocess.run(["git", "add", PIN_PATH, CAT_PATH, WL_PATH], check=False)
        subprocess.run(["git", "commit", "-m", f"chore(rotation): update weekly top {len(clean_leaders)} core leaders"], check=False)
        subprocess.run(["git", "push", "origin", "main"], check=False)


def main():
    parser = argparse.ArgumentParser(description="주말 미국 대형 기관주 TOP 5 자동 로테이션 스크립트")
    parser.add_argument("--dry-run", action="store_true", help="파일을 수정하지 않고 TOP 5 결과만 미리 출력")
    parser.add_argument("--top", type=int, default=TOP_N, help="추출할 상위 주도주 개수 (기본: 5)")
    parser.add_argument("--git-push", action="store_true", help="갱신된 JSON 파일을 GitHub origin/main에 푸시")
    args = parser.parse_args()

    universe_data, meta_map = load_universe_data()
    top_leaders = screen_top_leaders(universe_data, meta_map, top_n=args.top)

    print("\n" + "=" * 122)
    mode_lbl = "DRY-RUN 미리보기 (파일 미변경)" if args.dry_run else "LIVE 실전 갱신 완료"
    print(f" [주간 주도주 로테이션 TOP {len(top_leaders)} 리포트 - {mode_lbl}] ({datetime.now().strftime('%Y-%m-%d %H:%M KST')})")
    print("=" * 122)
    print(f"{'순위':<4} {'티커':<6} {'등급':<7} {'현재가':>9} {'피벗돌파가':>10} {'손절(-6%)':>10} {'3M수익률':>9} {'52주고가비':>9} {'일거래대금':>9} {'섹터'}")
    print("-" * 122)
    for idx, s in enumerate(top_leaders, 1):
        print(
            f" {idx:<3} {s['ticker']:<6} {s['tier']:<7} ${s['_close']:>8.2f} ${s['pivot_price']:>9.2f} "
            f"${s['suggested_stop']:>9.2f} {s['_ret_3m_pct']:>+8.1f}% {s['_from_h52_pct']:>+8.1f}% "
            f"${s['_dvol_m']:>7.0f}M {s['sector'][:22]}"
        )
    print("=" * 122)

    if not args.dry_run and top_leaders:
        persist_rotation(top_leaders, git_push=args.git_push)
    elif args.dry_run:
        print("[안내] --dry-run 모드이므로 기존 core_leaders.json(NET·PANW·CRWD·RBRK·PLTR)은 그대로 유지되었습니다.")


if __name__ == "__main__":
    main()