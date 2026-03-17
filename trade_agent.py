"""
trade_agent.py
Individual Trade Agent — manages one position's full lifecycle.

Responsibilities:
- Place entry LIMIT order via Fyers API
- WAIT for fill confirmation before placing SL
- Place GTT stop-loss order (survives overnight for CNC delivery)
- Poll price every 15 minutes during market hours
- Trail stop loss as price rises (7% trail)
- Modify GTT order when SL is trailed
- Exit position when SL is hit
- Log all actions to trade journal CSV
- Send WhatsApp notifications at every key event
- Support restart recovery (resume from saved position state)
"""

import time
import json
import csv
import os
import threading
from datetime import datetime, time as dtime
from typing import Optional

from darvas_engine import TradeSignal, OpenPosition, update_trailing_sl, _tick_round
from notifier import (notify_trade_entry, notify_sl_update,
                      notify_sl_hit, notify_error)
from config import (
    POLL_INTERVAL_MINUTES, MARKET_OPEN, MARKET_CLOSE,
    DEFAULT_PRODUCT_TYPE, TRADE_LOG_FILE, POSITIONS_FILE,
    USE_GTT_FOR_SL, ORDER_FILL_TIMEOUT_MINS, ORDER_POLL_INTERVAL_SECS,
    LOGS_DIR, OFFLINE_ORDER_CUTOFF, STOP_LIMIT_BUFFER_PCT, USE_STOP_LIMIT
)

# ── Thread-safe file access lock ─────────────────────────────────────────────
# Shared across all TradeAgent instances — prevents concurrent write corruption.
_positions_lock = threading.Lock()


# ── Trade Journal ────────────────────────────────────────────────────────────

def log_trade(action: str, position: OpenPosition, notes: str = ""):
    """Append a row to the CSV trade journal (thread-safe)."""
    file_exists = os.path.exists(TRADE_LOG_FILE)
    with _positions_lock:
        with open(TRADE_LOG_FILE, "a", newline="") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow([
                    "timestamp", "symbol", "action", "price",
                    "quantity", "sl", "pnl", "notes"
                ])
            writer.writerow([
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                position.symbol,
                action,
                position.entry_price,
                position.quantity,
                position.current_sl,
                position.pnl,
                notes
            ])


def save_positions(positions: dict):
    """Persist open positions to JSON file (thread-safe)."""
    with _positions_lock:
        data = {k: v.to_dict() for k, v in positions.items()}
        tmp_file = POSITIONS_FILE + ".tmp"
        with open(tmp_file, "w") as f:
            json.dump(data, f, indent=2, default=str)
        # Atomic replace to prevent partial writes from crashing recovery
        os.replace(tmp_file, POSITIONS_FILE)


def load_positions() -> dict:
    """Load open positions from JSON file."""
    if not os.path.exists(POSITIONS_FILE):
        return {}
    try:
        with open(POSITIONS_FILE, "r") as f:
            data = json.load(f)
        return {k: OpenPosition.from_dict(v) for k, v in data.items()}
    except (json.JSONDecodeError, KeyError) as e:
        print(f"⚠️ Could not load positions file: {e}. Starting fresh.")
        return {}


# ── Market Hours Check ───────────────────────────────────────────────────────

def is_market_open() -> bool:
    """Check if NSE market is currently open (Mon–Fri, 09:15–15:30)."""
    now = datetime.now().time()
    open_time = dtime(*map(int, MARKET_OPEN.split(":")))
    close_time = dtime(*map(int, MARKET_CLOSE.split(":")))
    weekday = datetime.now().weekday()
    return weekday < 5 and open_time <= now <= close_time


def is_after_hours() -> bool:
    """Return True if current time is at or past OFFLINE_ORDER_CUTOFF.

    Used to decide whether to place an offlineOrder (pre-market limit)
    for APPROACHING stocks rather than a live limit or stop-limit.
    """
    now = datetime.now().time()
    cutoff = dtime(*map(int, OFFLINE_ORDER_CUTOFF.split(":")))
    return now >= cutoff


