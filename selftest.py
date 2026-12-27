"""Offline self-tests for Calm Ledger. Run: python3 selftest.py"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bind import bind_nonce  # noqa: E402
from bot import order_outcome  # noqa: E402
from strategy import (  # noqa: E402
    GROSS_CAP, PER_CONTRACT_CAP, buyable, complement, edge, event_key,
    exit_reason, fair_price, min_buy_notional, mppm_gamma10,
    rank_candidates, size_frac, target_book,
)

FAILURES = []


def check(name: str, cond: bool) -> None:
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def pair(yes_bid, yes_ask, no_bid, no_ask, volume=1000.0, stem="EVENT_A"):
    return {f"{stem}_YES.POLYMARKET": {"bid": yes_bid, "ask": yes_ask, "volume": volume},
            f"{stem}_NO.POLYMARKET": {"bid": no_bid, "ask": no_ask, "volume": volume}}


# YES mid 0.60 -> fair NO = 0.40; NO ask 0.37 is 0.03 under fair: buyable.
q = pair(0.59, 0.61, 0.36, 0.37)
check("complement and event key", complement("EVENT_A_YES.POLYMARKET") == "EVENT_A_NO.POLYMARKET"
      and event_key("EVENT_A_NO.POLYMARKET") == "EVENT_A")
check("fair from complement", abs(fair_price("EVENT_A_NO.POLYMARKET", q) - 0.40) < 1e-9)
check("edge measured vs ask", abs(edge("EVENT_A_NO.POLYMARKET", q) - 0.03) < 1e-9)
check("mispriced side buyable", buyable("EVENT_A_NO.POLYMARKET", q))
# Mids summing to 1.00: neither ask sits under complement fair value.
fair_pair = pair(0.59, 0.61, 0.39, 0.41)
check("fairly priced sides not buyable", not buyable("EVENT_A_YES.POLYMARKET", fair_pair)
      and not buyable("EVENT_A_NO.POLYMARKET", fair_pair))

# Guards: wide spread, lottery tail, missing complement, wrong class.
check("wide spread rejected", not buyable("EVENT_A_NO.POLYMARKET", pair(0.59, 0.61, 0.30, 0.37)))
check("tail price rejected", not buyable("EVENT_A_YES.POLYMARKET", pair(0.02, 0.03, 0.90, 0.91)))
check("missing complement rejected", not buyable("EVENT_A_NO.POLYMARKET",
                                                 {"EVENT_A_NO.POLYMARKET": q["EVENT_A_NO.POLYMARKET"]}))
check("non-prediction rejected", not buyable("BTC-PERP.HYPERLIQUID", q))

# Ranking: one side per event, best edge first, capped at 8.
many = {}
for i in range(12):
    many.update(pair(0.59, 0.61, 0.36, 0.37 - i * 0.001, volume=100.0 + i, stem=f"EVENT_{i}"))
picks = rank_candidates(many)
check("picks capped at 8", len(picks) == 8)
check("one side per event", len({p["event"] for p in picks}) == len(picks))
check("best edge ranked first", picks[0]["edge"] == max(p["edge"] for p in picks))

# Sizing: edge-scaled, per-contract and gross caps, breakers flatten.
check("no size under min edge", size_frac(0.005) == 0.0)
check("size within per-contract cap", 0 < size_frac(0.03) <= PER_CONTRACT_CAP)
check("size capped on huge edge", size_frac(0.50) == PER_CONTRACT_CAP)
book = target_book(picks, day_return=0.0)
check("gross cap respected", sum(book.values()) <= GROSS_CAP + 1e-9)
check("daily stop flattens", target_book(picks, -0.004) == {})
check("daily target flattens", target_book(picks, 0.006) == {})
check("inside breakers trades", bool(target_book(picks, 0.001)))
check("min-qty floor", min_buy_notional(0.50) == 10.0 and min_buy_notional(0.90) > 4.5)

# Exits.
check("stop exit", exit_reason(0.40, 0.27, 0.45) is not None)
check("take-profit exit", exit_reason(0.40, 0.61, 0.65) is not None)
check("fair-value exit in profit", exit_reason(0.37, 0.40, 0.40) is not None)
check("fair-value touch at a loss holds", exit_reason(0.42, 0.40, 0.40) is None)
check("quiet position holds", exit_reason(0.37, 0.38, 0.42) is None)

# MPPM and order-outcome discipline (202 = accepted, never assumed filled).
check("mppm flat is par", abs(mppm_gamma10([0.0] * 8)) < 1e-9)
check("mppm steady gains positive", mppm_gamma10([0.004] * 8) > 0)
check("mppm ruin is floor", mppm_gamma10([-1.0] + [0.01] * 7) == -100.0)
check("mppm punishes variance", mppm_gamma10([0.02, -0.015] * 4) < mppm_gamma10([0.0025] * 8))
check("202 accepted is accepted", order_outcome(202, {"order": {"status": "accepted"}}) == "accepted")
check("explicit rejected", order_outcome(200, {"order": {"status": "rejected"}}) == "rejected")
check("4xx rejected", order_outcome(422, {"error": "bad"}) == "rejected")
check("5xx unknown, not rejected", order_outcome(503, {}) == "unknown")

# Bind nonce: deterministic, 44 chars, mf1:<40 lowercase base32>.
nonce = bind_nonce("account-1", "agent-1")
check("bind nonce format", re.fullmatch(r"mf1:[a-z2-7]{40}", nonce) is not None)
check("bind nonce deterministic", nonce == bind_nonce("account-1", "agent-1"))
check("bind nonce binds agent", nonce != bind_nonce("account-1", "agent-2"))

print("ALL PASSED" if not FAILURES else f"{len(FAILURES)} FAILURES")
raise SystemExit(1 if FAILURES else 0)
