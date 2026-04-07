# Soccer Arbitrage Monitor

Monitors Polymarket and Kalshi for **soccer match** arbitrage opportunities. Pulls live markets from both venues, uses Claude to match equivalent markets across platforms, and flags pairs where you can buy YES on one side and NO on the other for less than $1 (after fees).

> This is a **monitoring tool**, not an autotrader. It surfaces opportunities; you decide whether and how to execute. Read the warnings at the bottom.

## Architecture

```
┌─ polymarket_client ─┐
│                     ├─→ SQLite ─→ matcher (Claude) ─→ evaluator ─→ FastAPI ─→ React frontend
└─ kalshi_client ─────┘
```

Four loosely-coupled layers:

1. **Ingestion** — `polymarket_client.py` and `kalshi_client.py` poll each venue every 60s for soccer markets and write normalized rows to SQLite.
2. **Matching** — `matcher.py` generates candidate pairs by text similarity, then asks Claude to confirm economic equivalence. Confirmed pairs are cached in `market_matches`.
3. **Evaluation** — `evaluator.py` walks each venue's order book, applies fee schedules, and computes net edge for matched pairs.
4. **Presentation** — `main.py` (FastAPI) serves JSON; `frontend/index.html` is a zero-build React page that polls every 5 seconds.

## Quick start

```bash
git clone <your-repo>
cd soccer-arb

python -m venv venv && source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env and fill in:
#   ANTHROPIC_API_KEY=sk-ant-...
#   KALSHI_API_KEY_ID=...
#   KALSHI_PRIVATE_KEY_PATH=./kalshi_private_key.pem

python -m app.db init                # create tables
python -m app.scheduler               # terminal 1: ingest + match + evaluate
uvicorn app.main:app --reload         # terminal 2: API server on :8000
open frontend/index.html              # terminal 3: open the UI
```

The frontend talks to `http://localhost:8000` by default. Edit the `API_BASE` constant in `frontend/index.html` if you deploy the backend elsewhere.

## File map

| File | Purpose |
|---|---|
| `app/db.py` | SQLAlchemy models + SQLite setup. Run with `python -m app.db init` to create tables. |
| `app/polymarket_client.py` | Fetches active soccer markets from Polymarket Gamma API (public, no auth). |
| `app/kalshi_client.py` | Fetches soccer markets from Kalshi REST API (RSA-signed requests). |
| `app/matcher.py` | Candidate generation by token overlap, then Claude verification. |
| `app/evaluator.py` | Arbitrage math with order book walking and fee modeling. |
| `app/scheduler.py` | Async loop that orchestrates ingest → match → evaluate. |
| `app/main.py` | FastAPI app with `/opportunities`, `/matches`, `/markets`. |
| `frontend/index.html` | Single-file React UI (no npm, no build step). |

## How matching works

Comparing every Polymarket market against every Kalshi market is quadratic and burns LLM tokens. Instead:

1. For each Polymarket soccer market, find the top 5 nearest Kalshi markets by token-overlap similarity (team names are distinctive enough that this works well for soccer).
2. Send each candidate pair to Claude with a structured prompt asking whether they're economically equivalent — same teams, same kickoff, same resolution source, same tiebreakers.
3. Persist matches that come back with `equivalent: true` and `confidence >= 0.85`.

The prompt is biased toward **false negatives**. Better to miss an arbitrage than to chase a phantom one because of a cup-tie tiebreaker the model glossed over.

Matches are cached, so you only pay for an LLM call the first time a new pairing appears.

## How arbitrage is computed

For a matched binary market the check is:

```
cost_to_lock_in_$1 = poly_yes_ask_after_fees + kalshi_no_ask_after_fees
edge          = 1 − cost_to_lock_in_$1
```

(and the symmetric NO/YES direction). The evaluator:

- **Walks the order book** for the size you'd actually trade, not just top-of-book.
- **Applies fees**: Kalshi's published formula `ceil(0.07 × contracts × price × (1 − price))` plus a configurable Polymarket fee.
- **Discounts for match confidence**: edges from matches below 0.95 confidence are scaled down.
- Stores every evaluation in `arbitrage_opportunities` with a snapshot of the prices used.

All fee parameters live at the top of `app/evaluator.py` — adjust them to match the exact fee tier you're on.

## Warnings — read these

- **Polymarket is not available to US persons.** This tool monitors public data; it doesn't bypass geographic restrictions.
- **Kalshi prohibits unauthorized automated trading.** Building a *monitor* is fine; *executing* trades programmatically without their approval is not. Don't wire this up to an order-placement endpoint without checking your account terms.
- **Real arbitrage in liquid markets is rare and small.** Most apparent edges evaporate once you account for fees, slippage, and the cost of capital tied up until match resolution (sometimes weeks).
- **The matcher can be wrong.** Treat low-confidence matches as suspect and review the LLM reasoning shown in the UI before acting on anything.
- **Resolution criteria differ.** Two markets that look identical can resolve differently because of extra time, penalties, abandoned matches, or different data sources. The matcher tries to catch this; it won't always.
- **Not financial advice.** This is a software project, not a recommendation to trade.

## License

MIT — see `LICENSE`.
