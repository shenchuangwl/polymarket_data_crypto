"""Market-wide calibration: market selection, buyer view of taker fills, fees, clustered standard errors."""

import numpy as np
import pandas as pd

from pmresearch.market_calibration import enrich, favorite_rule, select_markets, summarize, wilson_lower

END = pd.Timestamp("2026-12-16 12:00:00")


def _markets(n=4, cadence="15m", asset="BTC", winners=None):
    return pd.DataFrame([{"condition_id": f"c{i}", "end_date": END + pd.Timedelta(minutes=15 * i), "is_updown": True,
                          "cadence": cadence, "crypto_asset": asset,
                          "winning_outcome_index": (winners[i] if winners else i % 2)} for i in range(n)])


def _trade(cid, side, oi, price, size, secs_before_end, i=0, fee=None):
    end = END + pd.Timedelta(minutes=15 * int(cid[1:]))
    return {"trade_uid": f"{cid}-{side}-{oi}-{price}-{secs_before_end}", "condition_id": cid, "side": side,
            "outcome_index": oi, "price": price, "size": size, "fee_usdc": fee,
            "ts_unix": int((end - pd.Timestamp("1970-01-01")).total_seconds()) - secs_before_end}


def test_select_markets_even_spacing_and_filters():
    m = pd.concat([_markets(12), _markets(2, cadence="5m"), _markets(2, asset="DOGE")], ignore_index=True)
    m.loc[0, "winning_outcome_index"] = None                                       # unresolved: dropped
    sel = select_markets(m, "2026-12-16", "2026-12-17", ["15m"], ["BTC"], per_group=3)
    assert len(sel) == 3 and set(sel["cadence"]) == {"15m"} and "c0" not in set(sel["condition_id"])
    assert len(select_markets(m, "2026-12-16", "2026-12-17", ["15m"], ["BTC"], per_group=0)) == 11


class _Fee:
    def fee(self, shares, price, maker=False, ts_ms=None, family=None):
        assert family == "crypto_updown_btc_15m" and not maker
        return shares * 0.07 * price * (1 - price)


def test_enrich_buyer_view_and_fees():
    m = _markets(2, winners=[0, 1])
    t = pd.DataFrame([_trade("c0", "BUY", 0, 0.9, 10, 30),                # taker bought the winner at 0.90
                      _trade("c0", "SELL", 1, 0.2, 5, 200),               # maker bought the loser at 0.20
                      _trade("c1", "BUY", 1, 0.6, 10, 50, fee=0.05)])     # API fee wins over the model
    f = enrich(t, m, _Fee(), split_at="2026-12-16 12:10").set_index("condition_id")
    a = f.loc["c0"].set_index("role")
    assert a.loc["taker_buy", "won"] == 1.0 and np.isclose(a.loc["taker_buy", "fee"], 10 * 0.07 * 0.09)
    assert a.loc["maker_buy", "won"] == 0.0 and a.loc["maker_buy", "fee"] == 0.0
    assert a.loc["taker_buy", "to_end"] == "<=30s" and a.loc["maker_buy", "to_end"] == "2-5m"
    assert a.loc["taker_buy", "period"] == "before" and f.loc["c1", "period"] == "after"
    assert f.loc["c1", "fee"] == 0.05


def test_summarize_edge_and_clustered_se():
    m = _markets(4, winners=[0, 0, 1, 1])
    # buy outcome 0 at 0.5 in every market, 2 fills each: wins in c0, c1, loses in c2, c3
    t = pd.DataFrame([_trade(f"c{i}", "BUY", 0, 0.5, 10, s) for i in range(4) for s in (30, 40)])
    f = enrich(t, m, None)
    s = summarize(f, ["role"]).iloc[0]
    assert s["markets"] == 4 and s["windows"] == 4 and s["fills"] == 8 and np.isclose(s["win_rate"], 0.5)
    assert np.isclose(s["edge_after_fee"], 0) and s["windows_lost"] == 2
    # per-round contributions are +10, +10, -10, -10 on 20 shares each -> se = sqrt(4/3 * 400) / 80
    assert np.isclose(s["se"], np.sqrt(4 / 3 * 400) / 80)
    assert np.isclose(s["eq_edge"], 0) and np.isclose(s["eq_edge_lb95"], wilson_lower(2, 4) - 0.5)
    fav = favorite_rule(f, 0.4, 0.6, 35)
    assert fav.iloc[0]["fills"] == 4 and fav.iloc[0]["role"] == "taker_buy"
    assert summarize(pd.DataFrame(), ["role"]).empty and enrich(pd.DataFrame(), m).empty


def test_rounds_ending_together_are_one_cluster_and_wilson_bound():
    m = pd.concat([_markets(2, winners=[0, 0]), _markets(2, asset="ETH", winners=[0, 0]).assign(
        condition_id=lambda d: "e" + d["condition_id"])], ignore_index=True)
    t = pd.DataFrame([_trade("c0", "BUY", 0, 0.95, 10, 30), _trade("c1", "BUY", 0, 0.95, 10, 30)])
    e = pd.DataFrame([_trade("c0", "BUY", 0, 0.95, 10, 30), _trade("c1", "BUY", 0, 0.95, 10, 30)]).assign(
        condition_id=["ec0", "ec1"], trade_uid=["x", "y"])
    s = summarize(enrich(pd.concat([t, e]), m, None), ["role"]).iloc[0]
    assert s["markets"] == 4 and s["windows"] == 2 and s["windows_lost"] == 0
    assert np.isclose(s["eq_edge_lb95"], wilson_lower(2, 2) - 0.95) and s["eq_edge_lb95"] < 0 < s["eq_edge"]
    assert wilson_lower(100, 100) < 1 and np.isnan(wilson_lower(0, 0))
