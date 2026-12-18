"""Market state, simulated orders and the simulated broker. Nothing here sends an order anywhere.

Prices come either from trade prints (replay) or from a live book (paper). A binary market has two outcome tokens
whose books mirror each other: a bid on outcome k at b is also an ask on the other outcome at 1 - b, and the
matching engine fills a buy of one outcome against a buy of the other ("mint") when their prices add up to 1. So
every taker print says something about both books:

  taker BUY  outcome o at p  ->  ask(o) = p,  bid(1-o) = 1 - p   (a seller of 1-o at 1-p, from 1-o's side)
  taker SELL outcome o at p  ->  bid(o) = p,  ask(1-o) = 1 - p

Fill model (simulation, see `SimBroker.on_print`):
- a resting maker BUY of outcome k at L fills against later prints that SELL k, directly (taker SELL k at s) or
  through the mirror (taker BUY 1-k at q, i.e. s = 1 - q): strictly through our price (s < L) fills
  `through_share` of the print size, exactly at our price (s == L) only `queue_share` of it (we would be behind
  the orders already there), at our limit price. Only prints in a later second than the order became active count.
- a taker BUY of k with limit L fills on the first later print that shows an ask for k at or below L (taker BUY k
  at p, or taker SELL 1-k at q -> ask 1 - q), at that ask, up to the print size, after latency + platform taker
  delay; it is cancelled after `taker_ttl_s`. Taker fees come from the dated fee schedule (UNVERIFIED values).
Adverse selection is in the data: a maker bid fills exactly when someone sells into it.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field

EPS = 1e-9


@dataclass
class MarketMeta:
    condition_id: str
    token_ids: list            # [outcome 0 token, outcome 1 token]
    end_ts: float              # unix seconds
    start_ts: float | None = None   # round start (up/down: end - cadence)
    cadence: str | None = None
    asset: str | None = None
    family: str = "other"
    question: str = ""
    outcomes: list = field(default_factory=lambda: ["Up", "Down"])

    def outcome_of(self, token_id: str) -> int | None:
        try:
            return [str(t) for t in self.token_ids].index(str(token_id))
        except ValueError:
            return None


class Book:
    """Best bid / ask per outcome, from prints (replay) or from the live book (paper)."""

    def __init__(self):
        self.bid = [None, None]
        self.ask = [None, None]
        self.last = [None, None]
        self.updated = None        # unix seconds of the last update

    def on_print(self, o: int, taker_side: str, price: float, ts: float) -> None:
        o2 = 1 - o
        if taker_side == "BUY":
            self.ask[o], self.bid[o2] = price, 1.0 - price
        else:
            self.bid[o], self.ask[o2] = price, 1.0 - price
        self.last[o], self.last[o2] = price, 1.0 - price
        self.updated = ts

    def on_quote(self, o: int, bid: float | None, ask: float | None, ts: float) -> None:
        if bid is not None:
            self.bid[o] = bid
        if ask is not None:
            self.ask[o] = ask
        self.updated = ts

    def price(self, o: int) -> float | None:
        b, a = self.bid[o], self.ask[o]
        if b is not None and a is not None and a >= b:
            return (a + b) / 2
        return self.last[o] if self.last[o] is not None else (b if b is not None else a)

    def leader(self) -> int | None:
        p0, p1 = self.price(0), self.price(1)
        if p0 is None and p1 is None:
            return None
        if p0 is None:
            return 1 if p1 > 0.5 else 0
        if p1 is None:
            return 0 if p0 > 0.5 else 1
        return 0 if p0 >= p1 else 1

    def age(self, now: float) -> float:
        return math.inf if self.updated is None else now - self.updated


@dataclass
class SimOrder:
    oid: str
    cid: str
    outcome: int
    price: float               # limit
    size: float
    order_type: str            # maker | taker
    rule: str
    tag: str
    placed_ts: float
    active_ts: float
    expires_ts: float | None = None
    remaining: float = 0.0
    filled: float = 0.0
    cost: float = 0.0
    fees: float = 0.0
    status: str = "open"       # open | filled | cancelled | expired
    first_fill_ts: float | None = None

    @property
    def avg_price(self) -> float | None:
        return self.cost / self.filled if self.filled > EPS else None


def floor_tick(p: float, tick: float) -> float:
    return math.floor(p / tick + 1e-9) * tick


class SimBroker:
    """Orders, fills, positions and settlement for simulated trading (replay or paper)."""

    def __init__(self, fee_model=None, delay_model=None, through_share: float = 1.0, queue_share: float = 0.3,
                 latency_ms: int = 250, taker_ttl_s: float = 5.0):
        self.fee_model, self.delay_model = fee_model, delay_model
        self.through_share, self.queue_share = through_share, queue_share
        self.latency_s, self.taker_ttl_s = latency_ms / 1000.0, taker_ttl_s
        self.orders: dict[str, SimOrder] = {}
        self.open_by_cid: dict[str, set] = defaultdict(set)
        self.pos: dict[tuple, dict] = {}            # (cid, outcome, rule) -> {qty, cost, fees}
        self.fills: list[dict] = []
        self.settlements: list[dict] = []
        self.settled: set = set()
        self.realized_by_day: dict[str, float] = defaultdict(float)
        self._n = 0

    # ------------------------------------------------------------------ orders
    def place(self, meta: MarketMeta, outcome: int, price: float, size: float, order_type: str, rule: str,
              tag: str, now: float) -> SimOrder:
        self._n += 1
        delay = 0.0
        if order_type == "taker" and self.delay_model is not None:
            delay = self.delay_model.delay_ms(int(now * 1000), meta.family) / 1000.0
        o = SimOrder(oid=f"o{self._n}", cid=meta.condition_id, outcome=outcome, price=price, size=size,
                     order_type=order_type, rule=rule, tag=tag, placed_ts=now,
                     active_ts=now + self.latency_s + delay, remaining=size,
                     expires_ts=(now + self.latency_s + delay + self.taker_ttl_s) if order_type == "taker" else None)
        self.orders[o.oid] = o
        self.open_by_cid[o.cid].add(o.oid)
        return o

    def cancel(self, oid: str, status: str = "cancelled") -> SimOrder | None:
        o = self.orders.get(oid)
        if o is None or o.status != "open":
            return None
        o.status = status
        self.open_by_cid[o.cid].discard(oid)
        return o

    def open_orders(self, cid: str | None = None) -> list[SimOrder]:
        ids = self.open_by_cid.get(cid, set()) if cid is not None else {i for s in self.open_by_cid.values() for i in s}
        return [self.orders[i] for i in ids]

    def expire(self, now: float) -> list[SimOrder]:
        out = []
        for o in self.open_orders():
            if o.expires_ts is not None and now > o.expires_ts:
                self.cancel(o.oid, "expired")
                out.append(o)
        return out

    # ------------------------------------------------------------------ fills
    def _fee(self, meta: MarketMeta, shares: float, price: float, maker: bool, ts: float) -> float:
        if self.fee_model is None:
            return 0.0
        return float(self.fee_model.fee(shares, price, maker=maker, ts_ms=int(ts * 1000), family=meta.family))

    def _fill(self, o: SimOrder, meta: MarketMeta, qty: float, price: float, ts: float, via: str) -> None:
        fee = self._fee(meta, qty, price, o.order_type == "maker", ts)
        o.filled += qty
        o.remaining -= qty
        o.cost += qty * price
        o.fees += fee
        o.first_fill_ts = o.first_fill_ts if o.first_fill_ts is not None else ts
        if o.remaining <= EPS:
            o.remaining = 0.0
            o.status = "filled"
            self.open_by_cid[o.cid].discard(o.oid)
        p = self.pos.setdefault((o.cid, o.outcome, o.rule), {"qty": 0.0, "cost": 0.0, "fees": 0.0})
        p["qty"] += qty
        p["cost"] += qty * price
        p["fees"] += fee
        self.fills.append({"ts": ts, "cid": o.cid, "oid": o.oid, "rule": o.rule, "tag": o.tag, "outcome": o.outcome,
                           "order_type": o.order_type, "price": price, "qty": qty, "fee": fee, "via": via})

    def on_print(self, meta: MarketMeta, o_print: int, taker_side: str, price: float, size: float,
                 ts: float) -> list[SimOrder]:
        """Fill our open orders of this market against one taker print. Returns orders that got a fill."""
        touched = []
        avail = float(size)
        if avail <= 0:
            return touched
        # makers first, best price first (a seller hits the highest bid first)
        orders = sorted(self.open_orders(meta.condition_id), key=lambda x: (x.order_type != "maker", -x.price))
        for o in orders:
            if avail <= EPS or ts <= o.placed_ts or ts < o.active_ts:
                continue
            k = o.outcome
            if o.order_type == "maker":
                if o_print == k and taker_side == "SELL":
                    s = price
                elif o_print == 1 - k and taker_side == "BUY":
                    s = 1.0 - price
                else:
                    continue
                if s < o.price - EPS:
                    q = min(o.remaining, avail * self.through_share)
                elif abs(s - o.price) <= EPS:
                    q = min(o.remaining, avail * self.queue_share)
                else:
                    continue
                if q > EPS:
                    self._fill(o, meta, q, o.price, ts, "through" if s < o.price - EPS else "at_price")
                    avail -= q
                    touched.append(o)
            else:
                if o.expires_ts is not None and ts > o.expires_ts:
                    continue
                if o_print == k and taker_side == "BUY":
                    a = price
                elif o_print == 1 - k and taker_side == "SELL":
                    a = 1.0 - price
                else:
                    continue
                if a <= o.price + EPS:
                    q = min(o.remaining, avail)
                    if q > EPS:
                        self._fill(o, meta, q, a, ts, "taker")
                        avail -= q
                        touched.append(o)
        return touched

    def on_book(self, meta: MarketMeta, o_book: int, bid: float | None, ask: float | None, ts: float) -> list[SimOrder]:
        """Live book: a taker order fills at the best ask when it is at or below the limit (size not known, the
        order is assumed to fit at the top of book); a maker bid at or above the best ask would have crossed and
        fills as a taker would, at the ask."""
        touched = []
        for o in list(self.open_orders(meta.condition_id)):
            if o.outcome != o_book or ask is None or ts < o.active_ts or ts <= o.placed_ts:
                continue
            if o.order_type == "taker" and (o.expires_ts is None or ts <= o.expires_ts) and ask <= o.price + EPS:
                self._fill(o, meta, o.remaining, ask, ts, "taker_book")
                touched.append(o)
        return touched

    # ------------------------------------------------------------------ positions, settlement
    def market_exposure(self, cid: str) -> float:
        held = sum(p["cost"] + max(p["fees"], 0.0) for (c, _, _), p in self.pos.items() if c == cid)
        if cid in self.settled:
            held = 0.0
        return held + sum(o.remaining * o.price for o in self.open_orders(cid))

    def gross_exposure(self) -> float:
        cids = {c for (c, _, _) in self.pos} | set(self.open_by_cid)
        return sum(self.market_exposure(c) for c in cids if c not in self.settled)

    def filled_qty(self, oid: str | None) -> float:
        o = self.orders.get(oid) if oid else None
        return o.filled if o else 0.0

    def settle(self, meta: MarketMeta, winner: int | None, ts: float) -> list[dict]:
        """Pay 1 per share of the winning outcome, 0 otherwise; cancel what is still open. winner None: unresolved
        (left open, nothing paid)."""
        cid = meta.condition_id
        for o in self.open_orders(cid):
            self.cancel(o.oid, "cancelled")
        if winner is None or cid in self.settled:
            return []
        self.settled.add(cid)
        day = _day(ts)
        rows = []
        for (c, k, rule), p in list(self.pos.items()):
            if c != cid or p["qty"] <= EPS:
                continue
            payout = p["qty"] if k == winner else 0.0
            pnl = payout - p["cost"] - p["fees"]
            self.realized_by_day[day] += pnl
            rows.append({"ts": ts, "day": day, "cid": cid, "rule": rule, "outcome": k, "won": k == winner,
                         "qty": p["qty"], "cost": p["cost"], "fees": p["fees"], "payout": payout, "pnl": pnl,
                         "end_ts": meta.end_ts, "cadence": meta.cadence, "asset": meta.asset})
        self.settlements.extend(rows)
        return rows

    def realized_today(self, now: float) -> float:
        return self.realized_by_day.get(_day(now), 0.0)


def _day(ts: float) -> str:
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%d")
