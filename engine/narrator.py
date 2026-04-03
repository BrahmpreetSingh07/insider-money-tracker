"""Stage 2 narrative layer — sends 60+ clusters to Claude API for AI analysis."""
import json
import logging
from datetime import datetime, timezone

import anthropic

import config
from database import open_db
from engine.models import Cluster, Narrative, Score

logger = logging.getLogger(__name__)

_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
    return _client


# ── Prompt builders ───────────────────────────────────────────────────────────

def _build_mode_a_prompt(cluster: Cluster, score: Score) -> str:
    """Multi-source convergence: what story do these signals tell together?"""
    events_lines = []
    for e in cluster.events:
        amt = f"${e.amount_usd:,.0f}" if e.amount_usd else "undisclosed"
        events_lines.append(
            f"  - [{e.source.value}] {e.actor or 'Unknown'}"
            f" ({e.actor_role or 'Unknown role'}): {e.direction.value.upper()}"
            f" {cluster.ticker} | {amt}"
            f" | filed {e.filed_at.strftime('%Y-%m-%d %H:%M UTC')}"
        )

    window_hrs = (cluster.window_end - cluster.window_start).total_seconds() / 3600
    sources = ", ".join(s.value for s in cluster.sources)

    return f"""You are analysing smart money convergence signals for US stock {cluster.ticker}.

CLUSTER DATA:
Ticker: {cluster.ticker}
Stage 1 Score: {score.stage1_score}/100
Sources: {sources}
Time window: {window_hrs:.1f} hours
Total value: ${cluster.total_amount_usd:,.0f}

Events:
{chr(10).join(events_lines)}

TASK:
1. What narrative connects these signals? Is there a coherent story for why insiders/institutions are positioning in {cluster.ticker} right now?
2. How confident are you this represents coordinated informed positioning (vs. coincidence or noise)?
3. Is there a known upcoming catalyst (earnings, FDA ruling, Fed decision, M&A rumour, regulatory change, sector rotation) that fits this timeline?

Respond with valid JSON only — no prose, no markdown fences:
{{
  "summary": "<1-2 sentence narrative describing what these signals suggest>",
  "confidence_adjustment": <integer -15 to +15; positive = high conviction coordinated move, negative = likely noise/coincidence>,
  "catalyst_hint": "<specific upcoming catalyst if identified, otherwise null>"
}}"""


def _build_mode_b_prompt(cluster: Cluster, score: Score) -> str:
    """Single large trade: assess insider trading probability."""
    e = cluster.events[0]
    amt = f"${e.amount_usd:,.0f}" if e.amount_usd else "undisclosed"

    return f"""You are assessing a large single-actor trade in US stock {cluster.ticker} for potential insider trading signals.

TRADE DATA:
Ticker: {cluster.ticker}
Actor: {e.actor or 'Unknown'} ({e.actor_role or 'Unknown role'})
Direction: {e.direction.value.upper()}
Amount: {amt}
Filed: {e.filed_at.strftime('%Y-%m-%d %H:%M UTC')}
Trade date: {e.trade_date.strftime('%Y-%m-%d') if e.trade_date else 'Unknown'}
Source: {e.source.value}
Additional metadata: {json.dumps(e.metadata, default=str)}

Stage 1 Score: {score.stage1_score}/100

TASK:
1. Given the actor's role and trade size, does this look like a routine/scheduled trade (10b5-1 plan, compensation vesting, diversification) or unusual discretionary positioning?
2. Is there a publicly known reason for this trade, or does the size/timing suggest potential access to material non-public information?
3. What is the probability this represents informed trading?

Respond with valid JSON only — no prose, no markdown fences:
{{
  "summary": "<1-2 sentence assessment of this trade and its insider-trading significance>",
  "confidence_adjustment": <integer -15 to +15; positive = likely informed/unusual, negative = routine/explainable>,
  "catalyst_hint": "<upcoming event that might explain this positioning, otherwise null>"
}}"""


# ── Claude API call ───────────────────────────────────────────────────────────

def _call_claude(prompt: str) -> str:
    """Stream a Claude response with adaptive thinking. Returns the text content."""
    client = _get_client()

    with client.messages.stream(
        model=config.NARRATOR_MODEL,
        max_tokens=2048,
        thinking={"type": "adaptive"},
        messages=[{"role": "user", "content": prompt}],
    ) as stream:
        message = stream.get_final_message()

    # Extract text blocks only (skip thinking blocks)
    text_parts = [
        block.text for block in message.content if hasattr(block, "text")
    ]
    return "".join(text_parts).strip()


def _parse_response(raw: str) -> dict:
    """Parse JSON from Claude response, stripping markdown fences if present."""
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        # drop first line (```json or ```) and last line (```)
        inner = lines[1:] if lines[-1].strip() == "```" else lines[1:]
        text = "\n".join(ln for ln in inner if ln.strip() != "```")
    return json.loads(text)


# ── DB persistence ────────────────────────────────────────────────────────────

def _save_narrative(narrative: Narrative) -> None:
    with open_db() as conn:
        conn.execute(
            """INSERT OR REPLACE INTO narratives
               (id, cluster_id, score_id, summary, confidence_adjustment,
                catalyst_hint, raw_response, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                narrative.id, narrative.cluster_id, narrative.score_id,
                narrative.summary, narrative.confidence_adjustment,
                narrative.catalyst_hint, narrative.raw_response,
                narrative.created_at.isoformat(),
            ),
        )


# ── Public API ────────────────────────────────────────────────────────────────

def narrate(cluster: Cluster, score: Score) -> Narrative | None:
    """
    Run Stage 2 narrative analysis.
    Mode A: multi-source convergence (stage1_score >= SCORE_STAGE2_THRESHOLD)
    Mode B: single large trade (amount >= SCORE_STAGE2_LARGE_TRADE_MIN_USD)
    Returns None if API key is absent or call fails.
    """
    if not config.ANTHROPIC_API_KEY:
        logger.debug("ANTHROPIC_API_KEY not set — Stage 2 skipped")
        return None

    is_large_single = (
        cluster.event_count == 1
        and cluster.total_amount_usd >= config.SCORE_STAGE2_LARGE_TRADE_MIN_USD
    )

    if is_large_single:
        prompt = _build_mode_b_prompt(cluster, score)
        mode_label = "B (large single trade)"
    else:
        prompt = _build_mode_a_prompt(cluster, score)
        mode_label = "A (convergence)"

    logger.info(
        "Stage 2 Mode %s: %s (stage1=%d)", mode_label, cluster.ticker, score.stage1_score
    )

    try:
        raw = _call_claude(prompt)
    except Exception as exc:
        logger.error("Claude API error for %s: %s", cluster.ticker, exc)
        return None

    try:
        parsed = _parse_response(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        logger.error(
            "Failed to parse Claude response for %s: %s\nRaw: %.300s",
            cluster.ticker, exc, raw,
        )
        return None

    adj = max(-15, min(15, int(parsed.get("confidence_adjustment", 0))))

    narrative = Narrative(
        cluster_id=cluster.id,
        score_id=score.id,
        summary=parsed.get("summary", "No summary provided."),
        confidence_adjustment=adj,
        catalyst_hint=parsed.get("catalyst_hint") or None,
        raw_response=raw,
    )

    _save_narrative(narrative)
    logger.info("  Narrative adj=%+d: %s", adj, narrative.summary[:100])
    return narrative
