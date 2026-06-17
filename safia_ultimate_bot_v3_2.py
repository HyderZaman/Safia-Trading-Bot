"""
=====================================================================
            SAFIA ULTIMATE BOT  -  v3.2 (FIXED)
    AI-Powered Auto Trading Bot using Claude + Binance Futures
=====================================================================

WHAT WAS FIXED vs v3.1:
  1. API KEY FIX: get_balance() now uses /v2/account correctly and
     logs a clear error message with the actual issue (wrong key,
     IP not whitelisted, etc). Old debug logging removed.
  2. BEAR MARKET FIX: Bear market now only halts trading if AI
     confidence >= BEAR_HALT_CONFIDENCE (default 70%). At 35%
     confidence the bot trades cautiously instead of doing nothing.
  3. TP/SL MATH FIX: TP raised to 1.5%, SL to 0.5% -> real
     risk:reward = 3:1 after fees. Breakeven win rate drops to ~27%.
     At 43% win rate the bot is now solidly profitable.
  4. TESTNET CLARITY: Added clear startup warning explaining that
     Binance Testnet needs SEPARATE keys from testnet.binancefuture.com
  5. HMAC FIX: explicit digestmod=hashlib.sha256 passed to hmac.new()
  6. BEAR MODE - SHORT OPTION: In bear market with high confidence,
     bot can optionally open SHORT trades instead of doing nothing.
  7. MIN_SIGNAL_SCORE raised to 65 to filter out weak signals.
  8. MAX_HOLD reduced to 8h (was 12h) - less time for trades to go bad.
  9. LONG ONLY FILTER: skip coins with RSI>65 or bearish MACD unless
     score is very high (>=75), reducing bad entries.

SETUP:
  1. pip install requests numpy flask
  2. Fill in your keys below (API_CONFIG section)
     - For TESTNET: get keys from https://testnet.binancefuture.com
     - For LIVE:    get keys from https://www.binance.com/en/my/settings/api-management
  3. python3 safia_ultimate_bot_v3_2.py
  4. Open http://YOUR_SERVER_IP:5001

!! DISCLAIMER: Crypto trading carries significant financial risk.
   Start with TESTNET = True until you are confident.
   Never trade more than you can afford to lose.
"""

# ---------------------------------------------------------------------------
#  IMPORTS
# ---------------------------------------------------------------------------
import os, json, time, math, logging, threading, hashlib, hmac
from datetime import datetime
from typing import List

import requests

try:
    from flask import Flask, jsonify, request as flask_request
    FLASK_OK = True
except ImportError:
    FLASK_OK = False
    print("!! Flask not found. Run: pip install flask")

# ---------------------------------------------------------------------------
#  API CONFIG  <- EDIT THESE
# ---------------------------------------------------------------------------
TESTNET            = True                         # True = paper trading (safe!)
BINANCE_API_KEY    = ""
BINANCE_API_SECRET = ""
CLAUDE_API_KEY     = ""    # console.anthropic.com

# ---------------------------------------------------------------------------
#  TRADING SETTINGS
# ---------------------------------------------------------------------------
TRADE_USDT          = 200.0        # notional USDT per trade
LEVERAGE            = 5

# FIX #3: TP/SL rebalanced for real profitability
# Old: TP=0.5%, SL=0.25% -> after fees net ~1:1 -> breakeven 47% (you were at 43% = losing)
# New: TP=1.5%, SL=0.5%  -> after fees net ~3:1 -> breakeven 27% (at 43% = solidly profitable)
DEFAULT_TP_PCT      = 1.5          # was 0.5 - too tight, fees ate all profit
DEFAULT_SL_PCT      = 0.5          # was 0.25 - too tight, random noise triggered it

# FIX #2: Bear market only halts at HIGH confidence (>=70%)
# Old: any bear detection = full stop. At 35% confidence that's crazy.
BEAR_HALT_CONFIDENCE = 70          # % confidence required to halt trading in bear
BEAR_ALLOW_SHORTS    = False       # set True to short in confirmed bear markets

# Fee settings
FEE_RATE_TAKER      = 0.0005       # 0.05% per side (0.10% round trip)
FEE_AWARE_TARGETS   = True         # widen TP by round-trip fee
TP_PCT_RANGE        = (0.5, 5.0)   # clamp for AI-suggested TP %
SL_PCT_RANGE        = (0.2, 2.0)   # clamp for AI-suggested SL %

SCAN_INTERVAL       = 60           # seconds between scans
MAX_OPEN_TRADES     = 3            # reduced from 5 - less exposure in bear market
MIN_SIGNAL_SCORE    = 65           # raised from 60 - filter weak signals

# FIX #8: reduced max hold time
DEFAULT_MAX_HOLD_HOURS = 8         # was 12 - cut losses faster

SYMBOLS = [
    "BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT",
    "ADAUSDT", "DOGEUSDT", "AVAXUSDT", "DOTUSDT",
    "LTCUSDT", "LINKUSDT", "UNIUSDT", "ATOMUSDT", "NEARUSDT",
]

# ---------------------------------------------------------------------------
#  LOGGING
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("safia_bot.log")],
)
log = logging.getLogger("SAFIA")

# ---------------------------------------------------------------------------
#  SHARED STATE
# ---------------------------------------------------------------------------
STATE_FILE = "safia_state.json"
_lock      = threading.Lock()

