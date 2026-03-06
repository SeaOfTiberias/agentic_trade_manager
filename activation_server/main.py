"""
activation_server/main.py
─────────────────────────
Darvas Trader — License Activation Server

Tiny FastAPI app. Deploy to Railway.app or Render.com (both have free tiers).
SQLite for storage — zero external dependencies, zero cost.

Endpoints:
  POST /request-otp          → Check subscriber, send OTP via SMS
  POST /verify-otp           → Validate OTP, confirm activation
  GET  /health               → Health check

Admin endpoints (protected by ADMIN_KEY header):
  POST /admin/subscribers    → Add a subscriber
  DELETE /admin/subscribers  → Remove a subscriber
  GET  /admin/subscribers    → List all subscribers
  GET  /admin/activations    → Recent activation log

OTP Delivery:
  Set SMS_PROVIDER=fast2sms in env (India, cheap) or SMS_PROVIDER=twilio.
  Set SMS_PROVIDER=console to just print OTPs (for testing — insecure).
"""

import os
import random
import string
import hashlib
import hmac
from datetime import datetime, timedelta
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import sqlite3

# ── Configuration (all via environment variables) ────────────────────────────

ADMIN_KEY        = os.environ.get("ADMIN_KEY", "change-me-admin-key")
LICENSE_SECRET   = os.environ.get("LICENSE_SECRET", "change-me-in-production-use-env-var")
SMS_PROVIDER     = os.environ.get("SMS_PROVIDER", "console")   # console | fast2sms | twilio
FAST2SMS_KEY     = os.environ.get("FAST2SMS_API_KEY", "")
TWILIO_SID       = os.environ.get("TWILIO_ACCOUNT_SID", "")
TWILIO_TOKEN     = os.environ.get("TWILIO_AUTH_TOKEN", "")
TWILIO_FROM      = os.environ.get("TWILIO_FROM_NUMBER", "")
OTP_EXPIRY_MINS  = int(os.environ.get("OTP_EXPIRY_MINS", "10"))
DB_PATH          = os.environ.get("DB_PATH", "darvas_license.db")


# ── Database Setup ────────────────────────────────────────────────────────────

