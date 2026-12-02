#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Minervini V3.3 재료 강도(Catalyst Strength) & 신선도 자동 평가 엔진 (catalyst_scorer.py)
- active_watchlist.json 전체 후보의 최신 뉴스(yfinance)와 펀더멘털 메타데이터를 결합해
  [이벤트 강도 x 신선도 감쇠 + 펀더멘털 시너지 - SEO 노이즈] 공식으로 0~100점 채점합니다.
- TIER_1 (70점 이상): 실시간 돌파 감시 자동 승인
- TIER_2 (50~69점) : 보조 관찰군 (기본 실시간 알림 제외)
- NOISE  (50점 미만): SEO 기사 및 재료 소멸 종목 자동 차단
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

try:
    import yfinance as yf
except ImportError:
    yf = None

KST = timezone(timedelta(hours=9))
LOG_DIR = "paper_logs"
WL_PATH = os.path.join(LOG_DIR, "active_watchlist.json")
SCORES_PATH = os.path.join(LOG_DIR, "catalyst_scores.json")
MANUAL_PATH = os.path.join(LOG_DIR, "catalyst_notes.json")
ARCHETYPES_PATH = "minervini_archetypes.json"

TIER1_THRESHOLD = 70.0
TIER2_THRESHOLD = 50.0

# 자동 생성 SEO/시황 요약 기사 판별 정규식
SEO_NOISE_PATTERNS = [
    r"here['’]?s why",
    r"here['’]?s what fuels",
    r"fair value",
    r"upgraded to (?:strong )?buy",
    r"downgraded to",
    r"flashed golden cross",
    r"do you buy\?",
    r"read this before",
    r"market report \d{4}",
    r"industry outlook highlights",
    r"why is .+ up \d",
    r"bargain on cash flow",
    r"fine tune turnaround",
    r"positioned to benefit",
    r"hopes build",
    r"stocks to watch",
    r"wall street analysts think .+ could surge",
    r"what does it mean for the stock",
]
SEO_RE = re.compile("|".join(SEO_NOISE_PATTERNS), re.IGNORECASE)

BUYOUT_TARGET_RE = re.compile(
    r"\b(?:agrees to be acquired|to be acquired by|all-cash buyout|buyout agreement|tender offer to acquire|going[- ]private transaction)\b",
    re.IGNORECASE,
)

# 하드 카탈리스트 키워드 규칙 (우선순위 순)
EVENT_RULES = [
    # S-Tier (+60점): 지수 편입, 최종 승인, M&A
    (
        "S-Tier(지수편입)",
        60.0,
        re.compile(r"\b(?:joins the s&p|s&p\s*500|s&p\s*400|nasdaq[- ]100|added to the s&p|index inclusion)\b", re.I),
    ),
    (
        "S-Tier(FDA/CE최종승인)",
        60.0,
        re.compile(r"\b(?:fda approv|receives fda|ce mark|breakthrough therapy|marketing authorization)\b", re.I),
    ),
    (
        "S-Tier(M&A/인수합병)",
        60.0,
        re.compile(r"\b(?:to acquire|agrees to be acquired|buyout|merger agreement|tender offer)\b", re.I),
    ),
    # A-Tier (+45점): 가이던스 상향, FDA 허가 접수/임상3상, 대형 수주/자사주매입
    (
        "A-Tier(가이던스상향)",
        45.0,
        re.compile(r"\b(?:raises? (?:full[- ]year |annual |revenue |eps )?guidance|raised (?:revenue |eps )?guidance|boosts? outlook|hikes? forecast)\b", re.I),
    ),
    (
        "A-Tier(FDA접수/임상성공)",
        45.0,
        re.compile(r"\b(?:fda acceptance|sbla|nda acceptance|pdufa|phase 3 (?:positive|meets|success)|primary endpoint)\b", re.I),
    ),
    (
        "A-Tier(대형수주/자사주)",
        45.0,
        re.compile(r"\b(?:contract award|awarded \$|supply agreement|strategic partnership|share repurchase|buyback program)\b", re.I),
    ),
    # B-Tier (+30점): 실적 서프라이즈
    (
        "B-Tier(어닝서프라이즈)",
        30.0,
        re.compile(r"\b(?:beats? (?:q[1-4] )?(?:earnings|estimates|eps|revenue)|tops (?:q[1-4] )?estimates|earnings surprise)\b", re.I),
    ),
    # B-Tier (+25점): 분기 실적 기반 애널리스트 목표가 상향 (Fair Value SEO 오차단 방지)
    (
        "B-Tier(실적기반목표가상향)",
        25.0,
        re.compile(r"\b(?:q[1-4][- ]driven|after q[1-4]|earnings[- ]driven)\b.*\b(?:target increase|price target|target raised|target hike|upgrade)\b", re.I),
    ),
]