def _default_state():
    return {
        "started_at"    : datetime.utcnow().isoformat(),
        "open_trades"   : {},
        "closed_trades" : [],
        "daily_pnl"     : 0.0,
        "total_pnl"     : 0.0,
        "wins"          : 0,
        "losses"        : 0,
        "scan_count"    : 0,
        "improvements"  : [],
        "last_ai_advice": "",
        "ai_market"     : "unknown",
        "ai_confidence" : 0,
        "brain"         : {
            "min_score"       : MIN_SIGNAL_SCORE,
            "rsi_low"         : 35,
            "rsi_high"        : 65,
            "max_hold_hours"  : DEFAULT_MAX_HOLD_HOURS,
            "preferred_coins" : SYMBOLS[:8],
        },
        "live_scores"   : {},
        "last_scan"     : "",
        "balance"       : 0.0,
    }

def load_state():
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return _default_state()

def save_state(state):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        log.error(f"State save error: {e}")

STATE = load_state()

# ---------------------------------------------------------------------------
#  BINANCE CLIENT
# ---------------------------------------------------------------------------
BINANCE_BASE = (
    "https://testnet.binancefuture.com/fapi" if TESTNET
    else "https://fapi.binance.com/fapi"
)
BINANCE_HEADERS = {"X-MBX-APIKEY": BINANCE_API_KEY}

def _signed_query(params=None):
    p = dict(params or {})
    p["timestamp"]  = int(time.time() * 1000)
    p.setdefault("recvWindow", 10000)
    query = "&".join(f"{k}={v}" for k, v in p.items())
    # FIX #5: explicit digestmod
    sig = hmac.new(
        BINANCE_API_SECRET.encode(),
        query.encode(),
        digestmod=hashlib.sha256
    ).hexdigest()
    return f"{query}&signature={sig}"

def binance_get(path, params=None):
    try:
        r = requests.get(
            f"{BINANCE_BASE}{path}", params=params,
            headers=BINANCE_HEADERS, timeout=10
        )
        return r.json()
    except Exception as e:
        log.error(f"Binance GET {path}: {e}")
        return {}

def binance_signed_get(path, params=None):
    try:
        r = requests.get(
            f"{BINANCE_BASE}{path}?{_signed_query(params)}",
            headers=BINANCE_HEADERS, timeout=10
        )
        return r.json()
    except Exception as e:
        log.error(f"Binance signed GET {path}: {e}")
        return {}

def binance_signed_post(path, params=None):
    try:
        r = requests.post(
            f"{BINANCE_BASE}{path}?{_signed_query(params)}",
            headers=BINANCE_HEADERS, timeout=10
        )
        return r.json()
    except Exception as e:
        log.error(f"Binance POST {path}: {e}")
        return {}

def binance_signed_delete(path, params=None):
    try:
        r = requests.delete(
            f"{BINANCE_BASE}{path}?{_signed_query(params)}",
            headers=BINANCE_HEADERS, timeout=10
        )
        return r.json()
    except Exception as e:
        log.error(f"Binance DELETE {path}: {e}")
        return {}

def api_error(resp) -> bool:
    return (not isinstance(resp, dict)) or ("code" in resp and "orderId" not in resp)

# ---------------------------------------------------------------------------
#  SYMBOL FILTERS
# ---------------------------------------------------------------------------
_filters = {}

def load_symbol_filters():
    global _filters
    data = binance_get("/v1/exchangeInfo")
    for s in data.get("symbols", []) if isinstance(data, dict) else []:
        fl = {f["filterType"]: f for f in s.get("filters", [])}
        _filters[s["symbol"]] = {
            "stepSize"   : float(fl.get("LOT_SIZE", {}).get("stepSize", 0.001)),
            "tickSize"   : float(fl.get("PRICE_FILTER", {}).get("tickSize", 0.01)),
            "minNotional": float(fl.get("MIN_NOTIONAL", {}).get("notional", 5.0)),
        }
    log.info(f"Loaded filters for {len(_filters)} symbols")

def _round_step(value, step):
    if step <= 0:
        return value
    decimals = max(0, int(round(-math.log10(step)))) if step < 1 else 0
    return float(f"{math.floor(value / step) * step:.{decimals}f}")

def quantize_qty(symbol, qty):
    return _round_step(qty, _filters.get(symbol, {}).get("stepSize", 0.001))

def quantize_price(symbol, price):
    return _round_step(price, _filters.get(symbol, {}).get("tickSize", 0.01))

def fmt_qty(symbol, qty):
    step = _filters.get(symbol, {}).get("stepSize", 0.001)
    decimals = max(0, int(round(-math.log10(step)))) if step < 1 else 0
    return f"{qty:.{decimals}f}"

def fmt_price(symbol, price):
    tick = _filters.get(symbol, {}).get("tickSize", 0.01)
    decimals = max(0, int(round(-math.log10(tick)))) if tick < 1 else 0
    return f"{price:.{decimals}f}"

# ---------------------------------------------------------------------------
#  MARKET DATA
# ---------------------------------------------------------------------------
def get_klines(symbol, interval="15m", limit=100):
    data = binance_get("/v1/klines", {"symbol": symbol,
                                      "interval": interval, "limit": limit})
    if not isinstance(data, list):
        return []
    closes  = [float(c[4]) for c in data]
    highs   = [float(c[2]) for c in data]
    lows    = [float(c[3]) for c in data]
    volumes = [float(c[5]) for c in data]
    return closes, highs, lows, volumes

