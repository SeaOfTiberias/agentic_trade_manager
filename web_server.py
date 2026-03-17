"""
web_server.py
Flask-based UI server for manual pre-market GTT order placement.

Starts a browser-friendly HTTP server that:
  - Reads the latest darvas_scan_*.csv to show eligible APPROACHING stocks
  - Lets the user review/edit quantities and tick checkboxes
  - Places PRE_MARKET_LIMIT orders for selected stocks on demand

Usage:
    python web_server.py              # Live mode (real Fyers orders)
    python web_server.py --dry-run   # Simulate — no real orders
    python web_server.py --port 8080 # Custom port (default 5050)

The page auto-opens in the default browser on start.
"""

import argparse
import json
import os
import threading
import webbrowser
from datetime import datetime

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

# ── Re-use all existing trading logic ────────────────────────────────────────
from fyers_auth import get_fyers_client
from license_client import check_license
from config import (
    DARVAS_SCAN_DIR, PREMARKET_MAX_DIST_PCT,
    POSITIONS_FILE, MAX_OPEN_POSITIONS, TOTAL_CAPITAL,
)
from orchestrator import (
    find_latest_scan, signal_from_scan_row, spawn_agent,
    _agents, _agents_lock,
)
from trade_agent import load_positions

# ── Flask app ────────────────────────────────────────────────────────────────

app = Flask(__name__, static_folder="static", static_url_path="/static")
CORS(app)   # Allow browser JS to call the same-origin API

@app.after_request
def no_cache(response):
    """Prevent browsers caching API responses — always fetch fresh data."""
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response

# Global state (set in main() before server starts)
_fyers = None
_dry_run = False


# ── Static pages ─────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory("static", "index.html")


# ── API: pre-market candidates ────────────────────────────────────────────────

@app.route("/api/candidates")
def get_candidates():
    """
    Read the latest darvas_scan_*.csv and return eligible APPROACHING rows.
    Each item in the returned list already has an auto-calculated quantity.
    """
    import csv

    scan_file = find_latest_scan()
    if not scan_file:
        return jsonify({
            "ok": False,
            "error": f"No darvas_scan_*.csv found in: {DARVAS_SCAN_DIR}",
            "candidates": [],
            "scan_file": None,
        })

    candidates = []
    skipped = []
    try:
        with open(scan_file, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e), "candidates": [], "scan_file": scan_file})

    for row in rows:
        symbol     = row.get("symbol", "").strip().upper()
        status     = row.get("status", "").strip().upper()
        alert_tier = row.get("alert_tier", "").strip().upper()

        is_approaching    = "APPROACHING" in status
        is_fresh_breakout = "BREAKOUT" in status   # catches "FRESH BREAKOUT"

        if not is_approaching and not is_fresh_breakout:
            skipped.append({"symbol": symbol, "reason": f"status={status}"})
            continue

        try:
            dist = float(row.get("dist_to_ceil", 0))
        except (ValueError, TypeError):
            dist = 0.0

        # For APPROACHING stocks: skip if price is still too far from ceiling
        # For FRESH BREAKOUT stocks: dist is negative (price already above ceiling),
        # so the distance filter doesn't apply — signal_from_scan_row's extension
        # guard (MAX_BREAKOUT_EXTENSION_PCT) will reject stocks that ran too far.
        if is_approaching and dist > PREMARKET_MAX_DIST_PCT:
            skipped.append({
                "symbol": symbol,
                "reason": f"dist {dist:.1f}% > {PREMARKET_MAX_DIST_PCT}% limit",
            })
            continue

        signal = signal_from_scan_row(row)
        if not signal:
            skipped.append({"symbol": symbol, "reason": "signal validation failed"})
            continue

        try:
            close = float(row.get("close", 0))
        except (ValueError, TypeError):
            close = 0.0

        risk_rs = round(signal.quantity * (signal.entry_price - signal.initial_sl), 2)

        candidates.append({
            "symbol":      symbol,
            "status":      status,
            "alert_tier":  alert_tier,
            "close":       round(close, 2),
            "entry_price": round(signal.entry_price, 2),
            "sl_price":    round(signal.initial_sl, 2),
            "dist_pct":    round(dist, 2),
            "auto_qty":    signal.quantity,
            "qty":         signal.quantity,          # editable by browser
            "capital_req": round(signal.capital_required, 2),
            "risk_rs":     risk_rs,
            "risk_pct":    round(signal.risk_pct, 2),
            "box_top":     round(signal.box_top, 2),
            "box_bottom":  round(signal.box_bottom, 2),
        })

    return jsonify({
        "ok":        True,
        "scan_file": os.path.basename(scan_file),
        "scan_dir":  DARVAS_SCAN_DIR,
        "ts":        datetime.now().strftime("%d-%b-%Y %H:%M:%S"),
        "candidates": candidates,
        "skipped":   skipped,
        "total_capital": TOTAL_CAPITAL,
        "max_dist_pct":  PREMARKET_MAX_DIST_PCT,
    })


# ── API: place orders ─────────────────────────────────────────────────────────

