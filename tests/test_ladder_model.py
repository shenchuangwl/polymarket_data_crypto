# SYNTHETIC TEST FIXTURE — not real Polymarket data
from __future__ import annotations

import numpy as np
import pandas as pd

from pmresearch import ladder_model as lmod


def test_norm_cdf_known_values():
    x = np.array([-3.0, -1.96, 0.0, 1.0, 1.96, 3.0])
    want = np.array([0.0013499, 0.0249979, 0.5, 0.8413447, 0.9750021, 0.9986501])
    assert np.allclose(lmod.norm_cdf(x), want, atol=1e-6)


def test_prob_above_shape():
    k = np.array([90.0, 100.0, 110.0])
    q = lmod.prob_above(100.0, k, 1 / 365, 0.6)
    assert q[0] > q[1] > q[2]                                  # higher strike, lower probability
    assert abs(q[1] - 0.5) < 0.01                              # at the money, about one half
    assert lmod.prob_above(100.0, 90.0, 1 / 365, 0.6, kappa=2.0) < q[0]   # more volatility, less certainty
    mix = lmod.prob_above(100.0, 90.0, 1 / 365, 0.6, w=0.2)
    assert mix < q[0]                                          # the fat-tailed component lowers deep-ITM odds


def test_resample_bar_includes_its_end_time():
    spot = pd.DataFrame({"asset": "BTC", "ts_unix": [60, 90, 120, 179], "price": [1.0, 2.0, 3.0, 4.0]})
    r = lmod.resample_spot(spot).set_index("ts_unix")["price"]
    assert r[60] == 1.0 and r[120] == 3.0 and r[180] == 4.0   # a price at exactly t belongs to the bar ending at t


def test_attach_spot_never_uses_later_prices():
    spot = pd.DataFrame({"asset": "BTC", "ts_unix": np.arange(60, 3660, 60), "price": np.arange(1, 61, dtype=float)})
    s1 = lmod.resample_spot(spot)
    sig = pd.DataFrame({"asset": "BTC", "ts_unix": s1["ts_unix"], "sigma": 0.5})
    rows = pd.DataFrame({"asset": "BTC", "ts_unix": [1800, 1830]})
    out = lmod.attach_spot(rows, s1, sig, lag_s=60)
    assert list(out["s"]) == [29.0, 29.0]                      # last bar ending at or before t - 60


def test_walk_forward_uses_earlier_quarters_only():
    rng = np.random.default_rng(0)
    n = 600
    pts = pd.DataFrame({"s": 100.0, "strike": rng.uniform(85, 115, n), "sigma": 0.6, "end_unix": 86400 * 3,
                        "ts_unix": 0, "quarter": np.repeat(["2026Q1", "2026Q2", "2026Q3"], n // 3)})
    pts["yes_won"] = (rng.random(n) < lmod.prob_above(100.0, pts["strike"], 3 / 365, 0.6)).astype(float)
    a = lmod.walk_forward(pts, ["2026Q1", "2026Q2", "2026Q3"], min_points=150)
    changed = pts.copy()
    changed.loc[changed["quarter"] == "2026Q3", "yes_won"] = 1 - changed["yes_won"]   # rewrite the last quarter
    b = lmod.walk_forward(changed, ["2026Q1", "2026Q2", "2026Q3"], min_points=150)
    assert pd.isna(a.loc[0, "kappa"])                           # no earlier data: burn-in
    assert a.loc[1:, ["kappa", "w"]].equals(b.loc[1:, ["kappa", "w"]])   # Q3 outcomes never chose Q2 or Q3 params


def _run(mispriced: float) -> float:
    spot, lad, f = lmod.synthetic(days=40, assets=("BTC",), mispriced_share=mispriced, seed=3, fills_per_strike=30)
    s1 = lmod.resample_spot(spot)
    sig = lmod.ewma_sigma(s1, half_life_h=24)
    f = lmod.attach_spot(f, s1, sig)
    q = lmod.prob_above(f["s"], f["strike"], (f["end_unix"] - f["ts_unix"]) / lmod.YEAR_S, f["sigma"])
    f["q_fav"] = np.where(f["fav_is_yes"], q, 1 - q)
    tr = lmod.rule_trades(f.dropna(subset=["q_fav"]), theta=0.03, lo=0.85, hi=0.98, h_lo=24, h_hi=96,
                          maker_only=False)
    assert len(tr) > 20
    return float(tr["edge_c"].mean())


def test_synthetic_rule_finds_planted_mispricing():
    assert _run(0.25) > _run(0.0) + 1.0


def test_bracket_check_on_synthetic_ladders():
    spot, lad, _ = lmod.synthetic(days=12, assets=("BTC",), fills_per_strike=1)
    b = lmod.bracket_check(lad, lmod.resample_spot(spot))
    assert b["inside_0"].mean() == 1.0                          # outcomes were drawn from the price at the end bar


def test_parse_strike_formats():
    assert lmod.parse_strike("Bitcoin above $112K on August 25?") == 112_000.0
    assert lmod.parse_strike("Will the price of Bitcoin be above $116,000 on September 20?") == 116_000.0
    assert lmod.parse_strike("Will the price of XRP be above $0.40 on November 28?") == 0.40
    assert lmod.parse_strike("Bitcoin above $1.2M on June 1?") == 1_200_000.0
    assert lmod.parse_strike("Will Bitcoin reach $150,000 in December?") is None
