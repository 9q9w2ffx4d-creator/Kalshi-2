# Kalshi PGA Golf Trading Bot

A live, continuous trading bot for PGA Tour golf prediction markets on [Kalshi](https://kalshi.com).

## Markets Traded

| Market Type | Description |
|---|---|
| **Outright Winner** | Will [player] win the tournament? |
| **Top 5** | Will [player] finish in the top 5? |
| **Top 10** | Will [player] finish in the top 10? |
| **Top 20** | Will [player] finish in the top 20? |

---

## Architecture

```
main.py                 ← CLI entry point + graceful shutdown
config.py               ← All settings (env vars + CLI overrides)
kalshi_client.py        ← Kalshi REST API v2 (RSA auth, markets, orders, positions)
pga_scraper.py          ← Multi-source golf data aggregator
edge_analyzer.py        ← Probability estimation + edge detection + Kelly sizing
position_manager.py     ← SQLite-backed position tracking, stop-loss, take-profit
trading_engine.py       ← Live trading loop (scan → analyze → trade → monitor)
utils.py                ← Coloured logging + odds conversion helpers
positions.db            ← Created at runtime; persists trades across restarts
```

### Data Sources

| Source | Data | API Key |
|---|---|---|
| **DataGolf** | Win / Top-5 / Top-10 / Top-20 live in-play probabilities | Optional (free tier) |
| **ESPN** | Live leaderboard, scores, positions, holes completed | None required |
| **PGA Tour** | Official stats, Strokes Gained, world ranking | None required |
| **The Odds API** | Consensus bookmaker odds (FanDuel, DraftKings, Pinnacle…) | Optional |

---

## Edge Detection Logic

The bot estimates a player's "true" probability for each outcome by blending three signals:

```
true_prob = 0.55 × DataGolf_prob
          + 0.25 × Bookmaker_consensus_prob
          + 0.20 × Live_position_model_prob
```

Then applies a **live position multiplier** that boosts/discounts probabilities
based on current leaderboard position and holes remaining.

**Trade signal:**
- `true_prob > Kalshi_ask + MIN_EDGE` → **BUY YES**
- `(1 - true_prob) > Kalshi_no_ask + MIN_EDGE` → **BUY NO**

---

## Stop Loss & Take Profit

| Parameter | Default | Meaning |
|---|---|---|
| `STOP_LOSS_PCT` | **30%** | Exit if position loses 30% of entry cost |
| `TAKE_PROFIT_PCT` | **50%** | Exit if position gains 50% of entry cost |

**Example:** Buy YES at 40¢
- Stop-loss triggers at **28¢** (40 × 0.70)
- Take-profit triggers at **60¢** (40 × 1.50)

---

## Position Sizing

Uses **fractional Kelly criterion** (25% Kelly × confidence score):

```
Kelly f* = (b×p − q) / b        where b = profit ratio, p = win prob
Position = bankroll × 0.25 × confidence × f*
```

---

## Setup

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Generate RSA key pair

```bash
openssl genrsa -out kalshi_private_key.pem 2048
openssl rsa -in kalshi_private_key.pem -pubout -out kalshi_public_key.pem
```

Upload `kalshi_public_key.pem` at **Kalshi → Settings → API**.

### 3. Configure environment

```bash
cp .env.example .env
# Edit .env with your credentials
```

Required:
```env
KALSHI_API_KEY=your_api_key_id
KALSHI_PRIVATE_KEY_PATH=./kalshi_private_key.pem
```

Optional (improves edge quality):
```env
ODDS_API_KEY=your_odds_api_key        # https://the-odds-api.com
DATAGOLF_API_KEY=your_datagolf_key   # https://datagolf.com/api-access
```

### 4. Run (dry-run first!)

```bash
# Simulate without placing real orders
python main.py --dry-run

# Live trading with default settings
python main.py

# Custom settings
python main.py \
  --scan-interval 3 \
  --min-edge 0.07 \
  --stop-loss 0.25 \
  --take-profit 0.60 \
  --max-positions 5 \
  --max-exposure 200
```

---

## CLI Options

```
--scan-interval SECS    Seconds between market scans (0–10, default: 5)
--min-edge PCT          Minimum edge fraction (default: 0.05 = 5%)
--stop-loss PCT         Stop-loss from entry (default: 0.30 = 30%)
--take-profit PCT       Take-profit from entry (default: 0.50 = 50%)
--max-positions N       Max simultaneous positions (default: 10)
--max-exposure DOLLARS  Max total $ exposure (default: 500)
--dry-run               Simulate only — no real orders
--demo                  Use Kalshi demo environment
--verbose               Show DEBUG logs
```

---

## Runtime Output

```
======================================================================
  KALSHI PGA GOLF TRADING BOT
======================================================================
  Scan interval : 5.0s
  Min edge      : 5.0%
  Stop loss     : 30.0%
  Take profit   : 50.0%
  Mode          : LIVE
  Environment   : PRODUCTION

  Found 3 edge opportunities:
   1. BUY YES  PGA-24MASTERSWIN-SCHEFFLER  true=28.0%  kalshi=18%  edge=+10.0%  conf=0.85
   2. BUY NO   PGA-24MASTERSWIN-LOWRY      true=8.5%   kalshi=2%   edge=+6.5%   conf=0.72
   3. BUY YES  PGA-24MASTERSTOP10-MORIKAWA true=65.0%  kalshi=55%  edge=+10.0%  conf=0.80

  OPENED BUY YES PGA-24MASTERSWIN-SCHEFFLER x45 @ 18¢  edge=+10.0%

[14:32:07] Scan #1  markets=87  players=156  positions=1  balance=$9999.82

================================================================================
OPEN POSITIONS
================================================================================
  [1] PGA-24MASTERSWIN-SCHEFFLER (YES) x45 @ 18¢  SL=13¢  TP=27¢  curr=21¢  P&L: +$1.35 (+16.7%)
```

---

## Risk Warnings

- Prediction market trading involves substantial risk of loss.
- Past performance of any model does not guarantee future results.
- Start with `--dry-run` to validate the bot's behaviour before using real money.
- Set conservative `--max-exposure` limits when starting out.
- The bot trades continuously — monitor it regularly.

---

## Database

Position data is persisted in `positions.db` (SQLite). The bot resumes tracking
existing positions after a restart. To view historical trades:

```bash
sqlite3 positions.db "SELECT ticker, side, contracts, entry_price_cents, realized_pnl_cents, close_reason FROM positions ORDER BY opened_at DESC LIMIT 20;"
```