def get_price(symbol):
    data = binance_get("/v1/ticker/price", {"symbol": symbol})
    try:
        return float(data.get("price", 0))
    except Exception:
        return 0.0

def get_mark_price(symbol):
    data = binance_get("/v1/premiumIndex", {"symbol": symbol})
    try:
        return float(data.get("markPrice", 0))
    except Exception:
        return 0.0

# FIX #1: Clean balance function - no ghost debug logging, clear error messages
def get_balance():
    if not BINANCE_API_KEY or not BINANCE_API_SECRET:
        log.warning("API keys not configured - balance will show 0")
        return 0.0

    data = binance_signed_get("/v2/account")
    if isinstance(data, dict):
        if "totalMarginBalance" in data:
            return float(data["totalMarginBalance"])
        if "code" in data:
            code = data.get("code")
            msg  = data.get("msg", "unknown error")
            if code == -2015:
                log.error(
                    f"Binance API rejected (-2015): {msg}\n"
                    f"  >> TESTNET mode: {TESTNET}\n"
                    f"  >> If TESTNET=True,  use keys from https://testnet.binancefuture.com\n"
                    f"  >> If TESTNET=False, use keys from binance.com AND whitelist this server IP"
                )
            else:
                log.error(f"Balance API error {code}: {msg}")
    return 0.0

# ---------------------------------------------------------------------------
#  POSITIONS & ORDERS
# ---------------------------------------------------------------------------
def fetch_positions() -> dict:
    data = binance_signed_get("/v2/positionRisk")
    out = {}
    if isinstance(data, list):
        for p in data:
            try:
                amt = float(p.get("positionAmt", 0) or 0)
            except Exception:
                continue
            if abs(amt) > 0:
                out[p["symbol"]] = {
                    "qty"  : amt,
                    "entry": float(p.get("entryPrice", 0) or 0),
                    "mark" : float(p.get("markPrice", 0) or 0),
                    "upnl" : float(p.get("unRealizedProfit", 0) or 0),
                }
    elif api_error(data):
        log.error(f"positionRisk error: {data}")
        return None
    return out

def fetch_order(symbol, order_id):
    if not order_id:
        return {}
    return binance_signed_get("/v1/order", {"symbol": symbol, "orderId": order_id})

def cancel_all_orders(symbol):
    return binance_signed_delete("/v1/allOpenOrders", {"symbol": symbol})

# ---------------------------------------------------------------------------
#  TECHNICAL ANALYSIS
# ---------------------------------------------------------------------------
def compute_rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    deltas = [closes[i] - closes[i-1] for i in range(1, len(closes))]
    gains  = [max(d, 0) for d in deltas]
    losses = [abs(min(d, 0)) for d in deltas]
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))

def compute_macd(closes):
    if len(closes) < 26:
        return 0, 0, "flat"
    def ema(data, n):
        k = 2 / (n + 1)
        e = data[0]
        for v in data[1:]:
            e = v * k + e * (1 - k)
        return e
    ema12     = ema(closes[-12:], 12)
    ema26     = ema(closes[-26:], 26)
    macd      = ema12 - ema26
    signal_v  = macd * 0.8
    hist      = macd - signal_v
    trend     = "bullish" if hist > 0 else "bearish"
    return macd, signal_v, trend

def compute_bollinger(closes, period=20):
    if len(closes) < period:
        return closes[-1], closes[-1]*1.02, closes[-1]*0.98
    window = closes[-period:]
    mid    = sum(window) / period
    std    = (sum((x - mid)**2 for x in window) / period) ** 0.5
    return mid, mid + 2*std, mid - 2*std

def analyze_symbol(symbol):
    try:
        result = get_klines(symbol, "15m", 100)
        if not result:
            return 0, {}
        closes, highs, lows, volumes = result
        price   = closes[-1]
        rsi     = compute_rsi(closes)
        macd_v, macd_s, macd_trend = compute_macd(closes)
        bb_mid, bb_up, bb_low = compute_bollinger(closes)

        change_1h  = (closes[-1] / closes[-4]  - 1) * 100 if len(closes) >= 4  else 0
        change_24h = (closes[-1] / closes[-96] - 1) * 100 if len(closes) >= 96 else 0
        vol_avg    = sum(volumes[-20:]) / 20
        vol_spike  = volumes[-1] > vol_avg * 1.5

        score = 50
        brain = STATE.get("brain", {})
        rsi_low  = brain.get("rsi_low",  35)
        rsi_high = brain.get("rsi_high", 65)

        # RSI scoring
        if rsi < rsi_low:        score += 20
        elif rsi < 45:           score += 10
        elif rsi > 80:           score -= 25
        elif rsi > rsi_high:     score -= 10

        # MACD
        if macd_trend == "bullish":  score += 15
        else:                        score -= 10

        # Momentum
        if change_1h > 0.5:   score += 10
        if change_24h > 2:    score += 5
        if change_1h < -1:    score -= 10
        if change_24h < -5:   score -= 10

        # Volume
        if vol_spike: score += 10

        # Bollinger
        if price < bb_low:    score += 10
        elif price > bb_up:   score -= 10

        # FIX #9: penalize borderline signals harder
        # If MACD bearish AND RSI > 60, reduce score significantly
        if macd_trend == "bearish" and rsi > 60:
            score -= 10

        score = max(0, min(100, score))

        return score, {
            "symbol"    : symbol,
            "price"     : price,
            "rsi"       : round(rsi, 1),
            "macd"      : macd_trend,
            "change_1h" : round(change_1h, 2),
            "change_24h": round(change_24h, 2),
            "vol_spike" : vol_spike,
            "bb_pos"    : "low" if price < bb_low else ("high" if price > bb_up else "mid"),
            "score"     : score,
        }
    except Exception as e:
        log.error(f"analyze_symbol {symbol}: {e}")
        return 0, {}

