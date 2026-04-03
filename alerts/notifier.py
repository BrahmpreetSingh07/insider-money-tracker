"""Push notification sender via Ntfy.sh."""
import logging

import requests

import config
from database import open_db
from engine.models import AlertSent, Cluster, Score

logger = logging.getLogger(__name__)


def send_alert(
    cluster: Cluster,
    score: Score,
    narrative_text: str | None = None,
) -> AlertSent:
    """Build notification, POST to Ntfy, persist record. Always returns AlertSent."""
    title, body = _build_message(cluster, score, narrative_text)

    url = f"{config.NTFY_SERVER.rstrip('/')}/{config.NTFY_CHANNEL}"
    priority = "urgent" if score.final_score >= config.SCORE_URGENT else "high"

    status_code: int | None = None
    try:
        resp = requests.post(
            url,
            data=body.encode("utf-8"),
            headers={
                "Title": title,
                "Priority": priority,
                "Tags": f"chart_with_upwards_trend,{cluster.ticker.lower()}",
            },
            timeout=10,
        )
        status_code = resp.status_code
        if resp.ok:
            logger.info(
                "Alert sent: %s (score=%d, ntfy=%d)", cluster.ticker, score.final_score, status_code
            )
        else:
            logger.warning("Ntfy returned %d for %s", status_code, cluster.ticker)
    except Exception as exc:
        logger.error("Failed to send alert for %s: %s", cluster.ticker, exc)

    alert = AlertSent(
        cluster_id=cluster.id,
        score_id=score.id,
        final_score=score.final_score,
        ticker=cluster.ticker,
        title=title,
        body=body,
        ntfy_status_code=status_code,
    )
    _save_alert(alert)
    return alert


# ── helpers ──────────────────────────────────────────────────────────────────

def _build_message(
    cluster: Cluster, score: Score, narrative_text: str | None
) -> tuple[str, str]:
    tier = "URGENT" if score.final_score >= config.SCORE_URGENT else "ALERT"
    title = f"[SCORE: {score.final_score}] {cluster.ticker} — Smart Money {tier}"

    # e.g. "sec_form4 buy"
    source_labels = {
        "sec_form4": "Insider buy",
        "sec_13f": "Hedge fund",
        "congress": "Congress",
        "options": "Options flow",
    }
    parts = []
    seen_sources: set[str] = set()
    for e in cluster.events:
        if e.source.value not in seen_sources:
            parts.append(source_labels.get(e.source.value, e.source.value))
            seen_sources.add(e.source.value)

    total_usd = cluster.total_amount_usd
    usd_str = f"${total_usd:,.0f}" if total_usd else "undisclosed $"

    if cluster.event_count > 1:
        times = sorted(e.filed_at for e in cluster.events)
        hours = (times[-1] - times[0]).total_seconds() / 3600
        time_str = f"{cluster.event_count} signals in {hours:.0f}hrs"
    else:
        time_str = "1 signal"

    body = f"{', '.join(parts)}. {usd_str}. {time_str}."
    if narrative_text:
        body += f"\nNarrative: {narrative_text}"

    return title, body


def _save_alert(alert: AlertSent) -> None:
    with open_db() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO alerts_sent
               (id, cluster_id, score_id, final_score, ticker, title, body, sent_at, ntfy_status_code)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                alert.id, alert.cluster_id, alert.score_id, alert.final_score,
                alert.ticker, alert.title, alert.body,
                alert.sent_at.isoformat(), alert.ntfy_status_code,
            ),
        )
