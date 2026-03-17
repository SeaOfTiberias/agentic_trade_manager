"""
orchestrator.py
Master Orchestrator — manages multiple TradeAgents simultaneously.

Key improvements over original:
- Resumes existing positions on startup (restart-safe)
- Reconciles with Fyers API on launch to detect positions modified externally
- Thread-safe shared position state
- Exposes HTTP endpoint for scanner to POST signals directly (no JSON file polling)
- SaaS mode flag (Phase 1): wraps everything in a FastAPI app

Usage:
  python orchestrator.py                  # Interactive manual mode
  python orchestrator.py --auto           # Poll scanner_signals.json
  python orchestrator.py --dry-run        # Simulate without real orders
  python orchestrator.py --saas           # Start REST API server (Phase 1)
"""

import threading
import time
import json
import csv
import glob
import argparse
import os
from datetime import datetime

from fyers_auth import get_fyers_client
from darvas_engine import create_manual_signal, DarvasBox, generate_signal, _tick_round
from trade_agent import (
    TradeAgent, load_positions, save_positions,
    is_after_hours
)
from notifier import send_whatsapp, notify_new_signal, notify_error
from license_client import check_license
from config import (MAX_OPEN_POSITIONS, TOTAL_CAPITAL, MAX_RISK_PER_TRADE,
                    MAX_CAPITAL_PER_TRADE, BREAKOUT_BUFFER_PCT,
                    POLL_INTERVAL_MINUTES, SAAS_MODE, API_HOST, API_PORT,
                    USE_STOP_LIMIT, DARVAS_SCAN_DIR, PREMARKET_MAX_DIST_PCT)

# File your Python scanner writes signals to (for --auto mode)
SCANNER_OUTPUT_FILE = "scanner_signals.json"

# Global shared agent registry (symbol → TradeAgent)
# Protected by _agents_lock for thread safety
_agents: dict = {}
_agents_lock = threading.Lock()


# ── Portfolio Summary ────────────────────────────────────────────────────────

def print_portfolio_summary():
    """Print current portfolio status to console."""
    with _agents_lock:
        agents = dict(_agents)

    print(f"\n{'='*65}")
    print(f"  DARVAS PORTFOLIO — {datetime.now().strftime('%d-%b-%Y %H:%M')}")
    print(f"{'='*65}")

    if not agents:
        print("  No open positions.")
    else:
        total_pnl = 0
        total_capital_used = 0
        for symbol, agent in agents.items():
            if agent.position:
                pos = agent.position
                status = "🟢 ACTIVE" if agent.active else "⚫ CLOSED"
                pnl_str = f"₹{pos.pnl:+,.0f}"
                print(f"  {symbol:15} {status} | "
                      f"Entry: ₹{pos.entry_price:.0f} | "
                      f"SL: ₹{pos.current_sl:.0f} | "
                      f"High: ₹{pos.highest_price:.0f} | "
                      f"P&L: {pnl_str}")
                if agent.active:
                    total_pnl += pos.pnl
                    total_capital_used += pos.entry_price * pos.quantity

        print(f"{'─'*65}")
        print(f"  {'TOTAL P&L':15}     {'₹'+f'{total_pnl:+,.0f}':>20}")

    active_count = sum(1 for a in agents.values() if a.active)
    print(f"\n  Active positions : {active_count}/{MAX_OPEN_POSITIONS}")
    print(f"{'='*65}\n")


# ── Reconcile with Fyers on Startup ─────────────────────────────────────────