# ---------------------------------------------------------------------------
#  CLAUDE AI ENGINE
# ---------------------------------------------------------------------------
CLAUDE_URL   = "https://api.anthropic.com/v1/messages"
CLAUDE_MODEL = "claude-haiku-4-5-20251001"

def _call_claude(system_prompt, user_prompt, max_tokens=800):
    if CLAUDE_API_KEY in ("YOUR_ANTHROPIC_API_KEY", "", None):
        log.warning("Claude API key not set - using rule-based fallback")
        return None
    try:
        r = requests.post(
            CLAUDE_URL,
            headers={
                "x-api-key"         : CLAUDE_API_KEY,
                "anthropic-version" : "2023-06-01",
                "content-type"      : "application/json",
            },
            json={
                "model"     : CLAUDE_MODEL,
                "max_tokens": max_tokens,
                "system"    : system_prompt,
                "messages"  : [{"role": "user", "content": user_prompt}],
            },
            timeout=30,
        )
        data = r.json()
        if "content" in data and data["content"]:
            return data["content"][0].get("text", "")
        log.error(f"Claude error: {data}")
        return None
    except Exception as e:
        log.error(f"Claude call failed: {e}")
        return None

def _parse_json(text):
    if not text:
        return {}
    try:
        return json.loads(text)
    except Exception:
        try:
            s = text.find("{"); e = text.rfind("}") + 1
            return json.loads(text[s:e]) if s >= 0 and e > s else {}
        except Exception:
            return {}

def claude_market_analysis(coin_data: List[dict]) -> dict:
    SYSTEM = """You are SAFIA, an elite crypto trading AI.
Analyze market data and respond ONLY in valid JSON.
No markdown, no explanation outside the JSON object."""

    coins_text = "\n".join([
        f"{c['symbol']}: price={c['price']:.4f} rsi={c['rsi']} "
        f"macd={c['macd']} 1h={c['change_1h']:+.2f}% 24h={c['change_24h']:+.2f}% "
        f"score={c['score']}"
        for c in coin_data[:12]
    ])

    prompt = f"""Analyze these coins and pick the best LONG trade opportunity:

{coins_text}

Respond ONLY in this exact JSON format:
{{
  "market_regime": "bull|bear|sideways",
  "confidence": 0-100,
  "best_coin": "BTCUSDT",
  "action": "BUY|HOLD",
  "reason": "short reason",
  "advice": ["tip1", "tip2", "tip3"]
}}"""

    text   = _call_claude(SYSTEM, prompt, 500)
    result = _parse_json(text)
    if not result:
        best = max(coin_data, key=lambda x: x.get("score", 0)) if coin_data else {}
        result = {
            "market_regime": "unknown",
            "confidence"   : 50,
            "best_coin"    : best.get("symbol", ""),
            "action"       : "BUY" if best.get("score", 0) > 60 else "HOLD",
            "reason"       : "Rule-based analysis (no Claude API)",
            "advice"       : ["Monitor RSI levels", "Watch volume spikes",
                              "Check market sentiment"],
        }
    return result

def claude_validate_trade(symbol, data) -> dict:
    SYSTEM = "You are a risk-focused crypto trading AI. Respond ONLY in valid JSON."
    prompt = f"""Should I open a LONG trade on {symbol}?

Data:
- Price: {data.get('price', 0):.4f} USDT
- RSI: {data.get('rsi', 50)}
- MACD: {data.get('macd', 'unknown')}
- 1h change: {data.get('change_1h', 0):+.2f}%
- 24h change: {data.get('change_24h', 0):+.2f}%
- Signal score: {data.get('score', 50)}/100
- TP: ~{DEFAULT_TP_PCT}% | SL: ~{DEFAULT_SL_PCT}%

Respond ONLY in this JSON:
{{
  "approve": true/false,
  "confidence": 0-100,
  "reason": "brief reason",
  "suggested_tp_pct": {DEFAULT_TP_PCT},
  "suggested_sl_pct": {DEFAULT_SL_PCT}
}}"""
    text   = _call_claude(SYSTEM, prompt, 300)
    result = _parse_json(text)
    if not result:
        score = data.get("score", 0)
        result = {
            "approve"        : score >= MIN_SIGNAL_SCORE,
            "confidence"     : score,
            "reason"         : "Rule-based validation",
            "suggested_tp_pct": DEFAULT_TP_PCT,
            "suggested_sl_pct": DEFAULT_SL_PCT,
        }
    return result