def _extract_yf_news_items(ticker: str, max_items: int = 8) -> list[dict]:
    """yfinance 최신/구버전 스키마를 모두 지원하여 (title, pub_dt_utc, publisher) 추출"""
    if yf is None:
        return []
    out = []
    try:
        raw_news = yf.Ticker(ticker).news or []
        for item in raw_news[:max_items]:
            if not isinstance(item, dict):
                continue
            content = item.get("content") if isinstance(item.get("content"), dict) else item
            title = str(content.get("title") or item.get("title") or "").strip()
            if not title:
                continue

            pub_dt = None
            ts_unix = item.get("providerPublishTime")
            if isinstance(ts_unix, (int, float)) and ts_unix > 0:
                pub_dt = datetime.fromtimestamp(float(ts_unix), tz=timezone.utc)
            else:
                pub_str = str(content.get("pubDate") or content.get("displayTime") or "").strip()
                if pub_str:
                    try:
                        pub_dt = datetime.fromisoformat(pub_str.replace("Z", "+00:00"))
                    except ValueError:
                        pub_dt = None

            provider = content.get("provider") if isinstance(content.get("provider"), dict) else {}
            publisher = str(provider.get("displayName") or item.get("publisher") or "").strip()
            out.append({"title": title, "pub_dt": pub_dt, "publisher": publisher})
    except Exception:
        pass
    return out


def _freshness_multiplier(age_days: float | None) -> tuple[float, str]:
    if age_days is None:
        return 0.90, "기본가중(0.90x)"
    if age_days <= 3.0:
        return 1.25, f"{age_days:.1f}일전(초신선 1.25x)"
    if age_days <= 14.0:
        return 1.00, f"{age_days:.1f}일전(유효 1.00x)"
    if age_days <= 21.0:
        return 0.65, f"{age_days:.1f}일전(경과감쇠 0.65x)"
    return 0.25, f"{age_days:.0f}일전(재료소멸 0.25x)"


def _score_headline(title: str, pub_dt: datetime | None, now_utc: datetime) -> dict:
    age_days = None
    if pub_dt is not None:
        age_days = max(0.0, (now_utc - pub_dt).total_seconds() / 86400.0)

    if BUYOUT_TARGET_RE.search(title):
        return {
            "score": -100.0,
            "event_tag": "BUYOUT_CAPPED",
            "age_days": age_days,
            "fresh_tag": "피인수상방제한제외",
            "title": title,
        }

    base_pts = 0.0
    event_tag = "일반공시/뉴스"
    for tag, pts, pat in EVENT_RULES:
        if pat.search(title):
            base_pts = pts
            event_tag = tag
            break

    # 하드 카탈리스트가 없는 경우에만 SEO/시황 요약 기사 배제
    if base_pts == 0.0 and SEO_RE.search(title):
        return {
            "score": -100.0,
            "event_tag": "SEO_NOISE",
            "age_days": age_days,
            "fresh_tag": "SEO노이즈제외",
            "title": title,
        }

    if base_pts == 0.0:
        base_pts = 10.0

    mult, fresh_tag = _freshness_multiplier(age_days)
    return {
        "score": base_pts * mult,
        "event_tag": event_tag,
        "age_days": age_days,
        "fresh_tag": fresh_tag,
        "title": title,
    }


