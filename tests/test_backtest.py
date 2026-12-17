# SYNTHETIC TEST FIXTURE — not real Polymarket data
from __future__ import annotations

import json

import pandas as pd
import pytest

from fixtures.synthetic import T0, book_rows, pair_books, updown_market
from pmresearch.backtest import (FeeModel, FillModel, LookAheadError, MarketView, OrderIntent, build_data,
                                 run_one, run_scenarios)
from pmresearch.backtest.engine import Engine
from pmresearch.backtest.runner import run_splits, walk_forward_bounds
from pmresearch.backtest.strategies import Strategy

MS = 1000


@pytest.fixture
def cfg(cfg):
    """These tests model costs explicitly: the dated fee schedule and platform taker delay from config.yaml
    (unverified, effective-date based) are switched off here and tested on their own in test_fee_schedule.py."""
    return cfg.with_overrides({"fees.schedule": [], "backtest.platform_taker_delay": []})


def _world(winner=0, minutes=15, fee_rate=None):
    mk = pd.DataFrame([updown_market("c1", T0, minutes=minutes, winner=winner, fee_rate=fee_rate)])
    snap = pd.DataFrame(pair_books("c1", T0, seconds=minutes * 60 - 30))
    return build_data(mk, None, snap)


def test_fee_and_slippage_models():
    f = FeeModel("power", rate=0.1, exponent=1.0)
    assert f.fee(10, 0.5) == pytest.approx(10 * 0.1 * 0.25)
    assert f.fee(10, 0.5, maker=True) == 0.0                     # taker-only
    assert FeeModel("legacy_min", bps=100).fee(10, 0.3) == pytest.approx(0.01 * 0.3 * 10)
    assert FeeModel("power", rate=0.1, multiplier=2).fee(10, 0.5) == pytest.approx(0.5)


def test_pair_cost_profits_without_costs_and_fees_reduce_pnl(cfg):
    base = run_one(cfg, _world(), "pair_cost")
    assert base.metrics["n_fills"] == 10                          # 5 sets x 2 legs
    assert base.metrics["total_pnl"] == pytest.approx(5 * 10 * (1 - 0.95))
    fee_cfg = cfg.with_overrides({"fees.power.rate": 0.02})
    fee = run_one(fee_cfg, _world(), "pair_cost")
    assert fee.metrics["fees_usdc"] > 0
    assert fee.metrics["total_pnl"] < base.metrics["total_pnl"]
    x2 = run_one(fee_cfg, _world(), "pair_cost", scenario="fees_x2")
    assert x2.metrics["total_pnl"] < fee.metrics["total_pnl"]


def test_slippage_reduces_pnl(cfg):
    mk = pd.DataFrame([updown_market("c1", T0, winner=0)])
    ph = pd.DataFrame([{"token_id": t, "ts_unix": int(T0.timestamp()) + s, "price": p}
                       for s in range(0, 600, 30) for t, p in (("c1-up", 0.46), ("c1-down", 0.47))])
    d = build_data(mk, None, None, ph, half_spread=0.005)        # no depth -> bps slippage model
    r0 = run_one(cfg.with_overrides({"backtest.slippage_bps_no_depth": 0}), d, "pair_cost")
    r1 = run_one(cfg.with_overrides({"backtest.slippage_bps_no_depth": 50}), d, "pair_cost")
    assert r0.metrics["n_fills"] > 0 and r1.metrics["slippage_usdc"] > 0
    assert r1.metrics["total_pnl"] < r0.metrics["total_pnl"]
    wide = run_one(cfg, _world(), "pair_cost", scenario="spread_widen_2ticks")
    assert wide.metrics["total_pnl"] <= run_one(cfg, _world(), "pair_cost").metrics["total_pnl"]