@app.route("/api/place", methods=["POST"])
def place_orders():
    """
    Body: [{"symbol": "RELIANCE", "qty": 5}, ...]
    Only called for stocks the user ticked in the browser.
    Returns per-symbol result list.
    """
    import csv as _csv

    body = request.get_json(force=True, silent=True) or []
    if not isinstance(body, list) or not body:
        return jsonify({"ok": False, "error": "Expected a non-empty JSON array"}), 400

    # Reload scan rows so we have all the price / box data
    import csv
    scan_file = find_latest_scan()
    row_by_symbol = {}
    if scan_file:
        try:
            with open(scan_file, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    row_by_symbol[row.get("symbol", "").strip().upper()] = row
        except Exception as e:
            return jsonify({"ok": False, "error": f"Could not re-read scan file: {e}"})

    results = []
    for item in body:
        symbol = str(item.get("symbol", "")).strip().upper()
        qty_override = int(item.get("qty", 0))

        if symbol not in row_by_symbol:
            results.append({"symbol": symbol, "status": "error",
                             "reason": "Symbol not found in scan file"})
            continue

        signal = signal_from_scan_row(row_by_symbol[symbol])
        if not signal:
            results.append({"symbol": symbol, "status": "error",
                             "reason": "Signal validation failed"})
            continue

        # Apply user's qty override
        if qty_override > 0:
            signal.quantity = qty_override
            signal.capital_required = round(signal.quantity * signal.entry_price, 2)
            signal.risk_amount      = round(signal.quantity * (signal.entry_price - signal.initial_sl), 2)
            signal.risk_pct         = round((signal.risk_amount / TOTAL_CAPITAL) * 100, 2)

        signal.order_mode = "PRE_MARKET_LIMIT"

        spawned = spawn_agent(_fyers, signal, dry_run=_dry_run)
        results.append({
            "symbol":      symbol,
            "status":      "spawned" if spawned else "skipped",
            "entry_price": signal.entry_price,
            "sl_price":    signal.initial_sl,
            "qty":         signal.quantity,
            "dry_run":     _dry_run,
        })

    return jsonify({"ok": True, "results": results})


# ── API: live positions ───────────────────────────────────────────────────────

@app.route("/api/positions")
def get_positions():
    """Return all agents + persisted positions."""
    with _agents_lock:
        agents_snap = dict(_agents)

    positions = []
    for symbol, agent in agents_snap.items():
        pos = agent.position
        positions.append({
            "symbol":        symbol,
            "active":        agent.active,
            "status":        pos.status if pos else "PENDING",
            "entry_price":   pos.entry_price if pos else None,
            "current_sl":    pos.current_sl if pos else None,
            "highest_price": pos.highest_price if pos else None,
            "quantity":      pos.quantity if pos else None,
            "pnl":           pos.pnl if pos else None,
            "entry_time":    pos.entry_time if pos else None,
        })

    # Also include persisted positions not yet in _agents (e.g. PENDING_OVERNIGHT)
    saved = load_positions()
    agent_symbols = set(agents_snap.keys())
    for symbol, pos in saved.items():
        if symbol not in agent_symbols:
            positions.append({
                "symbol":        symbol,
                "active":        False,
                "status":        pos.status,
                "entry_price":   pos.entry_price,
                "current_sl":    pos.current_sl,
                "highest_price": pos.highest_price,
                "quantity":      pos.quantity,
                "pnl":           pos.pnl,
                "entry_time":    pos.entry_time,
            })

    return jsonify({
        "ok":        True,
        "positions": positions,
        "ts":        datetime.now().strftime("%d-%b-%Y %H:%M:%S"),
        "max_positions": MAX_OPEN_POSITIONS,
    })


# ── API: health ───────────────────────────────────────────────────────────────

@app.route("/api/health")
def health():
    with _agents_lock:
        active = sum(1 for a in _agents.values() if a.active)
    return jsonify({
        "ok":             True,
        "dry_run":        _dry_run,
        "active_agents":  active,
        "max_positions":  MAX_OPEN_POSITIONS,
        "total_capital":  TOTAL_CAPITAL,
        "ts":             datetime.now().isoformat(),
    })


# ── Entrypoint ────────────────────────────────────────────────────────────────

def main():
    global _fyers, _dry_run

    parser = argparse.ArgumentParser(description="Darvas GTT Pre-Market Web UI")
    parser.add_argument("--dry-run", action="store_true",
                        help="Simulate orders without hitting Fyers API")
    parser.add_argument("--port", type=int, default=5050,
                        help="HTTP port (default 5050)")
    parser.add_argument("--no-browser", action="store_true",
                        help="Don't auto-open the browser")
    args = parser.parse_args()

    _dry_run = args.dry_run

    # License gate
    if not check_license():
        print("\n🔒 System locked. Exiting.")
        return

    mode_label = "DRY RUN" if _dry_run else "LIVE"
    print(f"\n🌐 Darvas Pre-Market Web UI — {mode_label}")

    # Authenticate Fyers
    try:
        _fyers = get_fyers_client()
        print("✅ Fyers authenticated")
    except Exception as e:
        if _dry_run:
            print(f"⚠️  Fyers auth failed ({e}) — continuing in dry-run mode")
            _fyers = None
        else:
            print(f"❌ Fyers auth failed: {e}")
            return

    url = f"http://127.0.0.1:{args.port}"
    print(f"   Opening: {url}")
    print(f"   Ctrl+C to stop\n")

    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    app.run(host="0.0.0.0", port=args.port, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
