"""Sector ETF daily performance cache using yfinance.

Not a collector — this is a read module used by the scorer.
Call refresh() on startup and then hourly via the scheduler.
"""
import logging
from datetime import date

import yfinance as yf

import config

logger = logging.getLogger(__name__)

# {date_str: {etf_symbol: pct_change_today}}
_cache: dict[str, dict[str, float]] = {}


def refresh() -> dict[str, float]:
    """Fetch today's % change for all configured sector ETFs. Caches per calendar day."""
    today = str(date.today())
    result: dict[str, float] = {}

    for symbol in config.SECTOR_ETFS:
        try:
            hist = yf.Ticker(symbol).history(period="2d")
            if len(hist) >= 2:
                prev = float(hist["Close"].iloc[-2])
                now = float(hist["Close"].iloc[-1])
                result[symbol] = round((now - prev) / prev * 100, 3)
            else:
                result[symbol] = 0.0
        except Exception as exc:
            logger.warning("Could not fetch %s: %s", symbol, exc)
            result[symbol] = 0.0

    _cache[today] = result
    logger.info(
        "Market baseline refreshed: SPY=%.2f%% QQQ=%.2f%%",
        result.get("SPY", 0.0),
        result.get("QQQ", 0.0),
    )
    return result


def get_all() -> dict[str, float]:
    """Return today's cached data, refreshing if not yet fetched today."""
    today = str(date.today())
    if today not in _cache:
        refresh()
    return _cache.get(today, {})


def is_market_down(threshold_pct: float | None = None) -> bool:
    """True if SPY is down >= threshold_pct today (broad market proxy)."""
    pct = config.AGAINST_MARKET_SECTOR_DROP_PCT if threshold_pct is None else threshold_pct
    return get_all().get("SPY", 0.0) <= -pct
