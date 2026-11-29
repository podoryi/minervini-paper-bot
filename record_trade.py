import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from broker_api import MockUSBroker


def print_usage() -> None:
    print("사용법:")
    print("  1) 잔고 조회 : python record_trade.py status")
    print("  2) 주수 매수 : python record_trade.py buy SWK 0.9651 111.90 \"돌파 진입\"")
    print("  3) 금액 매수 : python record_trade.py buy-usd SWK 108.00 111.90 \"돌파 진입\"")
    print("  4) 전량/부분 매도 : python record_trade.py sell SWK 0.9651 105.75 \"VCP -5.5% 손절\"")


def main() -> None:
    broker = MockUSBroker()
    if len(sys.argv) < 2 or sys.argv[1].lower() == "status":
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