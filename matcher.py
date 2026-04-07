"""Market matcher.

Two-stage matching:
  1. Cheap candidate generation by token overlap (Jaccard) — soccer team names
     are distinctive enough that this works well without embeddings.
  2. LLM verification with Claude — asks for a structured JSON judgment about
     economic equivalence (same teams, kickoff, resolution source, tiebreakers).

Confirmed pairs are cached in `market_matches` so we only pay for the LLM call
once per pairing.
"""
from __future__ import annotations

import json
import os
import re
from typing import Iterable

from anthropic import Anthropic
from dotenv import load_dotenv

from app.db import Market, MarketMatch, get_session

load_dotenv()

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
MIN_CONFIDENCE = float(os.getenv("MIN_MATCH_CONFIDENCE", "0.85"))

TOP_K_CANDIDATES = 5

# Stop words to drop before token comparison.
_STOPWORDS = {
    "will", "the", "a", "an", "be", "to", "in", "on", "at", "of", "for",
    "vs", "v", "versus", "win", "match", "game", "by", "and", "or",
}

_client: Anthropic | None = None


def _anthropic() -> Anthropic:
    global _client
    if _client is None:
        if not ANTHROPIC_API_KEY:
            raise RuntimeError("ANTHROPIC_API_KEY not set")
        _client = Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


def _tokens(text: str) -> set[str]:
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower())
    return {t for t in cleaned.split() if t and t not in _STOPWORDS and len(t) > 1}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _candidates(poly: Market, kalshi_markets: list[Market]) -> list[tuple[Market, float]]:
    poly_tokens = _tokens(poly.question + " " + (poly.description or ""))
    scored = []
    for k in kalshi_markets:
        k_tokens = _tokens(k.question + " " + (k.description or ""))
        score = _jaccard(poly_tokens, k_tokens)
        if score > 0:
            scored.append((k, score))
    scored.sort(key=lambda x: -x[1])
    return scored[:TOP_K_CANDIDATES]


_PROMPT_TEMPLATE = """\
You are auditing whether two prediction-market questions are economically \
equivalent — meaning a YES on one is functionally identical to a YES on the \
other. Be strict. When in doubt, say no.

Compare carefully:
- The teams involved (must be the same two teams)
- The competition / league
- The kickoff date and time
- What "YES" actually resolves on (full-time result? including extra time? \
penalties? aggregate over two legs?)
- Edge cases: abandoned matches, postponements, walkovers

POLYMARKET MARKET
question:    {poly_q}
description: {poly_d}
kickoff:     {poly_t}

KALSHI MARKET
question:    {kalshi_q}
description: {kalshi_d}
kickoff:     {kalshi_t}

Respond with ONLY a JSON object, no prose, no markdown fences:
{{
  "equivalent": true | false,
  "confidence": 0.0 to 1.0,
  "reasoning": "one or two sentences explaining the call, especially any \
resolution-criteria mismatch"
}}
"""


def _verify_with_claude(poly: Market, kalshi: Market) -> dict:
    prompt = _PROMPT_TEMPLATE.format(
        poly_q=poly.question,
        poly_d=(poly.description or "")[:800],
        poly_t=poly.kickoff_time.isoformat() if poly.kickoff_time else "unknown",
        kalshi_q=kalshi.question,
        kalshi_d=(kalshi.description or "")[:800],
        kalshi_t=kalshi.kickoff_time.isoformat() if kalshi.kickoff_time else "unknown",
    )

    msg = _anthropic().messages.create(
        model=ANTHROPIC_MODEL,
        max_tokens=400,
        messages=[{"role": "user", "content": prompt}],
    )
    text = "".join(block.text for block in msg.content if hasattr(block, "text")).strip()

    # Strip accidental fences if Claude added them despite the instructions.
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.MULTILINE).strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {"equivalent": False, "confidence": 0.0, "reasoning": f"unparseable: {text[:200]}"}

    return {
        "equivalent": bool(parsed.get("equivalent", False)),
        "confidence": float(parsed.get("confidence", 0.0)),
        "reasoning": str(parsed.get("reasoning", ""))[:1000],
    }


def run_matching() -> int:
    """Generate candidate pairs, verify with Claude, persist matches.

    Returns the number of new matches written.
    """
    session = get_session()
    new_matches = 0
    try:
        poly_markets = session.query(Market).filter_by(venue="polymarket").all()
        kalshi_markets = session.query(Market).filter_by(venue="kalshi").all()

        existing = {
            (m.polymarket_id, m.kalshi_id)
            for m in session.query(MarketMatch).all()
        }

        for poly in poly_markets:
            for kalshi, score in _candidates(poly, kalshi_markets):
                if (poly.id, kalshi.id) in existing:
                    continue
                if score < 0.15:
                    continue  # Not enough overlap to bother asking the LLM.

                try:
                    judgment = _verify_with_claude(poly, kalshi)
                except Exception as exc:  # pragma: no cover
                    print(f"[matcher] Claude call failed: {exc}")
                    continue

                match = MarketMatch(
                    polymarket_id=poly.id,
                    kalshi_id=kalshi.id,
                    confidence=judgment["confidence"],
                    equivalent=1 if judgment["equivalent"] else 0,
                    reasoning=judgment["reasoning"],
                    model_version=ANTHROPIC_MODEL,
                )
                session.add(match)
                existing.add((poly.id, kalshi.id))
                if judgment["equivalent"] and judgment["confidence"] >= MIN_CONFIDENCE:
                    new_matches += 1

        session.commit()
    finally:
        session.close()

    return new_matches


if __name__ == "__main__":
    n = run_matching()
    print(f"[matcher] {n} new confirmed matches")
