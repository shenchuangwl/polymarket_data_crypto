# SYNTHETIC TEST FIXTURE — not real Polymarket data
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from fixtures.synthetic import T0, T0_UNIX, W1, tokens_for, trade, updown_market
from pmresearch.metrics import bilateral_ratio, capital_deployed, compute_metrics, dominance_hhi, max_drawdown
from pmresearch.pnl import build_events, maps_from_markets, run_ledger


def test_max_drawdown():
    assert max_drawdown([1, 3, 2, 5, 1]) == pytest.approx(4.0)
    assert max_drawdown([-2, -1]) == pytest.approx(2.0)     # curve starts at 0
    assert max_drawdown([]) == 0.0


def test_dominance_and_hhi():
    d, h = dominance_hhi([10, -10, 20])
    assert d == pytest.approx(0.5) and h == pytest.approx(0.375)
    assert np.isnan(dominance_hhi([0, 0])[0])


def test_bilateral_ratio():
    t = pd.DataFrame([trade(W1, "c1", "c1-up", 0, "BUY", 10, 0.4, T0_UNIX),
                      trade(W1, "c1", "c1-down", 1, "BUY", 10, 0.5, T0_UNIX + 1),
                      trade(W1, "c2", "c2-up", 0, "BUY", 10, 0.4, T0_UNIX + 2),
                      trade(W1, "c3", "c3-up", 0, "SELL", 10, 0.4, T0_UNIX + 3)])
    assert bilateral_ratio(t) == pytest.approx(0.5)   # c1 both sides, c2 one side; c3 has no buys


def test_capital_deployed():
    assert capital_deployed(pd.Series([-10.0, -5.0, 20.0, -30.0])) == pytest.approx(25.0)


def test_compute_metrics_matches_ledger_total_for_all_window(cfg):
    mk = pd.DataFrame([updown_market("c1", T0, winner=0), updown_market("c2", T0 + pd.Timedelta(days=1), winner=1)])
    tk = tokens_for(mk)
    tr = pd.DataFrame([trade(W1, "c1", "c1-up", 0, "BUY", 10, 0.45, T0_UNIX + 30),
                       trade(W1, "c1", "c1-down", 1, "BUY", 10, 0.50, T0_UNIX + 40),
                       trade(W1, "c2", "c2-up", 0, "BUY", 20, 0.30, T0_UNIX + 86400 + 60)])
    cond_tokens, winners = maps_from_markets(mk, tk)
    led = run_ledger(build_events(None, tr), cond_tokens, winners, {})
    m = compute_metrics(tr, led, mk, cfg, as_of=T0 + pd.Timedelta(days=3), windows=["24h", "all"])
    allw = m[m["window_name"] == "all"].iloc[0]
    assert allw["total_pnl"] == pytest.approx(led.summary.iloc[0]["total_pnl_fifo"])
    assert allw["total_pnl"] == pytest.approx((10 - 9.5) + (0 - 6.0))
    assert allw["bilateral_ratio"] == pytest.approx(0.5)
    assert allw["timing_ratio"] == pytest.approx(1.0)        # all buys within first 4 minutes
    assert allw["hold_to_resolution_ratio"] == pytest.approx(1.0)
    assert allw["win_rate_market"] == pytest.approx(0.5)
    w24 = m[m["window_name"] == "24h"].iloc[0]
    assert w24["trade_count"] == 0


def test_crypto_share_from_ledger_fills():
    """Volume-weighted over all ledger fills; markets not stored are unknown, not non-Crypto."""
    from pmresearch.metrics import crypto_share
    led = pd.DataFrame([{"kind": "TRADE_BUY", "condition_id": "btc", "cash_flow_usdc": -60.0},
                        {"kind": "TRADE_SELL", "condition_id": "btc", "cash_flow_usdc": 20.0},
                        {"kind": "TRADE_BUY", "condition_id": "election", "cash_flow_usdc": -20.0},
                        {"kind": "TRADE_BUY", "condition_id": "unstored", "cash_flow_usdc": -100.0},
                        {"kind": "INCOME", "condition_id": None, "cash_flow_usdc": 500.0},
                        {"kind": "REDEEM", "condition_id": "election", "cash_flow_usdc": 900.0}])
    share, known = crypto_share(led, {"btc", "election"}, {"btc"})
    assert share == 80 / 100 and known == 100 / 200
    assert all(x != x for x in crypto_share(pd.DataFrame(), set(), set()))


