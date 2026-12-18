"""Trading rules R1, R2, R6 (stage D/E report, section 4). Each rule looks at one market and returns intents:
place a buy, or cancel an order. Rules never see outcomes; the risk manager (risk.py) approves every new order.

Priority inside one evaluation: risk (0) > exit (1) > entry (2). Every action is written to the decision journal
with the rule id and the reason.

R1 pair (maker): in the entry window of a round, if one outcome's best bid is between cheap_leg_min and
   cheap_leg_max, bid for it (first leg). When it fills, cancel what is left of it and bid for the other outcome at
   most target_pair_cost - (first leg average) and 1 - min_lock_margin - (first leg average), for the filled size
   (second leg). If the second leg is not filled within leg_timeout_s, cancel it and hold the unhedged first leg to
   resolution (counted and reported separately).
R2 favorite: in rounds of the configured cadences, within window_s of the end, when the leader's best bid (maker) or
   best ask (taker) is in [min_price, max_price], buy `shares` of the leader once per market and hold to resolution.
R6 mid favorite (candidate): the same with the 0.60-0.80 band.
"""

from __future__ import annotations

from dataclasses import dataclass

from pmresearch.strategy.core import EPS, Book, MarketMeta, SimBroker, floor_tick
from pmresearch.strategy.params import CADENCE_SECONDS, StrategyParams

RISK, EXIT, ENTRY = 0, 1, 2


@dataclass
class Intent:
    kind: str                  # place | cancel
    rule: str
    reason: str
    cid: str
    priority: int = ENTRY
    outcome: int | None = None
    price: float | None = None
    size: float = 0.0
    order_type: str = "maker"
    oid: str | None = None
    tag: str = ""


@dataclass
class Ctx:
    now: float
    meta: MarketMeta
    book: Book
    broker: SimBroker
    params: StrategyParams

    @property
    def secs_to_end(self) -> float:
        return self.meta.end_ts - self.now

    @property
    def since_start(self) -> float | None:
        return None if self.meta.start_ts is None else self.now - self.meta.start_ts


def _eligible(meta: MarketMeta, cadences: list, assets: list) -> bool:
    return meta.cadence in cadences and (not assets or meta.asset in assets)


class Rule:
    rule_id = "R?"

    def __init__(self, params: StrategyParams):
        self.p = params
        self.state: dict[str, dict] = {}

    def evaluate(self, ctx: Ctx) -> list[Intent]:  # pragma: no cover - interface
        return []

    def forget(self, cid: str) -> None:
        self.state.pop(cid, None)

    def on_placed(self, intent: "Intent", oid: str) -> None:
        pass

    def on_rejected(self, intent: "Intent") -> None:
        pass


class LeaderBuy(Rule):
    """R2 / R6: buy the leader once per market when its price is in a band, near the end."""

    def __init__(self, params: StrategyParams, rule_id: str, section: str):
        super().__init__(params)
        self.rule_id, self.section = rule_id, section

    @property
    def rp(self):
        return getattr(self.p, self.section)

    def evaluate(self, ctx: Ctx) -> list[Intent]:
        rp, ex = self.rp, self.p.execution
        m = ctx.meta
        if not rp.enabled or not _eligible(m, rp.cadences, self.p.assets):
            return []
        st = self.state.setdefault(m.condition_id, {"oid": None, "done": False})
        out = []
        if st["oid"]:
            o = ctx.broker.orders.get(st["oid"])
            if o is not None and o.status == "open" and ctx.secs_to_end <= self.p.risk.min_secs_to_end:
                out.append(Intent("cancel", self.rule_id, "R5: too close to the end, cancel the unfilled rest",
                                  m.condition_id, EXIT, oid=o.oid))
            return out
        if st["done"] or ctx.secs_to_end > rp.window_s or ctx.secs_to_end <= self.p.risk.min_secs_to_end:
            return out
        lead = ctx.book.leader()
        if lead is None:
            return out
        bid, ask = ctx.book.bid[lead], ctx.book.ask[lead]
        if rp.order_type == "maker":
            ref = bid
            if ref is None or not (rp.min_price - EPS <= ref <= rp.max_price + EPS):
                return out
            px = ref + rp.improve_ticks * ex.tick
            if ask is not None:
                px = min(px, ask - ex.tick)           # never cross: a maker bid stays below the ask
            px = round(min(px, rp.max_price), 6)
            if px < rp.min_price - EPS:
                return out
            reason = f"{self.rule_id}: leader bid {ref:.3f} in [{rp.min_price}, {rp.max_price}], {ctx.secs_to_end:.0f}s left"
        else:
            ref = ask
            if ref is None or not (rp.min_price - EPS <= ref <= rp.max_price + EPS):
                return out
            px = round(rp.max_price, 6)              # marketable limit: fill at the ask, never above max_price
            reason = f"{self.rule_id}: leader ask {ref:.3f} in [{rp.min_price}, {rp.max_price}], {ctx.secs_to_end:.0f}s left"
        st["done"] = True
        out.append(Intent("place", self.rule_id, reason, m.condition_id, ENTRY, outcome=lead, price=px,
                          size=rp.shares, order_type=rp.order_type, tag=self.section))
        return out

    def on_placed(self, intent: Intent, oid: str) -> None:
        st = self.state.get(intent.cid)
        if st is not None:
            st["oid"] = oid

    def on_rejected(self, intent: Intent) -> None:
        st = self.state.get(intent.cid)
        if st is not None:
            st["done"] = False             # the signal may still be valid on a later evaluation