def reconcile_with_broker(fyers) -> None:
    """
    On startup, check Fyers holdings vs our saved positions.
    Alerts if discrepancies found (e.g., SL was hit overnight via GTT).
    """
    print("\n🔍 Reconciling with Fyers...")
    try:
        resp = fyers.holdings()
        if resp.get("s") != "ok":
            print(f"⚠️ Could not fetch Fyers holdings: {resp}")
            return

        holdings = {
            h["symbol"].replace("NSE:", "").replace("-EQ", ""): h
            for h in resp.get("holdings", [])
        }

        saved = load_positions()
        for symbol, pos in saved.items():
            if pos.status != "OPEN":
                continue
            if symbol not in holdings:
                print(f"⚠️ {symbol}: was OPEN in our records but NOT in Fyers holdings!")
                print(f"   Possible GTT SL was triggered overnight. Check trade journal.")
                notify_error(
                    f"RECONCILE: {symbol} missing from Fyers holdings. "
                    f"SL may have hit overnight. Review your account."
                )
                # Mark as closed in our records
                pos.status = "CLOSED_RECONCILE"
            else:
                fyers_qty = holdings[symbol].get("quantity", 0)
                if fyers_qty != pos.quantity:
                    print(f"⚠️ {symbol}: qty mismatch — "
                          f"our records: {pos.quantity}, Fyers: {fyers_qty}")
                    notify_error(
                        f"RECONCILE: {symbol} qty mismatch. "
                        f"Expected {pos.quantity}, found {fyers_qty}."
                    )
                else:
                    print(f"  ✅ {symbol}: {pos.quantity} shares confirmed in Fyers")

        # Save reconciled positions
        save_positions(saved)
        print("✅ Reconciliation complete.\n")

    except Exception as e:
        print(f"⚠️ Reconciliation error: {e}")


# ── Agent Spawner ────────────────────────────────────────────────────────────

def spawn_agent(fyers, signal, dry_run: bool = False) -> bool:
    """
    Spawn a new TradeAgent thread for a given signal.
    Returns True if spawned, False if skipped (duplicate or max positions).
    """
    with _agents_lock:
        symbol = signal.symbol

        if symbol in _agents and _agents[symbol].active:
            print(f"⚠️  Agent for {symbol} already active. Skipping.")
            return False

        active_count = sum(1 for a in _agents.values() if a.active)
        if active_count >= MAX_OPEN_POSITIONS:
            msg = f"Max positions ({MAX_OPEN_POSITIONS}) reached. Cannot add {symbol}."
            print(f"⛔ {msg}")
            notify_error(msg)
            return False

        notify_new_signal(
            signal.symbol, signal.signal_type,
            signal.current_price, signal.box_top, signal.entry_price
        )

        agent = TradeAgent(fyers, signal, dry_run=dry_run)
        _agents[symbol] = agent

    thread = threading.Thread(
        target=_run_agent_and_save,
        args=(agent, symbol),
        name=f"agent_{symbol}",
        daemon=True
    )
    thread.start()
    print(f"🚀 Agent spawned for {symbol} in background thread.")
    return True


def _run_agent_and_save(agent: TradeAgent, symbol: str):
    """Wrapper: run agent, then save position state when done."""
    try:
        agent.run()
    except Exception as e:
        print(f"💥 Agent for {symbol} crashed: {e}")
        notify_error(f"Trade agent for {symbol} crashed: {e}")
    finally:
        # Persist final position state after agent completes/crashes
        with _agents_lock:
            positions_to_save = {
                sym: ag.position
                for sym, ag in _agents.items()
                if ag.position is not None
            }
        save_positions(positions_to_save)


# ── Startup: Resume Saved Positions ─────────────────────────────────────────

def resume_saved_positions(fyers, dry_run: bool) -> int:
    """
    On startup, reload any positions saved from the previous session.
    Each open position gets its agent resumed in a background thread.
    Returns number of positions resumed.
    """
    saved = load_positions()
    resumed = 0

    for symbol, pos in saved.items():
        if pos.status != "OPEN":
            continue

        print(f"♻️ Resuming position: {symbol} | SL: ₹{pos.current_sl:.2f}")
        agent = TradeAgent.from_position(fyers, pos, dry_run=dry_run)

        with _agents_lock:
            _agents[symbol] = agent

        thread = threading.Thread(
            target=_run_agent_and_save,
            args=(agent, symbol),
            name=f"agent_{symbol}_resumed",
            daemon=True
        )
        thread.start()
        resumed += 1

    return resumed


# ── DarvasTrader Scanner CSV Integration ─────────────────────────────────────

