"""Event-driven replay engine (simulation only — it never sends an order anywhere).

Order of operations for every event at time t:
  1. pending orders whose execution time (decision time + latency) is < t are filled against the book state
     at their execution time (all events <= exec time already applied);
  2. resting maker orders are checked against the event (tape print / crossed book);
  3. markets whose settlement time is <= t are settled (winner pays 1.0 per share, loser 0);
  4. the event is applied to the book;
  5. the strategy sees a read-only MarketView at time t and may return order intents.

Look-ahead guard: the view exposes only state already applied (nothing later than t), refuses any lookup
for a time > t (LookAheadError), and never exposes outcomes. Events must arrive in time order.
"""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from pmresearch.backtest.data import BacktestData, Event, universe_report
from pmresearch.backtest.models import FeeModel, FillModel, SlippageModel, TakerDelayModel
from pmresearch.config import Config


class LookAheadError(RuntimeError):
    pass


@dataclass
class OrderIntent:
    token_id: str
    side: str                  # BUY | SELL
    shares: float
    limit: float | None = None
    order_type: str = "taker"  # taker | maker
    tag: str = ""


@dataclass
class Order:
    oid: str
    intent: OrderIntent
    decision_ms: int
    exec_ms: int
    side: str
    limit: float
    remaining: float
    queue_ahead: float = 0.0
    resting: bool = False


@dataclass
class BacktestResult:
    equity: pd.DataFrame
    fills: pd.DataFrame
    rejections: pd.DataFrame
    metrics: dict
    params: dict = field(default_factory=dict)


class MarketView:
    """Read-only, point-in-time view handed to strategies."""

    def __init__(self, engine: "Engine"):
        self._e = engine

    @property
    def now_ms(self) -> int:
        return self._e.now_ms

    def _guard(self, ts_ms: int | None) -> None:
        if ts_ms is not None and ts_ms > self._e.now_ms:
            raise LookAheadError(f"lookup at {ts_ms} > now {self._e.now_ms}")

    def markets(self) -> list[str]:
        """Markets with replay data that have started (or have no start time) and have not reached their end time.
        A market without any event has no prices and cannot be traded, so it is never listed; scanning only these
        keeps a large market table (the whole Crypto catalogue) from making every event cost O(all markets)."""
        out = []
        for cid in self._e.replay_markets:
            m = self._e.data.markets[cid]
            if cid in self._e.settled:
                continue
            if m.start_ts_ms is not None and m.start_ts_ms > self.now_ms:
                continue
            if m.end_ts_ms is not None and m.end_ts_ms <= self.now_ms:
                continue
            out.append(cid)
        return out

    def tokens(self, cid: str) -> list[str]:
        return list(self._e.data.markets[cid].token_ids)

    def outcomes(self, cid: str) -> list[str]:
        return list(self._e.data.markets[cid].outcomes)

    def seconds_to_end(self, cid: str) -> float | None:
        end = self._e.data.markets[cid].end_ts_ms
        return None if end is None else (end - self.now_ms) / 1000.0

    def best_ask(self, token: str, at_ms: int | None = None) -> float | None:
        self._guard(at_ms)
        a = self._e.levels(token, "ask")
        return a[0][0] if a else None

    def best_bid(self, token: str, at_ms: int | None = None) -> float | None:
        self._guard(at_ms)
        b = self._e.levels(token, "bid")
        return b[0][0] if b else None

    def asks(self, token: str, depth: int = 10) -> list:
        return self._e.levels(token, "ask")[:depth]

    def bids(self, token: str, depth: int = 10) -> list:
        return self._e.levels(token, "bid")[:depth]

    def mid(self, token: str) -> float | None:
        b, a = self.best_bid(token), self.best_ask(token)
        return (a + b) / 2 if a is not None and b is not None else (a if b is None else b)

    def position(self, token: str) -> float:
        return self._e.pos.get(token, 0.0)

    def cash(self) -> float:
        return self._e.cash

    def fee_estimate(self, token: str, shares: float, price: float) -> float:
        return self._e.fee_for(token, shares, price, maker=False)

    def winner(self, cid: str):
        raise LookAheadError("outcomes are never visible to strategies")


