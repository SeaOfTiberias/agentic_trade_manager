"""
darvas_engine.py
Core Darvas Box calculation engine.
- Detects box top and bottom from price history
- Confirms breakout conditions
- Calculates position sizing with 2% risk rule
- Determines trailing stop loss levels
"""

import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from typing import Optional
import json

from config import (
    BOX_LOOKBACK_DAYS, MIN_BOX_HEIGHT_PCT, MAX_BOX_HEIGHT_PCT,
    BREAKOUT_BUFFER_PCT, MAX_BREAKOUT_EXTENSION_PCT,
    TRAIL_PCT, INITIAL_SL_BUFFER,
    TOTAL_CAPITAL, MAX_RISK_PER_TRADE, MAX_CAPITAL_PER_TRADE,
    USE_STOP_LIMIT, OFFLINE_ORDER_CUTOFF
)


# ── Data Structures ──────────────────────────────────────────────────────────

@dataclass
class DarvasBox:
    symbol: str
    box_top: float
    box_bottom: float
    box_height_pct: float
    formed_date: str
    is_valid: bool
    reason: str = ""

    def __str__(self):
        return (f"[{self.symbol}] Box: ₹{self.box_bottom:.0f} → ₹{self.box_top:.0f} "
                f"({self.box_height_pct*100:.1f}%) | Valid: {self.is_valid}")


@dataclass
class TradeSignal:
    symbol: str
    exchange: str
    signal_type: str          # "BREAKOUT" or "APPROACHING"
    current_price: float
    box_top: float
    box_bottom: float
    entry_price: float        # box_top + buffer
    initial_sl: float         # box_bottom - buffer
    quantity: int
    capital_required: float
    risk_amount: float
    risk_pct: float
    trail_sl: float           # initial trailing SL = entry * (1 - TRAIL_PCT)
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())
    order_mode: str = "LIMIT"
    # "LIMIT"          → plain limit buy at entry_price (existing behaviour)
    # "STOP_LIMIT"     → stop-limit: triggered at entry_price, limit ceiling above
    # "PRE_MARKET_LIMIT" → offline limit: placed after hours, fills at next open

    def to_dict(self):
        return self.__dict__

    def __str__(self):
        return (
            f"\n{'='*55}\n"
            f"  DARVAS SIGNAL: {self.symbol} ({self.signal_type})\n"
            f"{'='*55}\n"
            f"  Current Price  : ₹{self.current_price:.2f}\n"
            f"  Box Top        : ₹{self.box_top:.2f}\n"
            f"  Box Bottom     : ₹{self.box_bottom:.2f}\n"
            f"  Entry Trigger  : ₹{self.entry_price:.2f}\n"
            f"  Initial SL     : ₹{self.initial_sl:.2f}\n"
            f"  Trail SL       : ₹{self.trail_sl:.2f}\n"
            f"  Quantity       : {self.quantity} shares\n"
            f"  Capital        : ₹{self.capital_required:,.0f}\n"
            f"  Risk Amount    : ₹{self.risk_amount:,.0f}\n"
            f"  Risk %         : {self.risk_pct:.1f}%\n"
            f"{'='*55}"
        )


@dataclass
class OpenPosition:
    symbol: str
    exchange: str
    entry_price: float
    quantity: int
    box_top: float
    box_bottom: float
    initial_sl: float
    current_sl: float         # This moves up as price rises
    highest_price: float      # Track highest price seen for trailing
    product_type: str         # CNC or INTRADAY
    entry_time: str
    fyers_order_id: str = ""
    sl_order_id: str = ""
    status: str = "OPEN"      # OPEN, CLOSED, SL_HIT
    pnl: float = 0.0

    def to_dict(self):
        return self.__dict__

    @classmethod
    def from_dict(cls, d):
        return cls(**d)


# ── Darvas Box Detection ─────────────────────────────────────────────────────