def find_latest_scan(scan_dir: str = DARVAS_SCAN_DIR) -> str | None:
    """Return the path of the most recently written darvas_scan_*.csv file.

    DarvasTrader names files:  darvas_scan_YYYYMMDD_HHMM.csv
    Alphabetical sort == chronological order (ISO date prefix).
    Returns None if directory doesn't exist or has no matching files.
    """
    if not os.path.isdir(scan_dir):
        return None
    pattern = os.path.join(scan_dir, "darvas_scan_*.csv")
    matches = sorted(glob.glob(pattern))
    return matches[-1] if matches else None


def signal_from_scan_row(row: dict, exchange: str = "NSE"):
    """Convert one row from a darvas_scan CSV into a TradeSignal.

    Column mapping (darvas_trader -> TradeSignal):
      box_ceiling -> box_top & entry_price (ceiling * 1.002, 0.2% buffer)
      box_floor   -> box_bottom
      sl_price    -> initial_sl  (scanner already applied its buffer)
      close       -> current_price
      status      -> signal_type (APPROACHING / FRESH BREAKOUT)

    Quantity is computed from current config risk settings.
    Returns None if the row is malformed or quantity works out to zero.
    """
    from config import MAX_BREAKOUT_EXTENSION_PCT, TRAIL_PCT
    from darvas_engine import TradeSignal

    try:
        symbol      = row["symbol"].strip().upper()
        status_raw  = row["status"].strip().upper()
        close       = float(row["close"])
        box_ceiling = float(row["box_ceiling"])
        box_floor   = float(row["box_floor"])
        sl_price    = float(row["sl_price"])
    except (KeyError, ValueError) as e:
        print(f"  [scan_row] Bad data in row {row.get('symbol', '?')}: {e}")
        return None

    # Entry = 0.2% above ceiling (same formula as darvas_engine)
    entry_price    = _tick_round(box_ceiling * (1 + BREAKOUT_BUFFER_PCT))
    risk_per_share = entry_price - sl_price
    if risk_per_share <= 0:
        print(f"  [{symbol}] SL >= entry. Skipping.")
        return None

    # Extension guard: stock already ran more than MAX_BREAKOUT_EXTENSION_PCT above entry
    if close > entry_price:
        ext = (close - entry_price) / entry_price
        if ext > MAX_BREAKOUT_EXTENSION_PCT:
            print(f"  [{symbol}] Rs.{close:.1f} is {ext*100:.1f}% above entry "
                  f"Rs.{entry_price} -- extended, skipping.")
            return None

    # 2% risk rule, capped at max capital per trade
    max_risk_rs  = TOTAL_CAPITAL * MAX_RISK_PER_TRADE
    quantity     = int(max_risk_rs / risk_per_share)
    capital_req  = quantity * entry_price
    max_capital  = TOTAL_CAPITAL * MAX_CAPITAL_PER_TRADE
    if capital_req > max_capital:
        quantity    = int(max_capital / entry_price)
        capital_req = quantity * entry_price
    if quantity <= 0:
        print(f"  [{symbol}] Qty rounds to 0. Skipping.")
        return None

    actual_risk = quantity * risk_per_share
    trail_sl    = _tick_round(entry_price * (1 - TRAIL_PCT))
    signal_type = "BREAKOUT" if "BREAKOUT" in status_raw else "APPROACHING"

    return TradeSignal(
        symbol           = symbol,
        exchange         = exchange,
        signal_type      = signal_type,
        current_price    = close,
        box_top          = box_ceiling,
        box_bottom       = box_floor,
        entry_price      = entry_price,
        initial_sl       = _tick_round(sl_price),  # round to valid tick (0.5 default)
        quantity         = quantity,
        capital_required = capital_req,
        risk_amount      = actual_risk,
        risk_pct         = round((actual_risk / TOTAL_CAPITAL) * 100, 2),
        trail_sl         = trail_sl,
        order_mode       = "LIMIT",         # caller overrides for pre-market
    )


# ── Scanner File Poller (Auto Mode) ─────────────────────────────────────────

