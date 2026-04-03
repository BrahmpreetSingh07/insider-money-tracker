"""Flask dashboard — feed, ticker detail, watchlist, settings."""
import json
import os
from datetime import datetime, timezone

from flask import Flask, flash, redirect, render_template, request, url_for

import config
from database import open_db

app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = "smart-money-local-only"


# ── Template helpers ──────────────────────────────────────────────────────────

@app.template_filter("timeago")
def timeago(dt_str: str) -> str:
    try:
        dt = datetime.fromisoformat(dt_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        secs = int((datetime.now(tz=timezone.utc) - dt).total_seconds())
        if secs < 60:
            return f"{secs}s ago"
        if secs < 3600:
            return f"{secs // 60}m ago"
        if secs < 86400:
            return f"{secs // 3600}h {(secs % 3600) // 60}m ago"
        return f"{secs // 86400}d ago"
    except Exception:
        return dt_str


@app.template_filter("usd")
def usd(value) -> str:
    try:
        v = float(value)
        if v >= 1_000_000:
            return f"${v / 1_000_000:.1f}M"
        if v >= 1_000:
            return f"${v / 1_000:.0f}K"
        return f"${v:,.0f}"
    except (TypeError, ValueError):
        return "—"


@app.template_global()
def score_tier(score: int) -> str:
    if score >= 90:
        return "urgent"
    if score >= 70:
        return "alert"
    if score >= 50:
        return "log"
    return "low"


# ── DB helpers ────────────────────────────────────────────────────────────────

def _get_setting(key: str, default: str) -> str:
    try:
        with open_db() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return row["value"] if row else default
    except Exception:
        return default


def _set_setting(key: str, value: str) -> None:
    with open_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )


def _load_feed_signals(min_score: int = 50, limit: int = 200) -> list[dict]:
    """Return signals scored >= min_score, deduplicated per cluster (latest score)."""
    with open_db() as conn:
        rows = conn.execute(
            """SELECT s.id AS score_id, s.final_score, s.stage1_score,
                      s.stage2_adjustment, s.breakdown, s.scored_at,
                      c.id AS cluster_id, c.ticker, c.event_ids,
                      c.window_start, c.window_end,
                      n.summary AS narrative_summary, n.catalyst_hint
               FROM scores s
               JOIN clusters c ON c.id = s.cluster_id
               LEFT JOIN narratives n ON n.score_id = s.id
               WHERE s.final_score >= ?
               ORDER BY s.scored_at DESC
               LIMIT ?""",
            (min_score, limit),
        ).fetchall()

    seen: set[str] = set()
    signals: list[dict] = []
    for r in rows:
        cid = r["cluster_id"]
        if cid in seen:
            continue
        seen.add(cid)
        event_ids = json.loads(r["event_ids"])
        sources = _sources_for_event_ids(event_ids, conn=None)
        bd = json.loads(r["breakdown"]) if r["breakdown"] else {}
        signals.append(
            dict(
                score_id=r["score_id"],
                final_score=r["final_score"],
                stage1_score=r["stage1_score"],
                stage2_adjustment=r["stage2_adjustment"],
                breakdown=bd,
                scored_at=r["scored_at"],
                cluster_id=cid,
                ticker=r["ticker"],
                event_count=len(event_ids),
                sources=sources,
                window_start=r["window_start"],
                window_end=r["window_end"],
                narrative_summary=r["narrative_summary"],
                catalyst_hint=r["catalyst_hint"],
            )
        )
    return signals


def _sources_for_event_ids(event_ids: list[str], conn=None) -> list[str]:
    """Return distinct sources for the given event IDs."""
    if not event_ids:
        return []
    placeholders = ",".join("?" * len(event_ids))
    with open_db() as c:
        rows = c.execute(
            f"SELECT DISTINCT source FROM raw_events WHERE id IN ({placeholders})",
            event_ids,
        ).fetchall()
    return [r["source"] for r in rows]


