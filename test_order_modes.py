"""
test_order_modes.py  --  Smoke test for A+B order placement strategy
Run with: python test_order_modes.py

Verifies the order payload that would be sent for each mode.
Does NOT call the Fyers API.
"""

import json
from unittest.mock import MagicMock
from darvas_engine import TradeSignal
from config import STOP_LIMIT_BUFFER_PCT


def make_signal(order_mode: str) -> TradeSignal:
    return TradeSignal(
        symbol="GLENMARK",
        exchange="NSE",
        signal_type="APPROACHING" if order_mode == "PRE_MARKET_LIMIT" else "BREAKOUT",
        current_price=2100.0,
        box_top=2100.0,
        box_bottom=1900.0,
        entry_price=2104.2,       # box_top * 1.002, tick-rounded
        initial_sl=1890.5,
        quantity=47,
        capital_required=98897.4,
        risk_amount=9997.9,
        risk_pct=2.0,
        trail_sl=1956.9,
        order_mode=order_mode,
    )


def capture_order(fyers_mock, signal):
    """Call place_buy_order and capture what payload was passed to Fyers."""
    from trade_agent import place_buy_order
    place_buy_order(fyers_mock, signal)
    return fyers_mock.place_order.call_args[1]["data"]


def test_pre_market_limit():
    print("\n=== TEST 1: PRE_MARKET_LIMIT ===")
    fyers = MagicMock()
    fyers.place_order.return_value = {"s": "ok", "id": "FAKE_ID_001"}
    signal = make_signal("PRE_MARKET_LIMIT")
    payload = capture_order(fyers, signal)
    print(f"  Payload: {json.dumps(payload, indent=4)}")
    assert payload["type"] == 1,            f"Expected type=1, got {payload['type']}"
    assert payload["offlineOrder"] is True, "Expected offlineOrder=True"
    assert payload["stopPrice"] == 0,       "Expected stopPrice=0 for pre-market limit"
    print("  PASS: PRE_MARKET_LIMIT")


def test_stop_limit():
    print("\n=== TEST 2: STOP_LIMIT ===")
    fyers = MagicMock()
    fyers.place_order.return_value = {"s": "ok", "id": "FAKE_ID_002"}
    signal = make_signal("STOP_LIMIT")
    payload = capture_order(fyers, signal)
    expected_ceiling = round(signal.entry_price * (1 + STOP_LIMIT_BUFFER_PCT) * 10) / 10
    print(f"  Payload: {json.dumps(payload, indent=4)}")
    assert payload["type"] == 4,                         f"Expected type=4, got {payload['type']}"
    assert payload["stopPrice"] == signal.entry_price,   "stopPrice should equal entry_price"
    assert payload["limitPrice"] == expected_ceiling,    f"Expected limitPrice={expected_ceiling}"
    assert payload["offlineOrder"] is False,             "offlineOrder must be False for STOP_LIMIT"
    print(f"  PASS: STOP_LIMIT (stop={payload['stopPrice']}, limit={payload['limitPrice']})")


def test_plain_limit():
    print("\n=== TEST 3: LIMIT (plain, backward-compat) ===")
    fyers = MagicMock()
    fyers.place_order.return_value = {"s": "ok", "id": "FAKE_ID_003"}
    signal = make_signal("LIMIT")
    payload = capture_order(fyers, signal)
    print(f"  Payload: {json.dumps(payload, indent=4)}")
    assert payload["type"] == 1,            f"Expected type=1, got {payload['type']}"
    assert payload["offlineOrder"] is False, "offlineOrder must be False for plain LIMIT"
    assert payload["stopPrice"] == 0,        "stopPrice must be 0 for plain LIMIT"
    print("  PASS: LIMIT")


if __name__ == "__main__":
    test_pre_market_limit()
    test_stop_limit()
    test_plain_limit()
    print("\nAll order mode tests passed.\n")
