# SYNTHETIC TEST FIXTURE — not real Polymarket data
from __future__ import annotations

import pandas as pd

from fixtures.synthetic import T0, T0_UNIX, W1, W2, trade
from pmresearch.dq import (check_duplicates, check_missing, check_monotonic, check_pagination,
                           check_positions_vs_trades, check_reconciliation, check_timestamps, coverage_checks,
                           wallet_coverage)


def _status(rows, check):
    return {r["status"] for r in rows if r["check"] == check}


def test_duplicates_and_natural_key():
    t = pd.DataFrame([trade(W1, "c1", "t1", 0, "BUY", 10, 0.5, T0_UNIX, tx="0x1")] * 2)
    assert _status(check_duplicates(t, "trades", "trade_uid"), "duplicate_ids") == {"fail"}
    t2 = t.copy()
    t2.loc[1, "trade_uid"] = "other-uid"            # same fill under another id (e.g. two sources)
    rows = check_duplicates(t2, "trades", "trade_uid")
    assert _status(rows, "duplicate_ids") == {"pass"} and _status(rows, "duplicate_natural_key") == {"warn"}


def _fl(rows):
    base = {"source": "data", "endpoint": "/v2/trades", "params_json": "{}", "cursor": "", "rows": 1,
            "http_status": 200, "error": None, "archive_path": None}
    return pd.DataFrame([{**base, **r} for r in rows])


def test_pagination_complete_gap_and_error():
    ok = _fl([{"params_hash": "a", "page": 0, "status": "page", "fetched_at_utc": T0},
              {"params_hash": "a", "page": 1, "status": "page", "fetched_at_utc": T0 + pd.Timedelta(seconds=1)},
              {"params_hash": "a", "page": 1, "status": "complete", "fetched_at_utc": T0 + pd.Timedelta(seconds=2)}])
    r = check_pagination(ok)
    assert _status(r, "pagination_complete") == {"pass"} and _status(r, "pagination_page_gaps") == {"pass"}
    gap = _fl([{"params_hash": "b", "page": 0, "status": "page", "fetched_at_utc": T0},
               {"params_hash": "b", "page": 2, "status": "page", "fetched_at_utc": T0 + pd.Timedelta(seconds=1)}])
    r = check_pagination(gap)
    assert _status(r, "pagination_page_gaps") == {"fail"} and _status(r, "pagination_complete") == {"warn"}


def test_timestamps_monotonic_and_missing():
    t = pd.DataFrame([trade(W1, "c1", "t1", 0, "BUY", 10, 0.5, T0_UNIX),
                      trade(W1, "c1", "t1", 0, "BUY", 10, 0.5, 4_102_444_800)])  # year 2100
    assert _status(check_timestamps(t, now_unix=T0_UNIX + 10), "timestamp_range") == {"fail"}
    snap = pd.DataFrame({"asset_id": ["a", "a", "b", "a"], "recv_ns": [1, 3, 2, 2]})
    assert _status(check_monotonic(snap, "asset_id", "recv_ns", "orderbook_snapshots"), "timestamp_monotonic") == {"fail"}
    t.loc[0, "price"] = None
    miss = check_missing(t, "trades", 0.01)
    assert {r["scope"] for r in miss if r["status"] == "fail"} == {"trades.price"}


def test_positions_vs_trades_and_reconciliation():
    t = pd.DataFrame([trade(W1, "c1", "t1", 0, "BUY", 10, 0.5, T0_UNIX),
                      trade(W1, "c1", "t1", 0, "SELL", 4, 0.6, T0_UNIX + 5),
                      trade(W2, "c1", "t2", 1, "BUY", 10, 0.5, T0_UNIX)])
    pos = pd.DataFrame([{"wallet": W1, "token_id": "t1", "current_size": 6.0, "status": "OPEN", "snapshot_at_utc": T0},
                        {"wallet": W2, "token_id": "t2", "current_size": 30.0, "status": "OPEN", "snapshot_at_utc": T0}])
    rows = check_positions_vs_trades(pos, t, 1.0, 0.01)
    assert rows[0]["value"] == 1 and {r["scope"] for r in rows[1:]} == {W2}
    rec = pd.DataFrame([{"wallet": W1, "computed_field": "x", "api_field": "y", "diff": 0.1, "within_tolerance": True},
                        {"wallet": W2, "computed_field": "x", "api_field": "y", "diff": 99.0, "within_tolerance": False}])
    r = check_reconciliation(rec, 0.8)
    assert r[0]["status"] == "fail" and r[0]["value"] == 0.5


def test_coverage_per_wallet_window():
    as_of = T0 + pd.Timedelta(days=30)
    t = pd.DataFrame([trade(W1, "c1", "t1", 0, "BUY", 10, 0.5, int((as_of - pd.Timedelta(days=3)).timestamp()))])
    fl = _fl([{"params_hash": "a", "page": 0, "status": "page", "fetched_at_utc": T0,
               "params_json": '{"user": "%s"}' % W1}])
    cov = wallet_coverage(t, fl, [W1], ["7d", "all"], as_of).set_index("window_name")
    assert abs(cov.loc["7d", "coverage"] - 3 / 7) < 1e-6 and not cov.loc["7d", "fetch_complete"]
    st = {r["scope"]: r["status"] for r in coverage_checks(cov.reset_index(), 0.95)}
    assert st[f"{W1}|7d"] == "fail" and st[f"{W1}|all"] == "warn"
    fl2 = pd.concat([fl, _fl([{"params_hash": "a", "page": 0, "status": "complete",
                               "fetched_at_utc": T0 + pd.Timedelta(seconds=1), "params_json": '{"user": "%s"}' % W1}])])
    cov2 = wallet_coverage(t, fl2, [W1], ["7d"], as_of)
    assert cov2.iloc[0]["coverage"] == 1.0
