"""Quiver Quantitative — Congressional STOCK Act trade disclosures."""
import hashlib
import re
from datetime import datetime

import config
from collectors.base_collector import BaseCollector
from database import open_db
from engine.models import EventSource, RawEvent, TradeDirection

_API_URL = "https://api.quiverquant.com/beta/live/congresstrading"

# Standard STOCK Act disclosure amount ranges → midpoint USD
# Quiver returns these exact strings in the 'Range' field.
_EXACT_MIDPOINTS: dict[str, float] = {
    "$1,001 - $15,000":            8_000,
    "$15,001 - $50,000":          32_500,
    "$50,001 - $100,000":         75_000,
    "$100,001 - $250,000":       175_000,
    "$250,001 - $500,000":       375_000,
    "$500,001 - $1,000,000":     750_000,
    "$1,000,001 - $5,000,000":  3_000_000,
    "$5,000,001 - $25,000,000": 15_000_000,
    "Over $5,000,000":           7_500_000,
}


def _parse_range(s: str) -> float | None:
    """Return midpoint USD for a STOCK Act amount range string."""
    if not s:
        return None
    clean = s.strip()
    if clean in _EXACT_MIDPOINTS:
        return _EXACT_MIDPOINTS[clean]
    # "Over $X,XXX,XXX" → 1.5× the floor
    m = re.match(r"[Oo]ver\s+\$([0-9,]+)", clean)
    if m:
        return float(m.group(1).replace(",", "")) * 1.5
    # "$X - $Y" or "$X–$Y"
    m = re.match(r"\$([0-9,]+)\s*[-–]\s*\$([0-9,]+)", clean)
    if m:
        lo = float(m.group(1).replace(",", ""))
        hi = float(m.group(2).replace(",", ""))
        return (lo + hi) / 2
    return None


def _trade_id(r: dict) -> str:
    """Stable 16-char dedup key derived from the fields that make a disclosure unique."""
    key = "|".join([
        str(r.get("Senator") or r.get("Representative") or r.get("Name", "")),
        str(r.get("Ticker", "")),
        str(r.get("Date", "")),
        str(r.get("Transaction", "")),
        str(r.get("Range", "")),
    ])
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def _direction(txn: str) -> TradeDirection | None:
    t = txn.lower()
    if "purchase" in t or "buy" in t:
        return TradeDirection.BUY
    if "sale" in t or "sell" in t:
        return TradeDirection.SELL
    return None   # exchange, receipt of gift, etc. — skip


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except ValueError:
            continue
    return None


class CongressTradesCollector(BaseCollector):
    name = "congress"
    _rate_limit_delay = 1.0   # polite default for Quiver free tier

    def collect(self) -> list[RawEvent]:
        if not config.QUIVER_QUANT_API_KEY:
            self.logger.warning("QUIVER_QUANT_API_KEY not set — skipping")
            return []

        seen = self._seen_trade_ids()
        resp = self._get(
            _API_URL,
            headers={"Authorization": f"Token {config.QUIVER_QUANT_API_KEY}"},
        )

        events: list[RawEvent] = []
        for record in resp.json():
            tid = _trade_id(record)
            if tid in seen:
                continue
            event = self._build_event(record, tid)
            if event:
                events.append(event)

        self.logger.info("Collected %d new congress trade event(s)", len(events))
        return events

    # ── helpers ─────────────────────────────────────────────────────────────

    def _seen_trade_ids(self) -> set[str]:
        with open_db() as conn:
            rows = conn.execute(
                "SELECT json_extract(metadata, '$.trade_id') "
                "FROM raw_events WHERE source = ?",
                (EventSource.CONGRESS.value,),
            ).fetchall()
        return {r[0] for r in rows if r[0]}

    def _build_event(self, r: dict, trade_id: str) -> RawEvent | None:
        ticker = (r.get("Ticker") or "").strip().upper()
        if not ticker:
            return None

        direction = _direction(r.get("Transaction", ""))
        if direction is None:
            return None

        # Quiver uses "Senator" for both chambers (their field name, not our judgement)
        name = (
            r.get("Senator") or r.get("Representative") or r.get("Name") or "Unknown"
        ).strip()
        party  = (r.get("Party")   or "").strip()
        state  = (r.get("State")   or "").strip()
        chamber = (r.get("Chamber") or "Congress").strip()

        # e.g. "Senate (R-TX)" or "House (D-CA)"
        suffix = f" ({party}-{state})" if (party and state) else (
                 f" ({party})"         if party else
                 f" ({state})"         if state else "")
        actor_role = chamber + suffix

        range_str = (r.get("Range") or "").strip()

        trade_date  = _parse_dt(r.get("Date"))
        report_date = _parse_dt(r.get("ReportDate"))
        filed_at = report_date or trade_date or datetime.utcnow()

        return RawEvent(
            source=EventSource.CONGRESS,
            ticker=ticker,
            direction=direction,
            amount_usd=_parse_range(range_str),
            actor=name,
            actor_role=actor_role,
            trade_date=trade_date,
            filed_at=filed_at,
            metadata={
                "trade_id":     trade_id,
                "party":        party,
                "state":        state,
                "chamber":      chamber,
                "amount_range": range_str,
            },
        )