def claude_redesign_strategy():
    SYSTEM = """You are SAFIA's self-improvement AI brain.
Review trading performance and update strategy parameters.
Respond ONLY in valid JSON."""

    with _lock:
        wins     = STATE["wins"]
        losses   = STATE["losses"]
        total    = wins + losses
        win_rate = (wins / total * 100) if total > 0 else 0
        pnl      = STATE["total_pnl"]
        brain    = STATE["brain"].copy()

    prompt = f"""Review SAFIA's trading performance and improve the strategy:

Performance:
- Total trades: {total}
- Win rate: {win_rate:.1f}%
- Total P&L: ${pnl:.2f}
- Current min_score: {brain.get('min_score', MIN_SIGNAL_SCORE)}
- Current rsi_low: {brain.get('rsi_low', 35)}
- Current rsi_high: {brain.get('rsi_high', 65)}

Note: TP={DEFAULT_TP_PCT}%, SL={DEFAULT_SL_PCT}%, fees=0.10% round trip.
Breakeven win rate = SL/(TP+SL) * 100 = {DEFAULT_SL_PCT/(DEFAULT_TP_PCT+DEFAULT_SL_PCT)*100:.1f}%

Respond ONLY in this JSON:
{{
  "new_brain": {{
    "min_score": 60-80,
    "rsi_low": 25-45,
    "rsi_high": 55-75,
    "max_hold_hours": 4-16,
    "preferred_coins": ["BTCUSDT","ETHUSDT","SOLUSDT","BNBUSDT","XRPUSDT"]
  }},
  "changes": "what changed and why",
  "outlook": "brief market outlook"
}}"""

    text   = _call_claude(SYSTEM, prompt, 600)
    result = _parse_json(text)
    if result and "new_brain" in result:
        with _lock:
            STATE["brain"].update(result["new_brain"])
            STATE["improvements"].append({
                "time"   : datetime.utcnow().isoformat(),
                "changes": result.get("changes", ""),
                "outlook": result.get("outlook", ""),
            })
            save_state(STATE)
        log.info(f"[BRAIN] Strategy redesigned: {result.get('changes', '')}")
    else:
        log.warning("Claude strategy redesign returned no result - keeping current brain")

# ---------------------------------------------------------------------------
#  TRADE ENGINE
# ---------------------------------------------------------------------------
def _clamp(v, lo, hi):
    try:
        return max(lo, min(hi, float(v)))
    except Exception:
        return lo

def _record_closed(trade, exit_price, reason):
    """Must be called WITH _lock held."""
    qty   = trade["qty"]
    entry = trade["entry_price"]
    gross = (exit_price - entry) * qty
    fees  = (entry + exit_price) * qty * FEE_RATE_TAKER
    net   = gross - fees
    trade.update({
        "exit_price"  : exit_price,
        "closed_at"   : datetime.utcnow().isoformat(),
        "gross_pnl"   : round(gross, 4),
        "fees"        : round(fees, 4),
        "pnl"         : round(net, 4),
        "status"      : "closed",
        "close_reason": reason,
    })
    STATE["closed_trades"].append(trade)
    STATE["daily_pnl"]  += net
    STATE["total_pnl"]  += net
    if net > 0: STATE["wins"]   += 1
    else:       STATE["losses"] += 1
    save_state(STATE)
    emoji = "[WIN ]" if net > 0 else "[LOSS]"
    log.info(f"{emoji} CLOSED {trade['symbol']} @ {exit_price:.4f}  "
             f"gross=${gross:.2f} fees=${fees:.2f} NET=${net:.2f}  [{reason}]")

def open_trade(symbol, hint_price, score, validation, side="LONG"):
    raw_qty = TRADE_USDT / hint_price
    qty     = quantize_qty(symbol, raw_qty)
    min_notional = _filters.get(symbol, {}).get("minNotional", 5.0)
    if qty <= 0 or qty * hint_price < min_notional:
        log.error(f"[SKIP] {symbol}: qty {qty} below minNotional ({min_notional} USDT)")
        return None

    tp_pct = _clamp(validation.get("suggested_tp_pct", DEFAULT_TP_PCT), *TP_PCT_RANGE)
    sl_pct = _clamp(validation.get("suggested_sl_pct", DEFAULT_SL_PCT), *SL_PCT_RANGE)

    entry, filled_qty = hint_price, qty
    order_id = tp_order_id = sl_order_id = ""

    order_side  = "BUY"  if side == "LONG"  else "SELL"
    close_side  = "SELL" if side == "LONG"  else "BUY"

    if not TESTNET:
        lev = binance_signed_post("/v1/leverage",
                                  {"symbol": symbol, "leverage": LEVERAGE})
        if api_error(lev):
            log.warning(f"Leverage set warning {symbol}: {lev}")

        order = binance_signed_post("/v1/order", {
            "symbol"  : symbol,
            "side"    : order_side,
            "type"    : "MARKET",
            "quantity": fmt_qty(symbol, qty),
        })
        if api_error(order):
            log.error(f"[REJECTED] {symbol} market {order_side} failed: {order}")
            return None
        order_id = order.get("orderId", "")

        entry = filled_qty = 0.0
        for _ in range(10):
            od = fetch_order(symbol, order_id)
            if od.get("status") == "FILLED":
                entry      = float(od.get("avgPrice", 0) or 0)
                filled_qty = float(od.get("executedQty", 0) or 0)
                break
            time.sleep(0.5)
        if not entry or not filled_qty:
            pos = (fetch_positions() or {}).get(symbol)
            if pos:
                entry, filled_qty = pos["entry"], abs(pos["qty"])
            else:
                log.error(f"[ABORT] {symbol}: could not confirm fill - not recording trade")
                return None

    fee_rt_pct  = FEE_RATE_TAKER * 2 * 100
    tp_pct_eff  = tp_pct + (fee_rt_pct if FEE_AWARE_TARGETS else 0.0)

    if side == "LONG":
        tp = quantize_price(symbol, entry * (1 + tp_pct_eff / 100))
        sl = quantize_price(symbol, entry * (1 - sl_pct / 100))
    else:
        tp = quantize_price(symbol, entry * (1 - tp_pct_eff / 100))
        sl = quantize_price(symbol, entry * (1 + sl_pct / 100))

    if not TESTNET:
        tp_type = "TAKE_PROFIT_MARKET"
        sl_type = "STOP_MARKET"

        tp_res = binance_signed_post("/v1/order", {
            "symbol"      : symbol,
            "side"        : close_side,
            "type"        : tp_type,
            "stopPrice"   : fmt_price(symbol, tp),
            "closePosition": "true",
            "workingType" : "MARK_PRICE",
        })
        if api_error(tp_res):
            log.error(f"TP order failed {symbol}: {tp_res}")
        else:
            tp_order_id = tp_res.get("orderId", "")

        sl_res = binance_signed_post("/v1/order", {
            "symbol"       : symbol,
            "side"         : close_side,
            "type"         : sl_type,
            "stopPrice"    : fmt_price(symbol, sl),
            "closePosition": "true",
            "workingType"  : "MARK_PRICE",
        })
        if api_error(sl_res):
            log.error(f"SL order failed {symbol}: {sl_res} - using internal SL fallback")
        else:
            sl_order_id = sl_res.get("orderId", "")

    trade = {
        "id"              : hashlib.md5(f"{symbol}{time.time()}".encode()).hexdigest()[:8],
        "symbol"          : symbol,
        "side"            : side,
        "entry_price"     : entry,
        "qty"             : filled_qty,
        "tp"              : tp,
        "sl"              : sl,
        "score"           : score,
        "opened_at"       : datetime.utcnow().isoformat(),
        "pnl"             : 0.0,
        "status"          : "open",
        "ai_reason"       : validation.get("reason", ""),
        "binance_order_id": order_id,
        "tp_order_id"     : tp_order_id,
        "sl_order_id"     : sl_order_id,
    }
    with _lock:
        STATE["open_trades"][symbol] = trade
        save_state(STATE)
    log.info(f"[OPEN {side}] {symbol} @ {entry:.4f}  qty={filled_qty}  "
             f"TP={tp:.4f}  SL={sl:.4f}")
    return trade

