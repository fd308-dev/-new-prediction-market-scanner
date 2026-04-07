"""Polymarket client.

Fetches active soccer markets from the public Gamma API and order books from
the public CLOB API. No authentication required.

Docs:
- Gamma:  https://docs.polymarket.com/developers/gamma-markets-api
- CLOB:   https://docs.polymarket.com/developers/CLOB
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Iterable

import httpx
from dotenv import load_dotenv

from app.db import Market, get_session

load_dotenv()

GAMMA_BASE = os.getenv("POLYMARKET_API_BASE", "https://gamma-api.polymarket.com")
CLOB_BASE = "https://clob.polymarket.com"

# Words that strongly indicate a soccer/football match market.
SOCCER_KEYWORDS = (
    "soccer",
    "premier league",
    "la liga",
    "serie a",
    "bundesliga",
    "ligue 1",
    "champions league",
    "europa league",
    "mls",
    "fifa",
    "uefa",
    "world cup",
    "vs",  # generic match-up indicator, filtered further below
)

# Words to exclude — "vs" matches a lot of non-soccer markets, so we require
# at least one of these stronger soccer signals.
SOCCER_STRONG_SIGNALS = tuple(k for k in SOCCER_KEYWORDS if k != "vs")


def _looks_like_soccer(text: str) -> bool:
    t = (text or "").lower()
    return any(sig in t for sig in SOCCER_STRONG_SIGNALS)


async def fetch_soccer_markets(limit: int = 200) -> list[dict[str, Any]]:
    """Fetch active Polymarket markets and filter for soccer."""
    params = {
        "active": "true",
        "closed": "false",
        "limit": str(limit),
        "order": "volume",
        "ascending": "false",
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(f"{GAMMA_BASE}/markets", params=params)
        resp.raise_for_status()
        data = resp.json()

    if isinstance(data, dict) and "data" in data:
        data = data["data"]

    soccer = []
    for m in data:
        haystack = " ".join(
            [
                str(m.get("question", "")),
                str(m.get("description", "")),
                " ".join(t.get("label", "") for t in (m.get("tags") or []) if isinstance(t, dict)),
                str(m.get("category", "")),
            ]
        )
        if _looks_like_soccer(haystack):
            soccer.append(m)
    return soccer


async def fetch_order_book(token_id: str) -> dict[str, list[list[float]]]:
    """Fetch the order book for a single CLOB token (YES or NO outcome)."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(f"{CLOB_BASE}/book", params={"token_id": token_id})
        if resp.status_code != 200:
            return {"bids": [], "asks": []}
        book = resp.json()

    bids = [[float(level["price"]), float(level["size"])] for level in book.get("bids", [])]
    asks = [[float(level["price"]), float(level["size"])] for level in book.get("asks", [])]
    bids.sort(key=lambda x: -x[0])
    asks.sort(key=lambda x: x[0])
    return {"bids": bids, "asks": asks}


def _parse_outcome_prices(market: dict[str, Any]) -> tuple[float | None, float | None]:
    """Extract (yes_price, no_price) from a Polymarket market dict."""
    raw = market.get("outcomePrices") or market.get("outcome_prices")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = None
    if isinstance(raw, list) and len(raw) >= 2:
        try:
            return float(raw[0]), float(raw[1])
        except (TypeError, ValueError):
            return None, None
    return None, None


def _parse_kickoff(market: dict[str, Any]) -> datetime | None:
    for key in ("gameStartTime", "startDate", "endDate"):
        v = market.get(key)
        if v:
            try:
                return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except ValueError:
                continue
    return None


async def ingest() -> int:
    """Fetch soccer markets from Polymarket and upsert them into the database.

    Returns the number of markets written.
    """
    markets = await fetch_soccer_markets()
    session = get_session()
    written = 0
    try:
        for m in markets:
            venue_id = str(m.get("id") or m.get("conditionId") or m.get("slug") or "")
            if not venue_id:
                continue

            yes_price, no_price = _parse_outcome_prices(m)

            row = (
                session.query(Market)
                .filter_by(venue="polymarket", venue_market_id=venue_id)
                .one_or_none()
            )
            if row is None:
                row = Market(venue="polymarket", venue_market_id=venue_id)
                session.add(row)

            row.question = str(m.get("question", ""))[:2000]
            row.description = str(m.get("description", ""))[:4000]
            row.kickoff_time = _parse_kickoff(m)
            row.yes_ask = yes_price
            row.no_ask = no_price
            row.yes_bid = yes_price  # Gamma doesn't expose bid/ask split; use last price
            row.no_bid = no_price
            row.raw_json = json.dumps(m)[:32000]
            row.last_updated = datetime.utcnow()

            # Order book — Polymarket markets have clobTokenIds: [yes_token, no_token]
            token_ids_raw = m.get("clobTokenIds") or m.get("clob_token_ids")
            if isinstance(token_ids_raw, str):
                try:
                    token_ids_raw = json.loads(token_ids_raw)
                except json.JSONDecodeError:
                    token_ids_raw = None

            book = {}
            if isinstance(token_ids_raw, list) and len(token_ids_raw) >= 2:
                try:
                    yes_book = await fetch_order_book(str(token_ids_raw[0]))
                    no_book = await fetch_order_book(str(token_ids_raw[1]))
                    book = {"yes": yes_book, "no": no_book}
                except Exception as exc:  # pragma: no cover
                    print(f"[polymarket] order book fetch failed for {venue_id}: {exc}")

            row.order_book_json = json.dumps(book)
            written += 1

        session.commit()
    finally:
        session.close()
    return written


if __name__ == "__main__":
    import asyncio

    n = asyncio.run(ingest())
    print(f"[polymarket] wrote {n} soccer markets")