def _assign_order_mode(signal, is_approaching: bool) -> None:
    """Set signal.order_mode based on signal type and time of day.

    Routing table:
      APPROACHING + after hours  → PRE_MARKET_LIMIT  (Strategy A)
      BREAKOUT   + USE_STOP_LIMIT → STOP_LIMIT        (Strategy B)
      anything else               → LIMIT             (existing)
    """
    if is_approaching and is_after_hours():
        signal.order_mode = "PRE_MARKET_LIMIT"
    elif not is_approaching and USE_STOP_LIMIT:
        signal.order_mode = "STOP_LIMIT"
    else:
        signal.order_mode = "LIMIT"


def poll_scanner(fyers, dry_run: bool, seen_signals: set):
    """
    Poll scanner_signals.json for new signals.
    Your Python scanner should write to this file periodically.

    Signal format:
    [{"symbol": "SUNDARMFIN", "exchange": "NSE",
      "box_top": 5536, "box_bottom": 5133, "current_price": 5560}]
    """
    if not os.path.exists(SCANNER_OUTPUT_FILE):
        return

    try:
        with open(SCANNER_OUTPUT_FILE, "r") as f:
            scanner_output = json.load(f)

        if not isinstance(scanner_output, list):
            print("⚠️ scanner_signals.json must be a list of signal objects.")
            return

        for item in scanner_output:
            symbol = item.get("symbol", "").upper()
            box_top = item.get("box_top")
            box_bottom = item.get("box_bottom")
            current_price = item.get("current_price")

            # Basic schema validation
            if not all([symbol, box_top, box_bottom, current_price]):
                print(f"⚠️ Skipping malformed signal: {item}")
                continue

            key = f"{symbol}_{box_top}_{box_bottom}"
            if key in seen_signals:
                continue

            print(f"\n🔔 New scanner signal: {symbol}")
            signal = create_manual_signal(
                symbol=symbol,
                exchange=item.get("exchange", "NSE"),
                box_top=float(box_top),
                box_bottom=float(box_bottom),
                current_price=float(current_price)
            )

            if signal:
                # ── Route to correct order mode (A+B strategy) ──────────────
                is_approaching = (signal.signal_type == "APPROACHING")
                _assign_order_mode(signal, is_approaching)
                print(f"   Order mode: {signal.order_mode}")
                seen_signals.add(key)
                spawn_agent(fyers, signal, dry_run=dry_run)
            else:
                print(f"  Signal invalid for {symbol} -- check box levels.")

    except json.JSONDecodeError as e:
        print(f"scanner_signals.json parse error: {e}")
    except Exception as e:
        print(f"Scanner poll error: {e}")


# ── Pre-market Pass: place overnight orders for APPROACHING stocks ────────────