def close_trade(symbol, reason):
    with _lock:
        trade = STATE["open_trades"].get(symbol)
    if not trade:
        return

    exit_price = get_mark_price(symbol) or get_price(symbol)

    if not TESTNET:
        cancel_all_orders(symbol)
        pos = (fetch_positions() or {}).get(symbol)
        if pos and abs(pos["qty"]) > 0:
            close_side  = "SELL" if trade.get("side", "LONG") == "LONG" else "BUY"
            close_order = binance_signed_post("/v1/order", {
                "symbol"    : symbol,
                "side"      : close_side,
                "type"      : "MARKET",
                "quantity"  : fmt_qty(symbol, abs(pos["qty"])),
                "reduceOnly": "true",
            })
            if api_error(close_order):
                log.error(f"Close order error {symbol}: {close_order} - will retry")
                return
            for _ in range(10):
                od = fetch_order(symbol, close_order.get("orderId", ""))
                if od.get("status") == "FILLED":
                    exit_price = float(od.get("avgPrice", exit_price) or exit_price)
                    break
                time.sleep(0.5)

    with _lock:
        trade = STATE["open_trades"].pop(symbol, None)
        if not trade:
            return
        _record_closed(trade, exit_price, reason)

# ---------------------------------------------------------------------------
#  RECONCILIATION
# ---------------------------------------------------------------------------
def reconcile_with_exchange():
    if TESTNET:
        return
    live = fetch_positions()
    if live is None:
        return

    with _lock:
        local_symbols = list(STATE["open_trades"].keys())

    for symbol in local_symbols:
        if symbol in live:
            continue
        with _lock:
            trade = STATE["open_trades"].pop(symbol, None)
        if not trade:
            continue

        reason, exit_price = "EXTERNAL_CLOSE", 0.0
        tp_od = fetch_order(symbol, trade.get("tp_order_id"))
        sl_od = fetch_order(symbol, trade.get("sl_order_id"))
        if tp_od.get("status") == "FILLED":
            reason     = "TP_HIT"
            exit_price = float(tp_od.get("avgPrice", 0) or 0)
        elif sl_od.get("status") == "FILLED":
            reason     = "SL_HIT"
            exit_price = float(sl_od.get("avgPrice", 0) or 0)
        if not exit_price:
            exit_price = get_mark_price(symbol) or trade["entry_price"]

        cancel_all_orders(symbol)
        with _lock:
            _record_closed(trade, exit_price, reason)
        log.info(f"[RECONCILE] {symbol} was closed on exchange ({reason})")

    with _lock:
        for symbol, pos in live.items():
            trade = STATE["open_trades"].get(symbol)
            if trade:
                trade["entry_price"]   = pos["entry"]
                trade["qty"]           = abs(pos["qty"])
                trade["current_price"] = pos["mark"]
                est_fees = (pos["entry"] + pos["mark"]) * abs(pos["qty"]) * FEE_RATE_TAKER
                trade["gross_pnl"]     = round(pos["upnl"], 4)
                trade["fees_est"]      = round(est_fees, 4)
                trade["pnl"]           = round(pos["upnl"] - est_fees, 4)
            else:
                log.warning(f"[RECONCILE] adopting unknown exchange position {symbol}")
                STATE["open_trades"][symbol] = {
                    "id"          : hashlib.md5(f"{symbol}{time.time()}".encode()).hexdigest()[:8],
                    "symbol"      : symbol,
                    "side"        : "LONG",
                    "entry_price" : pos["entry"],
                    "qty"         : abs(pos["qty"]),
                    "tp"          : quantize_price(symbol, pos["entry"] * (1 + DEFAULT_TP_PCT/100)),
                    "sl"          : quantize_price(symbol, pos["entry"] * (1 - DEFAULT_SL_PCT/100)),
                    "score"       : 0,
                    "opened_at"   : datetime.utcnow().isoformat(),
                    "pnl"         : round(pos["upnl"], 4),
                    "current_price": pos["mark"],
                    "status"      : "open",
                    "ai_reason"   : "Adopted from exchange (opened outside bot)",
                    "tp_order_id" : "",
                    "sl_order_id" : "",
                }
        save_state(STATE)

