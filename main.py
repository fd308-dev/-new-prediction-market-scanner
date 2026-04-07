"""FastAPI server.

Exposes the latest evaluated opportunities, the matched market pairs, and
individual market detail. The frontend polls these endpoints every few
seconds.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import desc

from app.db import ArbitrageOpportunity, Market, MarketMatch, get_session

app = FastAPI(title="Soccer Arbitrage Monitor")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _market_summary(m: Market) -> dict[str, Any]:
    return {
        "id": m.id,
        "venue": m.venue,
        "venue_market_id": m.venue_market_id,
        "question": m.question,
        "kickoff_time": m.kickoff_time.isoformat() if m.kickoff_time else None,
        "yes_ask": m.yes_ask,
        "no_ask": m.no_ask,
        "league": m.league,
        "last_updated": m.last_updated.isoformat() if m.last_updated else None,
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/opportunities")
def list_opportunities(min_edge: float = 0.0, limit: int = 50) -> list[dict[str, Any]]:
    """Return the most recent opportunity snapshot per match, filtered by edge."""
    session = get_session()
    try:
        # Most recent snapshot per match.
        cutoff = datetime.utcnow() - timedelta(minutes=10)
        rows = (
            session.query(ArbitrageOpportunity)
            .filter(ArbitrageOpportunity.evaluated_at >= cutoff)
            .order_by(desc(ArbitrageOpportunity.evaluated_at))
            .all()
        )

        seen: set[tuple[int, str]] = set()
        latest: list[ArbitrageOpportunity] = []
        for r in rows:
            key = (r.match_id, r.direction)
            if key in seen:
                continue
            seen.add(key)
            latest.append(r)

        latest = [r for r in latest if r.net_edge >= min_edge]
        latest.sort(key=lambda r: -r.net_edge)
        latest = latest[:limit]

        out = []
        for r in latest:
            match = session.get(MarketMatch, r.match_id)
            if not match:
                continue
            poly = session.get(Market, match.polymarket_id)
            kalshi = session.get(Market, match.kalshi_id)
            out.append(
                {
                    "id": r.id,
                    "match_id": r.match_id,
                    "direction": r.direction,
                    "gross_edge": r.gross_edge,
                    "net_edge": r.net_edge,
                    "max_size": r.max_size,
                    "poly_price": r.poly_price,
                    "kalshi_price": r.kalshi_price,
                    "evaluated_at": r.evaluated_at.isoformat(),
                    "confidence": match.confidence,
                    "reasoning": match.reasoning,
                    "polymarket": _market_summary(poly) if poly else None,
                    "kalshi": _market_summary(kalshi) if kalshi else None,
                }
            )
        return out
    finally:
        session.close()


@app.get("/matches")
def list_matches(limit: int = 100) -> list[dict[str, Any]]:
    session = get_session()
    try:
        rows = (
            session.query(MarketMatch)
            .filter(MarketMatch.equivalent == 1)
            .order_by(desc(MarketMatch.created_at))
            .limit(limit)
            .all()
        )
        out = []
        for m in rows:
            poly = session.get(Market, m.polymarket_id)
            kalshi = session.get(Market, m.kalshi_id)
            out.append(
                {
                    "id": m.id,
                    "confidence": m.confidence,
                    "reasoning": m.reasoning,
                    "model_version": m.model_version,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                    "polymarket": _market_summary(poly) if poly else None,
                    "kalshi": _market_summary(kalshi) if kalshi else None,
                }
            )
        return out
    finally:
        session.close()


@app.get("/markets")
def list_markets(venue: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
    session = get_session()
    try:
        q = session.query(Market)
        if venue:
            q = q.filter_by(venue=venue)
        q = q.order_by(desc(Market.last_updated)).limit(limit)
        return [_market_summary(m) for m in q.all()]
    finally:
        session.close()


@app.get("/markets/{market_id}")
def get_market(market_id: int) -> dict[str, Any]:
    session = get_session()
    try:
        m = session.get(Market, market_id)
        if not m:
            raise HTTPException(status_code=404, detail="market not found")
        out = _market_summary(m)
        out["order_book"] = m.order_book()
        out["description"] = m.description
        return out
    finally:
        session.close()
