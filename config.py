import os
from dotenv import load_dotenv

load_dotenv()

# ── Score thresholds ────────────────────────────────────────────────────────
SCORE_URGENT = 90          # push immediately
SCORE_ALERT = 70           # push within 5 minutes
SCORE_LOG = 50             # log only, no push
SCORE_STAGE2_THRESHOLD = int(os.getenv("SCORE_STAGE2_THRESHOLD", "60"))
SCORE_ALERT_THRESHOLD = int(os.getenv("SCORE_ALERT_THRESHOLD", "70"))

# ── Convergence ─────────────────────────────────────────────────────────────
CONVERGENCE_WINDOW_HOURS = 72  # events within this window cluster together

# ── Time decay ──────────────────────────────────────────────────────────────
# Events N hours apart receive a multiplier: 1.1 at 0hrs → 1.0 at 72hrs
TIME_DECAY_MAX_BOOST = 0.10   # +10% for simultaneous events
TIME_DECAY_WINDOW_HOURS = 72  # window over which boost decays to 0

# ── Stage 1 score factor caps ───────────────────────────────────────────────
SCORE_INSIDER_OVERLAP_MAX = 25   # 2 insiders=15, 3+=25
SCORE_CONGRESS_HEDGE_MAX = 20    # congress + hedge fund within 7 days
SCORE_OPTIONS_SIZE_MAX = 20      # unusual options volume
SCORE_AGAINST_MARKET_MAX = 20    # buying when sector ETF down >3%
SCORE_TRADE_SIZE_MAX = 15        # large $ vs actor's history
SCORE_WATCHLIST_BOOST = 10       # ticker is pinned on watchlist

# ── Contrarian signal threshold ─────────────────────────────────────────────
AGAINST_MARKET_SECTOR_DROP_PCT = 3.0  # sector ETF must be down this % to count

# ── Congress hedge overlap window ───────────────────────────────────────────
CONGRESS_HEDGE_OVERLAP_DAYS = 7

# ── Stage 2 narrator ────────────────────────────────────────────────────────
NARRATOR_MODEL = "claude-opus-4-6"
SCORE_STAGE2_LARGE_TRADE_MIN_USD = 1_000_000  # single trade bypass to Stage 2

# ── Poll intervals (seconds) ────────────────────────────────────────────────
POLL_SEC_FORM4_SECS = 15 * 60       # 15 minutes
POLL_SEC_13F_SECS = 24 * 60 * 60    # daily
POLL_CONGRESS_SECS = 30 * 60        # 30 minutes
POLL_OPTIONS_SECS = 15 * 60         # 15 minutes
POLL_MARKET_BASELINE_SECS = 60 * 60 # hourly
POLL_PIPELINE_SECS = 15 * 60        # convergence + scoring pipeline

# ── Ntfy ────────────────────────────────────────────────────────────────────
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")
NTFY_CHANNEL = os.getenv("NTFY_CHANNEL", "smart-money-default")

# ── API keys ────────────────────────────────────────────────────────────────
QUIVER_QUANT_API_KEY = os.getenv("QUIVER_QUANT_API_KEY", "")
UNUSUAL_WHALES_API_KEY = os.getenv("UNUSUAL_WHALES_API_KEY", "")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

# ── Database ─────────────────────────────────────────────────────────────────
DB_PATH = os.getenv("DB_PATH", "smart_money.db")

# ── Sector ETFs tracked for market baseline ──────────────────────────────────
SECTOR_ETFS = ["SPY", "QQQ", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLRE", "XLB"]