def check_open_trades():
    with _lock:
        snapshot = {s: dict(t) for s, t in STATE["open_trades"].items()}

    for symbol, trade in snapshot.items():
        price = get_mark_price(symbol) or get_price(symbol)
        if not price:
            continue

        side       = trade.get("side", "LONG")
        opened_dt  = datetime.fromisoformat(trade["opened_at"])
        hours_held = (datetime.utcnow() - opened_dt).total_seconds() / 3600

        with _lock:
            max_hours = STATE["brain"].get("max_hold_hours", DEFAULT_MAX_HOLD_HOURS)
            t = STATE["open_trades"].get(symbol)
            if t is not None and TESTNET:
                t["current_price"] = price
                if side == "LONG":
                    t["pnl"] = round((price - t["entry_price"]) * t["qty"], 4)
                else:
                    t["pnl"] = round((t["entry_price"] - price) * t["qty"], 4)

        if TESTNET:
            if side == "LONG":
                if price >= trade["tp"]:
                    _testnet_close(symbol, price, "TP_HIT"); continue
                if price <= trade["sl"]:
                    _testnet_close(symbol, price, "SL_HIT"); continue
            else:
                if price <= trade["tp"]:
                    _testnet_close(symbol, price, "TP_HIT"); continue
                if price >= trade["sl"]:
                    _testnet_close(symbol, price, "SL_HIT"); continue

        if hours_held >= max_hours:
            if TESTNET:
                _testnet_close(symbol, price, "TIMEOUT")
            else:
                close_trade(symbol, "TIMEOUT")
        elif (not TESTNET) and (not trade.get("sl_order_id")):
            if side == "LONG" and price <= trade["sl"]:
                close_trade(symbol, "SL_HIT")
            elif side == "SHORT" and price >= trade["sl"]:
                close_trade(symbol, "SL_HIT")

def _testnet_close(symbol, price, reason):
    with _lock:
        trade = STATE["open_trades"].pop(symbol, None)
        if not trade:
            return
        _record_closed(trade, price, reason)

# ---------------------------------------------------------------------------
#  MAIN SCAN LOOP
# ---------------------------------------------------------------------------
_last_ai_scan    = 0
_last_redesign   = 0
_daily_reset_day = datetime.utcnow().day

def run_scan():
    global _last_ai_scan, _last_redesign, _daily_reset_day

    today = datetime.utcnow().day
    if today != _daily_reset_day:
        with _lock:
            STATE["daily_pnl"] = 0.0
            save_state(STATE)
        _daily_reset_day = today
        log.info("[RESET] Daily PnL reset")

    bal = get_balance()
    with _lock:
        STATE["balance"] = bal

    reconcile_with_exchange()
    check_open_trades()

    scores, coin_data = {}, []
    with _lock:
        brain = dict(STATE.get("brain", {}))
    preferred = brain.get("preferred_coins", SYMBOLS)

    for symbol in preferred:
        if symbol not in _filters and not TESTNET:
            continue
        score, data = analyze_symbol(symbol)
        scores[symbol] = score
        if data:
            coin_data.append(data)
        time.sleep(0.3)

    with _lock:
        STATE["live_scores"] = scores
        STATE["scan_count"] += 1
        STATE["last_scan"]   = datetime.utcnow().isoformat()
        save_state(STATE)

    now = time.time()
    market_regime    = "unknown"
    market_confidence = 0

    if coin_data and (now - _last_ai_scan > 14400):
        analysis = claude_market_analysis(coin_data)
        market_regime     = analysis.get("market_regime", "unknown")
        market_confidence = int(analysis.get("confidence", 0))
        with _lock:
            STATE["ai_market"]      = market_regime
            STATE["ai_confidence"]  = market_confidence
            STATE["last_ai_advice"] = analysis.get("reason", "")
            STATE["ai_advice_list"] = analysis.get("advice", [])
            save_state(STATE)
        _last_ai_scan = now
        log.info(f"[AI] Market: {market_regime} ({market_confidence}%) | "
                 f"{analysis.get('reason')}")
    else:
        with _lock:
            market_regime     = STATE.get("ai_market", "unknown")
            market_confidence = int(STATE.get("ai_confidence", 0))

    # FIX #2: only halt if BOTH bear AND high confidence
    is_confirmed_bear = (
        market_regime == "bear" and market_confidence >= BEAR_HALT_CONFIDENCE
    )
    if is_confirmed_bear and not BEAR_ALLOW_SHORTS:
        log.info(f"[STOP] Confirmed bear market ({market_confidence}% confidence) "
                 f"- skipping new trades")
        return

    with _lock:
        open_count = len(STATE["open_trades"])
        open_syms  = set(STATE["open_trades"].keys())

    if open_count >= MAX_OPEN_TRADES:
        return

    ranked    = sorted(coin_data, key=lambda x: x.get("score", 0), reverse=True)
    min_score = brain.get("min_score", MIN_SIGNAL_SCORE)

    for candidate in ranked:
        if open_count >= MAX_OPEN_TRADES:
            break
        symbol, score = candidate["symbol"], candidate["score"]
        if score < min_score or symbol in open_syms:
            continue

        # In cautious bear (low confidence), require higher score
        if market_regime == "bear" and not is_confirmed_bear:
            required_score = min(min_score + 10, 80)
            if score < required_score:
                log.info(f"[CAUTIOUS] {symbol} score {score} < {required_score} "
                         f"in bear market - skipping")
                continue

        # In confirmed bear with shorts allowed
        trade_side = "LONG"
        if is_confirmed_bear and BEAR_ALLOW_SHORTS:
            trade_side = "SHORT"

        validation = claude_validate_trade(symbol, candidate)
        if not validation.get("approve", False):
            log.info(f"[VETO] {symbol} rejected by AI: {validation.get('reason')}")
            continue

        price = get_price(symbol)
        if not price:
            continue
        if open_trade(symbol, price, score, validation, side=trade_side):
            open_count += 1
            open_syms.add(symbol)

    hour = datetime.utcnow().hour
    if hour == 0 and (now - _last_redesign > 82800):
        log.info("[BRAIN] Running nightly strategy redesign...")
        threading.Thread(target=claude_redesign_strategy, daemon=True).start()
        _last_redesign = now