def get_db():
    """Return a database connection. Called per-request."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Create tables if they don't exist."""
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS subscribers (
            phone       TEXT PRIMARY KEY,
            name        TEXT,
            plan        TEXT DEFAULT 'pro',
            active      INTEGER DEFAULT 1,
            added_at    TEXT DEFAULT (datetime('now')),
            expires_at  TEXT,
            notes       TEXT
        );

        CREATE TABLE IF NOT EXISTS otp_store (
            phone       TEXT PRIMARY KEY,
            otp         TEXT NOT NULL,
            expires_at  TEXT NOT NULL,
            attempts    INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS activation_log (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            phone       TEXT,
            event       TEXT,       -- REQUEST_OTP | VERIFY_OK | VERIFY_FAIL | DENIED
            ip          TEXT,
            created_at  TEXT DEFAULT (datetime('now'))
        );
    """)
    conn.commit()
    conn.close()


# ── App Lifecycle ─────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    print(f"🟢 Darvas License Server ready | DB: {DB_PATH} | SMS: {SMS_PROVIDER}")
    yield


app = FastAPI(
    title="Darvas Trader — License Server",
    description="OTP-based daily activation for Darvas Trader subscribers",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Request Models ────────────────────────────────────────────────────────────

class OTPRequest(BaseModel):
    phone: str

class OTPVerify(BaseModel):
    phone: str
    otp: str

class SubscriberAdd(BaseModel):
    phone: str
    name: str = ""
    plan: str = "pro"
    expires_at: str = ""    # ISO date string, e.g. "2026-12-31". Empty = no expiry.
    notes: str = ""

class SubscriberRemove(BaseModel):
    phone: str


# ── Admin Auth Dependency ─────────────────────────────────────────────────────

def require_admin(x_admin_key: str = Header(...)):
    if not hmac.compare_digest(x_admin_key, ADMIN_KEY):
        raise HTTPException(status_code=401, detail="Invalid admin key")


# ── OTP Helpers ───────────────────────────────────────────────────────────────

def generate_otp(length: int = 6) -> str:
    """Generate a random numeric OTP."""
    return "".join(random.choices(string.digits, k=length))


def send_otp(phone: str, otp: str) -> bool:
    """
    Send OTP via configured provider.
    Returns True if sent successfully.
    """
    message = f"Your Darvas Trader activation OTP is: {otp}. Valid for {OTP_EXPIRY_MINS} minutes."

    if SMS_PROVIDER == "console":
        # Development mode — just print to server console
        print(f"\n{'='*50}")
        print(f"  [DEV] OTP for {phone}: {otp}")
        print(f"{'='*50}\n")
        return True

    elif SMS_PROVIDER == "fast2sms":
        # Fast2SMS — great for India, cheap (https://fast2sms.com)
        try:
            import requests
            resp = requests.post(
                "https://www.fast2sms.com/dev/bulkV2",
                headers={"authorization": FAST2SMS_KEY},
                json={
                    "route": "q",           # Transactional route
                    "message": message,
                    "language": "english",
                    "flash": 0,
                    "numbers": phone.replace("+91", "").replace("+", ""),
                },
                timeout=10,
            )
            result = resp.json()
            return result.get("return", False)
        except Exception as e:
            print(f"Fast2SMS error: {e}")
            return False

    elif SMS_PROVIDER == "twilio":
        try:
            from twilio.rest import Client
            client = Client(TWILIO_SID, TWILIO_TOKEN)
            client.messages.create(body=message, from_=TWILIO_FROM, to=phone)
            return True
        except Exception as e:
            print(f"Twilio error: {e}")
            return False

    return False


# ── Public Endpoints ──────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "timestamp": datetime.utcnow().isoformat(),
        "sms_provider": SMS_PROVIDER,
    }


@app.post("/request-otp")
async def request_otp(req: OTPRequest):
    """
    Check if phone is an active subscriber.
    If yes, generate and send OTP.
    If no, return 403.
    """
    phone = req.phone.strip()
    if not phone:
        raise HTTPException(status_code=400, detail="Phone number required.")

    conn = get_db()

    # Check subscriber status
    sub = conn.execute(
        "SELECT * FROM subscribers WHERE phone=? AND active=1", (phone,)
    ).fetchone()

    if not sub:
        conn.execute(
            "INSERT INTO activation_log (phone, event) VALUES (?, 'DENIED')",
            (phone,)
        )
        conn.commit()
        conn.close()
        raise HTTPException(
            status_code=403,
            detail=f"Phone {phone} is not an active subscriber."
        )

    # Check subscription expiry
    if sub["expires_at"]:
        expiry = datetime.fromisoformat(sub["expires_at"])
        if datetime.utcnow() > expiry:
            conn.execute(
                "UPDATE subscribers SET active=0 WHERE phone=?", (phone,)
            )
            conn.execute(
                "INSERT INTO activation_log (phone, event) VALUES (?, 'EXPIRED')",
                (phone,)
            )
            conn.commit()
            conn.close()
            raise HTTPException(
                status_code=403,
                detail=f"Subscription for {phone} has expired. Please renew."
            )

    # Generate and store OTP
    otp = generate_otp()
    expires_at = (datetime.utcnow() + timedelta(minutes=OTP_EXPIRY_MINS)).isoformat()

    conn.execute(
        """INSERT OR REPLACE INTO otp_store (phone, otp, expires_at, attempts)
           VALUES (?, ?, ?, 0)""",
        (phone, otp, expires_at)
    )
    conn.execute(
        "INSERT INTO activation_log (phone, event) VALUES (?, 'REQUEST_OTP')",
        (phone,)
    )
    conn.commit()
    conn.close()

    # Send OTP
    sent = send_otp(phone, otp)
    if not sent:
        raise HTTPException(
            status_code=500,
            detail="OTP delivery failed. Please try again or contact support."
        )

    return {"status": "sent", "message": f"OTP sent to {phone}. Valid {OTP_EXPIRY_MINS} min."}


@app.post("/verify-otp")
async def verify_otp(req: OTPVerify):
    """
    Validate OTP. Returns 200 on success, 400/410 on failure.
    Enforces 5-attempt lockout to prevent brute-force.
    """
    phone = req.phone.strip()
    otp_entered = req.otp.strip()

    conn = get_db()
    record = conn.execute(
        "SELECT * FROM otp_store WHERE phone=?", (phone,)
    ).fetchone()

    if not record:
        conn.close()
        raise HTTPException(status_code=400, detail="No OTP requested for this number.")

    # Check expiry
    if datetime.utcnow() > datetime.fromisoformat(record["expires_at"]):
        conn.execute("DELETE FROM otp_store WHERE phone=?", (phone,))
        conn.commit()
        conn.close()
        raise HTTPException(status_code=410, detail="OTP expired. Request a new one.")

    # Check attempts (max 5)
    if record["attempts"] >= 5:
        conn.execute("DELETE FROM otp_store WHERE phone=?", (phone,))
        conn.execute(
            "INSERT INTO activation_log (phone, event) VALUES (?, 'LOCKED')", (phone,)
        )
        conn.commit()
        conn.close()
        raise HTTPException(status_code=429, detail="Too many attempts. Request a new OTP.")

    # Validate OTP (constant-time compare)
    if not hmac.compare_digest(record["otp"], otp_entered):
        conn.execute(
            "UPDATE otp_store SET attempts=attempts+1 WHERE phone=?", (phone,)
        )
        conn.execute(
            "INSERT INTO activation_log (phone, event) VALUES (?, 'VERIFY_FAIL')", (phone,)
        )
        conn.commit()
        remaining = 4 - record["attempts"]
        conn.close()
        raise HTTPException(
            status_code=400,
            detail=f"Invalid OTP. {remaining} attempt(s) remaining."
        )

    # Success — clean up OTP and log
    conn.execute("DELETE FROM otp_store WHERE phone=?", (phone,))
    conn.execute(
        "INSERT INTO activation_log (phone, event) VALUES (?, 'VERIFY_OK')", (phone,)
    )
    conn.commit()
    conn.close()

    return {
        "status": "activated",
        "phone": phone,
        "message": "Activation successful. Have a great trading day!",
    }


# ── Admin Endpoints ───────────────────────────────────────────────────────────

@app.post("/admin/subscribers", dependencies=[Depends(require_admin)])
async def add_subscriber(sub: SubscriberAdd):
    """Add a subscriber. Call this when someone pays via Razorpay/Stripe."""
    conn = get_db()
    try:
        conn.execute(
            """INSERT OR REPLACE INTO subscribers
               (phone, name, plan, active, expires_at, notes)
               VALUES (?, ?, ?, 1, ?, ?)""",
            (sub.phone, sub.name, sub.plan, sub.expires_at or None, sub.notes)
        )
        conn.commit()
        return {"status": "added", "phone": sub.phone, "plan": sub.plan}
    finally:
        conn.close()


@app.delete("/admin/subscribers", dependencies=[Depends(require_admin)])
async def remove_subscriber(req: SubscriberRemove):
    """Deactivate a subscriber (soft delete)."""
    conn = get_db()
    conn.execute("UPDATE subscribers SET active=0 WHERE phone=?", (req.phone,))
    conn.commit()
    conn.close()
    return {"status": "deactivated", "phone": req.phone}


@app.get("/admin/subscribers", dependencies=[Depends(require_admin)])
async def list_subscribers():
    """List all subscribers with status."""
    conn = get_db()
    rows = conn.execute(
        "SELECT phone, name, plan, active, added_at, expires_at, notes "
        "FROM subscribers ORDER BY added_at DESC"
    ).fetchall()
    conn.close()
    return {"subscribers": [dict(r) for r in rows]}


@app.get("/admin/activations", dependencies=[Depends(require_admin)])
async def activation_log(limit: int = 50):
    """Recent activation events — useful for support and debugging."""
    conn = get_db()
    rows = conn.execute(
        "SELECT * FROM activation_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return {"events": [dict(r) for r in rows]}


@app.post("/admin/send-test-otp", dependencies=[Depends(require_admin)])
async def test_sms(req: OTPRequest):
    """Send a test OTP to verify SMS provider is working."""
    test_otp = generate_otp()
    sent = send_otp(req.phone, test_otp)
    return {
        "sent": sent,
        "otp": test_otp if SMS_PROVIDER == "console" else "[hidden]",
        "provider": SMS_PROVIDER,
    }
