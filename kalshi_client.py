"""Kalshi client.

Fetches soccer markets and order books from the Kalshi REST API. Requires an
API key ID and an RSA private key — generate them at:
    https://kalshi.com → Account → API Keys

Authentication scheme: every request includes three headers:
    KALSHI-ACCESS-KEY        — your API key ID
    KALSHI-ACCESS-TIMESTAMP  — current time in milliseconds
    KALSHI-ACCESS-SIGNATURE  — base64( RSA-PSS-SHA256( timestamp + method + path ) )

The signed message uses the path *without* the host and *without* the query
string.
"""
from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from dotenv import load_dotenv

from app.db import Market, get_session

load_dotenv()

KALSHI_BASE = os.getenv("KALSHI_API_BASE", "https://api.elections.kalshi.com/trade-api/v2")
KEY_ID = os.getenv("KALSHI_API_KEY_ID", "")
KEY_PATH = os.getenv("KALSHI_PRIVATE_KEY_PATH", "./kalshi_private_key.pem")

# Known Kalshi soccer series tickers. Add more as Kalshi launches them.
SOCCER_SERIES = [
    "KXEPL",       # English Premier League
    "KXLALIGA",    # La Liga
    "KXSERIEA",    # Serie A
    "KXBUNDES",    # Bundesliga
    "KXLIGUE1",    # Ligue 1
    "KXUCL",       # Champions League
    "KXMLS",       # MLS
    "KXWORLDCUP",  # World Cup
]


def _load_private_key() -> RSAPrivateKey:
    with open(KEY_PATH, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=None)
    if not isinstance(key, RSAPrivateKey):
        raise ValueError("Kalshi private key must be RSA")
    return key


def _sign(method: str, path: str, private_key: RSAPrivateKey) -> dict[str, str]:
    timestamp = str(int(time.time() * 1000))
    message = (timestamp + method.upper() + path).encode("utf-8")
    signature = private_key.sign(
        message,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return {
        "KALSHI-ACCESS-KEY": KEY_ID,
        "KALSHI-ACCESS-TIMESTAMP": timestamp,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode("ascii"),
        "Content-Type": "application/json",
    }


async def _get(client: httpx.AsyncClient, path: str, params: dict | None = None) -> dict[str, Any]:
    """Authenticated GET. `path` is the API path without the host (e.g. /markets)."""
    full_path = "/trade-api/v2" + path
    headers = _sign("GET", full_path, _load_private_key())
    resp = await client.get(KALSHI_BASE + path, params=params, headers=headers)
    resp.raise_for_status()
    return resp.json()


async def fetch_soccer_markets() -> list[dict[str, Any]]:
    """Fetch open markets across all known soccer series."""
    out: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=30.0) as client:
        for series in SOCCER_SERIES:
            cursor = None
            while True:
                params: dict[str, Any] = {
                    "series_ticker": series,
                    "status": "open",
                    "limit": 200,
                }
                if cursor:
                    params["cursor"] = cursor
                try:
                    data = await _get(client, "/markets", params=params)
                except httpx.HTTPStatusError as exc:
                    print(f"[kalshi] {series} fetch failed: {exc.response.status_code}")
                    break

                markets = data.get("markets", []) or []
                out.extend(markets)
                cursor = data.get("cursor")
                if not cursor or not markets:
                    break
    return out


async def fetch_order_book(ticker: str) -> dict[str, list[list[float]]]:
    """Fetch the order book for a single Kalshi market.

    Kalshi returns prices in cents (1–99). We normalize to dollars (0.01–0.99).
    """
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            data = await _get(client, f"/markets/{ticker}/orderbook")
        except httpx.HTTPStatusError:
            return {"yes": {"bids": [], "asks": []}, "no": {"bids": [], "asks": []}}

    book = data.get("orderbook", {}) or {}

    def _convert(levels: list[list[int]] | None) -> list[list[float]]:
        return [[round(p / 100, 4), float(s)] for p, s in (levels or [])]

    return {
        "yes": {
            "bids": _convert(book.get("yes")),
            "asks": _convert(book.get("no")),  # No-bids = inverse of Yes-asks on Kalshi
        },
        "no": {
            "bids": _convert(book.get("no")),
            "asks": _convert(book.get("yes")),
        },
    }


def _parse_kickoff(m: dict[str, Any]) -> datetime | None:
    for key in ("expected_expiration_time", "close_time", "open_time"):
        v = m.get(key)
        if v:
            try:
                return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except ValueError:
                continue
    return None


async def ingest() -> int:
    """Fetch soccer markets from Kalshi and upsert them into the database."""
    if not KEY_ID or not os.path.exists(KEY_PATH):
        print("[kalshi] missing credentials, skipping ingest")
        return 0

    markets = await fetch_soccer_markets()
    session = get_session()
    written = 0
    try:
        for m in markets:
            ticker = m.get("ticker")
            if not ticker:
                continue

            row = (
                session.query(Market)
                .filter_by(venue="kalshi", venue_market_id=ticker)
                .one_or_none()
            )
            if row is None:
                row = Market(venue="kalshi", venue_market_id=ticker)
                session.add(row)

            row.question = str(m.get("title") or m.get("subtitle") or "")[:2000]
            row.description = str(m.get("rules_primary", ""))[:4000]
            row.kickoff_time = _parse_kickoff(m)
            row.league = m.get("series_ticker")

            yes_bid = m.get("yes_bid")
            yes_ask = m.get("yes_ask")
            no_bid = m.get("no_bid")
            no_ask = m.get("no_ask")
            row.yes_bid = yes_bid / 100 if yes_bid is not None else None
            row.yes_ask = yes_ask / 100 if yes_ask is not None else None
            row.no_bid = no_bid / 100 if no_bid is not None else None
            row.no_ask = no_ask / 100 if no_ask is not None else None

            try:
                book = await fetch_order_book(ticker)
            except Exception as exc:  # pragma: no cover
                print(f"[kalshi] order book fetch failed for {ticker}: {exc}")
                book = {}
            row.order_book_json = json.dumps(book)

            row.raw_json = json.dumps(m)[:32000]
            row.last_updated = datetime.utcnow()
            written += 1

        session.commit()
    finally:
        session.close()
    return written


if __name__ == "__main__":
    import asyncio

    n = asyncio.run(ingest())
    print(f"[kalshi] wrote {n} soccer markets")
