from __future__ import annotations

import uuid
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def _uid() -> str:
    return str(uuid.uuid4())


# ── Enums ────────────────────────────────────────────────────────────────────

class EventSource(str, Enum):
    SEC_FORM4 = "sec_form4"
    SEC_13F = "sec_13f"
    CONGRESS = "congress"
    OPTIONS = "options"


class TradeDirection(str, Enum):
    BUY = "buy"
    SELL = "sell"
    CALL = "call"   # options bullish
    PUT = "put"     # options bearish
    HOLD = "hold"   # 13F position maintained (no change from prior quarter)


# ── RawEvent ─────────────────────────────────────────────────────────────────

class RawEvent(BaseModel):
    """A single incoming data point from any collector."""
    id: str = Field(default_factory=_uid)
    source: EventSource
    ticker: str                          # uppercase, e.g. "NVDA"
    direction: TradeDirection
    amount_usd: float | None = None      # exact for SEC/options; midpoint for congress ranges
    actor: str | None = None             # person or fund name
    actor_role: str | None = None        # "CEO", "CFO", "Senator (R-TX)", "Hedge Fund", etc.
    trade_date: datetime | None = None   # when the trade actually happened
    filed_at: datetime                   # when it was filed/reported (SEC or Quiver timestamp)
    fetched_at: datetime = Field(default_factory=datetime.utcnow)
    metadata: dict[str, Any] = Field(default_factory=dict)
    # metadata examples:
    #   SEC Form 4: {"shares": 10000, "price_per_share": 142.50, "transaction_code": "P"}
    #   Congress:   {"amount_range": "$15,001-$50,000", "party": "R", "state": "TX"}
    #   13F:        {"shares_held": 500000, "value_usd": 71250000, "pct_change": 12.5}
    #   Options:    {"strike": 150, "expiry": "2024-03-15", "volume": 8500,
    #                "oi": 200, "volume_ratio": 42.5, "premium_usd": 2300000}


# ── Cluster ──────────────────────────────────────────────────────────────────

class Cluster(BaseModel):
    """A group of RawEvents for the same ticker within the 72-hour convergence window."""
    id: str = Field(default_factory=_uid)
    ticker: str
    events: list[RawEvent]
    window_start: datetime
    window_end: datetime
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)

    @property
    def event_count(self) -> int:
        return len(self.events)

    @property
    def sources(self) -> set[EventSource]:
        return {e.source for e in self.events}

    @property
    def total_amount_usd(self) -> float:
        return sum(e.amount_usd for e in self.events if e.amount_usd is not None)


# ── Score ─────────────────────────────────────────────────────────────────────

class ScoreBreakdown(BaseModel):
    """Per-factor breakdown of the Stage 1 mechanical score."""
    insider_overlap: int = 0        # 0–25: multiple insiders on same ticker
    congress_hedge_overlap: int = 0 # 0–20: congress + hedge fund within 7 days
    options_size: int = 0           # 0–20: unusual options volume vs 30-day avg
    against_market: int = 0         # 0–20: buying while sector ETF is down >3%
    trade_size: int = 0             # 0–15: large $ value vs actor's history
    time_decay_multiplier: float = 1.0  # 1.0–1.1: tighter time spread = higher multiplier
    watchlist_boost: int = 0        # 0 or 10: ticker is pinned on watchlist


class Score(BaseModel):
    """Full scoring result for a Cluster."""
    id: str = Field(default_factory=_uid)
    cluster_id: str
    breakdown: ScoreBreakdown
    stage1_score: int               # factor sum × time_decay_multiplier (before watchlist)
    stage2_adjustment: int | None = None  # -15 to +15, filled after Stage 2 narrative runs
    final_score: int                # stage1_score + watchlist_boost + (stage2_adjustment or 0)
    scored_at: datetime = Field(default_factory=datetime.utcnow)


# ── Narrative ─────────────────────────────────────────────────────────────────

class Narrative(BaseModel):
    """Stage 2 AI narrative from Claude API, attached to a 60+ cluster."""
    id: str = Field(default_factory=_uid)
    cluster_id: str
    score_id: str
    summary: str                    # 1–2 sentence story
    confidence_adjustment: int      # -15 to +15 added to final_score
    catalyst_hint: str | None = None  # known upcoming catalyst if identified
    raw_response: str | None = None   # full Claude response for debugging
    created_at: datetime = Field(default_factory=datetime.utcnow)


# ── AlertSent ─────────────────────────────────────────────────────────────────

class AlertSent(BaseModel):
    """Record of a push notification dispatched to Ntfy."""
    id: str = Field(default_factory=_uid)
    cluster_id: str
    score_id: str
    final_score: int
    ticker: str
    title: str
    body: str
    sent_at: datetime = Field(default_factory=datetime.utcnow)
    ntfy_status_code: int | None = None