def _calc_fundamental_synergy(item: dict) -> tuple[float, list[str]]:
    fsum = str(item.get("fund_summary") or "")
    bonus = 0.0
    tags = []

    if "선행2Q가속" in fsum or "컨센서스상향" in fsum:
        bonus += 15.0
        tags.append("추정치상향(+15)")

    m_rev = re.search(r"매출YoY:([+-]?\d+(?:\.\d+)?)%", fsum)
    if m_rev and float(m_rev.group(1)) >= 25.0:
        bonus += 10.0
        tags.append(f"매출+{float(m_rev.group(1)):.0f}%(+10)")

    if "이익YoY:흑자전환" in fsum:
        bonus += 10.0
        tags.append("흑자전환(+10)")
    else:
        m_eps = re.search(r"이익YoY:([+-]?\d+(?:\.\d+)?)%", fsum)
        if m_eps and float(m_eps.group(1)) >= 50.0:
            bonus += 10.0
            tags.append(f"이익+{float(m_eps.group(1)):.0f}%(+10)")

    if "PEAD갭+" in fsum:
        bonus += 10.0
        tags.append("PEAD갭(+10)")

    rs_val = float(item.get("rs_score") or 0.0)
    if rs_val >= 95.0:
        bonus += 10.0
        tags.append(f"RS{rs_val:.0f}(+10)")

    # 최근 10일 이내 어닝 발표 직후(어닝D-80 ~ D-90)인 경우 B-Tier 실적 신선도 보정
    m_earn = re.search(r"어닝D-(\d+)", fsum)
    if m_earn:
        d_left = int(m_earn.group(1))
        if d_left >= 80:
            bonus += 15.0
            tags.append(f"실적발표직후[D-{d_left}](+15)")

    return bonus, tags



def _match_minervini_archetype(item: dict, event_tag: str) -> tuple[float, int, str]:
    """
    현재 후보의 재료·RS·매출성장·가속 지표를 미너비니 실전 매수 원형 DB와 비교해
    (추가보너스점수, 유사도_퍼센트, 매칭원형설명) 반환
    """
    if not os.path.exists(ARCHETYPES_PATH):
        return 0.0, 0, "-"
    try:
        with open(ARCHETYPES_PATH, "r", encoding="utf-8-sig") as f:
            db = json.load(f)
        archs = db.get("archetypes", [])
    except Exception:
        return 0.0, 0, "-"

    fsum = str(item.get("fund_summary") or "")
    rs_val = float(item.get("rs_score") or 0.0)
    m_rev = re.search(r"매출YoY:([+-]?\d+(?:\.\d+)?)%", fsum)
    rev_yoy = float(m_rev.group(1)) if m_rev else 0.0
    has_accel = ("선행2Q가속" in fsum) or ("컨센서스상향" in fsum) or ("PEAD갭+" in fsum)

    best_sim = 0
    best_bonus = 0.0
    best_label = "-"

    for a in archs:
        if event_tag not in a.get("event_tags", []):
            continue
        # 4대 조건 유사도 산출 (재료일치 45% + RS 20% + 매출성장 20% + 가속/PEAD 15%)
        sim = 45
        if rs_val >= float(a.get("min_rs", 90.0)):
            sim += 20
        elif rs_val >= 85.0:
            sim += 10

        if rev_yoy >= float(a.get("min_rev_yoy", 15.0)):
            sim += 20
        elif rev_yoy > 0:
            sim += 10

        if has_accel:
            sim += 15

        if sim > best_sim:
            best_sim = sim
            best_bonus = round(float(a.get("bonus_pts", 10.0)) * (sim / 100.0), 1)
            winners = "/".join(a.get("historical_winners", [])[:2])
            best_label = f"{a['name']}[{winners}형 {sim}%]"

    return best_bonus, best_sim, best_label