def detect_darvas_box(symbol: str, price_data: pd.DataFrame) -> DarvasBox:
    """
    Detect Darvas Box from OHLCV data.
    
    price_data: DataFrame with columns [date, open, high, low, close, volume]
    Returns DarvasBox with top, bottom, validity.
    
    Logic:
    - Box TOP = highest high in lookback period that was NOT exceeded for N days
    - Box BOTTOM = lowest low AFTER the box top was set
    """
    df = price_data.tail(BOX_LOOKBACK_DAYS * 3).copy()  # Extra buffer
    df = df.reset_index(drop=True)

    if len(df) < BOX_LOOKBACK_DAYS:
        return DarvasBox(symbol, 0, 0, 0, "", False, "Insufficient data")

    # Step 1: Find Box Top
    # A valid box top is a high that held for at least 3 consecutive days
    recent = df.tail(BOX_LOOKBACK_DAYS)
    box_top = recent["high"].max()
    top_idx = recent["high"].idxmax()

    # Confirm top held for 3 days (price didn't exceed it)
    post_top = recent.loc[top_idx:]
    if len(post_top) < 3:
        return DarvasBox(symbol, 0, 0, 0, "", False, "Box top too recent, not confirmed")

    top_confirmed = all(post_top["high"].iloc[1:] <= box_top * 1.001)  # 0.1% tolerance

    if not top_confirmed:
        # Find previous confirmed top
        for i in range(len(recent) - 4, 5, -1):
            candidate_top = recent["high"].iloc[i]
            post = recent.iloc[i+1:]
            if all(post["high"] <= candidate_top * 1.001):
                box_top = candidate_top
                top_idx = recent.index[i]
                top_confirmed = True
                break

    if not top_confirmed:
        return DarvasBox(symbol, 0, 0, 0, "", False, "Cannot confirm box top")

    # Step 2: Find Box Bottom (lowest low after box top was set)
    post_top_data = recent.loc[top_idx:]
    box_bottom = post_top_data["low"].min()

    # Step 3: Validate box dimensions
    box_height_pct = (box_top - box_bottom) / box_bottom

    if box_height_pct < MIN_BOX_HEIGHT_PCT:
        return DarvasBox(symbol, box_top, box_bottom, box_height_pct,
                        str(recent["date"].iloc[-1] if "date" in recent.columns else ""),
                        False, f"Box too tight ({box_height_pct*100:.1f}%)")

    if box_height_pct > MAX_BOX_HEIGHT_PCT:
        return DarvasBox(symbol, box_top, box_bottom, box_height_pct,
                        str(recent.index[-1]),
                        False, f"Box too wide ({box_height_pct*100:.1f}%)")

    formed_date = str(datetime.now().strftime("%Y-%m-%d"))
    return DarvasBox(symbol, box_top, box_bottom, box_height_pct, formed_date, True)


# ── Signal Generation ────────────────────────────────────────────────────────

def _tick_round(price: float, tick: float = 0.5) -> float:
    """Round price to the nearest exchange tick size.

    Default is 0.5 — safe for ALL NSE equity tick classes:
      - 0.05-tick stocks : 0.5 is a valid price (10 × 0.05)   e.g. most mid-caps
      - 0.1-tick stocks  : 0.5 is a valid price (5 × 0.1)     e.g. DATAPATTNS
      - 0.5-tick stocks  : exactly correct                     e.g. KEI, ADANIENT
    Max rounding error is ±0.25 Rs — negligible for order placement.
    """
    return round(round(price / tick) * tick, 2)