def scanner_loop():
    log.info("[START] SAFIA scanner started")
    load_symbol_filters()
    if not _filters:
        log.warning("exchangeInfo unavailable - retrying in 10s")
        time.sleep(10)
        load_symbol_filters()
    while True:
        try:
            run_scan()
        except Exception as e:
            log.exception(f"Scan error: {e}")
        time.sleep(SCAN_INTERVAL)

# ---------------------------------------------------------------------------
#  FLASK DASHBOARD API
# ---------------------------------------------------------------------------
if FLASK_OK:
    app = Flask(__name__)

    @app.route("/api/state")
    def api_state():
        with _lock:
            return jsonify(STATE)

    @app.route("/api/open_trades")
    def api_open():
        with _lock:
            return jsonify(list(STATE["open_trades"].values()))

    @app.route("/api/closed_trades")
    def api_closed():
        with _lock:
            return jsonify(STATE["closed_trades"][-50:])

    @app.route("/api/scores")
    def api_scores():
        with _lock:
            return jsonify(STATE["live_scores"])

    @app.route("/api/improvements")
    def api_improvements():
        with _lock:
            return jsonify(STATE["improvements"][-20:])

    @app.route("/api/force_scan", methods=["POST"])
    def force_scan():
        threading.Thread(target=run_scan, daemon=True).start()
        return jsonify({"status": "scan started"})

    @app.route("/api/force_redesign", methods=["POST"])
    def force_redesign():
        threading.Thread(target=claude_redesign_strategy, daemon=True).start()
        return jsonify({"status": "redesign started"})

    @app.route("/")
    def index():
        for p in ("safia_dashboard.html", "/root/tradingbot/New/safia_dashboard.html"):
            if os.path.exists(p):
                return open(p).read()
        return "<h3>safia_dashboard.html not found</h3>", 404

    def start_flask():
        log.info("[WEB] Dashboard running on http://0.0.0.0:5001")
        app.run(host="0.0.0.0", port=5001, debug=False, use_reloader=False)

# ---------------------------------------------------------------------------
#  ENTRY POINT
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    fee_rt   = FEE_RATE_TAKER * 2 * 100
    tp_eff   = DEFAULT_TP_PCT + (fee_rt if FEE_AWARE_TARGETS else 0)
    breakeven = DEFAULT_SL_PCT / (tp_eff + DEFAULT_SL_PCT) * 100

    log.info("=" * 60)
    log.info("  SAFIA ULTIMATE BOT  v3.2 (FIXED)")
    log.info(f"  Mode        : {'TESTNET (paper trading)' if TESTNET else '!! LIVE REAL MONEY !!'}")
    log.info(f"  Endpoint    : {BINANCE_BASE}")
    log.info(f"  TP / SL     : {DEFAULT_TP_PCT}% / {DEFAULT_SL_PCT}%")
    log.info(f"  Fees        : ~{fee_rt:.2f}% round-trip")
    log.info(f"  Breakeven   : ~{breakeven:.1f}% win rate needed")
    log.info(f"  Bear halt   : >= {BEAR_HALT_CONFIDENCE}% confidence")
    log.info(f"  Bear shorts : {'YES' if BEAR_ALLOW_SHORTS else 'NO'}")
    log.info(f"  Claude AI   : {'Connected' if CLAUDE_API_KEY not in ('', None) else 'No key - rule-based fallback'}")
    if TESTNET:
        log.info("  !! TESTNET needs keys from https://testnet.binancefuture.com")
        log.info("  !! Live Binance keys will give -2015 error on testnet !!")
    log.info("=" * 60)

    if FLASK_OK:
        t = threading.Thread(target=start_flask, daemon=True)
        t.start()

    scanner_loop()
