"""Groups raw events into 72-hour convergence clusters and persists them to DB."""
import hashlib
import json
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import config
from database import open_db
from engine.models import Cluster, EventSource, RawEvent, TradeDirection

logger = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _utc(dt: datetime) -> datetime:
    """Ensure datetime is UTC-aware."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fingerprint(event_ids: list[str]) -> str:
    """SHA1 of sorted event IDs — changes only when cluster membership changes."""
    blob = "|".join(sorted(event_ids))
    return hashlib.sha1(blob.encode()).hexdigest()


# ── DB loaders ────────────────────────────────────────────────────────────────

def _load_all_recent_events() -> list[RawEvent]:
    """Load all raw_events filed in the last CONVERGENCE_WINDOW_HOURS from DB."""
    cutoff = (
        datetime.now(tz=timezone.utc) - timedelta(hours=config.CONVERGENCE_WINDOW_HOURS)
    ).isoformat()

    with open_db() as conn:
        rows = conn.execute(
            """SELECT id, source, ticker, direction, amount_usd, actor, actor_role,
                      trade_date, filed_at, fetched_at, metadata
               FROM raw_events
               WHERE filed_at >= ?
               ORDER BY filed_at""",
            (cutoff,),
        ).fetchall()

    events: list[RawEvent] = []
    for r in rows:
        try:
            events.append(
                RawEvent(
                    id=r["id"],
                    source=EventSource(r["source"]),
                    ticker=r["ticker"],
                    direction=TradeDirection(r["direction"]),
                    amount_usd=r["amount_usd"],
                    actor=r["actor"],
                    actor_role=r["actor_role"],
                    trade_date=datetime.fromisoformat(r["trade_date"]) if r["trade_date"] else None,
                    filed_at=datetime.fromisoformat(r["filed_at"]),
                    fetched_at=datetime.fromisoformat(r["fetched_at"]),
                    metadata=json.loads(r["metadata"]),
                )
            )
        except Exception as exc:
            logger.warning("Skipping malformed event %s: %s", r["id"], exc)
    return events


# ── Windowing ─────────────────────────────────────────────────────────────────

def _group_into_windows(events: list[RawEvent]) -> list[list[RawEvent]]:
    """
    Greedy 72-hour windowing. Sort by filed_at, anchor window at first event.
    Start a new window when an event exceeds CONVERGENCE_WINDOW_HOURS from window_start.
    """
    if not events:
        return []

    sorted_evts = sorted(events, key=lambda e: _utc(e.filed_at))
    windows: list[list[RawEvent]] = []
    current: list[RawEvent] = [sorted_evts[0]]
    window_start = _utc(sorted_evts[0].filed_at)

    for evt in sorted_evts[1:]:
        delta_hrs = (_utc(evt.filed_at) - window_start).total_seconds() / 3600
        if delta_hrs <= config.CONVERGENCE_WINDOW_HOURS:
            current.append(evt)
        else:
            windows.append(current)
            current = [evt]
            window_start = _utc(evt.filed_at)

    windows.append(current)
    return windows


# ── DB persistence ────────────────────────────────────────────────────────────

def _upsert_cluster(cluster: Cluster, fp: str) -> bool:
    """
    Persist cluster to DB. Returns True if new or updated (needs re-scoring).
    Lookup order:
      1. Same fingerprint → unchanged, skip
      2. Same (ticker, window_start) → cluster grew, update
      3. Neither → insert new cluster
    """
    ws_iso = _utc(cluster.window_start).isoformat()
    we_iso = _utc(cluster.window_end).isoformat()
    now_iso = datetime.now(tz=timezone.utc).isoformat()
    event_ids_json = json.dumps([e.id for e in cluster.events])

    with open_db() as conn:
        # 1. Identical fingerprint → nothing changed
        existing = conn.execute(
            "SELECT id FROM clusters WHERE fingerprint = ?", (fp,)
        ).fetchone()
        if existing:
            cluster.id = existing["id"]
            return False

        # 2. Same window anchor → cluster grew with new events
        parent = conn.execute(
            "SELECT id FROM clusters WHERE ticker = ? AND window_start = ?",
            (cluster.ticker, ws_iso),
        ).fetchone()
        if parent:
            cluster.id = parent["id"]
            conn.execute(
                """UPDATE clusters
                   SET event_ids = ?, window_end = ?, updated_at = ?, fingerprint = ?
                   WHERE id = ?""",
                (event_ids_json, we_iso, now_iso, fp, cluster.id),
            )
            logger.debug(
                "Updated cluster %s for %s (%d events)",
                cluster.id[:8], cluster.ticker, cluster.event_count,
            )
            return True

        # 3. Brand-new cluster
        conn.execute(
            """INSERT INTO clusters
               (id, ticker, event_ids, window_start, window_end,
                created_at, updated_at, fingerprint)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (cluster.id, cluster.ticker, event_ids_json,
             ws_iso, we_iso, now_iso, now_iso, fp),
        )
        logger.debug(
            "New cluster %s for %s (%d events)",
            cluster.id[:8], cluster.ticker, cluster.event_count,
        )
        return True


# ── Public API ────────────────────────────────────────────────────────────────

def build_clusters() -> list[Cluster]:
    """
    Load all events from the past 72 hours, group into per-ticker windows,
    fingerprint each window, and return only new or updated clusters for scoring.
    """
    events = _load_all_recent_events()
    if not events:
        return []

    by_ticker: defaultdict[str, list[RawEvent]] = defaultdict(list)
    for e in events:
        by_ticker[e.ticker].append(e)

    changed: list[Cluster] = []

    for ticker, ticker_events in by_ticker.items():
        for window_events in _group_into_windows(ticker_events):
            fp = fingerprint([e.id for e in window_events])
            cluster = Cluster(
                ticker=ticker,
                events=window_events,
                window_start=_utc(min(e.filed_at for e in window_events)),
                window_end=_utc(max(e.filed_at for e in window_events)),
            )
            if _upsert_cluster(cluster, fp):
                changed.append(cluster)

    logger.info(
        "Convergence: %d ticker(s), %d cluster(s) changed / %d total event(s)",
        len(by_ticker), len(changed), len(events),
    )
    return changed
