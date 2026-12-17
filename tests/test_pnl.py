# SYNTHETIC TEST FIXTURE — not real Polymarket data
from __future__ import annotations

import pandas as pd
import pytest

from fixtures.synthetic import T0_UNIX, W1, W2, activity
from pmresearch.pnl import build_events, reconcile, run_ledger

CID = "cond-1"
UP, DOWN = "cond-1-up", "cond-1-down"
COND_TOKENS = {CID: [UP, DOWN]}


def _run(rows, winners=None, marks=None):
    ev = build_events(pd.DataFrame(rows))
    return run_ledger(ev, COND_TOKENS, winners or {}, marks or {})


def test_deposits_and_transfers_are_not_profit():
    rows = [activity(W1, "DEPOSIT", T0_UNIX, usdc=1000),
            activity(W1, "TIP", T0_UNIX + 1, side="IN", usdc=50),
            activity(W1, "WITHDRAWAL", T0_UNIX + 2, usdc=200)]
    s = _run(rows).summary.iloc[0]
    assert s["total_pnl_fifo"] == 0 and s["total_pnl_avg"] == 0
    assert s["deposits"] == 1000 and s["transfers_in"] == 50 and s["withdrawals"] == 200
    assert s["net_external"] == 850


def test_fifo_vs_average_cost_and_settlement():
    rows = [activity(W1, "DEPOSIT", T0_UNIX, usdc=100),
            activity(W1, "TRADE", T0_UNIX + 10, CID, UP, "BUY", size=10, usdc=4.0, price=0.4),
            activity(W1, "TRADE", T0_UNIX + 20, CID, UP, "BUY", size=10, usdc=6.0, price=0.6),
            activity(W1, "TRADE", T0_UNIX + 30, CID, UP, "SELL", size=10, usdc=7.0, price=0.7)]
    s = _run(rows, winners={UP: True, DOWN: False}).summary.iloc[0]
    assert s["trading_realized_fifo"] == pytest.approx(3.0)     # 7 - 10*0.4
    assert s["trading_realized_avg"] == pytest.approx(2.0)      # 7 - 10*0.5
    # remaining 10 shares resolved as winner but not redeemed -> settle at 1.0
    assert s["settlement_unredeemed_fifo"] == pytest.approx(4.0)  # 10 - 6
    assert s["settlement_unredeemed_avg"] == pytest.approx(5.0)   # 10 - 5
    assert s["total_pnl_fifo"] == pytest.approx(7.0) and s["total_pnl_avg"] == pytest.approx(7.0)


def test_redeem_realises_settlement_and_identity_holds():
    rows = [activity(W1, "DEPOSIT", T0_UNIX, usdc=100),
            activity(W1, "TRADE", T0_UNIX + 10, CID, UP, "BUY", size=10, usdc=4.0, price=0.4),
            activity(W1, "TRADE", T0_UNIX + 11, CID, DOWN, "BUY", size=10, usdc=5.0, price=0.5),
            activity(W1, "REDEEM", T0_UNIX + 1000, CID, None, size=10, usdc=10.0),
            activity(W1, "REWARD", T0_UNIX + 2000, usdc=0.5)]
    r = _run(rows, winners={UP: True, DOWN: False})
    s = r.summary.iloc[0]
    assert s["settlement_realized_fifo"] == pytest.approx(1.0)  # 10 - (4 + 5)
    assert s["income"] == pytest.approx(0.5)
    assert s["total_pnl_fifo"] == pytest.approx(1.5)
    assert s["total_pnl_fifo"] == pytest.approx(s["non_external_cash"] + s["holdings_value"])
    assert set(r.closed_lots["close_kind"]) == {"REDEEM"}


def test_open_position_is_marked_and_unmarked_is_counted():
    rows = [activity(W1, "TRADE", T0_UNIX, CID, UP, "BUY", size=10, usdc=3.0, price=0.3),
            activity(W2, "TRADE", T0_UNIX, CID, UP, "BUY", size=10, usdc=3.0, price=0.3)]
    ev = build_events(pd.DataFrame(rows))
    r = run_ledger(ev, COND_TOKENS, {}, {UP: 0.5})
    s = r.summary.set_index("wallet")
    assert s.loc[W1, "unrealized_fifo"] == pytest.approx(2.0)
    assert s.loc[W1, "total_pnl_fifo"] == pytest.approx(s.loc[W1, "non_external_cash"] + s.loc[W1, "holdings_value"])
    r2 = run_ledger(ev, COND_TOKENS, {}, {})
    assert r2.summary.set_index("wallet").loc[W1, "unmarked_positions"] == 1


def test_split_and_merge_are_cost_neutral():
    rows = [activity(W1, "SPLIT", T0_UNIX, CID, None, size=10, usdc=10.0),
            activity(W1, "MERGE", T0_UNIX + 5, CID, None, size=10, usdc=10.0)]
    s = _run(rows).summary.iloc[0]
    assert s["total_pnl_fifo"] == pytest.approx(0.0)


def test_oversell_is_flagged_not_profit():
    rows = [activity(W1, "TRADE", T0_UNIX, CID, UP, "SELL", size=5, usdc=2.5, price=0.5)]
    s = _run(rows).summary.iloc[0]
    assert s["anomalies"] == 1 and s["unmatched_sell_proceeds"] == pytest.approx(2.5)
    assert s["trading_realized_fifo"] == 0


def test_reconcile_within_and_outside_tolerance():
    rows = [activity(W1, "TRADE", T0_UNIX, CID, UP, "BUY", size=10, usdc=4.0, price=0.4),
            activity(W1, "TRADE", T0_UNIX + 30, CID, UP, "SELL", size=10, usdc=7.0, price=0.7)]
    s = _run(rows).summary
    stats = {W1: {"all_time_pnl": {"realized_pnl": 3.1, "unrealized_pnl": 0.0, "economic_pnl": 50.0}}}
    rec = reconcile(s, None, stats, "fifo", tol_usd=1.0, tol_pct=0.0).set_index("api_field")
    assert bool(rec.loc["user_stats.realized_pnl", "within_tolerance"]) is True
    assert bool(rec.loc["user_stats.economic_pnl", "within_tolerance"]) is False
