# ============================================================
# DARVAS BOX TRADER — CONFIG
# ============================================================
# SAAS-READY: In Phase 2, these values move to DB per user.
# For now, this single file controls all behaviour.

import os

# --- Capital & Risk Management ---
TOTAL_CAPITAL = float(os.environ.get("TOTAL_CAPITAL", 500000))      # ₹5 Lakhs
MAX_RISK_PER_TRADE = float(os.environ.get("MAX_RISK_PCT", 0.02))    # 2% of capital = ₹10,000
MAX_OPEN_POSITIONS = int(os.environ.get("MAX_POSITIONS", 5))        # Max simultaneous trades
MAX_CAPITAL_PER_TRADE = float(os.environ.get("MAX_CAPITAL_PCT", 0.20))  # 20% per trade = ₹1L

# --- Darvas Box Parameters ---
BOX_LOOKBACK_DAYS = 20          # Days to look back to define box top/bottom
MIN_BOX_HEIGHT_PCT = 0.03       # Box must be at least 3% tall (filters noise)
MAX_BOX_HEIGHT_PCT = 0.20       # Box shouldn't be more than 20% tall (too wide)
BREAKOUT_BUFFER_PCT = 0.002     # Buy 0.2% above box top to confirm breakout
MAX_BREAKOUT_EXTENSION_PCT = 0.03  # Reject signal if price > 3% above entry — don't chase

# --- Trailing Stop Loss ---
TRAIL_PCT = float(os.environ.get("TRAIL_PCT", 0.07))   # Trail 7% below highest price seen
INITIAL_SL_BUFFER = 0.005                               # SL placed 0.5% below box bottom

# --- Order Management ---
# CRITICAL: For CNC/delivery swing trades, use GTT so SL survives overnight.
# Set USE_GTT_FOR_SL = True (recommended for swing trading).
# Set to False only for pure intraday (SL as DAY order is fine intraday).
USE_GTT_FOR_SL = True

# How long to wait for a limit buy to fill before cancelling (minutes)
ORDER_FILL_TIMEOUT_MINS = 15

# How often to poll order status when waiting for fill (seconds)
ORDER_POLL_INTERVAL_SECS = 30

# --- Order Placement Strategy (A+B) ---
# After this wall-clock time (HH:MM), orders are placed with offlineOrder=True
# so they sit on the exchange and fill at the next day's open.
# Set to market close time ("15:30") to never pre-place, or a few mins after
# ("15:35") to give GTT/SL logic time to complete before we pre-place.
OFFLINE_ORDER_CUTOFF = "15:35"

# For Stop-Limit orders (same-day breakout capture):
# The LIMIT leg is placed this % ABOVE the entry trigger.
# Example: entry=2147, STOP_LIMIT_BUFFER_PCT=0.015 → limit ceiling=2179.
# Prevents the order sitting open at too high a price if the move stalls.
STOP_LIMIT_BUFFER_PCT = float(os.environ.get("STOP_LIMIT_BUFFER_PCT", 0.015))

# When True, intraday breakout signals use a Stop-Limit order (type 4)
# instead of a plain Limit. This captures the breakout candle itself
# rather than waiting for a pullback to the entry level.
USE_STOP_LIMIT = os.environ.get("USE_STOP_LIMIT", "true").lower() == "true"

# --- Monitoring ---
POLL_INTERVAL_MINUTES = 15      # Check positions every 15 mins
MARKET_OPEN = "09:15"
MARKET_CLOSE = "15:30"

# --- Fyers API ---
# Load from environment variables first (safer for production/SaaS),
# fall back to placeholder strings for first-time setup.
FYERS_CLIENT_ID = os.environ.get("FYERS_CLIENT_ID", "YOUR_CLIENT_ID")
FYERS_SECRET_KEY = os.environ.get("FYERS_SECRET_KEY", "YOUR_SECRET_KEY")
FYERS_REDIRECT_URI = os.environ.get("FYERS_REDIRECT_URI", "http://127.0.0.1:5000/")
FYERS_ACCESS_TOKEN_FILE = "fyers_token.txt"

# --- WhatsApp Notifications (via CallMeBot) ---
# Register at https://www.callmebot.com/blog/free-api-whatsapp-messages/
WHATSAPP_PHONE = os.environ.get("WHATSAPP_PHONE", "+91XXXXXXXXXX")
WHATSAPP_API_KEY = os.environ.get("WHATSAPP_API_KEY", "YOUR_CALLMEBOT_KEY")

# --- Trade Journal & State ---
TRADE_LOG_FILE = "trade_journal.csv"
POSITIONS_FILE = "open_positions.json"
LOGS_DIR = "logs"

# --- DarvasTrader Scanner Integration ---
# Directory where darvas_trader writes its scan CSV files.
# Files are named: darvas_scan_YYYYMMDD_HHMM.csv
# The premarket pass will automatically pick the most recent file.
# Set via env var to keep this working across different machines.
DARVAS_SCAN_DIR = os.environ.get(
    "DARVAS_SCAN_DIR",
    r"D:\Exodus1414_staging\DarvasTrader\scanner"
)

# Maximum distance-to-ceiling (%) for pre-market order placement.
# Stocks further away than this are skipped — too far to realistically gap up
# through the ceiling by next open. Default: 3.0%
# Override via env: PREMARKET_MAX_DIST_PCT=2.5
PREMARKET_MAX_DIST_PCT = float(os.environ.get("PREMARKET_MAX_DIST_PCT", "3.0"))

# --- Product Type ---
# CNC = Delivery (swing trades), INTRADAY = same-day
DEFAULT_PRODUCT_TYPE = "CNC"
EXCHANGE = "NSE"

# --- SaaS Mode (Phase 1+) ---
# When True, the orchestrator exposes a REST API (FastAPI).
# When False, runs as CLI script (current behaviour).
SAAS_MODE = False
API_HOST = "0.0.0.0"
API_PORT = 8000

# ============================================================
# LICENSE & ACTIVATION
# ============================================================
#
# PILOT_MODE = True  → No OTP, no license check. Use during your
#                      own testing and for early trusted testers.
#
# PILOT_MODE = False → Full daily OTP activation via your server.
#                      Set this when you launch to paying users.
#
# DEV_BYPASS_KEY     → A secret passphrase you share with early
#                      trusted testers so they skip OTP but still
#                      activate daily. Safe middle ground.
#                      Leave empty to disable bypass.
#
# LICENSE_SERVER_URL → URL of your deployed activation server.
#                      Deploy activation_server/ to Railway/Render.
#
PILOT_MODE = os.environ.get("PILOT_MODE", "true").lower() == "true"
DEV_BYPASS_KEY = os.environ.get("DEV_BYPASS_KEY", "")
LICENSE_SERVER_URL = os.environ.get("LICENSE_SERVER_URL", "http://localhost:8765")
LICENSE_TOKEN_FILE = ".license_token"
# IMPORTANT: Change this secret in production and set via env var.
# This signs daily tokens so they can't be forged locally.
LICENSE_SECRET = os.environ.get("LICENSE_SECRET", "change-me-in-production-use-env-var")
