# 🟢 Darvas Box Automated Trader
### Fyers API · WhatsApp Alerts · Multi-Stock · Trailing SL

---

## System Architecture

```
Your Chartink Filter
       ↓
Your Python Scanner  ──→  scanner_signals.json
       ↓                         ↓ (auto mode)
Your TradingView         ORCHESTRATOR
  Indicator           (orchestrator.py)
       ↓                         ↓
  Manual Input     Spawns one TRADE AGENT per stock
                         ↓
              TRADE AGENT (trade_agent.py)
              • Places CNC buy order
              • Sets stop loss order
              • Polls price every 15 min
              • Trails SL 7% below high
              • Exits when SL is hit
              • Notifies via WhatsApp
```

---

## File Structure

```
darvas_trader/
├── config.py            ← All settings (capital, risk, API keys)
├── fyers_auth.py        ← Fyers API login & token management
├── darvas_engine.py     ← Box detection, signal generation, position sizing
├── trade_agent.py       ← Single trade lifecycle manager
├── orchestrator.py      ← Multi-stock coordinator (main entry point)
├── notifier.py          ← WhatsApp via CallMeBot
├── requirements.txt     ← Python dependencies
├── trade_journal.csv    ← Auto-generated trade log
├── open_positions.json  ← Auto-generated position state
└── scanner_signals.json ← Your scanner writes here (auto mode)
```

---

## Setup (One Time)

### 1. Install Dependencies
```bash
pip install -r requirements.txt
```

### 2. Create Fyers API App
1. Go to https://myapi.fyers.in
2. Create a new app
3. Set redirect URI to: `https://127.0.0.1:5000/`
4. Copy your **Client ID** and **Secret Key**

### 3. Configure config.py
```python
FYERS_CLIENT_ID = "YOUR_CLIENT_ID"
FYERS_SECRET_KEY = "YOUR_SECRET_KEY"
WHATSAPP_PHONE = "+919XXXXXXXXX"
WHATSAPP_API_KEY = "YOUR_CALLMEBOT_KEY"
```

### 4. Setup WhatsApp (CallMeBot — Free)
1. Save this number in WhatsApp: **+34 644 57 35 90**
2. Send this message: `I allow callmebot to send me messages`
3. You'll receive an API key via WhatsApp
4. Add it to config.py

### 5. Test Authentication
```bash
python fyers_auth.py
```
This opens your browser → login to Fyers → token saved for the day.

---

## Usage

### Manual Mode (Recommended to start with)
```bash
python orchestrator.py --dry-run    # Test without real orders first
python orchestrator.py              # Live trading
```

At the prompt, type `new` and enter:
```
Symbol: SUNDARMFIN
Exchange: NSE
Box Top: 5536
Box Bottom: 5133
Current Price: 5560
```
The agent will:
- Calculate position size (2% risk rule)
- Place CNC buy limit order at ₹5,547 (box top + 0.2% buffer)
- Set initial SL at ₹5,107 (box bottom - 0.5%)
- Monitor every 15 min, trailing SL 7% below high
- WhatsApp you at every key event

### Auto Mode (Connect to your Python Scanner)
Have your scanner write to `scanner_signals.json`:
```json
[
  {
    "symbol": "SUNDARMFIN",
    "exchange": "NSE",
    "box_top": 5536,
    "box_bottom": 5133,
    "current_price": 5560
  }
]
```
Then run:
```bash
python orchestrator.py --auto
```
New signals are picked up automatically every 15 minutes.

---

## Risk Management Rules Applied

| Rule | Value |
|------|-------|
| Total capital | ₹5,00,000 |
| Max risk per trade | 2% = ₹10,000 |
| Max capital per trade | 20% = ₹1,00,000 |
| Max simultaneous positions | 5 |
| Trailing stop loss | 7% below highest price |
| Initial SL | Box bottom - 0.5% |
| Entry trigger | Box top + 0.2% |

**Position size formula:**
```
Qty = Min(
    ₹10,000 / (entry_price - sl_price),   ← 2% risk rule
    ₹1,00,000 / entry_price                ← 20% capital cap
)
```

---

## Example: SUNDARMFIN

```
Box Top:    ₹5,536
Box Bottom: ₹5,133
Entry:      ₹5,547  (box top + 0.2%)
Initial SL: ₹5,107  (box bottom - 0.5%)
Risk/share: ₹440

Position size = ₹10,000 / ₹440 = 22 shares
Capital used = 22 × ₹5,547 = ₹1,22,034 → capped at ₹1,00,000 = 18 shares
Actual risk  = 18 × ₹440 = ₹7,920 (1.58% of capital)

If price rises to ₹6,000:
  New trail SL = ₹6,000 × 0.93 = ₹5,580
  SL moved up from ₹5,107 → ₹5,580 (+₹473)
```

---

## Phase 2 Roadmap (Coming Next)

- [ ] Pyramid logic when a new Darvas box forms above entry
- [ ] Zerodha Kite API support  
- [ ] Partial profit booking at 1.5× box height
- [ ] Dashboard web UI for portfolio monitoring
- [ ] Direct integration with your Python scanner (no JSON file)
- [ ] Backtesting module against historical signals

---

## Important Notes

- Always run `--dry-run` first to verify everything works before going live
- Fyers tokens expire daily — the system auto-refreshes on startup
- CNC (delivery) orders don't need intraday SL management — SL orders persist
- Check Fyers API rate limits: 10 req/sec, 200 req/min
- Market hours: Mon–Fri, 9:15 AM – 3:30 PM IST only
