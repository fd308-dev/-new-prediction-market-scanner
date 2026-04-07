"""Background scheduler.

Runs three loops concurrently:
  - ingest:   pull fresh market data + order books from both venues
  - match:    run the LLM matcher on any new market pairings
  - evaluate: recompute arbitrage edges from current order books

All intervals are configurable in .env.
"""
from __future__ import annotations

import asyncio
import os
import traceback
from datetime import datetime

from dotenv import load_dotenv

from app import kalshi_client, polymarket_client
from app.evaluator import run_evaluation
from app.matcher import run_matching

load_dotenv()

INGEST_INTERVAL = int(os.getenv("INGEST_INTERVAL", "60"))
MATCH_INTERVAL = int(os.getenv("MATCH_INTERVAL", "300"))
EVALUATE_INTERVAL = int(os.getenv("EVALUATE_INTERVAL", "30"))


def _log(tag: str, msg: str) -> None:
    print(f"[{datetime.utcnow().isoformat(timespec='seconds')}] {tag} {msg}", flush=True)


async def ingest_loop() -> None:
    while True:
        try:
            poly_n = await polymarket_client.ingest()
            _log("ingest", f"polymarket: {poly_n} markets")
        except Exception as exc:
            _log("ingest", f"polymarket error: {exc}")
            traceback.print_exc()

        try:
            kalshi_n = await kalshi_client.ingest()
            _log("ingest", f"kalshi: {kalshi_n} markets")
        except Exception as exc:
            _log("ingest", f"kalshi error: {exc}")
            traceback.print_exc()

        await asyncio.sleep(INGEST_INTERVAL)


async def match_loop() -> None:
    # Wait for the first ingest to complete.
    await asyncio.sleep(15)
    while True:
        try:
            n = await asyncio.to_thread(run_matching)
            _log("match", f"{n} new confirmed matches")
        except Exception as exc:
            _log("match", f"error: {exc}")
            traceback.print_exc()
        await asyncio.sleep(MATCH_INTERVAL)


async def evaluate_loop() -> None:
    await asyncio.sleep(20)
    while True:
        try:
            n = await asyncio.to_thread(run_evaluation)
            _log("evaluate", f"{n} opportunity snapshots")
        except Exception as exc:
            _log("evaluate", f"error: {exc}")
            traceback.print_exc()
        await asyncio.sleep(EVALUATE_INTERVAL)


async def main() -> None:
    _log("scheduler", "starting")
    await asyncio.gather(ingest_loop(), match_loop(), evaluate_loop())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[scheduler] stopped")
