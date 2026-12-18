"""Stage D profiler: buckets, pair cost, timing, PnL per market, wallet roll-up."""

import numpy as np
import pandas as pd

from pmresearch.profile import market_type, per_market, wallet_profile

END = pd.Timestamp("2026-06-01 12:00:00")
END_UNIX = int(END.timestamp())


def _fill(cid, side, oi, size, price, secs_before_end, taker=None):
    return {"condition_id": cid, "side": side, "outcome_index": oi, "size": size, "price": price,
            "usdc_size": size * price, "ts_unix": END_UNIX - secs_before_end, "taker": taker}


def _markets(*cids, updown=True, cadence="15m", minutes=15):
    return pd.DataFrame([{"condition_id": c, "is_crypto": True, "is_updown": updown, "cadence": cadence,
                          "cadence_minutes": minutes, "end_date": END, "question": c} for c in cids])


def _ledger(rows):
    cols = ["condition_id", "kind", "category", "qty_delta", "cash_flow_usdc", "ref_uid", "realized_fifo"]
    return pd.DataFrame([r if len(r) == 7 else (*r, 0.0) for r in rows], columns=cols)


def test_market_type():
    assert market_type({"is_crypto": True, "is_updown": True, "cadence": "1h"}) == "updown_1h"
    assert market_type({"is_crypto": np.bool_(True), "is_updown": np.bool_(False)}) == "crypto_other"
    assert market_type({"is_crypto": False}) == "non_crypto"
    assert market_type({"is_crypto": None}) == "unknown"
    assert market_type({}) == "unknown"


def test_buckets():
    f = pd.DataFrame([
        # pair: 100 Up at 0.48 and 90 Down at 0.49 -> pair cost 0.97 per set
        _fill("pair", "BUY", 0, 100, 0.48, 600), _fill("pair", "BUY", 1, 90, 0.49, 500),
        # favorite bought early in a 15 min window, then the late favorite in its last quarter
        _fill("fav", "BUY", 0, 100, 0.90, 800),
        _fill("late", "BUY", 1, 100, 0.95, 120),
        # longshot and directional
        _fill("long", "BUY", 0, 100, 0.08, 600),
        _fill("dir", "BUY", 1, 100, 0.55, 600), _fill("dir", "BUY", 0, 10, 0.45, 600),
        # split then sell one side
        _fill("split", "SELL", 0, 100, 0.52, 400),
        # sells with no buys and no split
        _fill("sold", "SELL", 1, 50, 0.40, 400),
    ])
    led = _ledger([("split", "SPLIT", "trading", 100.0, -100.0, "inferred:split:1")])
    pm = per_market(f, led, pd.DataFrame(), _markets("pair", "fav", "late", "long", "dir", "split", "sold"))
    got = dict(zip(pm["condition_id"], pm["bucket"]))
    assert got == {"pair": "pair", "fav": "favorite", "late": "late_fav", "long": "longshot", "dir": "directional",
                   "split": "split_sell", "sold": "sell_only"}
    r = pm.set_index("condition_id")
    assert np.isclose(r.loc["pair", "pair_cost"], 0.97)
    assert r.loc["pair", "pair_qty"] == 90
    assert np.isnan(r.loc["dir", "pair_cost"])           # one-sided: 10 < 0.5 * 100
    assert r.loc["split", "split_qty"] == 100 and bool(r.loc["split", "split_inferred"])
    assert r.loc["late", "buy_secs_to_end_median"] == 120
    assert r.loc["late", "late_buy_share"] == 1.0 and r.loc["fav", "late_buy_share"] == 0.0
    assert r.loc["fav", "market_type"] == "updown_15m"


def test_late_cut_without_window_uses_seconds():
    f = pd.DataFrame([_fill("m", "BUY", 0, 10, 0.9, 300)])
    mk = _markets("m", updown=False, cadence=None, minutes=None)
    assert per_market(f, None, None, mk).loc[0, "bucket"] == "late_fav"                     # 300 s <= 600 s
    assert per_market(f, None, None, mk, {"late_secs_unknown": 60}).loc[0, "bucket"] == "favorite"


