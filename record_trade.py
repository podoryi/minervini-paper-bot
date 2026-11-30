import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from broker_api import MockUSBroker

# --- [PATCH] 스나이퍼 익절·본절 잠금가 자동 계산 출력 ---
import os
import json
def _print_sniper_levels() -> None:
    state_path = os.path.join('paper_logs', 'paper_state.json')
    if not os.path.exists(state_path):
        state_path = os.path.join('paper_logs', 'positions.json')
    if not os.path.exists(state_path):
        return
    try:
        with open(state_path, 'r', encoding='utf-8-sig') as _f:
            _st = json.load(_f)
    except Exception:
        return
    _regime = str(_st.get('regime', 'BEAR')).upper() if isinstance(_st, dict) else 'BEAR'
    _raw_pos = _st.get('positions', {}) if isinstance(_st, dict) else _st
    _items = []
    if isinstance(_raw_pos, dict):
        for _tkr, _info in _raw_pos.items():
            if isinstance(_info, dict) and float(_info.get('shares', 0)) > 0:
                _row = dict(_info)
                _row['ticker'] = _tkr
                _items.append(_row)
    elif isinstance(_raw_pos, list):
        for _info in _raw_pos:
            if isinstance(_info, dict) and float(_info.get('shares', 0)) > 0:
                _items.append(dict(_info))
    print('\n=== [스나이퍼 익절 · 순본절(+0.3%) 잠금가 가이드] ===')
    if not _items:
        print(f'현재 보유 종목 없음 | 레짐: {_regime} (1종목 한도 8% = $108.00)')
        print(' -> 진입 후 규칙: -5.5% VCP 손절 | +3.0% 도달 시 순본절(+0.3%, 왕복비용 반영) 잠금 | +5.5%(1R) 50% 1차 익절 | 잔여 50% +11.0%(2R) 또는 20MA 이탈 청산')
        return
    hdr = f"{'티커':<6} | {'수량':>7} | {'평균단가':>9} | {'VCP손절(-5.5%)':>14} | {'본절발동(+3.0%)':>14} | {'순본절가(+0.3%)':>14} | {'1차익절(+5.5%)':>14} | {'2차목표(+11%)':>13}"
    print(hdr)
    print('-' * len(hdr))
    for _p in _items:
        _tkr = str(_p.get('ticker', 'UNK'))
        _sh = float(_p.get('shares', 0))
        _avg = float(_p.get('avg_price', _p.get('entry_price', 0)))
        if _avg <= 0:
            continue
        _stop = float(_p.get('stop_price', _p.get('suggested_stop', round(_avg * 0.945, 2))))
        _be_trig = _avg * 1.03
        _be_stop = _avg * 1.003
        _tp1 = _avg * 1.055
        _tp2 = _avg * 1.11
        print(f"{_tkr:<6} | {_sh:>7.4f} | ${_avg:>8.2f} | ${_stop:>13.2f} | ${_be_trig:>13.2f} | ${_be_stop:>13.2f} | ${_tp1:>13.2f} | ${_tp2:>12.2f}")
    print(' * +3.0% 도달 시 감시 손절가를 왕복수수료·슬리피지(~0.27%) 반영 순본절가(+0.3%)로 상향 | +5.5% 도달 시 50% 선익절 후 잔여 20MA 트레일링')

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