class Engine:
    def __init__(self, cfg: Config, data: BacktestData, strategy, fee: FeeModel | None = None,
                 slip: SlippageModel | None = None, fill: FillModel | None = None, latency_ms: int | None = None,
                 scenario: str = "base", split: str = "full", taker_delay: TakerDelayModel | None = None):
        bt = cfg.get("backtest", {}) or {}
        self.cfg, self.data, self.strategy = cfg, data, strategy
        self.fee = fee or FeeModel.from_config(cfg)
        self.slip = slip or SlippageModel(float(bt.get("slippage_bps_no_depth", 20)))
        self.fill = fill or FillModel(float(bt.get("maker_fill_base_prob", 0.5)), seed=int(bt.get("seed", 7)))
        self.latency_ms = int(latency_ms if latency_ms is not None else bt.get("latency_ms", 250))
        self.taker_delay = taker_delay or TakerDelayModel.from_config(cfg)
        self.delays_applied: list[int] = []
        self.max_pos = float(bt.get("max_position_usd_per_market", 100.0))
        self.max_gross = float(bt.get("max_gross_usd", 1000.0))
        self.initial_cash = self.cash = float(bt.get("initial_cash", 1000.0))
        self.unresolved_mark = bt.get("unresolved_mark", "last_mid")
        self.mark_price = bt.get("mark_price", "mid")
        self.sample_ms = int(float(bt.get("equity_sample_seconds", 60)) * 1000)
        self.settle_after_end = bool(bt.get("settle_after_data_end", True))
        self.scenario, self.split = scenario, split
        self.now_ms = -1
        self.book: dict[str, dict] = {}            # token -> {"bid": {p: s}, "ask": {p: s}, "depth": bool}
        self.last_mid: dict[str, float] = {}
        self.pos: dict[str, float] = {}
        self.cost: dict[str, float] = {}           # cost basis per token (USDC incl. fees)
        self.pending: list[Order] = []
        self.resting: list[Order] = []
        self.settled: set[str] = set()
        self.fills: list[dict] = []
        self.rejects: list[dict] = []
        self.equity_rows: list[dict] = []
        self.settle_queue = sorted(((m.settle_ts_ms, cid) for cid, m in data.markets.items()
                                    if m.settle_ts_ms is not None and m.winner_token), key=lambda x: x[0])
        replay_tokens = {e.token_id for e in data.events}
        self.replay_markets = [cid for cid, m in data.markets.items() if replay_tokens.intersection(m.token_ids)]
        self.view = MarketView(self)
        self._last_sample = None

    # ------------------------------------------------------------------ book state
    def levels(self, token: str, side: str) -> list[tuple[float, float | None]]:
        b = self.book.get(token)
        if not b:
            return []
        lv = sorted(b[side].items(), key=lambda x: -x[0] if side == "bid" else x[0])
        lv = [(p, s) for p, s in lv if s is None or s > 0]
        return self.slip.adjust_levels(lv, side)

    def _apply(self, e: Event) -> None:
        if e.kind == "book":
            self.book[e.token_id] = {"bid": {p: s for p, s in (e.bids or [])}, "ask": {p: s for p, s in (e.asks or [])},
                                     "depth": e.has_depth}
        elif e.kind == "delta":
            b = self.book.setdefault(e.token_id, {"bid": {}, "ask": {}, "depth": True})
            if e.size and e.size > 0:
                b[e.side][e.price] = e.size
            else:
                b[e.side].pop(e.price, None)
        bb, ba = self.levels(e.token_id, "bid"), self.levels(e.token_id, "ask")
        if bb and ba:
            self.last_mid[e.token_id] = (bb[0][0] + ba[0][0]) / 2
        elif e.kind == "trade" and e.price is not None:
            self.last_mid[e.token_id] = e.price

    # ------------------------------------------------------------------ helpers
    def cid(self, token: str) -> str:
        return self.data.token_to_cid[token]

    def fee_for(self, token: str, shares: float, price: float, maker: bool, ts_ms: int | None = None) -> float:
        """Fee at the fill time: the dated schedule (fees.schedule) is looked up by time and market family."""
        m = self.data.markets[self.cid(token)]
        return self.fee.fee(shares, price, maker=maker, rate=m.fee_rate, exponent=m.fee_exponent,
                            taker_only=m.fee_taker_only, ts_ms=self.now_ms if ts_ms is None else ts_ms,
                            family=m.family)

    def _market_exposure(self, cid: str) -> float:
        return sum(self.cost.get(t, 0.0) for t in self.data.markets[cid].token_ids)

    def _gross(self) -> float:
        return sum(v for v in self.cost.values() if v > 0)

    def _reject(self, o: Order | OrderIntent, reason: str, ts: int) -> None:
        it = o.intent if isinstance(o, Order) else o
        self.rejects.append({"ts_ms": ts, "token_id": it.token_id, "side": it.side, "shares": it.shares,
                             "limit": it.limit, "order_type": it.order_type, "tag": it.tag, "reason": reason})

    def _record_fill(self, o: Order, shares: float, px: float, fee: float, slip_usd: float, maker: bool, ts: int) -> None:
        tok = o.intent.token_id
        sign = 1 if o.side == "BUY" else -1
        if o.side == "BUY":
            self.cash -= shares * px + fee
            self.cost[tok] = self.cost.get(tok, 0.0) + shares * px + fee
        else:
            held = self.pos.get(tok, 0.0)
            basis = self.cost.get(tok, 0.0) * (shares / held) if held > 0 else 0.0
            self.cost[tok] = self.cost.get(tok, 0.0) - basis
            self.cash += shares * px - fee
        self.pos[tok] = self.pos.get(tok, 0.0) + sign * shares
        o.remaining -= shares
        self.fills.append({"ts_ms": ts, "decision_ms": o.decision_ms, "oid": o.oid, "condition_id": self.cid(tok),
                           "token_id": tok, "side": o.side, "shares": shares, "price": px, "fee_usdc": fee,
                           "slippage_usdc": slip_usd, "maker": maker, "tag": o.intent.tag})

    # ------------------------------------------------------------------ execution
    def _execute(self, o: Order) -> None:
        tok, ts = o.intent.token_id, o.exec_ms
        m = self.data.markets[self.cid(tok)]
        if (m.end_ts_ms is not None and ts >= m.end_ts_ms) or self.cid(tok) in self.settled:
            return self._reject(o, "market_closed_before_execution", ts)
        if o.intent.order_type == "maker":
            same = self.levels(tok, "bid" if o.side == "BUY" else "ask")
            o.queue_ahead = next((s or 0.0 for p, s in same if abs(p - o.limit) < 1e-9), 0.0)
            o.resting = True
            self.resting.append(o)
            return None
        side_levels = self.levels(tok, "ask" if o.side == "BUY" else "bid")
        if not side_levels:
            return self._reject(o, "no_liquidity", ts)
        has_depth = bool(self.book.get(tok, {}).get("depth", False))
        shares = o.remaining
        if o.side == "SELL":
            shares = min(shares, max(self.pos.get(tok, 0.0), 0.0))
            if shares <= 0:
                return self._reject(o, "no_position_to_sell", ts)
        filled, px, slip_usd = self.slip.take(side_levels, shares, o.limit, "buy" if o.side == "BUY" else "sell", has_depth)
        if filled <= 0:
            return self._reject(o, "limit_not_marketable_at_execution", ts)
        fee = self.fee_for(tok, filled, px, maker=False, ts_ms=ts)
        if o.side == "BUY":
            if self.cash < filled * px + fee:
                return self._reject(o, "insufficient_cash", ts)
            if self._market_exposure(self.cid(tok)) + filled * px + fee > self.max_pos + 1e-9:
                return self._reject(o, "max_position_usd_per_market", ts)
            if self._gross() + filled * px + fee > self.max_gross + 1e-9:
                return self._reject(o, "max_gross_usd", ts)
        self._record_fill(o, filled, px, fee, slip_usd, False, ts)
        if o.remaining > 1e-9:
            self._reject(o, f"partial_fill_remaining_{o.remaining:.4f}", ts)
        return None

    def _check_resting(self, e: Event) -> None:
        keep = []
        for o in self.resting:
            if o.remaining <= 1e-9 or self.cid(o.intent.token_id) in self.settled:
                continue
            q = 0.0
            if e.kind == "trade" and e.token_id == o.intent.token_id and e.price is not None:
                q = self.fill.on_print(o, e.price, e.size or 0.0)
            elif e.kind in ("book", "delta") and e.token_id == o.intent.token_id:
                opp = self.levels(o.intent.token_id, "ask" if o.side == "BUY" else "bid")
                if opp and ((o.side == "BUY" and opp[0][0] <= o.limit) or (o.side == "SELL" and opp[0][0] >= o.limit)):
                    q = self.fill.on_cross(o)
            if q > 0 and o.side == "BUY":
                fee = self.fee_for(o.intent.token_id, q, o.limit, maker=True, ts_ms=e.ts_ms)
                cid = self.cid(o.intent.token_id)
                if (self.cash < q * o.limit + fee or self._market_exposure(cid) + q * o.limit > self.max_pos + 1e-9
                        or self._gross() + q * o.limit > self.max_gross + 1e-9):
                    self._reject(o, "limit_breach_on_maker_fill", e.ts_ms)
                    continue
                self._record_fill(o, q, o.limit, fee, 0.0, True, e.ts_ms)
            elif q > 0:
                q = min(q, max(self.pos.get(o.intent.token_id, 0.0), 0.0))
                if q > 0:
                    self._record_fill(o, q, o.limit, self.fee_for(o.intent.token_id, q, o.limit, True, e.ts_ms), 0.0,
                                      True, e.ts_ms)
            if o.remaining > 1e-9:
                keep.append(o)
        self.resting = keep

    def _settle_until(self, ts: int) -> None:
        while self.settle_queue and self.settle_queue[0][0] <= ts:
            sts, cid = self.settle_queue.pop(0)
            m = self.data.markets[cid]
            for tok in m.token_ids:
                q = self.pos.get(tok, 0.0)
                if abs(q) > 1e-12:
                    payout = q * (1.0 if tok == m.winner_token else 0.0)
                    self.cash += payout
                    self.fills.append({"ts_ms": sts, "decision_ms": sts, "oid": "SETTLE", "condition_id": cid,
                                       "token_id": tok, "side": "SETTLE", "shares": q,
                                       "price": 1.0 if tok == m.winner_token else 0.0, "fee_usdc": 0.0,
                                       "slippage_usdc": 0.0, "maker": False, "tag": "settlement"})
                self.pos[tok] = 0.0
                self.cost[tok] = 0.0
            self.settled.add(cid)
            self.resting = [o for o in self.resting if self.cid(o.intent.token_id) != cid]

    def _mark(self, tok: str) -> float:
        if self.mark_price == "bid":
            b = self.levels(tok, "bid")
            return b[0][0] if b else self.last_mid.get(tok, 0.0)
        return self.last_mid.get(tok, 0.0)

    def holdings_value(self) -> float:
        return sum(q * self._mark(t) for t, q in self.pos.items() if abs(q) > 1e-12)

    def _sample(self, ts: int, force: bool = False) -> None:
        if force or self._last_sample is None or ts - self._last_sample >= self.sample_ms:
            hv = self.holdings_value()
            self.equity_rows.append({"ts_ms": ts, "cash": self.cash, "holdings_value": hv, "equity": self.cash + hv})
            self._last_sample = ts

    # ------------------------------------------------------------------ main loop
    def run(self) -> BacktestResult:
        for e in self.data.events:
            if e.ts_ms < self.now_ms:
                raise LookAheadError(f"events out of order: {e.ts_ms} < {self.now_ms}")
            while self.pending and self.pending[0].exec_ms < e.ts_ms:
                o = self.pending.pop(0)
                self._settle_until(o.exec_ms)
                self._execute(o)
            self._settle_until(e.ts_ms)
            self.now_ms = e.ts_ms
            self._apply(e)
            self._check_resting(e)
            if e.kind in ("book", "delta"):
                for it in self.strategy.on_event(self.view, e) or []:
                    self._submit(it)
            self._sample(e.ts_ms, force=bool(self.fills and self.fills[-1]["ts_ms"] == e.ts_ms))
        end_ms = self.now_ms
        for o in self.pending:  # orders whose execution time falls after the data end are not filled
            self._reject(o, "no_data_after_decision", o.exec_ms)
        self.pending = []
        if self.settle_after_end and self.settle_queue:
            # no new decisions after the data end; positions held to resolution are paid at their settle time
            end_ms = max(end_ms, self.settle_queue[-1][0])
        self._settle_until(end_ms)
        unresolved_tokens = [t for t, q in self.pos.items() if abs(q) > 1e-12]
        if self.unresolved_mark == "zero":
            for t in unresolved_tokens:
                self.last_mid[t] = 0.0
        self._sample(end_ms, force=True)
        return self._result(unresolved_tokens, end_ms)

    def _submit(self, it: OrderIntent) -> None:
        if it.shares <= 0 or it.side not in ("BUY", "SELL") or it.token_id not in self.data.token_to_cid:
            return self._reject(it, "invalid_intent", self.now_ms)
        limit = it.limit if it.limit is not None else (0.999 if it.side == "BUY" else 0.001)
        delay = 0
        if it.order_type != "maker":   # platform taker delay applies to taker orders only, on top of latency
            delay = self.taker_delay.delay_ms(self.now_ms, self.data.markets[self.cid(it.token_id)].family)
            self.delays_applied.append(delay)
        o = Order(uuid.uuid4().hex[:12], it, self.now_ms, self.now_ms + self.latency_ms + delay, it.side, limit,
                  it.shares)
        self.pending.append(o)
        self.pending.sort(key=lambda x: x.exec_ms)
        return None

    def _result(self, unresolved_tokens: list[str], end_ms: int) -> BacktestResult:
        eq = pd.DataFrame(self.equity_rows)
        fills = pd.DataFrame(self.fills)
        rej = pd.DataFrame(self.rejects)
        m = summarize(eq, fills, self.initial_cash)
        uni = universe_report(self.data, end_ms)
        d = self.delays_applied
        m.update({"scenario": self.scenario, "split": self.split, "latency_ms": self.latency_ms,
                  "platform_taker_delay_ms_mean": float(np.mean(d)) if d else 0.0,
                  "platform_taker_delay_ms_max": int(max(d)) if d else 0,
                  "fee_schedule_entries": len(self.fee.schedule),
                  "fee_model": self.fee.model, "fee_multiplier": self.fee.multiplier,
                  "spread_add": self.slip.spread_add, "fill_prob": self.fill.prob,
                  "rejections": len(rej), "unresolved_positions_marked": len(unresolved_tokens),
                  "unresolved_mark": self.unresolved_mark, "data_source": self.data.source, **uni})
        return BacktestResult(eq, fills, rej, m, getattr(self.strategy, "params", {}))


