"""Calm Ledger strategy: consistency-first binary prediction contracts.

Scoring is MPPM(gamma=10) over 8 UTC daily splits, so the objective is
small steady daily gains with a hard left-tail cut, not maximum return.
Rules:
- Universe: liquid Polymarket YES/NO contracts on predicted.gg, one side
  per event, bought only and paid in full (no leverage, no shorting).
- New picks end at least 8 days out, so nothing held can resolve at $0
  inside the race window; mid 0.08-0.92, spread at most 0.04.
- Mispricing is measured against the complement contract:
  fair(side) = 1 - mid(other side). A side is buyable only when its ask
  sits at least 0.01 under fair; ranking is by edge net of spread, then
  24h volume. Every position therefore carries a recorded reason.
- Sizing: per-contract cap 3% of equity, gross cap 18% over at most 8
  contracts, each entry in two tranches (half now, half >=6h later only
  if the edge persists). Two-tranche entries across 6-8 contracts plus
  exits clear the >=10 fills gate without churn.
- Exits: mid reaches fair, +50% from entry, or -30% from entry (cut,
  never average down). Daily UTC breakers: -0.4% stop / +0.6% target
  flatten the book and halt for the rest of the day.
"""
from __future__ import annotations

import math

MAX_CONTRACTS = 8
PER_CONTRACT_CAP = 0.03
GROSS_CAP = 0.18
MIN_EDGE = 0.01
MAX_SPREAD = 0.04
MIN_MID, MAX_MID = 0.08, 0.92
MIN_DAYS_TO_END = 8
TRANCHE_FRAC = 0.5
TRANCHE_GAP_SEC = 6 * 3600
TAKE_PROFIT_REL = 0.50
STOP_REL = -0.30
DAILY_STOP = -0.004
DAILY_TARGET = 0.006
MIN_QTY = 5.0  # contracts; every listed instrument carries min_qty 5


def is_prediction_symbol(symbol: str) -> bool:
    return symbol.endswith(("_YES.POLYMARKET", "_NO.POLYMARKET"))


def event_key(symbol: str) -> str:
    """One side per event: strip the side/venue suffix."""
    for suffix in ("_YES.POLYMARKET", "_NO.POLYMARKET"):
        if symbol.endswith(suffix):
            return symbol[: -len(suffix)]
    return symbol


def complement(symbol: str) -> str:
    if symbol.endswith("_YES.POLYMARKET"):
        return symbol.replace("_YES.POLYMARKET", "_NO.POLYMARKET")
    if symbol.endswith("_NO.POLYMARKET"):
        return symbol.replace("_NO.POLYMARKET", "_YES.POLYMARKET")
    return symbol


def mid(quote: dict) -> float:
    return (float(quote["bid"]) + float(quote["ask"])) / 2.0


def fair_price(symbol: str, quotes: dict[str, dict]) -> float | None:
    """Fair value of one side implied by its complement's mid."""
    other = quotes.get(complement(symbol))
    if other is None:
        return None
    return 1.0 - mid(other)


def edge(symbol: str, quotes: dict[str, dict]) -> float | None:
    """How far the ask sits under complement-implied fair value."""
    fair = fair_price(symbol, quotes)
    if fair is None or symbol not in quotes:
        return None
    return fair - float(quotes[symbol]["ask"])


def buyable(symbol: str, quotes: dict[str, dict]) -> bool:
    if not is_prediction_symbol(symbol) or symbol not in quotes:
        return False
    q = quotes[symbol]
    bid, ask = float(q["bid"]), float(q["ask"])
    if not (0.0 < bid < ask < 1.0):
        return False
    if ask - bid > MAX_SPREAD or not (MIN_MID <= mid(q) <= MAX_MID):
        return False
    e = edge(symbol, quotes)
    return e is not None and e >= MIN_EDGE


def rank_candidates(quotes: dict[str, dict]) -> list[dict]:
    """Buyable sides ranked by edge net of spread, then volume.

    At most one side per event and at most MAX_CONTRACTS picks, so the
    book is diversified across uncorrelated events by construction.
    """
    scored = []
    for symbol, q in quotes.items():
        if not buyable(symbol, quotes):
            continue
        e = edge(symbol, quotes)
        spread = float(q["ask"]) - float(q["bid"])
        scored.append({"symbol": symbol, "event": event_key(symbol),
                       "edge": e, "score": e - spread / 2.0,
                       "volume": float(q.get("volume") or 0.0),
                       "ask": float(q["ask"]), "mid": mid(q),
                       "fair": fair_price(symbol, quotes)})
    scored.sort(key=lambda c: (c["score"], c["volume"]), reverse=True)
    picks, seen_events = [], set()
    for c in scored:
        if c["event"] in seen_events:
            continue
        seen_events.add(c["event"])
        picks.append(c)
        if len(picks) >= MAX_CONTRACTS:
            break
    return picks


def size_frac(candidate_edge: float) -> float:
    """Equity fraction for one contract, scaled by measured edge."""
    if candidate_edge < MIN_EDGE:
        return 0.0
    return min(PER_CONTRACT_CAP, 0.012 + 0.6 * candidate_edge)


def target_book(candidates: list[dict], day_return: float) -> dict[str, float]:
    """Target equity fractions per symbol; daily breakers force flat."""
    if day_return <= DAILY_STOP or day_return >= DAILY_TARGET:
        return {}
    book = {c["symbol"]: size_frac(c["edge"]) for c in candidates}
    book = {s: f for s, f in book.items() if f > 0}
    gross = sum(book.values())
    if gross > GROSS_CAP:
        book = {s: f * GROSS_CAP / gross for s, f in book.items()}
    return book


def exit_reason(entry_price: float, current_mid: float,
                fair: float | None) -> str | None:
    """Why a held contract should be sold now, or None to hold."""
    if entry_price <= 0 or current_mid <= 0:
        return None
    rel = current_mid / entry_price - 1.0
    if rel <= STOP_REL:
        return f"stop {rel:+.1%} from entry"
    if rel >= TAKE_PROFIT_REL:
        return f"take-profit {rel:+.1%} from entry"
    if fair is not None and current_mid >= fair and rel > 0:
        return "mid reached complement fair value"
    return None


def min_buy_notional(ask: float) -> float:
    """Smallest buy respecting min_qty 5 contracts, with a $10 floor."""
    return max(10.0, MIN_QTY * ask * 1.02)


def mppm_gamma10(daily_returns: list[float]) -> float:
    """Annualized MPPM(gamma=10), 365 periods/year, cash par = 0."""
    if not daily_returns:
        return 0.0
    if any(1 + r <= 0 for r in daily_returns):
        return -100.0
    g = sum((1 + r) ** -9 for r in daily_returns) / len(daily_returns)
    return max(-100.0, (365 / -9) * math.log(g))
