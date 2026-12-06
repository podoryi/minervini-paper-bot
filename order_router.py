from dataclasses import dataclass
import json
import math
import os
from typing import Any, Literal

RouteMode = Literal["WHOLE_QTY", "FRACTIONAL_NOTIONAL", "CLOSE_POSITION", "SKIP"]
FRAC_CACHE_PATH = os.path.join("paper_logs", "fractionable_cache.json")


@dataclass
class OrderPlan:
    ticker: str
    mode: RouteMode
    qty: float                  # WHOLE_QTY: 정수(float형), FRACTIONAL: 예상 수량(4자리)
    notional: float             # 실제 투입 예정 달러 금액
    fill_ratio: float           # 배정액 대비 체결 비율 (0.0 ~ 1.0)
    supports_native_stop: bool  # True일 때만 브로커 서버측 GTC Stop 주문 병행 가능
    reason: str


class HybridOrderRouter:
    """
    정수(WHOLE_QTY) · 소수점(FRACTIONAL_NOTIONAL) · 전량청산(CLOSE_POSITION) 하이브리드 주문 라우터
    - 배정액의 95% 이상이 정수로 채워지거나 fractionable=False인 종목 -> 정수 주문(WHOLE_QTY)
    - 고가주 또는 정수 충족률 95% 미만 종목 -> 금액 기준 소수점 주문(FRACTIONAL_NOTIONAL)
    - 전량 청산 -> 잔량 오차 방지를 위한 포지션 일괄 청산(CLOSE_POSITION)
    """

    def __init__(self, broker: Any, min_whole_fill_ratio: float = 0.95):
        self.broker = broker
        self.min_whole_fill_ratio = float(min_whole_fill_ratio)
        self._frac_cache: dict[str, bool] = self._load_frac_cache()

    def _load_frac_cache(self) -> dict[str, bool]:
        if os.path.exists(FRAC_CACHE_PATH):
            try:
                with open(FRAC_CACHE_PATH, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return {str(k).upper(): bool(v) for k, v in data.items()}
            except Exception:
                pass
        return {}

    def _save_frac_cache(self) -> None:
        os.makedirs(os.path.dirname(FRAC_CACHE_PATH), exist_ok=True)
        try:
            with open(FRAC_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(self._frac_cache, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def is_fractionable(self, ticker: str) -> bool:
        """브로커 자산 메타데이터에서 소수점 거래 가능 여부 조회 (캐시 적용)"""
        tkr = ticker.strip().upper()
        if tkr in self._frac_cache:
            return self._frac_cache[tkr]

        frac = True  # MockUSBroker 기본값은 소수점 4자리 지원
        if hasattr(self.broker, "is_fractionable"):
            try:
                frac = bool(self.broker.is_fractionable(tkr))
            except Exception:
                frac = True
        elif hasattr(self.broker, "get_asset"):
            try:
                asset = self.broker.get_asset(tkr)
                frac = bool(getattr(asset, "fractionable", True))
            except Exception:
                frac = True

        self._frac_cache[tkr] = frac
        self._save_frac_cache()
        return frac

    def plan_buy(self, ticker: str, alloc_usd: float, ref_price: float) -> OrderPlan:
        """신규 매수 또는 +80% 피라미딩 추가 매수의 최적 주문 방식 산출"""
        tkr = ticker.strip().upper()
        if alloc_usd < 1.0 or ref_price <= 0:
            return OrderPlan(tkr, "SKIP", 0.0, 0.0, 0.0, False, "INVALID_ALLOC_OR_PRICE")

        frac_ok = self.is_fractionable(tkr)
        whole_qty = math.floor(alloc_usd / ref_price)
        whole_notional = whole_qty * ref_price
        whole_ratio = whole_notional / alloc_usd

        # 1) 소수점 미지원(fractionable=False) 종목: 정수 전용 처리
        if not frac_ok:
            if whole_qty < 1:
                return OrderPlan(
                    tkr, "SKIP", 0.0, 0.0, 0.0, False,
                    f"SKIP_UNFRACTIONABLE: 1주(${ref_price:.2f}) > 배정액(${alloc_usd:.2f})",
                )
            return OrderPlan(
                tkr, "WHOLE_QTY", float(whole_qty), round(whole_notional, 2), whole_ratio, True,
                f"UNFRACTIONABLE_WHOLE: {whole_qty}주 (${whole_notional:.2f}, {whole_ratio*100:.1f}%)",
            )

        # 2) 배정액의 95% 이상이 정수로 채워지면 정수 주문 우선 선택
        if whole_qty >= 1 and whole_ratio >= self.min_whole_fill_ratio:
            return OrderPlan(
                tkr, "WHOLE_QTY", float(whole_qty), round(whole_notional, 2), whole_ratio, True,
                f"WHOLE_95PCT_PASS: {whole_qty}주 (${whole_notional:.2f}, {whole_ratio*100:.1f}%)",
            )

        # 3) 고가주 또는 95% 미만 중가주: 소수점(Notional) 주문으로 슬롯 100% 활용
        est_frac_qty = math.floor((alloc_usd / ref_price) * 10000) / 10000.0
        clean_notional = round(alloc_usd, 2)
        return OrderPlan(
            tkr, "FRACTIONAL_NOTIONAL", est_frac_qty, clean_notional, 1.0, False,
            f"FRACTIONAL_NOTIONAL: ${clean_notional:.2f} (~{est_frac_qty:.4f}주, 정수충족률 {whole_ratio*100:.1f}%)",
        )

    def execute_buy(self, ticker: str, alloc_usd: float, ref_price: float, reason: str = "") -> Any:
        """planned 방식에 따라 브로커 매수 실행 (MockUSBroker & 실계좌 API 공통)"""
        plan = self.plan_buy(ticker, alloc_usd, ref_price)
        if plan.mode == "SKIP":
            print(f"[ROUTER_SKIP] {plan.ticker}: {plan.reason}")
            return None

        print(f"[ROUTER_BUY] {plan.ticker} | {plan.mode} | {plan.reason} | {reason}")

        # 1) 실계좌 API 어댑터(Notional / Whole 분기 메서드가 구현된 브로커)
        if plan.mode == "WHOLE_QTY" and hasattr(self.broker, "buy_whole_shares"):
            return self.broker.buy_whole_shares(
                ticker=plan.ticker, qty=int(plan.qty), ref_price=ref_price, reason=reason
            )
        if plan.mode == "FRACTIONAL_NOTIONAL" and hasattr(self.broker, "buy_notional"):
            return self.broker.buy_notional(
                ticker=plan.ticker, notional=plan.notional, ref_price=ref_price, reason=reason
            )

        # 2) 현재 MockUSBroker 호환 폴백 (buy_market은 소수점 4자리 지원)
        exec_shares = float(int(plan.qty)) if plan.mode == "WHOLE_QTY" else plan.qty
        return self.broker.buy_market(
            ticker=plan.ticker, shares=exec_shares, price=ref_price, reason=reason
        )

    def execute_close_all(self, ticker: str, ref_price: float, reason: str = "") -> Any:
        """전량 청산 시 소수점 잔량 오차를 없애기 위해 close_position 우선 호출"""
        tkr = ticker.strip().upper()
        print(f"[ROUTER_CLOSE_ALL] {tkr} | CLOSE_POSITION | {reason}")

        if hasattr(self.broker, "close_position"):
            return self.broker.close_position(ticker=tkr, price=ref_price, reason=reason)

        # MockUSBroker 폴백: 원장에 기록된 정확한 보유 수량 전량 매도
        pos_map = getattr(self.broker, "positions", {}) or {}
        info = pos_map.get(tkr)
        rem_shares = float(info.get("shares", 0.0) if isinstance(info, dict) else getattr(info, "shares", 0.0))
        if rem_shares > 0:
            return self.broker.sell_market(ticker=tkr, shares=rem_shares, price=ref_price, reason=reason)
        return None


def compute_routed_shares(broker: Any, ticker: str, alloc_usd: float, ref_price: float, min_whole_fill_ratio: float = 0.95) -> float:
    """장중 진입 엔진에서 단일 라인으로 호출할 수 있는 라우팅 수량 계산 헬퍼"""
    plan = HybridOrderRouter(broker, min_whole_fill_ratio=min_whole_fill_ratio).plan_buy(ticker, alloc_usd, ref_price)
    if plan.mode == "SKIP":
        return 0.0
    if plan.mode == "WHOLE_QTY":
        return float(int(plan.qty))
    return math.floor((alloc_usd / ref_price) * 10000) / 10000.0 if ref_price > 0 else 0.0