def test_crypto_share_is_judged_on_the_whole_history(cfg):
    """One verdict per wallet for every window: recent Crypto trades do not make a non-Crypto wallet pass in 24h."""
    mk = pd.DataFrame([{**updown_market("e1", T0, winner=0), "is_crypto": False, "crypto_asset": None,
                        "is_updown": False, "question": "Will X win the election?"},
                       updown_market("c2", T0 + pd.Timedelta(days=2), winner=1)])
    tr = pd.DataFrame([trade(W1, "e1", "e1-up", 0, "BUY", 100, 0.90, T0_UNIX + 30),        # 90 USDC, not Crypto
                       trade(W1, "c2", "c2-up", 0, "BUY", 20, 0.50, T0_UNIX + 2 * 86400 + 60)])   # 10 USDC, Crypto
    cond_tokens, winners = maps_from_markets(mk, tokens_for(mk))
    led = run_ledger(build_events(None, tr), cond_tokens, winners, {})
    m = compute_metrics(tr, led, mk, cfg, as_of=T0 + pd.Timedelta(days=2, hours=1), windows=["24h", "all"])
    assert list(m["crypto_share"]) == [pytest.approx(0.1)] * 2 and list(m["crypto_share_known"]) == [1.0, 1.0]


def test_ledger_fills_use_every_fill_not_only_taker_trades():
    """/v2/trades is taker-only by default; metrics count all fills from activity (maker-heavy wallets included)."""
    from fixtures.synthetic import W2, activity
    from pmresearch.metrics import ledger_fills
    act = pd.DataFrame([activity(W1, "TRADE", T0_UNIX + i, "c1", "c1-up", "BUY", size=10, usdc=5.0, price=0.5, oi=0)
                        for i in range(5)] + [activity(W1, "REDEEM", T0_UNIX + 99, "c1", None, None, size=50, usdc=50)])
    taker = {**trade(W1, "c1", "c1-up", 0, "BUY", 10, 0.5, T0_UNIX + 2, role="taker"), "tx_hash": act.iloc[2]["tx_hash"]}
    tr = pd.DataFrame([taker, trade(W2, "c1", "c1-up", 0, "BUY", 4, 0.5, T0_UNIX)])   # W2 has no activity
    f = ledger_fills(act, tr)
    w1 = f[f["wallet"] == W1.lower()]
    assert len(w1) == 5 and w1["usdc_value"].sum() == 25.0                    # all 5 fills, not the 1 taker trade
    assert (w1["role"] == "taker").sum() == 1 and (w1["role"] == "unknown").sum() == 4   # roles carried over
    assert len(f[f["wallet"] == W2]) == 1                                     # no activity: its trades rows
    assert ledger_fills(None, tr) is tr


def test_capital_at_risk_counts_positions_carried_into_the_window():
    """Bought 100 before the window, redeemed 150 inside it: 100 was at risk, not 0 (old net-outlay definition)."""
    from pmresearch.metrics import capital_at_risk, capital_deployed
    ts = np.array([10, 20, 30])
    cash = pd.Series([-100.0, 150.0, -40.0])                  # buy, redeem (realized +50), buy
    realized = pd.Series([0.0, 50.0, 0.0])
    oc = (-cash + realized).cumsum().to_numpy()               # open cost basis: 100, 0, 40
    assert list(oc) == [100.0, 0.0, 40.0]
    assert capital_at_risk(ts, oc, 15, 40) == 100.0            # carried in
    assert capital_at_risk(ts, oc, 25, 40) == 40.0
    assert capital_deployed(cash.iloc[1:]) == 0.0              # the old measure saw no capital at all
    assert capital_at_risk(np.array([]), np.array([]), 0, 1) == 0.0
