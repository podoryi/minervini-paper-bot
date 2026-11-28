import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from broker_api import MockUSBroker


def main() -> None:
    broker = MockUSBroker()
    if len(sys.argv) < 2 or sys.argv[1].lower() == "status":
        return

    action = sys.argv[1].lower()
    if len(sys.argv) < 5:
        print("사용법: python record_trade.py [buy|sell] [티커] [수량] [체결단가] [사유(선택)]")
        return

    ticker = sys.argv[2].upper()
    shares = float(sys.argv[3])
    price = float(sys.argv[4])
    reason = sys.argv[5] if len(sys.argv) > 5 else ("1차 정찰병 돌파 진입" if action == "buy" else "VCP 손절/익절 청산")

    if action == "buy":
        broker.buy_market(ticker=ticker, shares=shares, price=price, reason=reason)
    elif action == "sell":
        broker.sell_market(ticker=ticker, shares=shares, price=price, reason=reason)
    else:
        print(f"지원하지 않는 명령입니다: {action} (status | buy | sell)")


if __name__ == "__main__":
    main()