def summarize(eq: pd.DataFrame, fills: pd.DataFrame, initial_cash: float) -> dict:
    out = {"initial_cash": initial_cash}
    if eq.empty:
        out.update(final_equity=initial_cash, total_pnl=0.0, return_frac=0.0, max_drawdown=0.0, sharpe_daily=float("nan"))
    else:
        e = eq["equity"].to_numpy()
        peak = np.maximum.accumulate(e)
        out["final_equity"] = float(e[-1])
        out["total_pnl"] = float(e[-1] - initial_cash)
        out["return_frac"] = out["total_pnl"] / initial_cash if initial_cash else float("nan")
        out["max_drawdown"] = float((peak - e).max())
        daily = eq.assign(d=pd.to_datetime(eq["ts_ms"], unit="ms").dt.floor("D")).groupby("d")["equity"].last()
        r = daily.pct_change().dropna()
        out["sharpe_daily"] = float(r.mean() / r.std() * math.sqrt(365)) if len(r) >= 2 and r.std() > 0 else float("nan")
    t = fills[fills["side"].isin(["BUY", "SELL"])] if not fills.empty else fills
    out["n_fills"] = int(len(t))
    out["fees_usdc"] = float(t["fee_usdc"].sum()) if not t.empty else 0.0
    out["slippage_usdc"] = float(t["slippage_usdc"].sum()) if not t.empty else 0.0
    out["maker_fills"] = int(t["maker"].sum()) if not t.empty else 0
    if not fills.empty:
        cf = fills.assign(cf=np.where(fills["side"] == "BUY", -(fills["shares"] * fills["price"] + fills["fee_usdc"]),
                                      np.where(fills["side"] == "SELL", fills["shares"] * fills["price"] - fills["fee_usdc"],
                                               fills["shares"] * fills["price"])))
        settled = set(fills.loc[fills["side"] == "SETTLE", "condition_id"])
        per = cf[cf["condition_id"].isin(settled)].groupby("condition_id")["cf"].sum()
        out["settled_markets_traded"] = int(len(per))
        out["win_rate_settled_markets"] = float((per > 0).mean()) if len(per) else float("nan")
    else:
        out["settled_markets_traded"], out["win_rate_settled_markets"] = 0, float("nan")
    return out


def result_to_row(res: BacktestResult, strategy: str, run_id: str | None = None) -> dict:
    return {"run_id": run_id or uuid.uuid4().hex[:16], "strategy": strategy, "scenario": res.metrics.get("scenario"),
            "split": res.metrics.get("split"), "params_json": json.dumps(res.params, default=str),
            "metrics_json": json.dumps(res.metrics, default=str),
            "started_at_utc": pd.Timestamp.now(tz="UTC").tz_localize(None)}
