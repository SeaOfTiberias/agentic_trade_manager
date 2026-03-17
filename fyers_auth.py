"""
fyers_auth.py
Handles Fyers API authentication and token management.
Run this file standalone once to generate your access token.
Token is saved to file and reused until expiry.
"""

import os
import json

# Load .env file if present (for local development)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # python-dotenv not installed — use system env vars directly
import time
import webbrowser
from datetime import datetime, timedelta
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import hashlib

try:
    from fyers_apiv3 import fyersModel
except ImportError:
    print("Installing fyers-apiv3...")
    os.system("pip install fyers-apiv3 --break-system-packages -q")
    from fyers_apiv3 import fyersModel

from config import (
    FYERS_CLIENT_ID, FYERS_SECRET_KEY,
    FYERS_REDIRECT_URI, FYERS_ACCESS_TOKEN_FILE
)


# ── Token capture via local HTTP server ──────────────────────────────────────

captured_auth_code = None

class AuthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        global captured_auth_code
        params = parse_qs(urlparse(self.path).query)
        if "auth_code" in params:
            captured_auth_code = params["auth_code"][0]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<h2>Auth successful! You can close this tab.</h2>")
        else:
            self.send_response(400)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # Suppress server logs


def get_access_token(force_refresh=False):
    """
    Returns a valid Fyers access token.
    Reads from file if valid, else triggers browser login flow.
    """
    token_file = FYERS_ACCESS_TOKEN_FILE

    # Try reading saved token
    if not force_refresh and os.path.exists(token_file):
        with open(token_file, "r") as f:
            data = json.load(f)
        saved_date = data.get("date", "")
        token = data.get("access_token", "")
        if saved_date == datetime.today().strftime("%Y-%m-%d") and token:
            print(f"✅ Using saved Fyers token (valid for today)")
            return token

    # Generate new token via browser flow
    print("🔐 Generating new Fyers access token...")

    session = fyersModel.SessionModel(
        client_id=FYERS_CLIENT_ID,
        secret_key=FYERS_SECRET_KEY,
        redirect_uri=FYERS_REDIRECT_URI,
        response_type="code",
        grant_type="authorization_code"
    )

    auth_url = session.generate_authcode()
    print(f"\n🌐 Opening browser for login...")
    print(f"   If browser doesn't open, visit:\n   {auth_url}\n")
    webbrowser.open(auth_url)

    # Start local server to capture redirect
    global captured_auth_code
    captured_auth_code = None
    server = HTTPServer(("127.0.0.1", 5000), AuthHandler)
    server.timeout = 120
    print("⏳ Waiting for login (2 min timeout)...")
    while captured_auth_code is None:
        server.handle_request()

    # Exchange auth code for access token
    session.set_token(captured_auth_code)
    response = session.generate_token()

    if "access_token" not in response:
        raise Exception(f"Token generation failed: {response}")

    access_token = response["access_token"]

    # Save token with today's date
    with open(token_file, "w") as f:
        json.dump({
            "access_token": access_token,
            "date": datetime.today().strftime("%Y-%m-%d")
        }, f)

    print("✅ Access token saved successfully!")
    return access_token


def get_fyers_client():
    """Returns an authenticated Fyers API client."""
    token = get_access_token()
    os.makedirs("logs", exist_ok=True)  # Fyers SDK requires this dir for fyersApi.log
    fyers = fyersModel.FyersModel(
        client_id=FYERS_CLIENT_ID,
        token=token,
        log_path="logs/"
    )
    return fyers


if __name__ == "__main__":
    token = get_access_token(force_refresh=True)
    print(f"\nToken: {token[:20]}...")
