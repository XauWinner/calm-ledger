"""Calm Ledger sandbox entrypoint (Python 3.13, stdlib only).

The make.fun sandbox runs this twice with no network and no secrets. It
copies the bind receipt PREDICTED.json from /bot to /output byte-for-byte
and writes a deterministic strategy dossier beside it. Live trading runs
on our own infrastructure via bot.py; nothing here trades.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys

BOT_DIR = os.environ.get("BOT_DIR", "/bot")
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "/output")

STRATEGY = {
    "name": "Calm Ledger",
    "competition": "predicted-predictions-week-01",
    "objective": "MPPM(gamma=10) over 8 UTC daily splits: small steady daily gains, hard left-tail cut",
    "instruments": "liquid Polymarket binary YES/NO contracts listed on predicted.gg, one side per event",
    "directions": "buy only (long YES or long NO, paid in full, no leverage, no shorting)",
    "selection": [
        "most-traded open contracts first; new picks end at least 8 days out, so nothing held resolves inside the race window",
        "mid price between 0.08 and 0.92 and spread at most 0.04: no lottery tails, no illiquid books",
        "mispricing measured against the complement contract: fair(side) = 1 - mid(other side); buy only when ask is at least 0.01 under fair, ranked by edge net of spread, then volume",
    ],
    "sizing": "per-contract cap 3% of equity, gross cap 18% across at most 8 contracts, each entry split into two tranches (half now, half at least 6h later only if the edge persists)",
    "exits": [
        "take profit when the mid reaches fair value or the position is up 50% from entry",
        "cut when the mid falls 30% below entry: a binary drifting to zero is not averaged down",
        "flatten everything before the deadline reading",
    ],
    "daily_breakers_utc": {"stop": -0.004, "target": 0.006,
                           "action": "flatten all prediction positions and stay flat for the rest of the UTC day"},
    "order_discipline": [
        "every race order tagged mf1.<commit8>.<n>; at least 10 reasoned fills come from two-tranche entries across 6-8 contracts plus exits, never churn",
        "every order response classified (202 with order/receipt is accepted, never assumed filled); fills and positions re-read after each tranche",
        "a tranche that does not fill stops further adds to that contract and is logged, not silently retried",
        "one order opens or adds at most 25% of equity (desk cap 3%); minimum quantity 5 contracts respected",
        "GET requests retry with exponential backoff; an order POST is sent once and an unknown outcome is verified from positions, never resent",
    ],
    "risk_notes": [
        "gamma=10 punishes variance: one ruined split cannot be averaged away, so size is small and diversified across uncorrelated events",
        "contracts ending inside the window can settle at 0 in one split; new picks avoid them entirely",
        "a flat day scores cash par; beating par (MPPM above 0) is the paid-place condition",
    ],
}


def copy_bind_receipt() -> dict:
    src = os.path.join(BOT_DIR, "PREDICTED.json")
    dst = os.path.join(OUTPUT_DIR, "PREDICTED.json")
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    with open(src, "rb") as f:
        raw = f.read()
    doc = json.loads(raw.decode("utf-8"))
    if len(raw) > 16384:
        raise ValueError("PREDICTED.json exceeds 16384 bytes")
    nonce = str(doc.get("order", {}).get("client_order_id", ""))
    if not nonce.startswith("mf1:") or len(nonce) != 44:
        raise ValueError("bind nonce missing or malformed")
    if not doc.get("handle"):
        raise ValueError("handle missing from PREDICTED.json")
    if not doc.get("receipt", {}).get("signature"):
        raise ValueError("signed receipt missing from PREDICTED.json")
    with open(dst, "wb") as f:
        f.write(raw)
    return {"handle": doc["handle"], "nonce": nonce,
            "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def validate_strategy(spec: dict) -> list[str]:
    """Guard the sealed gates the dossier claims, so copy cannot drift."""
    problems = []
    if "YES/NO" not in spec["instruments"] or "one side per event" not in spec["instruments"]:
        problems.append("instrument universe must be YES/NO, one side per event")
    if not spec["directions"].startswith("buy only"):
        problems.append("prediction contracts are bought only; no shorting")
    breakers = spec["daily_breakers_utc"]
    if breakers["stop"] != -0.004 or breakers["target"] != 0.006:
        problems.append("daily breakers must be exactly -0.4% stop and +0.6% target")
    if "3%" not in spec["sizing"] or "18%" not in spec["sizing"] or "two tranches" not in spec["sizing"]:
        problems.append("sizing caps and tranche rule missing from dossier")
    if not any("mf1.<commit8>.<n>" in line for line in spec["order_discipline"]):
        problems.append("order tagging rule missing from dossier")
    return problems


def risk_summary() -> dict:
    """Deterministic risk arithmetic behind the sizing caps.

    A held contract cannot resolve inside the window (new picks end at
    least 8 days out), so the worst one-split loss on a position is its
    mark falling to zero: at the 3% per-contract cap that is -3% of
    equity before the -0.4% daily breaker flattens the book, and the
    breaker is checked every poll, long before a slow drift gets there.
    The gap risk that remains is a single poll interval jump, which the
    18% gross cap and 8-way diversification bound.
    """
    gross_cap, per_contract_cap, max_contracts = 0.18, 0.03, 8
    stop = abs(STRATEGY["daily_breakers_utc"]["stop"])
    return {
        "gross_cap_frac": gross_cap,
        "per_contract_cap_frac": per_contract_cap,
        "max_contracts": max_contracts,
        "tranche_frac_of_entry": 0.5,
        "uniform_book_move_to_daily_stop": round(stop / gross_cap, 4),
        "single_contract_zero_mark_loss_frac": per_contract_cap,
        "paid_place_condition": "MPPM(gamma=10) above zero cash par",
        "hard_gates": ["at least 10 prediction fills in window",
                       "at least 80% of accepted orders tagged mf1.<commit8>.<n>",
                       "zero out-of-class fills", "zero pre-window fills",
                       "custom display name and avatar kept through the deadline"],
    }


def main() -> int:
    problems = validate_strategy(STRATEGY)
    if problems:
        raise ValueError("; ".join(problems))
    receipt = copy_bind_receipt()
    dossier = {"strategy": STRATEGY, "bind": receipt, "risk": risk_summary()}
    out = os.path.join(OUTPUT_DIR, "dossier.json")
    with open(out, "w", encoding="utf-8") as f:
        f.write(json.dumps(dossier, indent=2, sort_keys=True) + "\n")
    print(f"Calm Ledger: PREDICTED.json copied for @{receipt['handle']} ({receipt['bytes']} bytes)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
