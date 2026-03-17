"""
license_client.py
Local license verification for Darvas Trader.

Three operating modes (controlled via .env / config.py):
─────────────────────────────────────────────────────────
1. PILOT_MODE = True   → All checks bypassed. Use freely.
                          Set this during your own testing and
                          for trusted users in the pilot phase.

2. DEV_BYPASS_KEY set  → Entering the shared passphrase skips OTP.
                          Good for early paying beta users — you
                          share the key, no SMS infra needed yet.

3. Full OTP mode       → PILOT_MODE=False, no bypass key.
                          Daily SMS OTP via your activation server.
                          Standard flow for all paying subscribers.

Daily token logic:
  After successful activation, a signed token is saved locally in
  .license_token. While that token is valid (same calendar day),
  the system starts without any prompts. Re-activation happens
  automatically next morning when the day rolls over.
"""

import os
import json
import hmac
import hashlib
from datetime import date
from pathlib import Path
from typing import Optional

from config import (
    PILOT_MODE,
    DEV_BYPASS_KEY,
    LICENSE_SERVER_URL,
    LICENSE_TOKEN_FILE,
    LICENSE_SECRET,
    WHATSAPP_PHONE,
)

_TOKEN_FILE = Path(LICENSE_TOKEN_FILE)

# ── Public Entry Point ───────────────────────────────────────────────────────

def check_license() -> bool:
    """
    Call this before starting the orchestrator.
    Returns True if the app may proceed, False to abort.

    All activation modes handled here:
    - Pilot mode bypass
    - Cached daily token (no prompt needed)
    - Dev bypass key prompt
    - Full OTP flow
    """
    # Mode 1: Pilot / development — bypass everything
    if PILOT_MODE:
        print("🧪 PILOT MODE active — license check bypassed.")
        print("   Set PILOT_MODE=false in .env when launching to subscribers.")
        return True

    # Mode 2: Check cached daily token (valid for today)
    if _has_valid_cached_token():
        phone = _get_cached_phone()
        print(f"✅ License valid for today ({phone})")
        return True

    # Need fresh activation
    print("\n" + "═" * 55)
    print("  DARVAS TRADER — Daily Activation")
    print("═" * 55)
    return _activate()


# ── Token Management ─────────────────────────────────────────────────────────

def _compute_token(phone: str, date_str: str) -> str:
    """HMAC-SHA256 token. Prevents local token forgery without server call."""
    key = LICENSE_SECRET.encode("utf-8")
    message = f"{phone}:{date_str}".encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _has_valid_cached_token() -> bool:
    """True if .license_token file exists, is for today, and has a valid signature."""
    if not _TOKEN_FILE.exists():
        return False
    try:
        data = json.loads(_TOKEN_FILE.read_text())
        if data.get("date") != date.today().isoformat():
            return False  # Expired (yesterday's token)
        phone = data.get("phone", "")
        expected = _compute_token(phone, data["date"])
        # Constant-time compare to prevent timing attacks
        return hmac.compare_digest(data.get("token", ""), expected)
    except Exception:
        return False  # Corrupted token file — re-activate


def _get_cached_phone() -> str:
    """Return the phone from the cached token (for display)."""
    try:
        return json.loads(_TOKEN_FILE.read_text()).get("phone", "")
    except Exception:
        return ""


def _save_token(phone: str) -> None:
    """Persist a valid daily token for today. Called after any successful activation."""
    today = date.today().isoformat()
    token_data = {
        "phone": phone,
        "date": today,
        "token": _compute_token(phone, today),
    }
    _TOKEN_FILE.write_text(json.dumps(token_data, indent=2))


# ── Activation Flows ─────────────────────────────────────────────────────────

def _activate() -> bool:
    """
    Try activation in order:
    1. Dev bypass key (if DEV_BYPASS_KEY is configured)
    2. Full OTP via activation server
    """
    phone = WHATSAPP_PHONE

    # --- Dev Bypass Key ---
    if DEV_BYPASS_KEY:
        print(f"  Phone  : {phone}")
        print(f"  Options: Enter bypass key, or press Enter to receive OTP")
        entered = input("  Key / OTP route: ").strip()
        if entered == DEV_BYPASS_KEY:
            _save_token(phone)
            print("✅ Bypass key accepted. Activated for today.")
            return True
        # If they pressed Enter or entered something else, fall through to OTP
        if entered == "":
            print("  → Requesting OTP via SMS...")
        else:
            print("  → Key didn't match. Requesting OTP instead...")

    # --- Full OTP Flow ---
    return _otp_flow(phone)


def _otp_flow(phone: str) -> bool:
    """
    Request OTP from activation server → user enters it → save token.
    """
    import requests  # lazy import — not needed in pilot mode

    print(f"  Phone: {phone}")

    # Step 1: Request OTP from server
    try:
        resp = requests.post(
            f"{LICENSE_SERVER_URL}/request-otp",
            json={"phone": phone},
            timeout=15,
        )
        if resp.status_code == 403:
            print(f"\n❌ Activation denied: {resp.json().get('detail', 'Not a subscriber.')}")
            print(f"   Subscribe at: [your website URL here]")
            return False
        elif resp.status_code != 200:
            print(f"\n❌ Server error: {resp.status_code} — {resp.text}")
            return False
    except requests.exceptions.ConnectionError:
        print(f"\n❌ Cannot reach activation server ({LICENSE_SERVER_URL}).")
        print(f"   Check your internet connection or contact support.")
        return False
    except requests.exceptions.Timeout:
        print(f"\n❌ Activation server timed out. Try again.")
        return False

    print(f"  📱 OTP sent to {phone}. Check SMS.")

    # Step 2: User enters OTP
    otp = input("  Enter OTP: ").strip()

    # Step 3: Verify OTP with server
    try:
        resp = requests.post(
            f"{LICENSE_SERVER_URL}/verify-otp",
            json={"phone": phone, "otp": otp},
            timeout=15,
        )
        if resp.status_code == 200:
            _save_token(phone)
            print("✅ OTP verified. Activated for today.")
            return True
        else:
            detail = resp.json().get("detail", "Invalid OTP.")
            print(f"\n❌ {detail}")
            return False
    except requests.RequestException as e:
        print(f"\n❌ Verification failed: {e}")
        return False


# ── Standalone test ───────────────────────────────────────────────────────────

if __name__ == "__main__":
    result = check_license()
    print(f"\nLicense check result: {'PASS ✅' if result else 'FAIL ❌'}")