def seconds_until_market_open() -> int:
    """Return seconds until next market open. Used for smart sleep."""
    now = datetime.now()
    open_time = dtime(*map(int, MARKET_OPEN.split(":")))
    if now.weekday() >= 5:
        # Weekend — sleep till Monday
        days_until_monday = 7 - now.weekday()
        target = now.replace(hour=open_time.hour, minute=open_time.minute,
                             second=0, microsecond=0)
        return int((target - now).total_seconds()) + days_until_monday * 86400
    next_open = now.replace(hour=open_time.hour, minute=open_time.minute,
                            second=0, microsecond=0)
    if now.time() < open_time:
        return max(0, int((next_open - now).total_seconds()))
    # Already past today's open — next open is tomorrow
    from datetime import timedelta
    tomorrow_open = (now + timedelta(days=1)).replace(
        hour=open_time.hour, minute=open_time.minute, second=0, microsecond=0)
    return int((tomorrow_open - now).total_seconds())


# ── Fyers Order Helpers ──────────────────────────────────────────────────────

def place_buy_order(fyers, signal: TradeSignal) -> dict:
    """
    Place a CNC/delivery buy order via Fyers API.
    Supports three placement modes via signal.order_mode:

    - "LIMIT"            : Plain limit at entry_price (existing behaviour).
    - "STOP_LIMIT"       : Stop-Limit (type 4). Triggered when LTP touches
                           entry_price; limit ceiling = entry * (1 + STOP_LIMIT_BUFFER_PCT).
                           Captures the breakout candle without a manual refresh.
    - "PRE_MARKET_LIMIT" : offlineOrder=True limit placed after hours.
                           Sits on the exchange overnight and fills at the
                           next session's open if price is at or above entry.

    Returns the Fyers API response dict.
    """
    symbol_fyers = f"NSE:{signal.symbol}-EQ"
    mode = getattr(signal, "order_mode", "LIMIT")   # backwards-compat guard

    if mode == "PRE_MARKET_LIMIT":
        # ── Strategy A: pre-market overnight limit ────────────────────────
        order_data = {
            "symbol": symbol_fyers,
            "qty": signal.quantity,
            "type": 1,                          # Limit
            "side": 1,                          # Buy
            "productType": DEFAULT_PRODUCT_TYPE,
            "limitPrice": signal.entry_price,
            "stopPrice": 0,
            "validity": "DAY",
            "disclosedQty": 0,
            "offlineOrder": True,               # ← key: placed after hours
        }
        print(f"🌙 PRE-MARKET LIMIT order: {signal.symbol} "
              f"×{signal.quantity} @ ₹{signal.entry_price} "
              f"[offlineOrder=True — fills at tomorrow's open]")

    elif mode == "STOP_LIMIT":
        # ── Strategy B: stop-limit to capture same-day breakout ───────────
        limit_ceiling = _tick_round(signal.entry_price * (1 + STOP_LIMIT_BUFFER_PCT))
        order_data = {
            "symbol": symbol_fyers,
            "qty": signal.quantity,
            "type": 4,                          # Stop-Limit
            "side": 1,                          # Buy
            "productType": DEFAULT_PRODUCT_TYPE,
            "limitPrice": limit_ceiling,        # upper ceiling (1.5% above entry)
            "stopPrice": _tick_round(signal.entry_price),    # trigger = entry, tick-safe
            "validity": "DAY",
            "disclosedQty": 0,
            "offlineOrder": False,
        }
        print(f"⚡ STOP-LIMIT order: {signal.symbol} "
              f"×{signal.quantity} | "
              f"Stop ₹{signal.entry_price} → Limit ₹{limit_ceiling}")

    else:
        # ── Plain LIMIT (existing behaviour) ──────────────────────────────
        order_data = {
            "symbol": symbol_fyers,
            "qty": signal.quantity,
            "type": 1,
            "side": 1,
            "productType": DEFAULT_PRODUCT_TYPE,
            "limitPrice": signal.entry_price,
            "stopPrice": 0,
            "validity": "DAY",
            "disclosedQty": 0,
            "offlineOrder": False,
        }
        print(f"📤 LIMIT order: {signal.symbol} "
              f"×{signal.quantity} @ ₹{signal.entry_price}")

    response = fyers.place_order(data=order_data)
    return response