def test_decisions_do_not_depend_on_future_data_or_outcomes(cfg):
    full = run_one(cfg, _world(winner=0), "pair_cost")
    flipped = run_one(cfg, _world(winner=1), "pair_cost")
    trades = lambda r: r.fills[r.fills["side"] != "SETTLE"][["ts_ms", "token_id", "shares", "price"]].reset_index(drop=True)
    pd.testing.assert_frame_equal(trades(full), trades(flipped))   # outcome cannot leak into decisions
    d = _world()
    cut = int(T0.value // 1_000_000) + 45 * MS
    short = d.window(None, cut)
    trunc = run_one(cfg, short, "pair_cost")
    a = trades(full)
    b = trades(trunc)
    early = short.span_ms()[1]  # fills executed before the shorter data ends must be identical
    pd.testing.assert_frame_equal(a[a["ts_ms"] <= early].reset_index(drop=True), b[b["ts_ms"] <= early].reset_index(drop=True))
    assert len(a[a["ts_ms"] <= early]) > 0


class Peeker(Strategy):
    name = "peeker"

    def __init__(self):
        super().__init__()
        self.errors = []

    def on_event(self, view: MarketView, event):
        for fn in (lambda: view.winner("c1"), lambda: view.best_ask("c1-up", at_ms=view.now_ms + 1)):
            try:
                fn()
            except LookAheadError as exc:
                self.errors.append(str(exc))
        return []


def test_view_refuses_future_and_outcome_lookups(cfg):
    p = Peeker()
    Engine(cfg, _world(), p).run()
    assert p.errors and all("now" in e or "never visible" in e for e in p.errors)


def test_view_lists_only_markets_with_replay_data(cfg):
    """The whole catalogue can sit in data.markets; only markets with events are offered to strategies (a market
    without prices cannot be traded) and the universe used by the survivorship guard is unchanged."""
    mk = pd.DataFrame([updown_market("c1", T0, winner=0)] + [updown_market(f"x{i}", T0) for i in range(50)])
    d = build_data(mk, None, pd.DataFrame(pair_books("c1", T0, seconds=15 * 60 - 30)))
    seen = set()

    class Lister(Strategy):
        name = "lister"

        def on_event(self, view, event):
            seen.update(view.markets())
            return []

    res = Engine(cfg, d, Lister()).run()
    assert seen == {"c1"} and len(d.markets) == 51
    assert res.metrics["markets"] == 51                       # survivorship universe unchanged


def test_out_of_order_events_raise(cfg):
    d = _world()
    d.events = list(reversed(d.events))
    with pytest.raises(LookAheadError):
        Engine(cfg, d, Peeker()).run()


def test_unresolved_markets_are_kept_and_marked(cfg):
    r = run_one(cfg, _world(winner=None), "pair_cost")
    assert r.metrics["unresolved_in_window"] == 1 and r.metrics["resolved_in_window"] == 0
    assert r.metrics["unresolved_positions_marked"] == 2


def test_latency_can_make_an_order_miss(cfg):
    mk = pd.DataFrame([updown_market("c1", T0, winner=0)])
    t0 = int(T0.value // 1_000_000)
    snap = pd.DataFrame([book_rows("c1-up", t0, [[0.46, 100]], [[0.47, 100]]),
                         book_rows("c1-down", t0 + 1, [[0.47, 100]], [[0.48, 100]]),
                         book_rows("c1-up", t0 + 100, [[0.55, 100]], [[0.56, 100]]),   # ask jumps 100 ms later
                         book_rows("c1-up", t0 + 5000, [[0.55, 100]], [[0.56, 100]])])
    d = build_data(mk, None, snap)
    slow = run_one(cfg.with_overrides({"backtest.latency_ms": 250}), d, "pair_cost", {"max_sets_per_market": 1})
    fast = run_one(cfg.with_overrides({"backtest.latency_ms": 50}), d, "pair_cost", {"max_sets_per_market": 1})
    assert "limit_not_marketable_at_execution" in set(slow.rejections["reason"])
    assert fast.metrics["n_fills"] == 2


def test_position_limits_reject(cfg):
    r = run_one(cfg.with_overrides({"backtest.max_position_usd_per_market": 6.0}), _world(), "pair_cost")
    assert "max_position_usd_per_market" in set(r.rejections["reason"])


def test_maker_queue_heuristic():
    class O:
        side, limit, remaining, queue_ahead = "BUY", 0.45, 20.0, 50.0
    f = FillModel(base_prob=1.0)
    o = O()
    assert f.on_print(o, 0.45, 30) == 0.0 and o.queue_ahead == 20.0
    assert f.on_print(o, 0.45, 40) == 20.0          # 20 consumes the queue, 20 fill
    assert f.on_print(o, 0.50, 40) == 0.0           # print above a bid's limit does not fill
    assert FillModel(base_prob=0.0).on_cross(O()) == 0.0


def test_late_favorite_and_scenarios_and_splits(cfg):
    mk = pd.DataFrame([updown_market("c1", T0, winner=0)])
    t0 = int(T0.value // 1_000_000)
    rows = []
    for s in range(0, 900, 20):
        up = 0.95 if s >= 800 else 0.6
        rows += [book_rows("c1-up", t0 + s * MS, [[up - 0.01, 100]], [[up, 100]]),
                 book_rows("c1-down", t0 + s * MS + 1, [[1 - up - 0.01, 100]], [[1 - up + 0.01, 100]])]
    d = build_data(mk, None, pd.DataFrame(rows))
    r = run_one(cfg, d, "late_favorite")
    assert r.metrics["n_fills"] == 1 and r.metrics["total_pnl"] == pytest.approx(10 * (1 - 0.95))
    res = run_scenarios(cfg, d, "late_favorite")
    assert set(res) == {"base", "fees_x2", "latency_plus_200ms", "fill_prob_half", "spread_widen_2ticks", "taker_delay_x2"}
    sp = run_splits(cfg, _world(), "pair_cost", "is_oos")
    assert len(sp) == 1 and sp.iloc[0]["train_end"] < sp.iloc[0]["test_start"]
    assert len(walk_forward_bounds(0, 35 * 86_400_000, 14, 7, 7)) == 3
    json.dumps(r.metrics, default=str)