def test_pnl_matches_the_ledger():
    f = pd.DataFrame([_fill("a", "BUY", 0, 100, 0.6, 600), _fill("b", "BUY", 1, 10, 0.3, 600),
                      _fill("c", "SELL", 0, 50, 0.4, 600)])
    led = _ledger([
        ("a", "TRADE_BUY", "trading", 100.0, -60.0, "t1"),
        ("a", "REDEEM", "settlement", -100.0, 100.0, "r1", 40.0),
        ("a", "FEE", "fee", 0.0, -0.5, "f1"),
        ("a", "REWARD", "income", 0.0, 7.0, "x1"),          # income is wallet level, not a market's PnL
        ("b", "TRADE_BUY", "trading", 10.0, -3.0, "t2"),
        ("c", "TRADE_SELL", "trading", -50.0, 20.0, "t3"),  # shares never acquired in the feed: nothing realized
    ])
    held = pd.DataFrame([{"condition_id": "b", "value": 4.0, "fifo_cost": 3.0},
                         {"condition_id": "b", "value": np.nan, "fifo_cost": 2.0}])     # unmarked: left out
    pm = per_market(f, led, held, _markets("a", "b", "c")).set_index("condition_id")
    assert np.isclose(pm.loc["a", "pnl"], 39.5) and np.isclose(pm.loc["a", "pnl_cash"], 39.5)
    assert np.isclose(pm.loc["b", "pnl"], 1.0) and np.isclose(pm.loc["b", "pnl_cash"], 1.0)
    assert pm.loc["c", "pnl"] == 0.0 and pm.loc["c", "pnl_cash"] == 20.0 and pm.loc["c", "bucket"] == "sell_only"


def test_unknown_market_and_taker_share():
    f = pd.DataFrame([_fill("x", "BUY", 0, 10, 0.5, 60, taker=True), _fill("x", "BUY", 0, 10, 0.5, 30, taker=False),
                      _fill("x", "BUY", 0, 10, 0.5, 10, taker=None)])
    pm = per_market(f, None, None, pd.DataFrame(columns=["condition_id"]))
    assert pm.loc[0, "market_type"] == "unknown"
    assert pm.loc[0, "taker_share"] == 0.5
    assert np.isnan(pm.loc[0, "buy_secs_to_end_median"])
    assert pm.loc[0, "bucket"] == "directional"


def test_empty_fills():
    assert per_market(pd.DataFrame(), None, None, None).empty
    assert wallet_profile("w", pd.DataFrame(), pd.DataFrame()) == {"wallet": "w", "markets": 0}


def test_wallet_profile_rollup():
    f = pd.DataFrame([
        _fill("p1", "BUY", 0, 100, 0.47, 600, True), _fill("p1", "BUY", 1, 100, 0.50, 600, False),
        _fill("p2", "BUY", 0, 100, 0.52, 600, False), _fill("p2", "BUY", 1, 100, 0.51, 600, False),
        _fill("f1", "BUY", 0, 50, 0.92, 700, True),
    ])
    led = _ledger([
        ("p1", "TRADE_BUY", "trading", 200.0, -97.0, "t"), ("p1", "MERGE", "trading", -100.0, 100.0, "m", 3.0),
        ("p2", "TRADE_BUY", "trading", 200.0, -103.0, "t"), ("p2", "REDEEM", "settlement", -100.0, 100.0, "r", -3.0),
        ("f1", "TRADE_BUY", "trading", 50.0, -46.0, "t"), ("f1", "REDEEM", "settlement", -50.0, 50.0, "r", 4.0),
    ])
    mk = pd.concat([_markets("p1", "p2"), _markets("f1", updown=False, cadence=None, minutes=None)])
    pm = per_market(f, led, None, mk)
    prof = wallet_profile("w", pm, f, {"total_pnl_fifo": 7.0, "income": 1.0, "fees": 0.0})
    assert prof["markets"] == 3 and prof["fills"] == 5 and prof["active_days"] == 1
    assert prof["total_pnl_fifo"] == 7.0
    assert prof["taker_share_fills"] == 0.4
    assert prof["mix"] == {"updown_15m": round(200 / 246, 3), "crypto_other": round(46 / 246, 3)}
    assert prof["buy_price_bands"][">=0.90"] == round(46 / 246, 3)
    assert prof["buckets"]["pair"]["markets"] == 2 and prof["buckets"]["favorite"]["win_rate"] == 1.0
    assert prof["main_bucket_by_volume"] == "pair"
    pair = prof["pair"]
    assert pair["pair_cost_vwap"] == 1.0 and pair["share_below_1"] == 0.5 and pair["merged_share"] == 0.5
    assert prof["updown_buy_secs_to_end_median"] == 600


