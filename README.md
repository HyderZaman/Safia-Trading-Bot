# 🤖 SAFIA Ultimate Trading Bot

<div align="center">

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![Binance](https://img.shields.io/badge/Binance_Futures_API-F0B90B?style=for-the-badge&logo=binance&logoColor=black)
![Claude AI](https://img.shields.io/badge/Claude_AI-Anthropic-8A2BE2?style=for-the-badge)
![Flask](https://img.shields.io/badge/Flask_Dashboard-000000?style=for-the-badge&logo=flask&logoColor=white)

**AI-powered autonomous crypto trading bot using Claude AI + Binance Futures API**

</div>

---

## 🌟 Features

- **Claude AI Brain** — Market analysis, trade validation, nightly self-improvement
- **Binance Futures** — Live and Testnet, market/TP/SL orders, position reconciliation
- **Real-time Dashboard** — Flask UI with live scores, open trades, P&L, win rate
- **Exchange-side TP & SL** — Positions protected even if bot crashes
- **Fee-Aware Targets** — TP auto-widened by round-trip fees
- **Bear Market Protection** — Halts longs at configurable confidence threshold
- **Self-Learning** — Nightly Claude strategy redesign based on performance

---

## 📊 Strategy

```
Every 60 seconds:
  1. Fetch balance + reconcile positions with exchange
  2. Check open trades (TP/SL/timeout)
  3. Score all coins (0-100): RSI + MACD + Bollinger + momentum + volume
  4. Claude AI validates top candidate → approve/reject
  5. Open LONG if score >= 65 AND Claude approves
  6. Place TP (1.5%) + SL (0.5%) as exchange orders
  Every 4 hours: Full market regime analysis
  Every midnight: Strategy self-redesign
```

**Risk/Reward:** TP=1.5%, SL=0.5% → 3:1 → breakeven win rate ~27%

---

## ⚙️ Setup

```bash
pip install requests flask

# Edit API_CONFIG section in the script:
# TESTNET = True  (start here!)
# BINANCE_API_KEY / BINANCE_API_SECRET  ← testnet.binancefuture.com
# CLAUDE_API_KEY                         ← console.anthropic.com

python3 safia_ultimate_bot_v3_2.py
# Dashboard: http://localhost:5001
```

---

## ⚠️ Risk Warning

Crypto trading carries significant financial risk. Always test on TESTNET first. Never trade more than you can afford to lose.

---

<div align="center">
Made by <a href="https://github.com/HyderZaman">Hyder Zaman</a>
</div>