def generate_signal(symbol: str, exchange: str,
                    box: DarvasBox, current_price: float,
                    volume_ratio: float = 1.0) -> Optional[TradeSignal]:
    """
    Generate a trade signal if price is at or above breakout level.
    
    volume_ratio: current volume / avg volume (>1.5 preferred for confirmation)
    """
    if not box.is_valid:
        return None

    entry_price = _tick_round(box.box_top * (1 + BREAKOUT_BUFFER_PCT))
    initial_sl  = _tick_round(box.box_bottom * (1 - INITIAL_SL_BUFFER))
    risk_per_share = entry_price - initial_sl

    if risk_per_share <= 0:
        return None

    # --- Darvas Extension Guard: don't chase ---
    # If price has already run more than MAX_BREAKOUT_EXTENSION_PCT above the
    # entry trigger, the breakout moment has passed. Darvas never chased.
    extension_pct = (current_price - entry_price) / entry_price
    if extension_pct > MAX_BREAKOUT_EXTENSION_PCT:
        print(f"⛔ {box.symbol}: price ₹{current_price:.1f} is "
              f"{extension_pct*100:.1f}% above entry trigger ₹{entry_price:.1f} "
              f"(max allowed: {MAX_BREAKOUT_EXTENSION_PCT*100:.0f}%). "
              f"EXTENDED — do not chase. Wait for next box.")
        return None

    # --- Position Sizing (2% risk rule) ---
    max_risk_rupees = TOTAL_CAPITAL * MAX_RISK_PER_TRADE     # ₹10,000
    quantity = int(max_risk_rupees / risk_per_share)

    capital_required = quantity * entry_price
    max_capital = TOTAL_CAPITAL * MAX_CAPITAL_PER_TRADE      # ₹1,00,000

    # Cap by max capital per trade
    if capital_required > max_capital:
        quantity = int(max_capital / entry_price)
        capital_required = quantity * entry_price

    if quantity <= 0:
        return None

    actual_risk = quantity * risk_per_share
    risk_pct = (actual_risk / TOTAL_CAPITAL) * 100

    # Initial trail SL = entry * (1 - 7%)
    trail_sl = _tick_round(entry_price * (1 - TRAIL_PCT))

    # Determine signal type
    if current_price >= entry_price:
        signal_type = "BREAKOUT"
    elif current_price >= box.box_top * 0.98:  # Within 2% of box top
        signal_type = "APPROACHING"
    else:
        return None

    return TradeSignal(
        symbol=symbol,
        exchange=exchange,
        signal_type=signal_type,
        current_price=current_price,
        box_top=box.box_top,
        box_bottom=box.box_bottom,
        entry_price=entry_price,
        initial_sl=initial_sl,
        quantity=quantity,
        capital_required=capital_required,
        risk_amount=actual_risk,
        risk_pct=risk_pct,
        trail_sl=trail_sl
    )


# ── Trailing Stop Loss Engine ────────────────────────────────────────────────

def update_trailing_sl(position: OpenPosition, current_price: float) -> dict:
    """
    Update trailing stop loss for an open position.
    Uses fixed 7% trail below highest price seen.
    
    Returns dict with:
    - new_sl: updated stop loss price
    - sl_moved: True if SL was raised
    - exit_triggered: True if price hit SL
    """
    result = {
        "new_sl": position.current_sl,
        "sl_moved": False,
        "exit_triggered": False,
        "highest_price": position.highest_price
    }

    # Update highest price seen
    if current_price > position.highest_price:
        position.highest_price = current_price
        result["highest_price"] = current_price

        # Calculate new trail SL
        new_trail_sl = round(current_price * (1 - TRAIL_PCT), 2)

        # Only RAISE the SL, never lower it
        if new_trail_sl > position.current_sl:
            result["new_sl"] = new_trail_sl
            result["sl_moved"] = True

    # Check if current price has hit the stop loss
    if current_price <= position.current_sl:
        result["exit_triggered"] = True

    return result


# ── Manual Signal Override ───────────────────────────────────────────────────

def create_manual_signal(symbol: str, exchange: str,
                         box_top: float, box_bottom: float,
                         current_price: float,
                         qty_override: int = None) -> TradeSignal:
    """
    Create a signal manually (for override / testing).
    Used when you paste in box levels from your TradingView indicator.

    qty_override: If provided, replaces the risk-based quantity calculation.
                  capital_required and risk_amount are recalculated accordingly.
                  A warning is printed since this bypasses the 2% risk rule.
    """
    box = DarvasBox(
        symbol=symbol,
        box_top=box_top,
        box_bottom=box_bottom,
        box_height_pct=(box_top - box_bottom) / box_bottom,
        formed_date=datetime.now().strftime("%Y-%m-%d"),
        is_valid=True,
        reason="Manual override"
    )
    signal = generate_signal(symbol, exchange, box, current_price)
    if signal and qty_override is not None:
        if qty_override > 0:
            risk_per_share = signal.entry_price - signal.initial_sl
            signal.quantity = qty_override
            signal.capital_required = round(qty_override * signal.entry_price, 2)
            signal.risk_amount = round(qty_override * risk_per_share, 2)
            signal.risk_pct = round((signal.risk_amount / TOTAL_CAPITAL) * 100, 2)
            print(f"⚠️  QTY OVERRIDE applied: {qty_override} shares "
                  f"(auto-calc bypassed — risk rule not enforced)")
        else:
            print("⚠️  qty_override must be > 0. Using auto-calculated quantity.")
    if signal:
        print(signal)
    return signal


# ── Quick Test ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("Testing manual signal for SUNDARMFIN...")
    signal = create_manual_signal(
        symbol="SUNDARMFIN",
        exchange="NSE",
        box_top=5536,
        box_bottom=5133,
        current_price=5560
    )