def wait_for_fill(fyers, order_id: str, symbol: str,
                  timeout_mins: int = ORDER_FILL_TIMEOUT_MINS,
                  skip_fill_wait: bool = False) -> Optional[float]:
    """
    Poll Fyers orderbook until the order is filled or timeout.

    Fyers order statuses:
      1 = Cancelled, 2 = Traded/Filled, 3 = Transit, 4 = Rejected, 5 = Pending

    skip_fill_wait: When True (used for PRE_MARKET_LIMIT orders), returns the
      signal's entry_price immediately without polling — the order will fill
      overnight and position reconciliation at next startup will confirm it.

    Returns the actual traded price if filled, None if cancelled/timed out.
    """
    if skip_fill_wait:
        # Pre-market order: we cannot poll for fill right now (market is closed).
        # Return the entry price as an expected fill price; the actual fill
        # will be confirmed during next-session reconciliation.
        print(f"🌙 Pre-market order placed for {symbol} (id: {order_id}). "
              f"Fill will be confirmed at next session's reconciliation.")
        return None   # Caller handles via reconciliation, not fill-wait

    deadline = time.time() + timeout_mins * 60
    print(f"⏳ Waiting up to {timeout_mins} min for {symbol} fill (order: {order_id})...")
    # Give the exchange 10s to settle the order before first poll.
    # Polling immediately can return a transient status=4 (rejected) while the
    # order is still propagating — causing a false abort.
    time.sleep(10)

    while time.time() < deadline:
        try:
            resp = fyers.orderbook()
            if resp.get("s") == "ok":
                orders = resp.get("orderBook", [])
                for order in orders:
                    if str(order.get("id")) == str(order_id):
                        status = order.get("status")
                        if status == 2:  # Filled
                            filled_price = order.get("tradedPrice", 0)
                            print(f"✅ Order filled at ₹{filled_price}")
                            return filled_price
                        elif status in (1, 4):  # Cancelled or Rejected
                            reason = order.get("message") or order.get("reason") or "no reason given"
                            status_label = "cancelled" if status == 1 else "rejected"
                            print(f"❌ Order {order_id} {status_label} by exchange: {reason}")
                            return None
                        else:
                            print(f"   Order pending (status={status})... polling again.")
        except Exception as e:
            print(f"⚠️ Error polling orderbook: {e}")

        time.sleep(ORDER_POLL_INTERVAL_SECS)

    # Timed out — cancel the unfilled order
    print(f"⏰ Order fill timeout for {symbol}. Cancelling order {order_id}.")
    try:
        fyers.cancel_order(data={"id": order_id})
    except Exception as e:
        print(f"⚠️ Could not cancel timed-out order: {e}")
    return None


def place_gtt_sl_order(fyers, position: OpenPosition) -> dict:
    """
    Place a GTT (Good Till Triggered) stop-loss order for a CNC position.
    GTT orders persist overnight — critical for swing/delivery trading.
    
    When price drops to or below sl_price, a market SELL order triggers automatically.
    """
    symbol_fyers = f"NSE:{position.symbol}-EQ"
    gtt_data = {
        "symbol": symbol_fyers,
        "type": "single",       # Single condition GTT
        "condition": [          # Trigger when LTP <= SL price
            {
                "ltp": position.current_sl,
                "op": "<=",
            }
        ],
        "orders": [
            {
                "side": -1,                         # Sell
                "qty": position.quantity,
                "type": 2,                          # Market order on trigger
                "productType": position.product_type,
                "limitPrice": 0,
                "stopPrice": 0,
            }
        ],
        "validity": "GTT",
    }
    print(f"🛡️ Placing GTT SL for {position.symbol} @ ₹{position.current_sl} (persists overnight)")
    response = fyers.place_gtt(data=gtt_data)
    return response


