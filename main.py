"""Entry point: initialises DB, starts scheduler + (Phase 5) Flask."""
import json
import logging
import logging.handlers
from collections import defaultdict
from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler

import config
from database import init_db, open_db
from engine.models import Cluster

# ── Logging setup ─────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)-28s] %(levelname)-8s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.handlers.RotatingFileHandler(
            "smart_money.log", maxBytes=5_000_000, backupCount=3
        ),
    ],
)
logger = logging.getLogger(__name__)


# ── DB helpers ────────────────────────────────────────────────────────────────

def _save_raw_events(events) -> None:
    if not events:
        return
    with open_db() as conn:
        for e in events:
            conn.execute(
                """INSERT OR IGNORE INTO raw_events
                   (id, source, ticker, direction, amount_usd, actor, actor_role,
                    trade_date, filed_at, fetched_at, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    e.id, e.source.value, e.ticker, e.direction.value,
                    e.amount_usd, e.actor, e.actor_role,
                    e.trade_date.isoformat() if e.trade_date else None,
                    e.filed_at.isoformat(), e.fetched_at.isoformat(),
                    json.dumps(e.metadata),
                ),
            )
    logger.info("Saved %d raw event(s) to DB", len(events))


def _get_watchlist() -> set[str]:
    try:
        with open_db() as conn:
            rows = conn.execute("SELECT ticker FROM watchlist").fetchall()
        return {r[0] for r in rows}
    except Exception:
        return set()


# ── Scheduled jobs ────────────────────────────────────────────────────────────

def run_market_baseline_job() -> None:
    from collectors.market_baseline import refresh
    try:
        refresh()
    except Exception as exc:
        logger.error("Market baseline refresh failed: %s", exc)


def run_congress_trades_job() -> None:
    logger.info("▶ Congress trades job starting")
    from collectors.congress_trades import CongressTradesCollector
    from engine.scorer import score_cluster
    from alerts.notifier import send_alert

    try:
        events = CongressTradesCollector().collect()
    except Exception as exc:
        logger.error("Congress trades collection failed: %s", exc)
        return

    if not events:
        logger.info("No new congress trade events this cycle")
        return

    _save_raw_events(events)

    by_ticker: dict[str, list] = defaultdict(list)
    for e in events:
        by_ticker[e.ticker].append(e)

    watchlist = _get_watchlist()

    for ticker, ticker_events in by_ticker.items():
        cluster = Cluster(
            ticker=ticker,
            events=ticker_events,
            window_start=min(e.filed_at for e in ticker_events),
            window_end=max(e.filed_at for e in ticker_events),
        )
        score = score_cluster(cluster, watchlist=watchlist)
        logger.info(
            "  %s  score=%-3d  stage1=%-3d  watchlist_boost=%d  events=%d",
            ticker, score.final_score, score.stage1_score,
            score.breakdown.watchlist_boost, cluster.event_count,
        )
        if score.final_score >= config.SCORE_ALERT_THRESHOLD:
            send_alert(cluster, score)


def run_sec_13f_job() -> None:
    logger.info("▶ SEC 13F job starting")
    from collectors.sec_edgar import SEC13FCollector
    from engine.scorer import score_cluster
    from alerts.notifier import send_alert

    try:
        events = SEC13FCollector().collect()
    except Exception as exc:
        logger.error("SEC 13F collection failed: %s", exc)
        return

    if not events:
        logger.info("No new 13F events this cycle")
        return

    _save_raw_events(events)

    by_ticker: dict[str, list] = defaultdict(list)
    for e in events:
        by_ticker[e.ticker].append(e)

    watchlist = _get_watchlist()

    for ticker, ticker_events in by_ticker.items():
        cluster = Cluster(
            ticker=ticker,
            events=ticker_events,
            window_start=min(e.filed_at for e in ticker_events),
            window_end=max(e.filed_at for e in ticker_events),
        )
        score = score_cluster(cluster, watchlist=watchlist)
        logger.info(
            "  %s  score=%-3d  stage1=%-3d  watchlist_boost=%d  events=%d",
            ticker, score.final_score, score.stage1_score,
            score.breakdown.watchlist_boost, cluster.event_count,
        )
        if score.final_score >= config.SCORE_ALERT_THRESHOLD:
            send_alert(cluster, score)


def run_options_flow_job() -> None:
    logger.info("▶ Options flow job starting")
    from collectors.options_flow import OptionsFlowCollector
    from engine.scorer import score_cluster
    from alerts.notifier import send_alert

    try:
        events = OptionsFlowCollector().collect()
    except Exception as exc:
        logger.error("Options flow collection failed: %s", exc)
        return

    if not events:
        logger.info("No new options flow events this cycle")
        return

    _save_raw_events(events)

    by_ticker: dict[str, list] = defaultdict(list)
    for e in events:
        by_ticker[e.ticker].append(e)

    watchlist = _get_watchlist()

    for ticker, ticker_events in by_ticker.items():
        cluster = Cluster(
            ticker=ticker,
            events=ticker_events,
            window_start=min(e.filed_at for e in ticker_events),
            window_end=max(e.filed_at for e in ticker_events),
        )
        score = score_cluster(cluster, watchlist=watchlist)
        logger.info(
            "  %s  score=%-3d  stage1=%-3d  watchlist_boost=%d  events=%d",
            ticker, score.final_score, score.stage1_score,
            score.breakdown.watchlist_boost, cluster.event_count,
        )
        if score.final_score >= config.SCORE_ALERT_THRESHOLD:
            send_alert(cluster, score)


def run_sec_form4_job() -> None:
    logger.info("▶ SEC Form 4 job starting")
    from collectors.sec_edgar import SECEdgarCollector
    from engine.scorer import score_cluster
    from alerts.notifier import send_alert

    try:
        events = SECEdgarCollector().collect()
    except Exception as exc:
        logger.error("SEC Form 4 collection failed: %s", exc)
        return

    if not events:
        logger.info("No new Form 4 events this cycle")
        return

    _save_raw_events(events)

    # Group by ticker (simple in-cycle convergence; full convergence added in Phase 4)
    by_ticker: dict[str, list] = defaultdict(list)
    for e in events:
        by_ticker[e.ticker].append(e)

    watchlist = _get_watchlist()

    for ticker, ticker_events in by_ticker.items():
        cluster = Cluster(
            ticker=ticker,
            events=ticker_events,
            window_start=min(e.filed_at for e in ticker_events),
            window_end=max(e.filed_at for e in ticker_events),
        )
        score = score_cluster(cluster, watchlist=watchlist)
        logger.info(
            "  %s  score=%-3d  stage1=%-3d  watchlist_boost=%d  events=%d",
            ticker, score.final_score, score.stage1_score,
            score.breakdown.watchlist_boost, cluster.event_count,
        )
        if score.final_score >= config.SCORE_ALERT_THRESHOLD:
            send_alert(cluster, score)


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    init_db()
    logger.info("Database initialised at %s", config.DB_PATH)

    # Warm up market data before first scoring run
    run_market_baseline_job()

    now_utc = datetime.now(tz=timezone.utc)
    scheduler = BackgroundScheduler(timezone="UTC")

    # Run immediately on start, then repeat on interval
    scheduler.add_job(
        run_sec_13f_job, "interval",
        seconds=config.POLL_SEC_13F_SECS,
        id="sec_13f", next_run_time=now_utc,
    )
    scheduler.add_job(
        run_sec_form4_job, "interval",
        seconds=config.POLL_SEC_FORM4_SECS,
        id="sec_form4", next_run_time=now_utc,
    )
    scheduler.add_job(
        run_congress_trades_job, "interval",
        seconds=config.POLL_CONGRESS_SECS,
        id="congress_trades", next_run_time=now_utc,
    )
    scheduler.add_job(
        run_options_flow_job, "interval",
        seconds=config.POLL_OPTIONS_SECS,
        id="options_flow", next_run_time=now_utc,
    )
    scheduler.add_job(
        run_market_baseline_job, "interval",
        seconds=config.POLL_MARKET_BASELINE_SECS,
        id="market_baseline",
    )

    scheduler.start()
    logger.info(
        "Scheduler running — 13F every %dhr | Form4 every %dmin | "
        "Congress every %dmin | Options every %dmin | Market baseline every %dmin",
        config.POLL_SEC_13F_SECS // 3600,
        config.POLL_SEC_FORM4_SECS // 60,
        config.POLL_CONGRESS_SECS // 60,
        config.POLL_OPTIONS_SECS // 60,
        config.POLL_MARKET_BASELINE_SECS // 60,
    )

    try:
        import time
        while True:
            time.sleep(60)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()
        logger.info("Shutdown complete")


if __name__ == "__main__":
    main()