def evaluate_all_candidates(use_live_yf: bool = True, force_refresh: bool = False) -> dict:
    """
    active_watchlist.json 전체 후보를 평가해 티커별 재료 강도 결과를 반환하고 저장합니다.
    """
    now_utc = datetime.now(timezone.utc)
    now_kst_str = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")

    # 캐시 확인 (강제 갱신이 아니고 3시간 이내 평가 결과가 있으면 재사용)
    if not force_refresh and os.path.exists(SCORES_PATH):
        try:
            with open(SCORES_PATH, "r", encoding="utf-8-sig") as f:
                cached = json.load(f)
            if isinstance(cached, dict) and cached.get("evaluated_utc"):
                ev_dt = datetime.fromisoformat(cached["evaluated_utc"])
                if (now_utc - ev_dt).total_seconds() < 10800 and cached.get("scores"):
                    return cached["scores"]
        except Exception:
            pass

    if not os.path.exists(WL_PATH):
        return {}

    with open(WL_PATH, "r", encoding="utf-8-sig") as f:
        wl = json.load(f)

    items = wl if isinstance(wl, list) else (
        wl.get("watchlist") or wl.get("tickers") or wl.get("candidates") or []
        if isinstance(wl, dict) else []
    )

    manual_overrides = {}
    if os.path.exists(MANUAL_PATH):
        try:
            with open(MANUAL_PATH, "r", encoding="utf-8-sig") as f:
                m_raw = json.load(f)
            if isinstance(m_raw, dict):
                manual_overrides = {str(k).upper(): v for k, v in m_raw.items() if isinstance(v, dict)}
        except Exception:
            pass

    results = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        tkr = str(item.get("ticker", item.get("symbol", ""))).upper().strip()
        if not tkr:
            continue

        # 수동 강제 지정/제외 우선 확인
        if tkr in manual_overrides:
            ov = manual_overrides[tkr]
            if ov.get("ban"):
                results[tkr] = {
                    "ticker": tkr,
                    "tier": "NOISE",
                    "score": 0.0,
                    "event_tag": "수동제외",
                    "fresh_tag": "-",
                    "headline": ov.get("catalyst", "사용자 수동 제외"),
                    "summary": "수동 차단 등록됨",
                }
                continue
            if ov.get("catalyst"):
                results[tkr] = {
                    "ticker": tkr,
                    "tier": "TIER_1",
                    "score": 95.0,
                    "event_tag": "수동확정(Tier1)",
                    "fresh_tag": "수동핀",
                    "headline": ov["catalyst"],
                    "summary": f"[수동확정] {ov['catalyst']}",
                }
                continue

        # 후보 뉴스 수집 (yfinance 실시간 뉴스 + watchlist 내장 헤드라인 병합)
        cand_news = _extract_yf_news_items(tkr, max_items=8) if use_live_yf else []
        builtin_head = str(item.get("catalyst_headline") or "").strip()
        if builtin_head:
            cand_news.append({"title": builtin_head, "pub_dt": None, "publisher": "watchlist"})

        scored_news = [_score_headline(n["title"], n["pub_dt"], now_utc) for n in cand_news]
        valid_news = [s for s in scored_news if s["score"] > 0]

        if valid_news:
            best = max(valid_news, key=lambda x: x["score"])
        elif scored_news:
            best = scored_news[0]
        else:
            best = {"score": 0.0, "event_tag": "뉴스없음", "age_days": None, "fresh_tag": "-", "title": ""}

        fund_bonus, fund_tags = _calc_fundamental_synergy(item)
        arch_bonus, arch_sim, arch_label = _match_minervini_archetype(item, best["event_tag"])

        fsum = str(item.get("fund_summary") or "")
        rs_val = float(item.get("rs_score") or 0.0)
        m_rev = re.search(r"매출YoY:([+-]?\d+(?:\.\d+)?)%", fsum)
        rev_yoy = float(m_rev.group(1)) if m_rev else 0.0
        m_eps = re.search(r"이익YoY:([+-]?\d+(?:\.\d+)?)%", fsum)
        eps_yoy = float(m_eps.group(1)) if m_eps else 0.0
        has_strong_pead = (
            ("PEAD갭+" in fsum)
            and (rev_yoy >= 25.0)
            and (("이익YoY:흑자전환" in fsum) or (eps_yoy >= 50.0))
        )

        pead_floor_applied = False
        if best["score"] < 0:
            if best["event_tag"] == "SEO_NOISE" and has_strong_pead:
                raw_total = 63.0 if rs_val >= 98.0 else 58.0
                pead_floor_applied = True
            else:
                raw_total = 0.0
        else:
            raw_total = min(100.0, best["score"] + fund_bonus + arch_bonus)
            if has_strong_pead and raw_total < 58.0:
                raw_total = 63.0 if rs_val >= 98.0 else 58.0
                pead_floor_applied = True

        # 어닝 임박(D-0 ~ D-7) 리스크 차단 안전장치
        earn_imminent_days = None
        m_ed = re.search(r"어닝D-(\d+)", fsum)
        if m_ed and int(m_ed.group(1)) <= 7:
            earn_imminent_days = int(m_ed.group(1))
        else:
            ed_cache_path = os.path.join(LOG_DIR, "earnings_dates_cache.json")
            if os.path.exists(ed_cache_path):
                try:
                    with open(ed_cache_path, "r", encoding="utf-8-sig") as ef:
                        ed_map = json.load(ef)
                    today_kst_d = datetime.now(KST).date()
                    for d_str in ed_map.get(tkr, []) or []:
                        d_obj = datetime.strptime(str(d_str)[:10], "%Y-%m-%d").date()
                        diff_d = (d_obj - today_kst_d).days
                        if 0 <= diff_d <= 7:
                            earn_imminent_days = diff_d
                            break
                except Exception:
                    pass

        if earn_imminent_days is not None:
            raw_total = 0.0
            tier = "NOISE"
        elif raw_total >= TIER1_THRESHOLD:
            tier = "TIER_1"
        elif raw_total >= TIER2_THRESHOLD:
            tier = "TIER_2"
        else:
            tier = "NOISE"

        f_tag_str = ", ".join(fund_tags) if fund_tags else "펀더멘털보너스없음"
        if pead_floor_applied:
            f_tag_str += ", 고성장PEAD하한보장(TIER_2)"
        if earn_imminent_days is not None:
            f_tag_str += f", 어닝임박차단(D-{earn_imminent_days})"
        arch_str = f" | 미너비니DNA: {arch_label}" if arch_sim > 0 else ""
        summary = f"[{tier} {raw_total:.0f}점] {best['event_tag']} · {best['fresh_tag']}{arch_str} | {f_tag_str}"

        results[tkr] = {
            "ticker": tkr,
            "tier": tier,
            "score": round(raw_total, 1),
            "event_tag": best["event_tag"],
            "fresh_tag": best["fresh_tag"],
            "minervini_sim_pct": arch_sim,
            "minervini_archetype": arch_label,
            "headline": best["title"],
            "summary": summary,
        }

        # active_watchlist.json 항목 메타데이터도 동기화
        item["catalyst_tier"] = tier
        item["catalyst_score"] = round(raw_total, 1)
        item["catalyst_eval_summary"] = summary
        if best["title"]:
            item["catalyst_headline"] = best["title"]
        item["has_catalyst"] = (tier == "TIER_1")

    os.makedirs(LOG_DIR, exist_ok=True)
    with open(SCORES_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {"evaluated_kst": now_kst_str, "evaluated_utc": now_utc.isoformat(), "scores": results},
            f,
            ensure_ascii=False,
            indent=2,
        )

    if isinstance(wl, list):
        with open(WL_PATH, "w", encoding="utf-8") as f:
            json.dump(wl, f, ensure_ascii=False, indent=2)

    return results