def _load_cluster(cluster_id: str) -> dict | None:
    with open_db() as conn:
        c = conn.execute(
            "SELECT * FROM clusters WHERE id = ?", (cluster_id,)
        ).fetchone()
        if not c:
            return None

        event_ids = json.loads(c["event_ids"])
        placeholders = ",".join("?" * len(event_ids))
        events = conn.execute(
            f"""SELECT id, source, ticker, direction, amount_usd, actor, actor_role,
                       trade_date, filed_at, metadata
                FROM raw_events WHERE id IN ({placeholders})
                ORDER BY filed_at""",
            event_ids,
        ).fetchall()

        score = conn.execute(
            """SELECT * FROM scores WHERE cluster_id = ?
               ORDER BY scored_at DESC LIMIT 1""",
            (cluster_id,),
        ).fetchone()

        narrative = conn.execute(
            """SELECT * FROM narratives WHERE cluster_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (cluster_id,),
        ).fetchone()

        alerts = conn.execute(
            """SELECT final_score, sent_at, ntfy_status_code
               FROM alerts_sent WHERE cluster_id = ?
               ORDER BY sent_at DESC""",
            (cluster_id,),
        ).fetchall()

    return dict(
        cluster=dict(c),
        events=[dict(e) for e in events],
        score=dict(score) if score else None,
        narrative=dict(narrative) if narrative else None,
        alerts=[dict(a) for a in alerts],
    )


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def feed():
    min_score = int(_get_setting("score_alert_threshold", str(config.SCORE_LOG)))
    # Always show 50+ on feed regardless of alert threshold
    signals = _load_feed_signals(min_score=max(50, min_score))
    return render_template("feed.html", signals=signals, min_score=min_score)


@app.route("/ticker/<ticker>")
def ticker_view(ticker: str):
    ticker = ticker.upper()
    with open_db() as conn:
        cluster_rows = conn.execute(
            """SELECT c.id AS cluster_id, c.ticker, c.event_ids,
                      c.window_start, c.window_end, c.updated_at,
                      s.final_score, s.stage1_score, s.scored_at
               FROM clusters c
               JOIN scores s ON s.cluster_id = c.id
               WHERE c.ticker = ?
               ORDER BY s.scored_at DESC""",
            (ticker,),
        ).fetchall()

    seen: set[str] = set()
    clusters = []
    for r in cluster_rows:
        cid = r["cluster_id"]
        if cid in seen:
            continue
        seen.add(cid)
        event_ids = json.loads(r["event_ids"])
        clusters.append(
            dict(
                cluster_id=cid,
                ticker=r["ticker"],
                final_score=r["final_score"],
                stage1_score=r["stage1_score"],
                event_count=len(event_ids),
                sources=_sources_for_event_ids(event_ids),
                window_start=r["window_start"],
                scored_at=r["scored_at"],
            )
        )
    return render_template("ticker.html", ticker=ticker, clusters=clusters)


@app.route("/cluster/<cluster_id>")
def cluster_detail(cluster_id: str):
    data = _load_cluster(cluster_id)
    if not data:
        flash(f"Cluster {cluster_id[:8]}… not found.", "error")
        return redirect(url_for("feed"))

    bd = json.loads(data["score"]["breakdown"]) if data["score"] else {}
    return render_template(
        "cluster.html",
        cluster=data["cluster"],
        events=data["events"],
        score=data["score"],
        breakdown=bd,
        narrative=data["narrative"],
        alerts=data["alerts"],
    )


# ── Watchlist ─────────────────────────────────────────────────────────────────

@app.route("/watchlist")
def watchlist():
    with open_db() as conn:
        tickers = conn.execute(
            "SELECT ticker, added_at, note FROM watchlist ORDER BY added_at DESC"
        ).fetchall()
    return render_template("watchlist.html", tickers=[dict(t) for t in tickers])


@app.route("/watchlist/add", methods=["POST"])
def watchlist_add():
    ticker = request.form.get("ticker", "").strip().upper()
    note = request.form.get("note", "").strip()
    if not ticker:
        flash("Ticker cannot be empty.", "error")
        return redirect(url_for("watchlist"))
    now = datetime.now(tz=timezone.utc).isoformat()
    with open_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO watchlist (ticker, added_at, note) VALUES (?, ?, ?)",
            (ticker, now, note or None),
        )
    flash(f"{ticker} added to watchlist.", "success")
    return redirect(url_for("watchlist"))


@app.route("/watchlist/remove/<ticker>", methods=["POST"])
def watchlist_remove(ticker: str):
    with open_db() as conn:
        conn.execute("DELETE FROM watchlist WHERE ticker = ?", (ticker.upper(),))
    flash(f"{ticker.upper()} removed from watchlist.", "success")
    return redirect(url_for("watchlist"))


# ── Settings ──────────────────────────────────────────────────────────────────

@app.route("/settings")
def settings():
    current = {
        "score_alert_threshold": _get_setting(
            "score_alert_threshold", str(config.SCORE_ALERT_THRESHOLD)
        ),
        "score_stage2_threshold": _get_setting(
            "score_stage2_threshold", str(config.SCORE_STAGE2_THRESHOLD)
        ),
        "ntfy_server": _get_setting("ntfy_server", config.NTFY_SERVER),
        "ntfy_channel": _get_setting("ntfy_channel", config.NTFY_CHANNEL),
        "source_sec_form4": _get_setting("source_sec_form4", "on"),
        "source_sec_13f": _get_setting("source_sec_13f", "on"),
        "source_congress": _get_setting("source_congress", "on"),
        "source_options": _get_setting("source_options", "on"),
    }
    return render_template("settings.html", s=current)


@app.route("/settings", methods=["POST"])
def settings_save():
    try:
        alert_t = int(request.form.get("score_alert_threshold", 70))
        stage2_t = int(request.form.get("score_stage2_threshold", 60))
        alert_t = max(0, min(100, alert_t))
        stage2_t = max(0, min(100, stage2_t))
    except ValueError:
        flash("Thresholds must be integers 0–100.", "error")
        return redirect(url_for("settings"))

    _set_setting("score_alert_threshold", str(alert_t))
    _set_setting("score_stage2_threshold", str(stage2_t))
    _set_setting("ntfy_server", request.form.get("ntfy_server", "").strip() or config.NTFY_SERVER)
    _set_setting("ntfy_channel", request.form.get("ntfy_channel", "").strip() or config.NTFY_CHANNEL)

    for src in ("source_sec_form4", "source_sec_13f", "source_congress", "source_options"):
        _set_setting(src, "on" if request.form.get(src) else "off")

    flash("Settings saved.", "success")
    return redirect(url_for("settings"))
