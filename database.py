"""SQLite schema init and connection factory."""
import sqlite3
from contextlib import contextmanager
from config import DB_PATH

_SCHEMA = """
-- Raw events from all collectors
CREATE TABLE IF NOT EXISTS raw_events (
    id          TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    ticker      TEXT NOT NULL,
    direction   TEXT NOT NULL,
    amount_usd  REAL,
    actor       TEXT,
    actor_role  TEXT,
    trade_date  TEXT,
    filed_at    TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    metadata    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_re_ticker    ON raw_events(ticker);
CREATE INDEX IF NOT EXISTS idx_re_filed_at  ON raw_events(filed_at);
CREATE INDEX IF NOT EXISTS idx_re_source    ON raw_events(source);

-- Clusters: groups of raw events by ticker + 72hr window
CREATE TABLE IF NOT EXISTS clusters (
    id           TEXT PRIMARY KEY,
    ticker       TEXT NOT NULL,
    event_ids    TEXT NOT NULL,   -- JSON array of raw_event IDs
    window_start TEXT NOT NULL,
    window_end   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    fingerprint  TEXT             -- SHA1 of sorted event IDs; changes when membership changes
);
CREATE INDEX IF NOT EXISTS idx_cl_ticker      ON clusters(ticker);
CREATE INDEX IF NOT EXISTS idx_cl_window_end  ON clusters(window_end);

-- Stage 1 + Stage 2 scores per cluster
CREATE TABLE IF NOT EXISTS scores (
    id                TEXT PRIMARY KEY,
    cluster_id        TEXT NOT NULL REFERENCES clusters(id),
    breakdown         TEXT NOT NULL,    -- JSON ScoreBreakdown
    stage1_score      INTEGER NOT NULL,
    stage2_adjustment INTEGER,
    final_score       INTEGER NOT NULL,
    scored_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sc_cluster_id  ON scores(cluster_id);
CREATE INDEX IF NOT EXISTS idx_sc_final_score ON scores(final_score);

-- Stage 2 AI narratives
CREATE TABLE IF NOT EXISTS narratives (
    id                    TEXT PRIMARY KEY,
    cluster_id            TEXT NOT NULL REFERENCES clusters(id),
    score_id              TEXT NOT NULL REFERENCES scores(id),
    summary               TEXT NOT NULL,
    confidence_adjustment INTEGER NOT NULL,
    catalyst_hint         TEXT,
    raw_response          TEXT,
    created_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_na_cluster_id ON narratives(cluster_id);

-- Record of every push notification sent
CREATE TABLE IF NOT EXISTS alerts_sent (
    id               TEXT PRIMARY KEY,
    cluster_id       TEXT NOT NULL,
    score_id         TEXT NOT NULL,
    final_score      INTEGER NOT NULL,
    ticker           TEXT NOT NULL,
    title            TEXT NOT NULL,
    body             TEXT NOT NULL,
    sent_at          TEXT NOT NULL,
    ntfy_status_code INTEGER
);
CREATE INDEX IF NOT EXISTS idx_al_ticker   ON alerts_sent(ticker);
CREATE INDEX IF NOT EXISTS idx_al_sent_at  ON alerts_sent(sent_at);

-- Manually pinned tickers with boosted score sensitivity
CREATE TABLE IF NOT EXISTS watchlist (
    ticker    TEXT PRIMARY KEY,
    added_at  TEXT NOT NULL,
    note      TEXT
);

-- Runtime-configurable settings (overrides config.py at runtime)
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 13F quarterly holdings per fund, used to detect new/increased positions.
-- ALL significant holdings are stored (not just events) so Phase 4 convergence
-- can query "which funds hold ticker X right now?"
CREATE TABLE IF NOT EXISTS hedge_holdings (
    fund_name        TEXT NOT NULL,
    fund_cik         TEXT NOT NULL,
    ticker           TEXT NOT NULL,
    shares           REAL NOT NULL,
    value_usd        REAL NOT NULL,
    filed_at         TEXT NOT NULL,
    accession_number TEXT NOT NULL,
    PRIMARY KEY (fund_name, ticker, accession_number)
);
CREATE INDEX IF NOT EXISTS idx_hh_fund_ticker ON hedge_holdings(fund_name, ticker);
CREATE INDEX IF NOT EXISTS idx_hh_ticker      ON hedge_holdings(ticker);
"""


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def open_db():
    """Context manager: yields a connection, auto-commits on exit, always closes."""
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    conn = get_connection()
    conn.executescript(_SCHEMA)
    # Migration: add fingerprint column if this is an existing DB without it
    try:
        conn.execute("ALTER TABLE clusters ADD COLUMN fingerprint TEXT")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.commit()
    conn.close()