def place_intraday_sl_order(fyers, position: OpenPosition) -> dict:
    """
    DAY validity SL-M order — for intraday positions only.
    Do NOT use for CNC delivery trades (dies at 3:30 PM).
    """
    symbol_fyers = f"NSE:{position.symbol}-EQ"
    order_data = {
        "symbol": symbol_fyers,
        "qty": position.quantity,
        "type": 3,              # 3 = Stop order (SL-M)
        "side": -1,             # Sell
        "productType": position.product_type,
        "limitPrice": 0,
        "stopPrice": position.current_sl,
        "validity": "DAY",
        "disclosedQty": 0,
        "offlineOrder": False,
    }
    print(f"🛡️ Placing DAY SL for {position.symbol} @ ₹{position.current_sl}")
    response = fyers.place_order(data=order_data)
    return response


def place_sl_order(fyers, position: OpenPosition) -> dict:
    """
    Place SL order — uses GTT for CNC delivery (USE_GTT_FOR_SL=True)
    or DAY SL-M for intraday. GTT is STRONGLY recommended for swing trades.
    """
    if USE_GTT_FOR_SL and position.product_type == "CNC":
        return place_gtt_sl_order(fyers, position)
    else:
        return place_intraday_sl_order(fyers, position)


def modify_sl_order(fyers, position: OpenPosition, new_sl: float) -> dict:
    """
    Update SL when trailing SL moves up.
    For GTT: cancel old GTT and place new one (Fyers GTT doesn't support modify).
    For DAY SL: use modify_order API.
    """
    if USE_GTT_FOR_SL and position.product_type == "CNC":
        # Cancel old GTT
        if position.sl_order_id:
            try:
                fyers.cancel_gtt(data={"id": position.sl_order_id})
                print(f"🗑️ Cancelled old GTT {position.sl_order_id}")
            except Exception as e:
                print(f"⚠️ Could not cancel old GTT: {e}")
        # Place new GTT at higher SL
        position.current_sl = new_sl
        resp = place_gtt_sl_order(fyers, position)
        return resp
    else:
        order_data = {
            "id": position.sl_order_id,
            "type": 3,
            "stopPrice": new_sl,
            "limitPrice": 0,
        }
        print(f"📝 Modifying DAY SL order to ₹{new_sl}")
        return fyers.modify_order(data=order_data)


def cancel_sl_order(fyers, position: OpenPosition) -> dict:
    """Cancel the active SL order (before placing market sell on exit)."""
    if not position.sl_order_id:
        return {}
    try:
        if USE_GTT_FOR_SL and position.product_type == "CNC":
            resp = fyers.cancel_gtt(data={"id": position.sl_order_id})
        else:
            resp = fyers.cancel_order(data={"id": position.sl_order_id})
        print(f"🗑️ Cancelled SL order {position.sl_order_id}")
        return resp
    except Exception as e:
        print(f"⚠️ Could not cancel SL order: {e}")
        return {}


def place_market_sell(fyers, position: OpenPosition, reason: str = "SL_HIT") -> dict:
    """Place a market sell order to exit a position immediately."""
    symbol_fyers = f"NSE:{position.symbol}-EQ"
    order_data = {
        "symbol": symbol_fyers,
        "qty": position.quantity,
        "type": 2,              # Market order
        "side": -1,             # Sell
        "productType": position.product_type,
        "limitPrice": 0,
        "stopPrice": 0,
        "validity": "DAY",
        "disclosedQty": 0,
        "offlineOrder": False,
    }
    print(f"🚨 Market SELL: {position.symbol} × {position.quantity} | Reason: {reason}")
    return fyers.place_order(data=order_data)


