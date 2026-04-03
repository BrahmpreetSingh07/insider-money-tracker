# Smart Money Tracker (Stocks) — Project Requirements

## What we are building
A personal alert system that monitors what the world's top stock market investors, corporate insiders, and congress members are doing — and notifies me on my phone only when multiple signals converge on the same ticker, indicating a high-probability move.

**Scope: US stocks only.** Crypto will be a separate project built later.

The core insight: a single insider buying stock is noise. A congress member + a hedge fund + unusual options activity all pointing at the same ticker within 48–72 hours is a signal worth acting on.

---

## Core philosophy
- **Signal quality over quantity.** I do NOT want to be spammed. Only alert me when convergence is strong.
- **Speed matters.** Fetch data as fast as each source legally allows.
- **Start free, scale later.** Use free-tier APIs at launch. Build so paid APIs can be swapped in later.
- **Personal use first.** Built for me. Keep it simple, not enterprise-grade.
- **Narrative over taxonomy.** Don't just match tickers — use AI to detect what story the signals tell together.

---

## Data sources (all free)

### 1. SEC EDGAR (free, official)
- **Form 4**: corporate insider trades — CEOs, CFOs, board members buying/selling their own stock
- **13F filings**: hedge fund quarterly holdings (Berkshire, Bridgewater, etc.)
- Poll every 15 minutes for new Form 4 filings
- Poll 13F filings daily (they update quarterly but check for amendments)
- API base: `https://efts.sec.gov/LATEST/search-index`

### 2. Quiver Quantitative (free tier)
- Congressional trades under the STOCK Act
- API: `https://api.quiverquant.com/beta/live/congresstrading`
- Poll every 30 minutes

### 3. Unusual Whales (free tier)
- Large unusual options activity — big bets that something will move
- Focus on: contracts with >10x normal volume, deep OTM calls/puts, large dollar size
- This is our "contrarian signal" — someone making an outsized bet against current narrative

### 4. Market baseline (free)
- SPY, QQQ, and major sector ETF daily performance (XLK, XLF, XLE, XLV, etc.)
- Source: Yahoo Finance via `yfinance` Python library (free, no API key needed)
- Used to detect contrarian moves — insider buying into a sector that's down 3%+ is significant

---

## The two-stage scoring engine

### Stage 1 — Fast mechanical scorer (runs every poll cycle)
Scores every incoming event cluster 0–100 using pure pattern matching. Fast, no AI involved.

| Factor | Max points | Notes |
|--------|-----------|-------|
| Multiple insiders, same ticker | 25 | 2 insiders = 15pts, 3+ = 25pts |
| Congress + hedge fund overlap | 20 | Same ticker within 7 days |
| Unusual options size | 20 | Contract volume vs 30-day avg |
| Against-market direction | 20 | Buying when sector ETF down >3% that day |
| Trade size significance | 15 | Large $ value relative to insider's history |

**Convergence window**: Events on the same ticker within **72 hours** count as converging.

**Time decay bonus**: Two events 4 hours apart score 10% higher than two events 60 hours apart. Closeness in time amplifies the signal.

**Stage 1 threshold**: Clusters scoring 60+ proceed to Stage 2. Below 60 = logged only.

---

### Stage 2 — Narrative layer (AI, runs only on 60+ clusters)
When Stage 1 produces a cluster scoring 60+, send it to Claude API and ask:
- What narrative do these signals share?
- How confident are you this represents coordinated informed positioning?
- Is there a known upcoming catalyst (earnings, Fed meeting, regulatory decision) that fits?

Claude returns:
- A narrative summary (1–2 sentences)
- A confidence adjustment (+/- 0 to 15 points on top of Stage 1 score)
- A catalyst hint if one is identifiable

**Final score = Stage 1 score + Stage 2 adjustment**

### Final score thresholds
- **90–100**: URGENT — push notification immediately
- **70–89**: ALERT — push notification within 5 minutes
- **50–69**: LOG ONLY — visible in dashboard, no push notification
- **Below 50**: Discard silently

---

## Push notifications

Use **Ntfy.sh** (free, open source).
- Simple HTTP POST — no account needed for basic use
- Install Ntfy app on phone and subscribe to your personal channel
- Notification format:
  ```
  Title: [SCORE: 91] NVDA — Smart Money Convergence
  Body: Congress buy + hedge fund 13F + unusual calls. $2.3M bet. 3 signals in 31hrs.
  Narrative: Institutional positioning ahead of possible semiconductor export rule change.
  ```

---

## Web dashboard

Python + Flask. Runs locally at `http://localhost:5000`

