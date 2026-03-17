"""
notifier.py
WhatsApp notifications via CallMeBot free API.

Setup (one time):
1. Save this number on WhatsApp: +34 644 57 35 90
2. Send this message: "I allow callmebot to send me messages"
3. You'll receive your API key via WhatsApp
4. Add your phone + API key to config.py
"""

import requests
import urllib.parse
from datetime import datetime
from config import WHATSAPP_PHONE, WHATSAPP_API_KEY


def send_whatsapp(message: str, silent: bool = False) -> bool:
    """
    Send a WhatsApp message via CallMeBot.
    Returns True if successful.
    """
    if not WHATSAPP_API_KEY or WHATSAPP_API_KEY == "YOUR_CALLMEBOT_KEY":
        print(f"[NOTIFY - NOT SENT] {message}")
        return False

    try:
        encoded_msg = urllib.parse.quote(message)
        url = (f"https://api.callmebot.com/whatsapp.php"
               f"?phone={WHATSAPP_PHONE}"
               f"&text={encoded_msg}"
               f"&apikey={WHATSAPP_API_KEY}")

        response = requests.get(url, timeout=10)
        if response.status_code == 200:
            if not silent:
                print(f"📱 WhatsApp sent: {message[:60]}...")
            return True
        else:
            print(f"⚠️ WhatsApp failed: {response.status_code}")
            return False
    except Exception as e:
        print(f"⚠️ WhatsApp error: {e}")
        return False


# ── Message Templates ────────────────────────────────────────────────────────

def notify_trade_entry(symbol, entry_price, quantity, sl, capital):
    msg = (
        f"🟢 DARVAS BUY ORDER\n"
        f"Stock: {symbol}\n"
        f"Entry: ₹{entry_price:.2f}\n"
        f"Qty: {quantity} shares\n"
        f"Capital: ₹{capital:,.0f}\n"
        f"Stop Loss: ₹{sl:.2f}\n"
        f"Time: {datetime.now().strftime('%d-%b %H:%M')}"
    )
    return send_whatsapp(msg)


def notify_sl_update(symbol, old_sl, new_sl, current_price):
    msg = (
        f"📈 SL TRAILED UP\n"
        f"Stock: {symbol}\n"
        f"Price: ₹{current_price:.2f}\n"
        f"Old SL: ₹{old_sl:.2f}\n"
        f"New SL: ₹{new_sl:.2f}\n"
        f"Time: {datetime.now().strftime('%d-%b %H:%M')}"
    )
    return send_whatsapp(msg)


def notify_sl_hit(symbol, exit_price, entry_price, quantity, pnl):
    emoji = "🔴" if pnl < 0 else "🟡"
    msg = (
        f"{emoji} SL HIT - POSITION CLOSED\n"
        f"Stock: {symbol}\n"
        f"Entry: ₹{entry_price:.2f}\n"
        f"Exit: ₹{exit_price:.2f}\n"
        f"Qty: {quantity}\n"
        f"P&L: ₹{pnl:,.0f}\n"
        f"Time: {datetime.now().strftime('%d-%b %H:%M')}"
    )
    return send_whatsapp(msg)


def notify_target_hit(symbol, exit_price, entry_price, quantity, pnl):
    msg = (
        f"🎯 TARGET HIT - PROFIT BOOKED\n"
        f"Stock: {symbol}\n"
        f"Entry: ₹{entry_price:.2f}\n"
        f"Exit: ₹{exit_price:.2f}\n"
        f"Qty: {quantity}\n"
        f"P&L: ₹{pnl:,.0f} 🎉\n"
        f"Time: {datetime.now().strftime('%d-%b %H:%M')}"
    )
    return send_whatsapp(msg)


def notify_new_signal(symbol, signal_type, current_price, box_top, entry_price):
    msg = (
        f"🔔 DARVAS SIGNAL\n"
        f"Stock: {symbol}\n"
        f"Type: {signal_type}\n"
        f"Price: ₹{current_price:.2f}\n"
        f"Box Top: ₹{box_top:.2f}\n"
        f"Entry at: ₹{entry_price:.2f}\n"
        f"Time: {datetime.now().strftime('%d-%b %H:%M')}"
    )
    return send_whatsapp(msg)


def notify_error(message: str):
    msg = f"⚠️ DARVAS SYSTEM ALERT\n{message}\n{datetime.now().strftime('%d-%b %H:%M')}"
    return send_whatsapp(msg)


if __name__ == "__main__":
    # Test notification
    send_whatsapp("🤖 Darvas Trader system started successfully!")