def run_premarket_pass(fyers, dry_run: bool):
    """
    One-shot pass run after market close (e.g. via Task Scheduler at 16:00).

    SOURCE PRIORITY:
      1. Latest darvas_scan_*.csv from DARVAS_SCAN_DIR  <- preferred
         Box levels, entry and SL are read directly -- no recalculation.
      2. scanner_signals.json (fallback, existing behaviour)

    Only APPROACHING stocks are acted on; FRESH BREAKOUT rows are skipped
    (stock already moved -- wait for the next box to form).

    Usage:
        python orchestrator.py --premarket [--dry-run]
    """
    print(f"\n{'='*65}")
    print(f"  PRE-MARKET PASS -- {datetime.now().strftime('%d-%b-%Y %H:%M')}")
    if dry_run:
        print("  DRY RUN -- No real orders will be placed")
    print(f"{'='*65}")

    placed  = 0
    skipped = 0

    # ── Source 1: DarvasTrader scanner CSV ───────────────────────────────────
    scan_file = find_latest_scan()
    if scan_file:
        print(f"\n  Source : {os.path.basename(scan_file)}")
        print(f"  Dir    : {os.path.dirname(scan_file)}\n")

        try:
            with open(scan_file, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                rows = list(reader)
        except Exception as e:
            print(f"  Could not read scan file: {e}")
            rows = []

        for row in rows:
            symbol     = row.get("symbol", "").strip().upper()
            status     = row.get("status", "").strip().upper()
            alert_tier = row.get("alert_tier", "").strip().upper()

            # Only pre-place orders for APPROACHING stocks
            if "APPROACHING" not in status:
                print(f"  [{symbol:15}] status={status} -- skip (not APPROACHING)")
                skipped += 1
                continue

            # Distance-to-ceiling filter: skip if stock is too far from ceiling
            try:
                dist = float(row.get("dist_to_ceil", 0))
            except (ValueError, TypeError):
                dist = 0.0
            if dist > PREMARKET_MAX_DIST_PCT:
                print(f"  [{symbol:15}] dist={dist:.1f}% > {PREMARKET_MAX_DIST_PCT}% limit -- skip")
                skipped += 1
                continue

            signal = signal_from_scan_row(row)
            if not signal:
                skipped += 1
                continue

            # Print a mini order card before placing
            tier_tag = f"[{alert_tier}]" if alert_tier else ""
            print(f"  [{symbol:15}] {tier_tag:6} "
                  f"Entry Rs.{signal.entry_price:.1f} | "
                  f"SL Rs.{signal.initial_sl:.1f} | "
                  f"Qty {signal.quantity}")

            signal.order_mode = "PRE_MARKET_LIMIT"
            spawned = spawn_agent(fyers, signal, dry_run=dry_run)
            if spawned:
                placed += 1
            else:
                skipped += 1

    # ── Source 2: scanner_signals.json (fallback) ─────────────────────────────
    else:
        print(f"  No darvas_scan_*.csv found in {DARVAS_SCAN_DIR}.")
        print(f"  Falling back to {SCANNER_OUTPUT_FILE}...")

        if not os.path.exists(SCANNER_OUTPUT_FILE):
            print(f"  {SCANNER_OUTPUT_FILE} also not found. Nothing to do.")
            return

        try:
            with open(SCANNER_OUTPUT_FILE, "r") as f:
                scanner_output = json.load(f)
        except Exception as e:
            print(f"  Could not read {SCANNER_OUTPUT_FILE}: {e}")
            return

        for item in scanner_output:
            symbol        = item.get("symbol", "").upper()
            box_top       = item.get("box_top")
            box_bottom    = item.get("box_bottom")
            current_price = item.get("current_price")

            if not all([symbol, box_top, box_bottom, current_price]):
                print(f"  Malformed item, skipping: {item}")
                skipped += 1
                continue

            signal = create_manual_signal(
                symbol=symbol,
                exchange=item.get("exchange", "NSE"),
                box_top=float(box_top),
                box_bottom=float(box_bottom),
                current_price=float(current_price)
            )
            if not signal or signal.signal_type != "APPROACHING":
                skipped += 1
                continue

            signal.order_mode = "PRE_MARKET_LIMIT"
            spawned = spawn_agent(fyers, signal, dry_run=dry_run)
            if spawned:
                placed += 1
            else:
                skipped += 1

    time.sleep(2)  # Let threads log before printing summary
    print(f"\n  Pre-market pass complete: {placed} order(s) queued, {skipped} skipped.")
    send_whatsapp(f"Pre-market pass: {placed} overnight limit order(s) placed | "
                  f"{'DRY RUN' if dry_run else 'LIVE'}")



# ── Manual Input Mode ────────────────────────────────────────────────────────

def manual_input_loop(fyers, dry_run: bool):
    """Interactive CLI loop for manually entering trade signals."""
    print("\n" + "="*60)
    print("  DARVAS TRADER — MANUAL SIGNAL MODE")
    if dry_run:
        print("  🧪 DRY RUN — No real orders will be placed")
    print("="*60)
    print("Commands:")
    print("  new      → Enter a new trade signal")
    print("  status   → Show portfolio status")
    print("  save     → Force-save current position state")
    print("  exit     → Exit all positions and quit")
    print("  quit     → Quit (positions continue via GTT)")
    print("="*60)

    while True:
        try:
            cmd = input("\n> Command: ").strip().lower()

            if cmd == "new":
                print("\n── Enter Signal Details ──")
                symbol = input("  Symbol (e.g. SUNDARMFIN): ").strip().upper()
                exchange = input("  Exchange [NSE]: ").strip().upper() or "NSE"
                box_top = float(input("  Box Top (₹): "))
                box_bottom = float(input("  Box Bottom (₹): "))
                current_price = float(input("  Current Price (₹): "))

                # Show signal with auto-calculated qty first
                signal = create_manual_signal(symbol, exchange,
                                              box_top, box_bottom, current_price)
                if signal:
                    qty_input = input(
                        f"  Qty override [Enter to keep auto={signal.quantity}]: "
                    ).strip()
                    if qty_input:
                        signal = create_manual_signal(
                            symbol, exchange, box_top, box_bottom, current_price,
                            qty_override=int(qty_input)
                        )

                    confirm = input(f"\n  Confirm trade? (y/n): ").strip().lower()
                    if confirm == "y":
                        spawn_agent(fyers, signal, dry_run=dry_run)
                    else:
                        print("  Signal discarded.")
                else:
                    print("  ❌ Signal invalid — check box levels and current price.")

            elif cmd == "status":
                print_portfolio_summary()

            elif cmd == "save":
                with _agents_lock:
                    positions = {sym: ag.position for sym, ag in _agents.items()
                                 if ag.position}
                save_positions(positions)
                print("💾 Positions saved.")

            elif cmd == "exit":
                print("⚠️ Manually exiting all active positions...")
                with _agents_lock:
                    agents = dict(_agents)
                for symbol, agent in agents.items():
                    if agent.active and agent.position:
                        ltp = agent.position.highest_price
                        agent._exit_position(ltp, "MANUAL_EXIT")
                break

            elif cmd == "quit":
                print("👋 Exiting CLI. GTT SL orders remain active on exchange.")
                break

            else:
                print("  Unknown command. Try: new, status, save, exit, quit")

        except KeyboardInterrupt:
            print("\n\n👋 Interrupted.")
            break
        except ValueError as e:
            print(f"  ❌ Invalid input: {e}")
        except Exception as e:
            print(f"  ❌ Error: {e}")


# ── SaaS Mode: FastAPI Server ─────────────────────────────────────────────────
# Phase 1 stub — activate with --saas flag or SAAS_MODE=True in config.

def start_api_server(fyers, dry_run: bool):
    """
    Phase 1: FastAPI server that accepts signals via HTTP POST.
    Your scanner can call POST /api/signals instead of writing a JSON file.
    The dashboard can call GET /api/positions for live portfolio view.
    """
    try:
        from fastapi import FastAPI
        from fastapi.middleware.cors import CORSMiddleware
        import uvicorn
        from pydantic import BaseModel
    except ImportError:
        print("❌ FastAPI not installed. Run: pip install fastapi uvicorn pydantic")
        return

    app = FastAPI(
        title="Darvas Agentic Trader API",
        description="Automated Darvas Box trade management system",
        version="1.0.0"
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],   # Restrict to your frontend domain in production
        allow_methods=["*"],
        allow_headers=["*"],
    )

    class SignalRequest(BaseModel):
        symbol: str
        exchange: str = "NSE"
        box_top: float
        box_bottom: float
        current_price: float
        qty_override: int = None   # Optional: override risk-based qty calculation

    @app.post("/api/signals")
    async def receive_signal(signal_req: SignalRequest):
        """Accept a trade signal from your Python scanner."""
        signal = create_manual_signal(
            signal_req.symbol, signal_req.exchange,
            signal_req.box_top, signal_req.box_bottom, signal_req.current_price,
            qty_override=signal_req.qty_override
        )
        if not signal:
            return {"status": "rejected", "reason": "Invalid signal parameters"}

        spawned = spawn_agent(fyers, signal, dry_run=dry_run)
        return {
            "status": "spawned" if spawned else "skipped",
            "symbol": signal_req.symbol,
            "entry_price": signal.entry_price if signal else None,
            "initial_sl": signal.initial_sl if signal else None,
            "quantity": signal.quantity,
        }

    @app.get("/api/positions")
    async def get_positions():
        """Get all current positions with live status."""
        with _agents_lock:
            agents = dict(_agents)
        return {
            symbol: {
                "symbol": agent.position.symbol if agent.position else symbol,
                "active": agent.active,
                "entry_price": agent.position.entry_price if agent.position else None,
                "current_sl": agent.position.current_sl if agent.position else None,
                "highest_price": agent.position.highest_price if agent.position else None,
                "quantity": agent.position.quantity if agent.position else None,
                "pnl": agent.position.pnl if agent.position else None,
                "entry_time": agent.position.entry_time if agent.position else None,
            }
            for symbol, agent in agents.items()
        }

    @app.get("/api/health")
    async def health():
        return {
            "status": "ok",
            "active_agents": sum(1 for a in _agents.values() if a.active),
            "max_positions": MAX_OPEN_POSITIONS,
            "timestamp": datetime.now().isoformat()
        }

    print(f"\n🌐 SaaS API starting at http://{API_HOST}:{API_PORT}")
    print(f"   POST /api/signals  → send scanner signals")
    print(f"   GET  /api/positions → portfolio status")
    uvicorn.run(app, host=API_HOST, port=API_PORT, log_level="warning")


