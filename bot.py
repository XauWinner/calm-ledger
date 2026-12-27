"""Calm Ledger live runner (own infrastructure, stdlib only).

Once a day it picks liquid Polymarket YES/NO contracts from the
predicted.gg instrument list (most-traded first, ending at least 8 days
out), prices both sides of each event from Polymarket's public order
books (predicted.gg serves no quotes), and buys the side whose ask sits
under complement-implied fair value, in two tranches, sized by
strategy.py. Every race order is tagged mf1.<commit8>.<n>; every order
response is classified (202 with an order/receipt is accepted, never
assumed filled) and fills are verified by re-reading positions after
each tranche. A tranche that does not fill blocks further adds to that
contract instead of being silently retried. Daily UTC breakers
(-0.4% / +0.6%) flatten the book and halt for the day. State (day-start
equity, order counter, entries, verified fills) persists beside the
runner so restarts never reuse a client_order_id or reset a breaker.

Env: CT_API_KEY, RACE_COMMIT8 required. Optional: POLL_SEC (default
300), STATE_PATH, ONCE=1, FLATTEN=1 (sell everything and exit).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from strategy import (  # noqa: E402
    DAILY_STOP, DAILY_TARGET, MIN_DAYS_TO_END, TRANCHE_FRAC, TRANCHE_GAP_SEC,
    buyable, complement, edge, exit_reason, fair_price, is_prediction_symbol,
    min_buy_notional, rank_candidates, target_book,
)

API = "https://api.predicted.gg"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
UA = "calm-ledger"
DAY_SEC = 86_400


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def http_json(url: str, key: str | None = None, payload=None, timeout: int = 30):
    """One request, returning (status, body). GETs retry with backoff;
    an order POST is sent exactly once - its outcome is verified from
    positions, never assumed and never resent."""
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": UA}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None if payload is None else json.dumps(payload).encode()
    attempts = 3 if payload is None else 1
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="GET" if payload is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            try:
                return e.code, json.loads(body)
            except Exception:
                return e.code, {"raw": body[:400]}
        except OSError:
            if attempt == attempts - 1:
                raise
            time.sleep(2 ** attempt)  # 1s, 2s backoff on connection errors
    raise RuntimeError("unreachable")


def order_outcome(status: int, body: dict) -> str:
    """accepted = live or filled; rejected = explicit refusal; else unknown.
    predicted.gg answers 202 with an order/receipt for an accepted order."""
    order = body.get("order") if isinstance(body.get("order"), dict) else {}
    st = str(order.get("status") or body.get("status") or "").lower()
    if st in ("rejected", "refused", "denied"):
        return "rejected"
    if 200 <= status < 300 and (order or body.get("receipt")):
        return "accepted"
    if 400 <= status < 500:
        return "rejected"
    return "unknown"


def contract_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg's symbol for one side of a Polymarket market."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


class Desk:
    def __init__(self) -> None:
        self.key = os.environ["CT_API_KEY"].strip()
        self.commit8 = os.environ["RACE_COMMIT8"].strip().lower()
        assert len(self.commit8) == 8 and all(c in "0123456789abcdef" for c in self.commit8)
        self.state_path = Path(os.environ.get("STATE_PATH", Path(__file__).with_name("bot-state.json")))
        self.state = self._load_state()

    def _load_state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text())
        return {"seq": int(time.time()), "day": None, "day_start_equity": None,
                "halted_day": None, "entries": {}, "blocked": {},
                "fills_verified": 0, "pick_day": None, "picks": []}

    def save(self) -> None:
        self.state_path.write_text(json.dumps(self.state, indent=2) + "\n")

    # ---- predicted.gg reads -------------------------------------------------
    def account(self) -> dict:
        _, body = http_json(f"{API}/v1/account", self.key)
        return body

    def positions(self) -> dict[str, dict]:
        _, body = http_json(f"{API}/v1/positions", self.key)
        return {str(i["symbol"]): {"qty": float(i.get("qty") or 0),
                                   "qty_text": str(i.get("qty") or "0")}
                for i in body.get("items", [])}

    def listed_symbols(self) -> list[str]:
        listed, cursor = [], ""
        while True:
            path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            _, page = http_json(f"{API}{path}", self.key)
            listed += [i["symbol"] for i in page.get("items", [])
                       if i.get("tradable") and not i.get("close_only")
                       and is_prediction_symbol(i["symbol"])]
            cursor = page.get("next_cursor") if page.get("has_more") else ""
            if not cursor:
                return listed

    # ---- Polymarket public prices -------------------------------------------
    def find_contracts(self, symbols: list[str]) -> dict[str, dict]:
        """Map symbols to Polymarket token ids via the most-traded markets."""
        wanted, found = set(symbols), {}
        for offset in range(0, 500, 100):
            _, markets = http_json(
                f"{GAMMA}/markets?active=true&closed=false"
                f"&order=volume24hr&ascending=false&limit=100&offset={offset}")
            if not isinstance(markets, list):
                break
            for market in markets:
                tokens = market.get("positionIds" if market.get("version") == "v2"
                                    else "clobTokenIds") or []
                if isinstance(tokens, str):
                    tokens = json.loads(tokens)
                if not market.get("slug") or len(tokens) != 2:
                    continue
                ends = (datetime.fromisoformat(market["endDate"]).timestamp()
                        if market.get("endDate") else 0.0)
                for side, token in zip(("YES", "NO"), tokens):
                    symbol = contract_symbol(market["slug"], side, token)
                    if symbol in wanted:
                        found[symbol] = {"token": token, "ends_at": ends,
                                         "volume": float(market.get("volume24hr") or 0)}
            if len(markets) < 100 or len(found) == len(wanted):
                break
        return found

    def quotes(self, contracts: dict[str, dict]) -> dict[str, dict]:
        """Best bid/ask per symbol from Polymarket's public order books."""
        if not contracts:
            return {}
        _, books = http_json(f"{CLOB}/books",
                             payload=[{"token_id": c["token"]} for c in contracts.values()])
        by_token = {}
        for doc in books if isinstance(books, list) else []:
            bids = [float(x["price"]) for x in doc.get("bids") or []]
            asks = [float(x["price"]) for x in doc.get("asks") or []]
            if bids and asks:
                by_token[doc["asset_id"]] = (max(bids), min(asks))
        out = {}
        for symbol, c in contracts.items():
            if c["token"] in by_token:
                bid, ask = by_token[c["token"]]
                out[symbol] = {"bid": bid, "ask": ask, "volume": c["volume"]}
        return out

    def daily_picks(self, held: list[str]) -> tuple[list[str], dict[str, dict]]:
        """Today's candidate symbols plus token map (held always included)."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        contracts = self.find_contracts(list(dict.fromkeys([*held, *self.listed_symbols()])))
        if self.state["pick_day"] != today or not self.state["picks"]:
            ends_after = time.time() + MIN_DAYS_TO_END * DAY_SEC
            fresh = {s: c for s, c in contracts.items() if c["ends_at"] > ends_after}
            picks = [c["symbol"] for c in rank_candidates(self.quotes(fresh))]
            if picks:
                self.state.update(pick_day=today, picks=picks)
                self.save()
                log(f"daily picks: {picks}")
        return list(dict.fromkeys([*held, *self.state["picks"]])), contracts

    # ---- orders ---------------------------------------------------------------
    def place(self, symbol: str, side: str, notional: float | None = None,
              qty_text: str | None = None, reason: str = "") -> str:
        self.state["seq"] += 1
        cid = f"mf1.{self.commit8}.{self.state['seq']}"
        payload = {"client_order_id": cid, "symbol": symbol,
                   "asset_class": "prediction", "side": side, "type": "market",
                   "time_in_force": "gtc"}
        if side == "buy":
            payload["notional"] = f"{notional:.2f}"
            size = f"${notional:.2f}"
        else:
            payload["qty"] = qty_text
            size = f"qty {qty_text}"
        status, body = http_json(f"{API}/v1/orders", self.key, payload)
        outcome = order_outcome(status, body)
        order = body.get("order") if isinstance(body.get("order"), dict) else {}
        log(f"order {cid} {side} {size} {symbol} http={status} outcome={outcome} "
            f"status={order.get('status')} filled_qty={order.get('filled_qty')} reason={reason}")
        self.save()
        return outcome

    def buy_tranche(self, symbol: str, notional: float, ask: float, reason: str) -> None:
        before = self.positions().get(symbol, {"qty": 0.0})["qty"]
        outcome = self.place(symbol, "buy", notional=notional, reason=reason)
        time.sleep(3)
        after = self.positions().get(symbol, {"qty": 0.0})["qty"]
        if after > before:
            self.state["fills_verified"] += 1
            entry = self.state["entries"].get(symbol)
            if entry is None:
                self.state["entries"][symbol] = {
                    "entry_price": ask, "tranches": 1, "last_tranche_ts": time.time(),
                    "reason": reason}
            else:
                entry["entry_price"] = (entry["entry_price"] * before + ask * (after - before)) / after
                entry["tranches"] += 1
                entry["last_tranche_ts"] = time.time()
            log(f"fill verified {symbol} qty {before} -> {after} "
                f"(verified fills total {self.state['fills_verified']})")
        else:
            # Accepted is not filled: stop adding here, never resend blindly.
            self.state["blocked"][symbol] = f"{outcome} but no fill verified"
            log(f"NO FILL {symbol} outcome={outcome} qty unchanged at {after}; adds blocked")
        self.save()

    def sell_all(self, symbol: str, reason: str) -> None:
        pos = self.positions().get(symbol)
        if not pos or pos["qty"] <= 0:
            return
        outcome = self.place(symbol, "sell", qty_text=pos["qty_text"], reason=reason)
        time.sleep(3)
        after = self.positions().get(symbol, {"qty": 0.0})["qty"]
        if after < pos["qty"]:
            self.state["fills_verified"] += 1
            self.state["entries"].pop(symbol, None)
            log(f"sell verified {symbol} qty {pos['qty']} -> {after}")
        else:
            log(f"SELL NOT VERIFIED {symbol} outcome={outcome} qty still {after}")
        self.save()

    def flatten(self, reason: str) -> None:
        for symbol, pos in self.positions().items():
            if is_prediction_symbol(symbol) and pos["qty"] > 0:
                self.sell_all(symbol, reason)
        log(f"flatten({reason}) positions now: {self.positions()}")

    # ---- main cycle -------------------------------------------------------------
    def cycle(self) -> None:
        equity = float(self.account().get("equity") or 0)
        if equity <= 0:
            log("equity unavailable, cycle skipped")
            return
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.state["day"] != today:
            self.state.update(day=today, day_start_equity=equity, blocked={})
            self.save()
        day_return = equity / float(self.state["day_start_equity"]) - 1.0
        positions = self.positions()
        held = [s for s, p in positions.items() if p["qty"] > 0 and is_prediction_symbol(s)]
        log(f"equity={equity:.2f} day_return={day_return:+.4%} held={held} "
            f"fills_verified={self.state['fills_verified']}")

        if day_return <= DAILY_STOP or day_return >= DAILY_TARGET:
            if self.state["halted_day"] != today:
                log(f"daily breaker hit ({day_return:+.4%}); flattening and halting for {today}")
                self.flatten("daily breaker")
                self.state["halted_day"] = today
                self.save()
            return
        if self.state["halted_day"] == today:
            return

        symbols, contracts = self.daily_picks(held)
        # Complements of picks/held are needed for fair value.
        quote_symbols = list(dict.fromkeys([*symbols, *(complement(s) for s in symbols)]))
        quotes = self.quotes({s: contracts[s] for s in quote_symbols if s in contracts})
        missing = [s for s in symbols if s not in quotes]
        if missing:
            log(f"no book for {missing}; skipped this cycle")

        for symbol in held:  # exits before entries
            entry = self.state["entries"].get(symbol)
            if symbol not in quotes or entry is None:
                continue
            q = quotes[symbol]
            reason = exit_reason(entry["entry_price"], (q["bid"] + q["ask"]) / 2,
                                 fair_price(symbol, quotes))
            if reason:
                self.sell_all(symbol, reason)

        candidates = [c for c in rank_candidates(quotes)
                      if c["symbol"] in self.state["picks"]
                      and c["symbol"] not in self.state["blocked"]]
        book = target_book(candidates, day_return)
        positions = self.positions()
        for cand in candidates:
            symbol, target_frac = cand["symbol"], book.get(cand["symbol"], 0.0)
            if target_frac <= 0 or not buyable(symbol, quotes):
                continue
            held_qty = positions.get(symbol, {"qty": 0.0})["qty"]
            current_frac = held_qty * cand["mid"] / equity
            entry = self.state["entries"].get(symbol)
            if held_qty <= 0:
                notional = TRANCHE_FRAC * target_frac * equity
                reason = (f"tranche 1/2 edge {cand['edge']:+.3f} ask {cand['ask']:.3f} "
                          f"fair {cand['fair']:.3f} vol24h {cand['volume']:.0f}")
            elif (entry and entry["tranches"] == 1
                  and time.time() - entry["last_tranche_ts"] >= TRANCHE_GAP_SEC
                  and current_frac < target_frac):
                notional = (target_frac - current_frac) * equity
                reason = (f"tranche 2/2 edge persists {cand['edge']:+.3f} "
                          f"ask {cand['ask']:.3f} fair {cand['fair']:.3f}")
            else:
                continue
            if notional < min_buy_notional(cand["ask"]):
                log(f"{symbol} tranche ${notional:.2f} under min-qty floor; skipped")
                continue
            self.buy_tranche(symbol, notional, cand["ask"], reason)
        log(f"positions after cycle: {self.positions()} "
            f"equity={float(self.account().get('equity') or 0):.2f}")


def main() -> int:
    desk = Desk()
    if os.environ.get("FLATTEN") == "1":
        desk.flatten("manual")
        return 0
    poll = max(60, int(os.environ.get("POLL_SEC", "300")))
    while True:
        try:
            desk.cycle()
        except Exception as exc:
            log(f"cycle error (retry next poll): {exc}")
        if os.environ.get("ONCE") == "1":
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
