"""Stage 1 mechanical scorer. No AI, no external API calls."""
import logging

import config
from engine.models import Cluster, EventSource, Score, ScoreBreakdown, TradeDirection

logger = logging.getLogger(__name__)


def score_cluster(cluster: Cluster, watchlist: set[str] | None = None) -> Score:
    """Score a Cluster across all Stage 1 factors. Returns a Score."""
    bd = ScoreBreakdown(
        insider_overlap=_score_insider_overlap(cluster),
        congress_hedge_overlap=_score_congress_hedge(cluster),
        options_size=_score_options_size(cluster),
        against_market=_score_against_market(cluster),
        trade_size=_score_trade_size(cluster),
        time_decay_multiplier=_time_decay(cluster),
        watchlist_boost=(
            config.SCORE_WATCHLIST_BOOST
            if watchlist and cluster.ticker in watchlist
            else 0
        ),
    )

    factor_sum = (
        bd.insider_overlap
        + bd.congress_hedge_overlap
        + bd.options_size
        + bd.against_market
        + bd.trade_size
    )
    stage1 = min(100, int(factor_sum * bd.time_decay_multiplier))
    final = min(100, stage1 + bd.watchlist_boost)

    score = Score(
        cluster_id=cluster.id,
        breakdown=bd,
        stage1_score=stage1,
        final_score=final,
    )
    logger.debug(
        "%s score=%d (insider=%d chf=%d opt=%d mkt=%d size=%d decay=%.3f wl=%d)",
        cluster.ticker, final,
        bd.insider_overlap, bd.congress_hedge_overlap, bd.options_size,
        bd.against_market, bd.trade_size, bd.time_decay_multiplier, bd.watchlist_boost,
    )
    return score


# ── Factor scorers ────────────────────────────────────────────────────────────

def _score_insider_overlap(cluster: Cluster) -> int:
    """Multiple distinct insiders on the same ticker = stronger signal."""
    actors = {
        e.actor
        for e in cluster.events
        if e.source == EventSource.SEC_FORM4 and e.actor
    }
    if len(actors) >= 3:
        return config.SCORE_INSIDER_OVERLAP_MAX   # 25
    if len(actors) == 2:
        return 15
    return 0


def _score_congress_hedge(cluster: Cluster) -> int:
    """
    Congress trade + hedge fund 13F on same ticker within 7 days.
    Checks both the current cluster and the DB (7-day window > 72hr cluster window).
    """
    has_congress = any(e.source == EventSource.CONGRESS for e in cluster.events)
    has_hedge = any(e.source == EventSource.SEC_13F for e in cluster.events)

    if has_congress and has_hedge:
        return config.SCORE_CONGRESS_HEDGE_MAX

    if not has_congress and not has_hedge:
        return 0

    # DB fallback: look for the complementary source in the past 7 days
    from datetime import datetime, timedelta, timezone
    from database import open_db

    cutoff = (
        datetime.now(tz=timezone.utc)
        - timedelta(days=config.CONGRESS_HEDGE_OVERLAP_DAYS)
    ).isoformat()

    try:
        with open_db() as conn:
            complement = EventSource.SEC_13F.value if has_congress else EventSource.CONGRESS.value
            row = conn.execute(
                "SELECT 1 FROM raw_events WHERE ticker=? AND source=? AND filed_at>=? LIMIT 1",
                (cluster.ticker, complement, cutoff),
            ).fetchone()
        if row:
            return config.SCORE_CONGRESS_HEDGE_MAX
    except Exception as exc:
        logger.debug("congress_hedge DB fallback failed: %s", exc)

    return 0


def _score_options_size(cluster: Cluster) -> int:
    """Unusually large options contract volume vs 30-day average."""
    options = [e for e in cluster.events if e.source == EventSource.OPTIONS]
    if not options:
        return 0
    max_ratio = max(float(e.metadata.get("volume_ratio", 0)) for e in options)
    if max_ratio >= 20:
        return config.SCORE_OPTIONS_SIZE_MAX   # 20
    if max_ratio >= 10:
        return 12
    if max_ratio >= 5:
        return 6
    return 0
    # Phase 3+: returns > 0 once options collector is wired


def _score_against_market(cluster: Cluster) -> int:
    """BUY signal while the broad market is down >3% — contrarian strength."""
    has_buy = any(e.direction == TradeDirection.BUY for e in cluster.events)
    if not has_buy:
        return 0
    try:
        from collectors.market_baseline import is_market_down
        if is_market_down():
            return config.SCORE_AGAINST_MARKET_MAX   # 20
    except Exception as exc:
        logger.debug("market_baseline unavailable: %s", exc)
    return 0


def _score_trade_size(cluster: Cluster) -> int:
    """Large aggregate dollar value. Uses absolute thresholds until actor history exists."""
    total = cluster.total_amount_usd
    if total >= 5_000_000:
        return config.SCORE_TRADE_SIZE_MAX   # 15
    if total >= 1_000_000:
        return 10
    if total >= 500_000:
        return 6
    if total >= 100_000:
        return 3
    return 0


def _time_decay(cluster: Cluster) -> float:
    """Events packed tightly in time score up to 10% higher. Range: 1.0–1.10."""
    if len(cluster.events) < 2:
        return 1.0
    times = sorted(e.filed_at for e in cluster.events)
    spread_hrs = (times[-1] - times[0]).total_seconds() / 3600
    boost = config.TIME_DECAY_MAX_BOOST * max(
        0.0, 1.0 - spread_hrs / config.TIME_DECAY_WINDOW_HOURS
    )
    return round(1.0 + boost, 4)
