"""Entry point: initialises DB, starts scheduler + (Phase 5) Flask."""
import json
import logging
import logging.handlers
from datetime import datetime, timezone

from apscheduler.schedulers.background import BackgroundScheduler

import config
from database import init_db, open_db
from engine.models import Score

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


def _persist_score(score: Score) -> None:
    with open_db() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO scores
               (id, cluster_id, breakdown, stage1_score, stage2_adjustment,
                final_score, scored_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                score.id, score.cluster_id,
                json.dumps(score.breakdown.model_dump()),
                score.stage1_score, score.stage2_adjustment,
                score.final_score,
                score.scored_at.isoformat(),
            ),
        )


def _update_score_final(score: Score) -> None:
    with open_db() as conn:
        conn.execute(
            "UPDATE scores SET stage2_adjustment=?, final_score=? WHERE id=?",
            (score.stage2_adjustment, score.final_score, score.id),
        )


def _get_last_alerted_score(cluster_id: str) -> int:
    """Return the final_score of the most recent alert for this cluster, or -1."""
    with open_db() as conn:
        row = conn.execute(
            "SELECT final_score FROM alerts_sent WHERE cluster_id=? ORDER BY sent_at DESC LIMIT 1",
            (cluster_id,),
        ).fetchone()
    return row["final_score"] if row else -1


def _get_db_setting(key: str, default: int) -> int:
    """Read an integer setting from the DB settings table; fall back to default."""
    try:
        with open_db() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        if row:
            return int(row["value"])
    except Exception:
        pass
    return default


# ── Collector jobs (collect + save only — no scoring) ────────────────────────

def run_market_baseline_job() -> None:
    from collectors.market_baseline import refresh
    try:
        refresh()
    except Exception as exc:
        logger.error("Market baseline refresh failed: %s", exc)


def run_congress_trades_job() -> None:
    logger.info("Congress trades job starting")
    from collectors.congress_trades import CongressTradesCollector
    try:
        events = CongressTradesCollector().collect()
    except Exception as exc:
        logger.error("Congress trades collection failed: %s", exc)
        return
    if events:
        _save_raw_events(events)
    else:
        logger.info("No new congress trade events this cycle")


def run_sec_13f_job() -> None:
    logger.info("SEC 13F job starting")
    from collectors.sec_edgar import SEC13FCollector
    try:
        events = SEC13FCollector().collect()
    except Exception as exc:
        logger.error("SEC 13F collection failed: %s", exc)
        return
    if events:
        _save_raw_events(events)
    else:
        logger.info("No new 13F events this cycle")


def run_options_flow_job() -> None:
    logger.info("Options flow job starting")
    from collectors.options_flow import OptionsFlowCollector
    try:
        events = OptionsFlowCollector().collect()
    except Exception as exc:
        logger.error("Options flow collection failed: %s", exc)
        return
    if events:
        _save_raw_events(events)
    else:
        logger.info("No new options flow events this cycle")


def run_sec_form4_job() -> None:
    logger.info("SEC Form 4 job starting")
    from collectors.sec_edgar import SECEdgarCollector
    try:
        events = SECEdgarCollector().collect()
    except Exception as exc:
        logger.error("SEC Form 4 collection failed: %s", exc)
        return
    if events:
        _save_raw_events(events)
    else:
        logger.info("No new Form 4 events this cycle")


# ── Pipeline job (convergence + scoring + narrative + alerts) ─────────────────

def run_pipeline_job() -> None:
    logger.info("Pipeline job starting")
    from engine.convergence import build_clusters
    from engine.scorer import score_cluster
    from engine.narrator import narrate
    from alerts.notifier import send_alert

    try:
        changed_clusters = build_clusters()
    except Exception as exc:
        logger.error("Convergence failed: %s", exc)
        return

    if not changed_clusters:
        logger.info("Pipeline: no changed clusters this cycle")
        return

    watchlist = _get_watchlist()

    for cluster in changed_clusters:
        score = score_cluster(cluster, watchlist=watchlist)
        _persist_score(score)

        logger.info(
            "  %s  score=%-3d  stage1=%-3d  watchlist_boost=%d  events=%d  sources=%s",
            cluster.ticker, score.final_score, score.stage1_score,
            score.breakdown.watchlist_boost, cluster.event_count,
            ",".join(s.value for s in cluster.sources),
        )

        # Stage 2: narrative for convergence clusters (60+) or large single trades
        narrative = None
        stage2_threshold = _get_db_setting(
            "score_stage2_threshold", config.SCORE_STAGE2_THRESHOLD
        )
        should_narrate = (
            score.stage1_score >= stage2_threshold
            or cluster.total_amount_usd >= config.SCORE_STAGE2_LARGE_TRADE_MIN_USD
        )
        if should_narrate:
            try:
                narrative = narrate(cluster, score)
            except Exception as exc:
                logger.error("Narrator failed for %s: %s", cluster.ticker, exc)

            if narrative:
                score.stage2_adjustment = narrative.confidence_adjustment
                score.final_score = min(100, score.final_score + narrative.confidence_adjustment)
                _update_score_final(score)

        # Alert: send if score crosses threshold and has increased since last alert
        alert_threshold = _get_db_setting(
            "score_alert_threshold", config.SCORE_ALERT_THRESHOLD
        )
        if score.final_score >= alert_threshold:
            last_score = _get_last_alerted_score(cluster.id)
            if score.final_score > last_score:
                narrative_text = narrative.summary if narrative else None
                try:
                    send_alert(cluster, score, narrative_text)
                except Exception as exc:
                    logger.error("Alert failed for %s: %s", cluster.ticker, exc)


# ── Entry point ───────────────────────────────────────────────────────────────

def _start_flask() -> None:
    """Start Flask in a daemon thread so it doesn't block the scheduler."""
    import threading
    from web.app import app as flask_app

    def _run():
        flask_app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=False)

    t = threading.Thread(target=_run, name="flask", daemon=True)
    t.start()
    logger.info("Dashboard started at http://127.0.0.1:5000")


def main() -> None:
    init_db()
    logger.info("Database initialised at %s", config.DB_PATH)

    # Start Flask dashboard
    _start_flask()

    # Warm up market data before first scoring run
    run_market_baseline_job()

    now_utc = datetime.now(tz=timezone.utc)
    scheduler = BackgroundScheduler(timezone="UTC")

    # Collectors — run immediately, then on their own intervals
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

    # Pipeline — runs 60 seconds after start to let first collector cycle finish
    from datetime import timedelta
    scheduler.add_job(
        run_pipeline_job, "interval",
        seconds=config.POLL_PIPELINE_SECS,
        id="pipeline",
        next_run_time=now_utc + timedelta(seconds=60),
    )

    scheduler.start()
    logger.info(
        "Scheduler running — 13F every %dhr | Form4 every %dmin | "
        "Congress every %dmin | Options every %dmin | "
        "Market baseline every %dmin | Pipeline every %dmin",
        config.POLL_SEC_13F_SECS // 3600,
        config.POLL_SEC_FORM4_SECS // 60,
        config.POLL_CONGRESS_SECS // 60,
        config.POLL_OPTIONS_SECS // 60,
        config.POLL_MARKET_BASELINE_SECS // 60,
        config.POLL_PIPELINE_SECS // 60,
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