def get_ltp(fyers, symbol: str) -> Optional[float]:
    """Get Last Traded Price for a symbol."""
    symbol_fyers = f"NSE:{symbol}-EQ"
    try:
        response = fyers.quotes(data={"symbols": symbol_fyers})
        if response.get("s") == "ok":
            return response["d"][0]["v"]["lp"]
    except Exception as e:
        print(f"⚠️ LTP fetch error for {symbol}: {e}")
    return None


# ── Core Trade Agent ─────────────────────────────────────────────────────────

class TradeAgent:
    """
    Autonomous agent managing a single Darvas Box trade's full lifecycle:
    Entry → Fill Wait → SL Placement → Monitoring → Trail → Exit

    Can be created fresh (from signal) or resumed after restart (from position).
    """

    def __init__(self, fyers, signal: TradeSignal, dry_run: bool = False):
        self.fyers = fyers
        self.signal = signal
        self.dry_run = dry_run
        self.position: Optional[OpenPosition] = None
        self.active = False

    @classmethod
    def from_position(cls, fyers, position: OpenPosition,
                      dry_run: bool = False) -> "TradeAgent":
        """
        Resume a TradeAgent from a saved position (after orchestrator restart).
        The agent skips entry and goes straight to monitoring.
        """
        # Create a dummy signal so from_position works without needing the original signal
        from darvas_engine import TradeSignal
        dummy_signal = TradeSignal(
            symbol=position.symbol,
            exchange=position.exchange,
            signal_type="RESUMED",
            current_price=position.entry_price,
            box_top=position.box_top,
            box_bottom=position.box_bottom,
            entry_price=position.entry_price,
            initial_sl=position.initial_sl,
            quantity=position.quantity,
            capital_required=position.entry_price * position.quantity,
            risk_amount=0,
            risk_pct=0,
            trail_sl=position.current_sl,
        )
        agent = cls(fyers, dummy_signal, dry_run=dry_run)
        agent.position = position
        agent.active = (position.status == "OPEN")
        return agent

    def enter_trade(self) -> bool:
        """
        Place entry order → wait for fill confirmation → place SL.
        Returns True if trade was successfully entered (or queued overnight), False on error.

        For PRE_MARKET_LIMIT orders the flow is different:
          1. Place offlineOrder limit with Fyers (fills at next open)
          2. Log position as PENDING_OVERNIGHT (no fill-wait, no SL yet)
          3. Next-session reconciliation promotes it to OPEN and places the GTT SL.
        """
        signal = self.signal
        mode = getattr(signal, "order_mode", "LIMIT")
        print(f"\n{'='*55}")
        print(f"  TRADE AGENT STARTING: {signal.symbol} [{mode}]")
        print(f"{'='*55}")
        print(signal)

        if self.dry_run:
            order_id = f"DRY_RUN_{signal.symbol}_{int(time.time())}"
            filled_price = signal.entry_price
            if mode == "PRE_MARKET_LIMIT":
                print(f"🧪 DRY RUN — Pre-market order simulated (offlineOrder=True). "
                      f"Not waiting for fill.")
            else:
                print(f"🧪 DRY RUN — Simulated fill at ₹{filled_price}")
        else:
            # Step 1: Place buy order (mode-aware)
            resp = place_buy_order(self.fyers, signal)
            if resp.get("s") != "ok":
                msg = f"Buy order FAILED for {signal.symbol}: {resp}"
                print(f"❌ {msg}")
                notify_error(msg)
                return False
            order_id = resp.get("id", "UNKNOWN")

            if mode == "PRE_MARKET_LIMIT":
                # ── Strategy A: offline order placed, do NOT block on fill ──
                # Save as PENDING_OVERNIGHT; reconciliation at next session open
                # will detect the fill and transition to OPEN + place GTT SL.
                from config import DEFAULT_PRODUCT_TYPE
                self.position = OpenPosition(
                    symbol=signal.symbol,
                    exchange=signal.exchange,
                    entry_price=signal.entry_price,   # expected fill
                    quantity=signal.quantity,
                    box_top=signal.box_top,
                    box_bottom=signal.box_bottom,
                    initial_sl=signal.initial_sl,
                    current_sl=signal.initial_sl,
                    highest_price=signal.entry_price,
                    product_type=DEFAULT_PRODUCT_TYPE,
                    entry_time=datetime.now().isoformat(),
                    fyers_order_id=order_id,
                    status="PENDING_OVERNIGHT",
                )
                log_trade("PENDING_OVERNIGHT", self.position,
                          f"offlineOrder id: {order_id} | "
                          f"Entry target: ₹{signal.entry_price} | "
                          f"SL to be placed after fill confirmation")
                notify_trade_entry(
                    signal.symbol, signal.entry_price,
                    signal.quantity, signal.initial_sl,
                    signal.entry_price * signal.quantity
                )
                print(f"🌙 Pre-market order queued. Agent will resume at next session open.")
                self.active = False   # Not yet active — awaiting next-session fill
                return True

            # ── Step 2: WAIT for fill (LIMIT / STOP_LIMIT) ─────────────────
            filled_price = wait_for_fill(self.fyers, order_id, signal.symbol)
            if filled_price is None:
                msg = (f"Order did not fill within {ORDER_FILL_TIMEOUT_MINS} min "
                       f"for {signal.symbol}. Aborted.")
                print(f"⚠️ {msg}")
                notify_error(msg)
                return False

        # Step 3: Create position record using the ACTUAL filled price
        from config import DEFAULT_PRODUCT_TYPE
        self.position = OpenPosition(
            symbol=signal.symbol,
            exchange=signal.exchange,
            entry_price=filled_price,   # Use actual fill, not limit price
            quantity=signal.quantity,
            box_top=signal.box_top,
            box_bottom=signal.box_bottom,
            initial_sl=signal.initial_sl,
            current_sl=signal.initial_sl,
            highest_price=filled_price,
            product_type=DEFAULT_PRODUCT_TYPE,
            entry_time=datetime.now().isoformat(),
            fyers_order_id=order_id,
        )

        # Step 4: Place SL order (GTT for CNC, DAY SL-M for intraday)
        if not self.dry_run:
            sl_resp = place_sl_order(self.fyers, self.position)
            if sl_resp.get("s") == "ok":
                # GTT returns "id" inside data dict; regular order returns at top level
                sl_id = sl_resp.get("data", {}).get("id") or sl_resp.get("id", "")
                self.position.sl_order_id = str(sl_id)
                sl_type = "GTT" if USE_GTT_FOR_SL else "DAY SL"
                print(f"🛡️ {sl_type} order placed: {self.position.sl_order_id}")
            else:
                # SL failed — CRITICAL. Notify and still track position manually.
                msg = (f"⚠️ SL order FAILED for {signal.symbol}! "
                       f"Position is UNPROTECTED. Response: {sl_resp}. "
                       f"MANUALLY place SL at ₹{self.position.current_sl:.2f} NOW.")
                print(f"🚨 {msg}")
                notify_error(msg)
                # Don't abort — position is open, we must track it.

        # Step 5: Notify success and log
        notify_trade_entry(
            signal.symbol, filled_price,
            signal.quantity, signal.initial_sl,
            filled_price * signal.quantity
        )
        log_trade("ENTRY", self.position,
                  f"Box: {signal.box_bottom}-{signal.box_top} | "
                  f"Mode: {mode} | GTT_SL: {USE_GTT_FOR_SL} | "
                  f"SL_ID: {self.position.sl_order_id}")
        self.active = True
        print(f"✅ Trade entered. Fill: ₹{filled_price:.2f} | SL: ₹{self.position.current_sl:.2f}")
        return True

    def monitor_once(self) -> str:
        """
        Single monitoring cycle. Checks price, updates trailing SL.
        Returns: "ACTIVE" | "SL_HIT" | "ERROR"
        """
        if not self.position or not self.active:
            return "ERROR"

        ltp = get_ltp(self.fyers, self.position.symbol)
        if ltp is None:
            print(f"⚠️ Could not fetch price for {self.position.symbol}")
            return "ACTIVE"  # Don't exit on price fetch failure

        pos = self.position
        print(f"[{datetime.now().strftime('%H:%M')}] {pos.symbol}: "
              f"₹{ltp:.2f} | SL: ₹{pos.current_sl:.2f} | "
              f"High: ₹{pos.highest_price:.2f} | "
              f"P&L: ₹{(ltp - pos.entry_price) * pos.quantity:,.0f}")

        # Update trailing SL
        trail_result = update_trailing_sl(self.position, ltp)

        # Check for exit
        if trail_result["exit_triggered"]:
            print(f"🔴 SL HIT for {pos.symbol} at ₹{ltp:.2f}")
            return self._exit_position(ltp, reason="SL_HIT")

        # If SL moved up — update exchange order
        if trail_result["sl_moved"]:
            old_sl = pos.current_sl
            new_sl = trail_result["new_sl"]
            pos.highest_price = trail_result["highest_price"]

            if not self.dry_run and pos.sl_order_id:
                # modify_sl_order handles GTT cancel+replace internally
                resp = modify_sl_order(self.fyers, pos, new_sl)
                if resp.get("s") == "ok":
                    # Update sl_order_id if a new GTT was placed
                    new_id = resp.get("data", {}).get("id") or resp.get("id", "")
                    if new_id:
                        pos.sl_order_id = str(new_id)
                else:
                    print(f"⚠️ SL modify failed: {resp}")

            pos.current_sl = new_sl
            notify_sl_update(pos.symbol, old_sl, new_sl, ltp)
            log_trade("SL_TRAIL", pos, f"SL ₹{old_sl:.2f} → ₹{new_sl:.2f}")
            print(f"📈 SL trailed: ₹{old_sl:.2f} → ₹{new_sl:.2f}")

        return "ACTIVE"

    def _exit_position(self, exit_price: float, reason: str) -> str:
        """Handle position exit: cancel SL, place market sell, log, notify."""
        pos = self.position
        pos.pnl = (exit_price - pos.entry_price) * pos.quantity
        pos.status = reason

        if not self.dry_run:
            cancel_sl_order(self.fyers, pos)
            place_market_sell(self.fyers, pos, reason)

        notify_sl_hit(pos.symbol, exit_price, pos.entry_price, pos.quantity, pos.pnl)
        log_trade("EXIT", pos, f"Reason: {reason} | P&L: ₹{pos.pnl:,.0f}")
        self.active = False
        emoji = "🟢" if pos.pnl >= 0 else "🔴"
        print(f"{emoji} Position closed | {reason} | P&L: ₹{pos.pnl:,.0f}")
        return "SL_HIT"

    def run(self, poll_minutes: int = POLL_INTERVAL_MINUTES):
        """
        Full lifecycle loop. Enter trade → monitor → exit.
        If position is already open (resumed), skip to monitoring.
        """
        # For resumed positions (from restart), skip entry
        if self.position and self.position.status == "OPEN":
            print(f"\n♻️ Resuming monitoring for {self.position.symbol} "
                  f"(SL: ₹{self.position.current_sl:.2f})")
            self.active = True
        elif not self.enter_trade():
            return

        print(f"\n🔄 Monitoring {self.position.symbol} every {poll_minutes} min...")

        while self.active:
            if not is_market_open():
                wait_secs = min(seconds_until_market_open(), 300)  # check every 5 min max
                print(f"⏸️  Market closed. Resuming in ~{wait_secs//60} min.")
                time.sleep(wait_secs)
                continue

            status = self.monitor_once()
            if status == "SL_HIT":
                print(f"🏁 Agent for {self.position.symbol} completed.")
                break

            time.sleep(poll_minutes * 60)

        return self.position