def main():
    parser = argparse.ArgumentParser(description="Minervini V3.3 재료 강도 자동 스코어러")
    parser.add_argument("--refresh", action="store_true", help="캐시를 무시하고 yfinance 최신 뉴스로 즉시 재평가")
    args = parser.parse_args()

    scores = evaluate_all_candidates(use_live_yf=True, force_refresh=args.refresh)
    ranked = sorted(scores.values(), key=lambda x: (-x["score"], x["ticker"]))

    t1 = [r for r in ranked if r["tier"] == "TIER_1"]
    t2 = [r for r in ranked if r["tier"] == "TIER_2"]
    nz = [r for r in ranked if r["tier"] == "NOISE"]

    sep = "=" * 96
    print(sep)
    print(f" [Minervini V3.3 전체 후보군 재료 강도(Catalyst Strength) 자동 평가 결과]")
    print(f" 총 {len(ranked)}종목 스캔 -> TIER_1(자동통과): {len(t1)}종목 | TIER_2(보조관찰): {len(t2)}종목 | NOISE(차단): {len(nz)}종목")
    print(sep)
    print(f" {'등급':<7} | {'점수':>5} | {'티커':<6} | {'미너비니 실전 표본 매칭':<34} | 선별된 핵심 헤드라인")
    print("-" * 96)
    for r in ranked:
        arch_col = r.get("minervini_archetype") if r.get("minervini_sim_pct", 0) > 0 else f"{r['event_tag']}"
        head = (r["headline"] or "-")[:44]
        print(f" {r['tier']:<7} | {r['score']:>4.0f}점 | {r['ticker']:<6} | {arch_col:<34} | {head}")
    print(sep)


if __name__ == "__main__":
    main()