def test_leg_sequencing_entry_time_and_outcome():
    f = pd.DataFrame([
        _fill("p", "BUY", 1, 50, 0.30, 800), _fill("p", "BUY", 1, 50, 0.34, 780),     # cheap leg first
        _fill("p", "BUY", 0, 100, 0.62, 700), _fill("p", "SELL", 0, 20, 0.70, 400),
        _fill("d", "BUY", 0, 100, 0.85, 850),
    ])
    mk = _markets("p", "d").assign(winning_outcome_index=[0, 1], crypto_asset="BTC")
    r = per_market(f, None, None, mk).set_index("condition_id")
    assert r.loc["p", "first_leg_oi"] == 1 and np.isclose(r.loc["p", "first_leg_vwap"], 0.32)
    assert np.isclose(r.loc["p", "second_leg_vwap"], 0.62) and r.loc["p", "leg_gap_secs"] == 100
    assert r.loc["p", "entry_secs_from_start"] == 100                  # 15 min window, first buy 800 s before end
    assert np.isclose(r.loc["p", "sold_share"], 20 / 200)
    assert r.loc["p", "main_won"] is None                              # pairs have no single side
    assert r.loc["d", "main_won"] is not None and not r.loc["d", "main_won"]     # bought Up at 0.85, Down won
    assert np.isnan(r.loc["d", "leg_gap_secs"]) and r.loc["d", "asset"] == "BTC"


def test_calibration_edge_by_band():
    f = pd.DataFrame([
        _fill("a", "BUY", 0, 100, 0.90, 30), _fill("b", "BUY", 0, 100, 0.90, 30),
        _fill("c", "BUY", 1, 100, 0.92, 30),
        _fill("u", "BUY", 0, 100, 0.90, 30),                                # unresolved: left out
    ])
    f.loc[0, "usdc_size"] = 100 * 0.90 + 0.7                                 # implied fee 0.007 per share
    mk = _markets("a", "b", "c", "u").assign(winning_outcome_index=[0, 1, 1, None])
    pm = per_market(f, None, None, mk)
    from pmresearch.profile import calibration
    cal = calibration(f, pm)
    row = cal[cal["price_band"] == "[0.9, 0.95)"].iloc[0]
    assert row["fills"] == 3 and row["to_end"] == "<=1m"
    assert np.isclose(row["win_rate"], 2 / 3)
    assert np.isclose(row["avg_price"], (90 + 90 + 92) / 300)
    assert np.isclose(row["edge_after_fee"], row["edge"] - 0.7 / 300)
    prof = wallet_profile("w", pm, f)
    assert prof["buckets"]["late_fav"]["main_win_rate"] == round(2 / 3, 4)
    assert prof["buckets"]["late_fav"]["resolved_markets"] == 3
    assert prof["hold_to_resolution_share"] == 1.0
    assert len(prof["calibration"]) == 1


def test_render_markdown_and_pooled_calibration():
    from pmresearch.profile import pooled_calibration, render_markdown
    f = pd.DataFrame([_fill("a", "BUY", 0, 100, 0.90, 30, True), _fill("p", "BUY", 0, 100, 0.48, 600),
                      _fill("p", "BUY", 1, 100, 0.49, 590)])
    pm = per_market(f, None, None, _markets("a", "p").assign(winning_outcome_index=[0, 1]))
    p1, p2 = wallet_profile("0xaaaa1111", pm, f), wallet_profile("0xbbbb2222", pm, f)
    cal = pooled_calibration([p1, p2])
    assert cal.loc[0, "wallets"] == 2 and cal.loc[0, "qty"] == 200 and np.isclose(cal.loc[0, "win_rate"], 1.0)
    md = render_markdown([p1, p2, {"wallet": "0xempty", "markets": 0}])
    assert "## 3. Pair positions" in md and "0xaaaa11" in md and "0xempty" not in md