Pages:
1. **Feed** — all signals scored 50+, newest first, color-coded by score tier
2. **Ticker detail** — click any ticker to see every contributing event, Stage 1 breakdown, Stage 2 narrative
3. **Watchlist** — manually pin tickers with boosted sensitivity (+10 to score)
4. **Settings** — adjust score threshold, toggle data sources on/off, set notification channel

No login. Local use only.

---

## Tech stack

- **Language**: Python 3.11+
- **Scheduler**: APScheduler
- **Database**: SQLite
- **Web framework**: Flask + Jinja2
- **Push notifications**: Ntfy.sh via `requests`
- **HTTP client**: `httpx` (async) for collectors
- **Market data**: `yfinance` for sector ETF baseline
- **Data models**: `pydantic`
- **AI narrative layer**: Anthropic Python SDK (`anthropic`) — Claude API
- **Config**: `python-dotenv`

---

## Project structure

```
smart-money-tracker/
├── CLAUDE.md                   # This file — always read first
├── .env                        # API keys — never commit
├── .env.example                # Key names with blank values
├── requirements.txt
├── main.py                     # Entry point: starts scheduler + Flask
├── config.py                   # Thresholds, poll intervals, settings
│
├── collectors/
│   ├── base_collector.py       # Base class: retry logic, rate limiting, logging
│   ├── sec_edgar.py            # Form 4 + 13F filings
│   ├── congress_trades.py      # Quiver Quant congressional trades
│   ├── options_flow.py         # Unusual Whales options activity
│   └── market_baseline.py      # yfinance sector ETF daily performance
│
├── engine/
│   ├── models.py               # Pydantic: RawEvent, Signal, Cluster, Score, Narrative
│   ├── convergence.py          # Groups RawEvents by ticker + 72hr window into Clusters
│   ├── scorer.py               # Stage 1: mechanical scoring of Clusters
│   └── narrator.py             # Stage 2: sends 60+ Clusters to Claude API for narrative
│
├── alerts/
│   └── notifier.py             # Ntfy.sh sender
│
├── web/
│   ├── app.py
│   ├── templates/
│   │   ├── base.html
│   │   ├── feed.html
│   │   ├── ticker.html
│   │   ├── watchlist.html
│   │   └── settings.html
│   └── static/
│       └── style.css
│
└── tests/
    ├── test_scorer.py          # Unit tests with mock cluster data
    ├── test_convergence.py
    └── test_narrator.py        # Uses mock Claude API responses
```

---

## Build order

### Phase 1 — Foundation
1. Project structure, `requirements.txt`, `.env.example`
2. `models.py` — all Pydantic models
3. SQLite schema — tables: `raw_events`, `clusters`, `scores`, `narratives`, `alerts_sent`
4. `config.py` — all thresholds and intervals in one place

### Phase 2 — First collector + end-to-end test
5. `base_collector.py` — retry, backoff, logging
6. `sec_edgar.py` — Form 4 only first
7. `market_baseline.py` — sector ETF fetcher (needed for contrarian scoring)
8. `scorer.py` — Stage 1 mechanical scoring (single-source for now)
9. `notifier.py` — Ntfy.sh sender
10. Wire it: Form 4 detected → scored → notification sent. Verify on phone.

### Phase 3 — Remaining collectors
11. `congress_trades.py`
12. `options_flow.py`
13. Add 13F support to `sec_edgar.py`

### Phase 4 — Convergence + narrative
14. `convergence.py` — group events by ticker + 72hr window, apply time decay
15. Upgrade `scorer.py` to score full multi-source Clusters
16. `narrator.py` — Stage 2 Claude API narrative layer
17. Tune thresholds against real data

### Phase 5 — Dashboard
18. Flask feed page
19. Ticker detail page
20. Watchlist + settings pages

---

## Key engineering constraints

- Never hardcode API keys — always `.env`
- All collectors must handle rate limits gracefully (exponential backoff, never crash the service)
- Log every event, score, and decision to file — must be able to debug why a signal fired or didn't
- Stage 2 (Claude API) must be optional — the system works without it, just no narrative text
- Scorer must be fully unit-testable with mock data — no live API calls in tests
- SQLite only — no external database server required

---

## .env keys needed

```
QUIVER_QUANT_API_KEY=
ANTHROPIC_API_KEY=
NTFY_CHANNEL=your-personal-channel-name
NTFY_SERVER=https://ntfy.sh
SCORE_ALERT_THRESHOLD=70
SCORE_STAGE2_THRESHOLD=60
```

SEC EDGAR and yfinance require no API key.

---

## Future — separate crypto project (do not build here)
- Crypto whale wallet tracking (Etherscan, Whale Alert)
- On-chain options/futures positioning
- Crypto-native narrative detection
- Lessons from this stock tracker will directly inform that design