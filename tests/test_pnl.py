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
    rec = reconcile(s, None, stats, "fifo", tol_usd=1.0, tol_pct=0.0).set_index("computed_field")
    assert rec.loc["realized_net+unredeemed_fifo", "api_field"] == "user_stats.realized_pnl"
    assert bool(rec.loc["realized_net+unredeemed_fifo", "within_tolerance"]) is True
    assert rec.loc["total_pnl_fifo", "api_field"] == "user_stats.economic_pnl"
    assert bool(rec.loc["total_pnl_fifo", "within_tolerance"]) is False


def test_fees_on_open_positions_and_api_convention_row():
    """The API counts an open position's entry fees only when it closes; the ledger books fees when paid. The fees
    of positions still open are kept apart so the total can be compared on the API's convention too."""
    other = "0x" + "c2" * 32
    rows = [activity(W1, "TRADE", T0_UNIX, CID, UP, "BUY", size=10, usdc=4.2, price=0.4),          # fee 0.2, held
            {**activity(W1, "TRADE", T0_UNIX + 5, other, "o-up", "BUY", size=10, usdc=5.3, price=0.5),
             "tx_hash": "0xb2"},                                                                      # fee 0.3 ...
            {**activity(W1, "TRADE", T0_UNIX + 9, other, "o-up", "SELL", size=10, usdc=6.0, price=0.6),
             "tx_hash": "0xs2"}]                                                                      # ... closed
    s = run_ledger(build_events(pd.DataFrame(rows)), {CID: [UP, DOWN], other: ["o-up", "o-down"]}, {},
                   {UP: 0.5}).summary.iloc[0]
    assert abs(s["fees"] - 0.5) < 1e-9 and abs(s["fees_open_positions"] - 0.2) < 1e-9
    total = s["total_pnl_fifo"]                                     # 1.0 (closed) + 1.0 (open, marked) - 0.5 fees
    assert abs(total - 1.5) < 1e-9
    stats = {W1: {"all_time_pnl": {"economic_pnl": 1.7}}}           # API: open fee 0.2 not booked yet
    rec = reconcile(s.to_frame().T, None, stats, "fifo", tol_usd=0.01, tol_pct=0.0).set_index("computed_field")
    assert not rec.loc["total_pnl_fifo", "within_tolerance"]
    assert rec.loc["total_pnl_fifo+open_position_fees", "within_tolerance"]
    # partly sold: only the fee share of the shares still held counts as an open-position fee
    part = rows[:1] + [{**activity(W1, "TRADE", T0_UNIX + 20, CID, UP, "SELL", size=7.5, usdc=4.5, price=0.6),
                        "tx_hash": "0xs1"}]
    s2 = run_ledger(build_events(pd.DataFrame(part)), COND_TOKENS, {}, {UP: 0.5}).summary.iloc[0]
    assert abs(s2["fees_open_positions"] - 0.05) < 1e-9                     # 0.2 * 2.5 / 10


def test_nearest_user_stats_uses_the_api_computation_time():
    from pmresearch.pnl import nearest_user_stats
    t = lambda s: pd.Timestamp(s)                                        # noqa: E731
    snaps = [(t("2026-12-17 10:57"), {"all_time_pnl": {"timestamp": int(t("2026-12-17 10:10").timestamp()), "v": 1}}),
             (t("2026-12-17 12:11"), {"all_time_pnl": {"timestamp": int(t("2026-12-17 11:10").timestamp()), "v": 2}}),
             (t("2026-12-17 12:26"), {"all_time_pnl": {"timestamp": int(t("2026-12-17 12:10").timestamp()), "v": 3}})]
    # positions taken 10:57: the 11:10 computation (fetched 12:11) is nearer than the 10:10 one fetched at 10:57
    assert nearest_user_stats(snaps, t("2026-12-17 10:57"))["all_time_pnl"]["v"] == 2
    assert nearest_user_stats(snaps, None)["all_time_pnl"]["v"] == 3                     # no target: latest
    assert nearest_user_stats(snaps, t("2026-12-17 10:57"))["_as_of"].startswith("2026-12-17 11:10")
    assert nearest_user_stats([(t("2026-12-17 09:00"), {"x": 1})], t("2026-12-17 10:00"))["x"] == 1   # no api time
    assert nearest_user_stats([], None) is None


def test_unlisted_splits_are_inferred_from_shortfalls_on_both_outcomes():
    """A maker splits $225 into Up + Down off the feed, sells 140 Up at 0.45, redeems 84.92 Up (winner) and 225 Down
    (loser). The feed lists no acquisition; the API's positions price the pair at 0.505 + 0.495 = $1 (2026-12-17)."""
    rows = [activity(W1, "TRADE", T0_UNIX + 10, CID, UP, "SELL", size=140, usdc=63.0, price=0.45, oi=0),
            {**activity(W1, "REDEEM", T0_UNIX + 300, CID, UP, None, size=84.92, usdc=84.92, oi=0), "tx_hash": "0xr1"},
            {**activity(W1, "REDEEM", T0_UNIX + 310, CID, DOWN, None, size=225, usdc=0.0, oi=1), "tx_hash": "0xr2"}]
    winners = {UP: True, DOWN: False}
    ev = build_events(pd.DataFrame(rows))
    s = run_ledger(ev, COND_TOKENS, winners, {}).summary.iloc[0]
    assert s["inferred_split_markets"] == 1 and s["inferred_split_usdc"] == pytest.approx(224.92)
    assert s["total_pnl_fifo"] == pytest.approx(63.0 + 84.92 - 224.92)          # not +147.92 from zero cost
    nr = run_ledger(ev, COND_TOKENS, winners, {}, neg_risk={CID}).summary.iloc[0]       # neg-risk: not inferred
    assert nr["inferred_split_markets"] == 0
    raw = run_ledger(ev, COND_TOKENS, winners, {}, infer_splits=False).summary.iloc[0]
    # without it: the redemption is booked at zero cost (the unmatched sale's 63 is set aside as an anomaly)
    assert raw["total_pnl_fifo"] == pytest.approx(84.92) and raw["inferred_split_markets"] == 0


def test_no_split_is_inferred_for_one_sided_or_fully_listed_history():
    one_sided = [activity(W1, "TRADE", T0_UNIX + 10, CID, UP, "SELL", size=10, usdc=6.0, price=0.6, oi=0)]
    s = run_ledger(build_events(pd.DataFrame(one_sided)), COND_TOKENS, {}, {}).summary.iloc[0]
    assert s["inferred_split_markets"] == 0 and s["one_sided_shortfall_markets"] == 1
    listed = [activity(W1, "SPLIT", T0_UNIX, CID, None, None, size=10, usdc=10),
              activity(W1, "TRADE", T0_UNIX + 10, CID, UP, "SELL", size=10, usdc=6.0, price=0.6, oi=0),
              {**activity(W1, "TRADE", T0_UNIX + 20, CID, DOWN, "SELL", size=10, usdc=4.5, price=0.45, oi=1),
               "tx_hash": "0xs2"}]
    s = run_ledger(build_events(pd.DataFrame(listed)), COND_TOKENS, {}, {}).summary.iloc[0]
    assert s["inferred_split_markets"] == 0 and s["total_pnl_fifo"] == pytest.approx(0.5)
