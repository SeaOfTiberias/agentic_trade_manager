"""
debug_candidates.py
Run this standalone (no Flask needed) to trace exactly why
FRESH BREAKOUT stocks are being dropped from candidates.
"""
import csv
import sys
from orchestrator import find_latest_scan, signal_from_scan_row
from config import DARVAS_SCAN_DIR, PREMARKET_MAX_DIST_PCT

scan_file = find_latest_scan()
if not scan_file:
    print(f"ERROR: No darvas_scan_*.csv found in {DARVAS_SCAN_DIR}")
    sys.exit(1)

print(f"Scan file: {scan_file}\n")

with open(scan_file, newline="", encoding="utf-8") as f:
    rows = list(csv.DictReader(f))

for row in rows:
    symbol     = row.get("symbol", "").strip().upper()
    status     = row.get("status", "").strip().upper()
    dist_raw   = row.get("dist_to_ceil", "")
    close_raw  = row.get("close", "")

    is_approaching    = "APPROACHING" in status
    is_fresh_breakout = "BREAKOUT" in status

    if not is_approaching and not is_fresh_breakout:
        continue  # skip WATCHING etc — not what we care about

    try:
        dist = float(dist_raw)
    except (ValueError, TypeError):
        dist = 0.0

    print(f"\n{'='*55}")
    print(f"  SYMBOL : {symbol}")
    print(f"  STATUS : {status}")
    print(f"  CLOSE  : {close_raw}")
    print(f"  DIST   : {dist}%")
    print(f"  is_approaching={is_approaching}, is_fresh_breakout={is_fresh_breakout}")

    if is_approaching and dist > PREMARKET_MAX_DIST_PCT:
        print(f"  SKIPPED: dist {dist:.1f}% > {PREMARKET_MAX_DIST_PCT}% limit")
        continue

    print(f"  -> calling signal_from_scan_row ...")
    signal = signal_from_scan_row(row)
    if signal is None:
        print(f"  SKIPPED: signal_from_scan_row returned None")
    else:
        print(f"  OK: entry={signal.entry_price}, sl={signal.initial_sl}, qty={signal.quantity}")
