"""Baseline strategies for the replay backtest. They emit simulated order intents only.

PairCostArbitrage (route A in the user's notes): when ask_yes + ask_no (+ estimated taker fees per set) is at
or below target_pair_cost and enough time remains, buy one share of each outcome per set and hold both to
resolution (one side pays 1.0). Leg risk is real in the replay: each leg executes after latency at the book
then in force, so one leg can miss. Taker legs are marketable limit orders at ask + max_slippage.

LateWindowFavorite: in the last `window_seconds` before the market end time, buy the outcome whose ask lies in
[min_price, max_price] once per market, and hold to resolution.
"""

from __future__ import annotations

from pmresearch.backtest.engine import MarketView, OrderIntent


class Strategy:
    name = "base"

    def __init__(self, **params):
        self.params = params

    def on_event(self, view: MarketView, event) -> list[OrderIntent]:  # pragma: no cover - interface
        return []


class PairCostArbitrage(Strategy):
    name = "pair_cost"

    def __init__(self, target_pair_cost: float = 0.98, shares_per_leg: float = 10, min_seconds_to_expiry: float = 60,
                 max_sets_per_market: int = 5, order_type: str = "taker", max_slippage: float = 0.01, **_):
        super().__init__(target_pair_cost=target_pair_cost, shares_per_leg=shares_per_leg,
                         min_seconds_to_expiry=min_seconds_to_expiry, max_sets_per_market=max_sets_per_market,
                         order_type=order_type, max_slippage=max_slippage)
        self.sets: dict[str, int] = {}
        self.last_signal_ms: dict[str, int] = {}

    def on_event(self, view: MarketView, event) -> list[OrderIntent]:
        p = self.params
        out: list[OrderIntent] = []
        for cid in view.markets():
            toks = view.tokens(cid)
            if len(toks) != 2 or event.token_id not in toks:
                continue
            if self.sets.get(cid, 0) >= p["max_sets_per_market"]:
                continue
            ttl = view.seconds_to_end(cid)
            if ttl is not None and ttl < p["min_seconds_to_expiry"]:
                continue
            # one signal per market per latency window, so a burst of updates cannot stack orders
            if view.now_ms - self.last_signal_ms.get(cid, -10**15) < 1000:
                continue
            q = float(p["shares_per_leg"])
            if p["order_type"] == "maker":
                b0, b1 = view.best_bid(toks[0]), view.best_bid(toks[1])
                if b0 is None or b1 is None or b0 + b1 > p["target_pair_cost"]:
                    continue
                legs = [(toks[0], b0), (toks[1], b1)]
            else:
                a0, a1 = view.best_ask(toks[0]), view.best_ask(toks[1])
                if a0 is None or a1 is None:
                    continue
                fees = (view.fee_estimate(toks[0], q, a0) + view.fee_estimate(toks[1], q, a1)) / q
                if a0 + a1 + fees > p["target_pair_cost"]:
                    continue
                legs = [(toks[0], a0), (toks[1], a1)]
            self.sets[cid] = self.sets.get(cid, 0) + 1
            self.last_signal_ms[cid] = view.now_ms
            for tok, px in legs:
                lim = px if p["order_type"] == "maker" else min(0.999, px + p["max_slippage"])
                out.append(OrderIntent(tok, "BUY", q, limit=lim, order_type=p["order_type"], tag=f"pair_set_{self.sets[cid]}"))
        return out


class LateWindowFavorite(Strategy):
    name = "late_favorite"

    def __init__(self, min_price: float = 0.90, max_price: float = 0.98, window_seconds: float = 120,
                 shares: float = 10, max_slippage: float = 0.01, **_):
        super().__init__(min_price=min_price, max_price=max_price, window_seconds=window_seconds, shares=shares,
                         max_slippage=max_slippage)
        self.done: set[str] = set()

    def on_event(self, view: MarketView, event) -> list[OrderIntent]:
        p = self.params
        out: list[OrderIntent] = []
        for cid in view.markets():
            if cid in self.done or event.token_id not in view.tokens(cid):
                continue
            ttl = view.seconds_to_end(cid)
            if ttl is None or ttl <= 0 or ttl > p["window_seconds"]:
                continue
            best = None
            for tok in view.tokens(cid):
                a = view.best_ask(tok)
                if a is not None and p["min_price"] <= a <= p["max_price"] and (best is None or a > best[1]):
                    best = (tok, a)
            if best:
                self.done.add(cid)
                lim = min(0.999, best[1] + p["max_slippage"])
                out.append(OrderIntent(best[0], "BUY", float(p["shares"]), limit=lim, tag="late_favorite"))
        return out


STRATEGIES = {PairCostArbitrage.name: PairCostArbitrage, LateWindowFavorite.name: LateWindowFavorite}


def make_strategy(name: str, params: dict | None = None) -> Strategy:
    if name not in STRATEGIES:
        raise KeyError(f"unknown strategy {name!r}; available: {sorted(STRATEGIES)}")
    return STRATEGIES[name](**(params or {}))
