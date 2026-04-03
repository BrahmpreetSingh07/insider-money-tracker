"""Unusual Whales — unusual options flow collector (free tier).

API docs: https://unusualwhales.com/api/docs
Free-tier base URL: https://api.unusualwhales.com
Auth: Bearer token from your Unusual Whales account.

The free tier returns recent unusual options activity pre-filtered by UW's own
algorithms, so every record here is already flagged as unusual — our scorer
then grades *how* unusual via the volume_ratio in metadata.
"""
import hashlib
import re
from datetime import datetime

import config
from collectors.base_collector import BaseCollector
from database import open_db
from engine.models import EventSource, RawEvent, TradeDirection

# ── endpoint ─────────────────────────────────────────────────────────────────
# Verify this against your UW account's API docs — endpoint names occasionally
# change between free/paid tiers. Common alternatives:
#   /api/option-trades/unusual  •  /api/option-trades/recent-flows
_FLOW_URL = "https://api.unusualwhales.com/api/option-trades/flow"

# How many records to request per poll. UW free tier is typically capped here.
_PAGE_SIZE = 500


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    # Strip timezone suffix — store as naive UTC
    raw = str(s).strip()
    raw = re.sub(r"Z$|[+-]\d{2}:\d{2}$", "", raw).strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def _coerce_float(v) -> float | None:
    try:
        return float(v) if v is not None else None
    except (ValueError, TypeError):
        return None


def _flow_id(r: dict) -> str:
    """16-char dedup key: same contract + same calendar day = same ID."""
    date_part = str(r.get("date") or r.get("created_at") or "")[:10]
    key = "|".join([
        str(r.get("ticker") or r.get("symbol", "")),
        str(r.get("expiry") or r.get("expiration_date") or r.get("expiration", "")),
        str(r.get("strike_price") or r.get("strike", "")),
        str(r.get("type") or r.get("contract_type", "")),
        date_part,
    ])
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def _volume_ratio(volume, open_interest) -> float:
    """volume / open_interest — how many times over the normal OI this traded.

    UW only returns already-unusual flow, so if OI is missing we use a
    conservative floor of 10.0 rather than 0 (would mistakenly suppress scoring).
    """
    v = _coerce_float(volume) or 0.0
    oi = _coerce_float(open_interest) or 0.0
    if oi > 0:
        return round(v / oi, 2)
    return 10.0  # unknown OI but UW-flagged → treat as moderately unusual


class OptionsFlowCollector(BaseCollector):
    name = "options"
    _rate_limit_delay = 1.0   # Unusual Whales free tier: be conservative

    def collect(self) -> list[RawEvent]:
        if not config.UNUSUAL_WHALES_API_KEY:
            self.logger.warning("UNUSUAL_WHALES_API_KEY not set — skipping")
            return []

        seen = self._seen_flow_ids()
        resp = self._get(
            _FLOW_URL,
            params={"limit": _PAGE_SIZE},
            headers={"Authorization": f"Bearer {config.UNUSUAL_WHALES_API_KEY}"},
        )

        raw = resp.json()
        records = raw.get("data", raw) if isinstance(raw, dict) else raw

        events: list[RawEvent] = []
        for r in records:
            fid = _flow_id(r)
            if fid in seen:
                continue
            event = self._build_event(r, fid)
            if event:
                events.append(event)

        self.logger.info("Collected %d new options flow event(s)", len(events))
        return events

    # ── helpers ─────────────────────────────────────────────────────────────

    def _seen_flow_ids(self) -> set[str]:
        with open_db() as conn:
            rows = conn.execute(
                "SELECT json_extract(metadata, '$.flow_id') "
                "FROM raw_events WHERE source = ?",
                (EventSource.OPTIONS.value,),
            ).fetchall()
        return {r[0] for r in rows if r[0]}

    def _build_event(self, r: dict, flow_id: str) -> RawEvent | None:
        ticker = (r.get("ticker") or r.get("symbol") or "").strip().upper()
        if not ticker:
            return None

        # Normalise call/put — UW may return "C"/"P" or "call"/"put"
        raw_type = str(r.get("type") or r.get("contract_type") or "").strip().lower()
        if raw_type in ("c", "call"):
            contract_type = "call"
            direction = TradeDirection.CALL
        elif raw_type in ("p", "put"):
            contract_type = "put"
            direction = TradeDirection.PUT
        else:
            self.logger.debug("Unknown contract type %r for %s — skipping", raw_type, ticker)
            return None

        # Premium is the total dollar value of the flow (what was spent on these contracts)
        premium = (
            r.get("premium")
            or r.get("total_premium")
            or r.get("cost_basis")
            or r.get("ask_side_prem")     # UW alternative field
        )
        amount_usd = _coerce_float(premium)

        volume = r.get("volume")
        oi = r.get("open_interest") or r.get("oi")
        strike = r.get("strike_price") or r.get("strike")
        expiry = r.get("expiry") or r.get("expiration_date") or r.get("expiration")
        iv = r.get("iv") or r.get("implied_volatility")
        sentiment = (r.get("sentiment") or "").lower()

        vol_ratio = _volume_ratio(volume, oi)

        filed_at = (
            _parse_dt(r.get("created_at"))
            or _parse_dt(r.get("timestamp"))
            or _parse_dt(r.get("date"))
            or datetime.utcnow()
        )

        return RawEvent(
            source=EventSource.OPTIONS,
            ticker=ticker,
            direction=direction,
            amount_usd=amount_usd,
            actor=None,          # options flow is anonymous
            actor_role="Options Flow",
            filed_at=filed_at,
            metadata={
                "flow_id":       flow_id,
                "contract_type": contract_type,
                "strike":        _coerce_float(strike),
                "expiry":        str(expiry) if expiry else None,
                "volume":        _coerce_float(volume),
                "open_interest": _coerce_float(oi),
                "volume_ratio":  vol_ratio,  # ← read by scorer._score_options_size()
                "premium_usd":   amount_usd,
                "iv":            _coerce_float(iv),
                "sentiment":     sentiment,
            },
        )
