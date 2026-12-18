"""Strategy engine: one event loop for replay and paper trading (simulation only, no order leaves this process).

For every event at time t (unix seconds):
  1. a trade print first fills our resting / pending orders (SimBroker.on_print), then updates the book;
     a live book quote updates the book and can fill pending taker orders;
  2. the market's rules are evaluated: risk intents (0) before exits (1) before entries (2); every new order needs
     the risk manager's approval;
  3. a clock tick expires taker orders and evaluates every active market (time-based rules);
  4. settle(cid, winner, t) pays out and cancels what is left (replay: end + settle_delay_s; paper: when Gamma
     reports the market resolved).
The decision journal records each placement, cancellation, rejection, fill and settlement with its reason.
"""

from __future__ import annotations

import re

from pmresearch.strategy.core import Book, MarketMeta, SimBroker
from pmresearch.strategy.params import StrategyParams
from pmresearch.strategy.risk import RiskManager
from pmresearch.strategy.rules import Ctx, Intent, make_rules


class StrategyEngine:
    def __init__(self, params: StrategyParams, fee_model=None, delay_model=None, live: bool = False):
        ex = params.execution
        self.p = params
        self.broker = SimBroker(fee_model, delay_model, through_share=ex.through_share, queue_share=ex.queue_share,
                                latency_ms=ex.latency_ms, taker_ttl_s=ex.taker_ttl_s)
        self.rules = make_rules(params)
        self.risk = RiskManager(params, live=live)
        self.markets: dict[str, MarketMeta] = {}
        self.books: dict[str, Book] = {}
        self.journal: list[dict] = []
        self._last_reject: dict[tuple, str] = {}
        self.now = 0.0

    # ------------------------------------------------------------------ markets
    def add_market(self, meta: MarketMeta) -> None:
        if meta.condition_id not in self.markets:
            self.markets[meta.condition_id] = meta
            self.books[meta.condition_id] = Book()

    def active(self, now: float) -> list[str]:
        return [c for c, m in self.markets.items() if c not in self.broker.settled and m.end_ts > now]

    # ------------------------------------------------------------------ events
    def on_print(self, cid: str, outcome: int, taker_side: str, price: float, size: float, ts: float) -> None:
        meta = self.markets.get(cid)
        if meta is None or outcome not in (0, 1):
            return
        self.now = ts
        for o in self.broker.on_print(meta, outcome, taker_side, price, size, ts):
            self._log(ts, cid, o.rule, "fill", f"{o.order_type} fill, {o.filled:g}/{o.size:g} filled",
                      o.outcome, o.price, o.filled, o.oid)
        self.books[cid].on_print(outcome, taker_side, price, ts)
        self.evaluate(cid, ts)

    def on_quote(self, cid: str, outcome: int, bid: float | None, ask: float | None, ts: float) -> None:
        meta = self.markets.get(cid)
        if meta is None or outcome not in (0, 1):
            return
        self.now = ts
        self.books[cid].on_quote(outcome, bid, ask, ts)
        for o in self.broker.on_book(meta, outcome, bid, ask, ts):
            self._log(ts, cid, o.rule, "fill", f"{o.order_type} fill at the book ask", o.outcome, o.price, o.filled,
                      o.oid)
        self.evaluate(cid, ts)

    def on_tick(self, ts: float, cids: list[str] | None = None) -> None:
        self.now = ts
        for o in self.broker.expire(ts):
            self._log(ts, o.cid, o.rule, "expire", "taker order not filled in time", o.outcome, o.price,
                      o.filled, o.oid)
        for cid in (cids if cids is not None else self.active(ts)):
            self.evaluate(cid, ts)

    def settle(self, cid: str, winner: int | None, ts: float) -> None:
        meta = self.markets.get(cid)
        if meta is None:
            return
        self.now = ts
        for row in self.broker.settle(meta, winner, ts):
            self._log(ts, cid, row["rule"], "settle", f"outcome {row['outcome']} {'won' if row['won'] else 'lost'}",
                      row["outcome"], None, row["qty"], None, pnl=row["pnl"])
        if winner is not None:
            for r in self.rules:
                r.forget(cid)

    # ------------------------------------------------------------------ decisions
    def evaluate(self, cid: str, ts: float) -> None:
        meta = self.markets.get(cid)
        if meta is None or cid in self.broker.settled:
            return
        ctx = Ctx(ts, meta, self.books[cid], self.broker, self.p)
        intents: list[tuple[Intent, object]] = [(i, None) for i in self.risk.pre(self.broker, ts) if i.cid == cid]
        for r in self.rules:
            intents += [(i, r) for i in r.evaluate(ctx)]
        intents.sort(key=lambda x: x[0].priority)
        for it, rule in intents:
            if it.kind == "cancel":
                o = self.broker.cancel(it.oid)
                if o is not None:
                    self._log(ts, cid, it.rule, "cancel", it.reason, o.outcome, o.price, o.filled, o.oid)
                continue
            ok, why = self.risk.approve(it, ctx)
            if not ok:
                key, kind = (cid, it.rule), reason_kind(why)
                if self._last_reject.get(key) != kind:    # journal a rejection once per kind of reason, not every tick
                    self._log(ts, cid, it.rule, "reject", why, it.outcome, it.price, it.size, None, kind=kind)
                    self._last_reject[key] = kind
                if rule is not None:
                    rule.on_rejected(it)
                continue
            o = self.broker.place(meta, it.outcome, it.price, it.size, it.order_type, it.rule, it.tag, ts)
            self._log(ts, cid, it.rule, "place", it.reason, it.outcome, it.price, it.size, o.oid,
                      order_type=it.order_type)
            if rule is not None:
                rule.on_placed(it, o.oid)

    def _log(self, ts, cid, rule, action, reason, outcome, price, size, oid, **extra) -> None:
        self.journal.append({"ts": ts, "cid": cid, "rule": rule, "action": action, "reason": reason,
                             "outcome": outcome, "price": price, "size": size, "oid": oid, **extra})


def reason_kind(reason: str) -> str:
    """A rejection reason without its numbers ("R5: prices are 141s old (> 120s)" -> "R5: prices are Ns old (> Ns)")."""
    return re.sub(r"(?<![A-Za-z])\d+(?:\.\d+)?", "N", reason or "")
