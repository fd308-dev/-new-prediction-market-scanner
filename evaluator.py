"""Arbitrage evaluator.

For each confirmed market match, walks the two order books and computes
whether buying YES on one venue and NO on the other (or vice versa) yields a
risk-free profit after fees and confidence discount.

Fee parameters live at the top of the file — adjust them to match the exact
fee tier you're trading on.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable

from dotenv import load_dotenv

from app.db import ArbitrageOpportunity, Market, MarketMatch, get_session

load_dotenv()

TRADE_SIZE = int(os.getenv("TRADE_SIZE", "100"))
MIN_CONFIDENCE = float(os.getenv("MIN_MATCH_CONFIDENCE", "0.85"))

# --- Fee parameters ----------------------------------------------------------
# Polymarket: published 2% fee on winnings (configurable per access mode);
# CLOB itself charges no maker/taker fees at the time of writing, but gas costs
# on Polygon are real. We model the winnings fee as a flat reduction.
POLYMARKET_WINNINGS_FEE_RATE = 0.02

# Kalshi: ceil(0.07 * contracts * price * (1 - price)) cents per side.
KALSHI_FEE_COEFFICIENT = 0.07
# ----------------------------------------------------------------------------


@dataclass
class FillResult:
    avg_price: float       # weighted average price actually paid
    filled: int            # number of contracts filled
    fee_total: float       # total fees in dollars


def _walk_asks(asks: list[list[float]], target_size: int) -> FillResult | None:
    """Walk an asks ladder and return the average price for filling target_size."""
    if not asks or target_size <= 0:
        return None
    remaining = target_size
    notional = 0.0
    filled = 0
    for price, size in asks:
        take = min(remaining, int(size))
        if take <= 0:
            continue
        notional += take * price
        filled += take
        remaining -= take
        if remaining <= 0:
            break
    if filled == 0:
        return None
    return FillResult(avg_price=notional / filled, filled=filled, fee_total=0.0)


def _kalshi_fee(contracts: int, price: float) -> float:
    """Kalshi's published fee formula, returned in dollars."""
    if contracts <= 0:
        return 0.0
    cents = math.ceil(KALSHI_FEE_COEFFICIENT * contracts * price * (1 - price) * 100)
    return cents / 100


def _polymarket_fee(contracts: int, price: float) -> float:
    """Polymarket fee modeled as a fraction of expected winnings on this leg."""
    expected_winnings = contracts * (1 - price)
    return POLYMARKET_WINNINGS_FEE_RATE * expected_winnings


def _evaluate_direction(
    poly: Market,
    kalshi: Market,
    poly_side: str,   # 'yes' or 'no' — which side we BUY on Polymarket
    kalshi_side: str, # the opposite side we BUY on Kalshi
    size: int,
) -> dict | None:
    poly_book = poly.order_book().get(poly_side, {})
    kalshi_book = kalshi.order_book().get(kalshi_side, {})

    poly_fill = _walk_asks(poly_book.get("asks", []), size)
    kalshi_fill = _walk_asks(kalshi_book.get("asks", []), size)
    if not poly_fill or not kalshi_fill:
        return None

    filled = min(poly_fill.filled, kalshi_fill.filled)
    if filled == 0:
        return None

    poly_fee = _polymarket_fee(filled, poly_fill.avg_price)
    kalshi_fee = _kalshi_fee(filled, kalshi_fill.avg_price)

    cost_per_contract = poly_fill.avg_price + kalshi_fill.avg_price
    gross_edge = 1.0 - cost_per_contract
    total_fees = poly_fee + kalshi_fee
    net_edge = gross_edge - (total_fees / filled if filled else 0)

    return {
        "direction": f"poly_{poly_side}_kalshi_{kalshi_side}",
        "gross_edge": round(gross_edge, 4),
        "net_edge": round(net_edge, 4),
        "max_size": filled,
        "poly_price": round(poly_fill.avg_price, 4),
        "kalshi_price": round(kalshi_fill.avg_price, 4),
        "poly_fee": round(poly_fee, 4),
        "kalshi_fee": round(kalshi_fee, 4),
    }


def evaluate_match(match: MarketMatch, poly: Market, kalshi: Market) -> list[dict]:
    """Return any profitable directions for a single matched pair."""
    results = []
    for poly_side, kalshi_side in (("yes", "no"), ("no", "yes")):
        r = _evaluate_direction(poly, kalshi, poly_side, kalshi_side, TRADE_SIZE)
        if r is None:
            continue
        # Apply confidence discount: scale net edge by match confidence.
        r["net_edge"] = round(r["net_edge"] * match.confidence, 4)
        results.append(r)
    return results


def run_evaluation() -> int:
    """Walk all confirmed matches and write any profitable opportunities.

    Returns the number of new opportunities written (including non-profitable
    snapshots — the UI filters them).
    """
    session = get_session()
    written = 0
    try:
        matches = (
            session.query(MarketMatch)
            .filter(MarketMatch.equivalent == 1)
            .filter(MarketMatch.confidence >= MIN_CONFIDENCE)
            .all()
        )
        for match in matches:
            poly = session.get(Market, match.polymarket_id)
            kalshi = session.get(Market, match.kalshi_id)
            if not poly or not kalshi:
                continue

            for result in evaluate_match(match, poly, kalshi):
                opp = ArbitrageOpportunity(
                    match_id=match.id,
                    direction=result["direction"],
                    gross_edge=result["gross_edge"],
                    net_edge=result["net_edge"],
                    max_size=result["max_size"],
                    poly_price=result["poly_price"],
                    kalshi_price=result["kalshi_price"],
                    snapshot_json=json.dumps(result),
                    evaluated_at=datetime.utcnow(),
                )
                session.add(opp)
                written += 1

        session.commit()
    finally:
        session.close()
    return written


if __name__ == "__main__":
    n = run_evaluation()
    print(f"[evaluator] wrote {n} opportunity snapshots")
