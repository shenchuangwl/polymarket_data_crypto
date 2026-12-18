"""Risk manager: R3 (no longshots), R4 (size and loss limits), R5 (data and timing guards).

It runs before the rules' exits and entries. `pre` returns risk intents (cancel every open entry order once the
daily loss stop is hit); `approve` checks each new order. Sizes are fixed per rule, so nothing scales up after a
loss (R4); a rejected order is journaled with the reason.
"""

from __future__ import annotations

from pmresearch.strategy.core import EPS, SimBroker
from pmresearch.strategy.params import StrategyParams
from pmresearch.strategy.rules import RISK, Ctx, Intent

BASE_SIZE = {"R1": lambda p: p.pair.shares_per_leg, "R2": lambda p: p.favorite.shares, "R6": lambda p: p.mid.shares}


class RiskManager:
    def __init__(self, params: StrategyParams, live: bool = False):
        self.p = params
        self.live = live
        self.stopped_days: set = set()

    def stopped(self, broker: SimBroker, now: float) -> bool:
        from pmresearch.strategy.core import _day
        day = _day(now)
        if day in self.stopped_days:
            return True
        if broker.realized_today(now) <= -abs(self.p.risk.daily_loss_stop_usdc) + EPS:
            self.stopped_days.add(day)
            return True
        return False

    def pre(self, broker: SimBroker, now: float) -> list[Intent]:
        """R4 daily stop: cancel open orders that would open new exposure. Second legs of R1 pairs stay (they
        reduce exposure)."""
        if not self.stopped(broker, now):
            return []
        return [Intent("cancel", "R4", "R4: daily loss stop reached, cancel open entry orders", o.cid, RISK, oid=o.oid)
                for o in broker.open_orders() if o.tag != "pair_leg2"]

    def approve(self, it: Intent, ctx: Ctx) -> tuple[bool, str]:
        r, b = self.p.risk, ctx.broker
        if it.kind != "place":
            return True, ""
        if it.price is None or it.size <= EPS or not (0.0 < it.price < 1.0):
            return False, "invalid order"
        if ctx.secs_to_end <= r.min_secs_to_end:
            return False, f"R5: {ctx.secs_to_end:.0f}s to the end <= {r.min_secs_to_end:g}s"
        stale = r.stale_book_s if self.live else r.stale_price_s
        age = ctx.book.age(ctx.now)
        if age > stale:
            return False, f"R5: prices are {age:.0f}s old (> {stale:g}s)"
        if it.price < r.no_buy_below - EPS and not it.tag.startswith("pair_leg"):
            return False, f"R3: no buys below {r.no_buy_below} (price {it.price:.3f})"
        base = BASE_SIZE.get(it.rule)
        if r.no_size_up_after_loss and base is not None and it.size > base(self.p) + EPS:
            return False, f"R4: size {it.size:g} above the fixed size {base(self.p):g}"
        if it.tag != "pair_leg2" and self.stopped(b, ctx.now):
            return False, "R4: daily loss stop reached"
        notional = it.price * it.size
        if b.market_exposure(it.cid) + notional > r.max_usdc_per_market + EPS:
            return False, f"R4: market exposure would exceed {r.max_usdc_per_market:g} USDC"
        if it.tag != "pair_leg2" and b.gross_exposure() + notional > r.max_gross_usdc + EPS:
            return False, f"R4: gross exposure would exceed {r.max_gross_usdc:g} USDC"
        if it.tag == "pair_leg1":
            unhedged = _unhedged(b, it.cid)
            if unhedged + it.size > self.p.pair.max_unhedged_shares + EPS:
                return False, f"R1: unhedged shares would exceed {self.p.pair.max_unhedged_shares:g}"
        return True, ""


def _unhedged(b: SimBroker, cid: str) -> float:
    q = [0.0, 0.0]
    for (c, k, rule), p in b.pos.items():
        if c == cid and rule == "R1":
            q[k] += p["qty"]
    return abs(q[0] - q[1])