# ── Main Entry Point ─────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Darvas Box Trade Orchestrator")
    parser.add_argument("--auto", action="store_true",
                        help="Auto mode: poll scanner_signals.json")
    parser.add_argument("--premarket", action="store_true",
                        help="Pre-market pass: place overnight limit orders for APPROACHING stocks")
    parser.add_argument("--dry-run", action="store_true",
                        help="Simulate trades without placing real orders")
    parser.add_argument("--saas", action="store_true",
                        help="Start FastAPI server (Phase 1 SaaS mode)")
    parser.add_argument("--no-reconcile", action="store_true",
                        help="Skip Fyers reconciliation on startup")
    args = parser.parse_args()

    # ── Step 0: License Check (must pass before anything else) ──────────────
    if not check_license():
        print("\n🔒 System locked. Exiting.")
        print("   Subscribe at: [your website URL] or contact support.")
        return

    mode_label = "DRY RUN" if args.dry_run else "LIVE"
    print(f"\n🤖 Darvas Trader — Starting ({mode_label})...")

    # Authenticate with Fyers
    try:
        fyers = get_fyers_client()
        print("✅ Fyers authenticated")
    except Exception as e:
        print(f"❌ Fyers auth failed: {e}")
        return

    # Step 1: Reconcile with Fyers to detect overnight SL hits
    if not args.dry_run and not args.no_reconcile:
        reconcile_with_broker(fyers)

    # Step 2: Resume any open positions from last session
    resumed = resume_saved_positions(fyers, dry_run=args.dry_run)
    if resumed > 0:
        print(f"♻️ Resumed {resumed} position(s) from last session.")
        send_whatsapp(f"🔄 Darvas Trader restarted | {resumed} position(s) resumed | {mode_label}")
    else:
        send_whatsapp(f"🤖 Darvas Trader started | Capital: ₹{TOTAL_CAPITAL:,.0f} | {mode_label}")

    # Step 3: Start in chosen mode
    if args.saas or SAAS_MODE:
        start_api_server(fyers, args.dry_run)

    elif args.premarket:
        # ── One-shot post-close pass: pre-place overnight limit orders ───────
        run_premarket_pass(fyers, args.dry_run)

    elif args.auto:
        seen_signals = set()
        print(f"\n🔄 Auto mode — polling {SCANNER_OUTPUT_FILE} every {POLL_INTERVAL_MINUTES} min")
        while True:
            try:
                poll_scanner(fyers, args.dry_run, seen_signals)
                print_portfolio_summary()
                time.sleep(POLL_INTERVAL_MINUTES * 60)
            except KeyboardInterrupt:
                print("\n👋 Shutting down auto mode.")
                break

    else:
        manual_input_loop(fyers, args.dry_run)

    print("\n📊 Final Portfolio:")
    print_portfolio_summary()


if __name__ == "__main__":
    main()