class PairMaker(Rule):
    """R1: cheap leg first, then the other leg at a locked pair cost; unhedged leg held on timeout."""
    rule_id = "R1"

    def _window(self, cadence: str | None) -> tuple[float, float, float]:
        rp = self.p.pair
        if cadence == "5m":
            return rp.entry_start_s_5m, rp.entry_end_s_5m, rp.leg_timeout_s_5m
        return rp.entry_start_s, rp.entry_end_s, rp.leg_timeout_s

    def evaluate(self, ctx: Ctx) -> list[Intent]:
        rp, ex = self.p.pair, self.p.execution
        m = ctx.meta
        if not rp.enabled or not _eligible(m, rp.cadences, self.p.assets) or m.start_ts is None:
            return []
        st = self.state.setdefault(m.condition_id, {"phase": "idle", "cheap": None, "leg1": None, "leg2": None,
                                                    "t_fill": None, "sets": 0})
        start_s, end_s, timeout = self._window(m.cadence)
        since = ctx.since_start
        b = ctx.broker
        out: list[Intent] = []
        late = ctx.secs_to_end <= self.p.risk.min_secs_to_end
        if st["phase"] == "leg1":
            o1 = b.orders.get(st["leg1"])
            if o1 is not None and o1.filled > EPS:
                if o1.status == "open":
                    out.append(Intent("cancel", "R1", "R1: first leg filled, cancel its rest (one set per cycle)",
                                      m.condition_id, EXIT, oid=o1.oid))
                p1 = o1.avg_price
                px = floor_tick(min(rp.target_pair_cost - p1, 1.0 - rp.min_lock_margin - p1), ex.tick)
                st.update(phase="leg2", t_fill=o1.first_fill_ts, leg2_size=o1.filled)
                if px <= EPS or late:
                    st["phase"] = "done"
                    return out
                out.append(Intent("place", "R1", f"R1: second leg, first leg {o1.filled:g} @ {p1:.3f}; bid {px:.2f} "
                                                 f"keeps the set <= {rp.target_pair_cost}", m.condition_id, ENTRY,
                                  outcome=1 - st["cheap"], price=round(px, 6), size=o1.filled, order_type="maker",
                                  tag="pair_leg2"))
                return out
            if o1 is not None and o1.status == "open" and (since > end_s or late):
                out.append(Intent("cancel", "R1", "R1: entry window over, first leg not filled", m.condition_id,
                                  EXIT, oid=o1.oid))
                st["phase"] = "done"
            elif o1 is None or o1.status != "open":
                st["phase"] = "done"
            return out
        if st["phase"] == "leg2":
            o2 = b.orders.get(st["leg2"]) if st["leg2"] else None
            if o2 is None:
                return out
            if o2.remaining <= EPS:
                st["sets"] += 1
                st.update(phase="idle" if st["sets"] < rp.max_sets_per_market else "done", leg1=None, leg2=None)
                return out
            if o2.status == "open" and (ctx.now - st["t_fill"] > timeout or late):
                why = "leg timeout" if not late else "too close to the end"
                out.append(Intent("cancel", "R1", f"R1: {why}; hold {o2.remaining:g} unhedged first-leg shares to "
                                                  "resolution", m.condition_id, EXIT, oid=o2.oid))
                st["phase"] = "done"
            elif o2.status != "open":
                st["phase"] = "done"
            return out
        if st["phase"] != "idle" or since is None or not (start_s <= since <= end_s) or late:
            return out
        cands = [(ctx.book.bid[k], k) for k in (0, 1)
                 if ctx.book.bid[k] is not None and rp.cheap_leg_min - EPS <= ctx.book.bid[k] <= rp.cheap_leg_max + EPS]
        if not cands:
            return out
        bid, k = min(cands)
        px = round(min(bid, rp.cheap_leg_max), 6)
        ask = ctx.book.ask[k]
        if ask is not None and px >= ask - EPS:
            px = round(ask - ex.tick, 6)
        if px < rp.cheap_leg_min - EPS:
            return out
        st.update(phase="leg1", cheap=k)
        out.append(Intent("place", "R1", f"R1: first leg, outcome {k} bid {bid:.3f} in [{rp.cheap_leg_min}, "
                                         f"{rp.cheap_leg_max}], {since:.0f}s after the start", m.condition_id, ENTRY,
                          outcome=k, price=px, size=rp.shares_per_leg, order_type="maker", tag="pair_leg1"))
        return out

    def on_placed(self, intent: Intent, oid: str) -> None:
        st = self.state.get(intent.cid)
        if st is None:
            return
        if intent.tag == "pair_leg1":
            st["leg1"] = oid
        elif intent.tag == "pair_leg2":
            st["leg2"] = oid

    def on_rejected(self, intent: Intent) -> None:
        st = self.state.get(intent.cid)
        if st is not None and intent.tag == "pair_leg1":
            st["phase"] = "idle"            # try again on a later evaluation
        elif st is not None and intent.tag == "pair_leg2":
            st["phase"] = "done"            # first leg stays unhedged


def make_rules(params: StrategyParams) -> list[Rule]:
    return [PairMaker(params), LeaderBuy(params, "R2", "favorite"), LeaderBuy(params, "R6", "mid")]


def cadence_seconds(cadence: str | None) -> float | None:
    return CADENCE_SECONDS.get(cadence) if cadence else None
