# SYNTHETIC TEST FIXTURE — not real Polymarket data
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from pmresearch.scoring import hard_filter_reasons, score_wallets, verification_status


def _metrics():
    base = {"window_name": "30d", "trade_count": 200, "active_days": 20, "history_days": 60, "volume_usdc": 50_000,
            "dominance": 0.2, "max_drawdown_frac": 0.1, "roi": 0.3, "total_pnl": 1000, "sharpe_daily": 2.0,
            "profit_factor": 2.0, "win_rate_market": 0.6, "consistency_weekly": 0.7, "bilateral_ratio": 0.8,
            "timing_ratio": 0.5, "hold_to_resolution_ratio": 0.5, "maker_ratio": 0.4, "flag_contract_like": False,
            "crypto_share": 0.95, "crypto_share_known": 1.0}
    rows = [dict(base, wallet="0xgood1"), dict(base, wallet="0xgood2", total_pnl=500, roi=0.1, sharpe_daily=1.0),
            dict(base, wallet="0xfew", trade_count=10, dominance=0.9),
            dict(base, wallet="0xoutlier", roi=500.0)]
    return pd.DataFrame(rows)


def test_hard_filter_reasons():
    r = hard_filter_reasons({"trade_count": 10, "dominance": 0.9, "active_days": 5, "history_days": 30,
                             "volume_usdc": 5000, "max_drawdown_frac": 0.1, "roi": 0.2},
                            {"min_trades": 50, "max_dominance": 0.6, "min_active_days": 3})
    assert any("trade_count" in x for x in r) and any("dominance" in x for x in r) and len(r) == 2
    assert hard_filter_reasons({}, {"min_trades": 50}) == ["trade_count missing (required by min_trades)"]


def test_contributions_sum_to_score_and_failures_explained(cfg):
    scores, comps = score_wallets(_metrics(), cfg, "default")
    s = scores.set_index("wallet")
    for w in ("0xgood1", "0xgood2"):
        total = comps[comps["wallet"] == w]["contribution"].sum()
        assert s.loc[w, "score"] == pytest.approx(total + s.loc[w, "bonus_points"])
        assert bool(s.loc[w, "passed_filters"])
    assert s.loc["0xgood1", "score"] > s.loc["0xgood2", "score"]
    assert np.isnan(s.loc["0xfew", "score"]) and not s.loc["0xfew", "passed_filters"]
    reasons = json.loads(s.loc["0xfew", "filter_reasons"])
    assert any("trade_count" in x for x in reasons) and any("dominance" in x for x in reasons)
    assert any("outlier" in x for x in json.loads(s.loc["0xoutlier", "filter_reasons"]))


def test_legacy_v1_reproduces_notes_formula(cfg):
    scores, comps = score_wallets(_metrics(), cfg, "legacy_v1")
    s = scores.set_index("wallet").loc["0xgood1", "score"]
    # (0.8/0.8)*30 + 0.8*25 + 0.5*15 + 0.5*15 + 0.4*15
    assert s == pytest.approx(30 + 20 + 7.5 + 7.5 + 6.0)


def test_unverifiable_pnl_fails_the_hard_filters(cfg):
    """A page-capped fetch or a history short of the join date can show profits that are not there."""
    recon = pd.DataFrame([
        {"wallet": "0xgood1", "api_field": "user_stats.realized_pnl", "comparable": True, "scope_note": "ok"},
        {"wallet": "0xgood1", "api_field": "positions.sum(total_pnl)", "comparable": False, "scope_note": "pos"},
        {"wallet": "0xgood2", "api_field": "user_stats.realized_pnl", "comparable": False,
         "scope_note": "/v2/activity fetch cut by the page cap: the oldest history is missing; user-stats as of x"},
        {"wallet": "0xfew", "api_field": "positions.sum(total_pnl)", "comparable": False, "scope_note": "pos"}])
    ver = verification_status(recon)
    assert ver["0xgood1"] == (True, "") and not ver["0xgood2"][0] and "page cap" in ver["0xgood2"][1]
    assert "as of" not in ver["0xgood2"][1] and "0xfew" not in ver                # only user-stats rows count
    cfg2 = cfg.with_overrides({"screening.require_verifiable_pnl": True})
    s = score_wallets(_metrics(), cfg2, verification=ver)[0].set_index("wallet")
    assert s.loc["0xgood1", "passed_filters"] and not s.loc["0xgood2", "passed_filters"]
    assert "PnL not verifiable" in s.loc["0xgood2", "filter_reasons"]
    assert "no user-stats reconciliation" in s.loc["0xoutlier", "filter_reasons"]
    unchecked = score_wallets(_metrics(), cfg2)[0].set_index("wallet")             # no verification given
    assert unchecked.loc["0xgood2", "passed_filters"]


def test_crypto_share_filter(cfg):
    """Mainly-Crypto wallets only; a share computed on too little classified volume counts as unknown."""
    scr = {"min_crypto_share": 0.5, "min_crypto_share_known": 0.9}
    assert hard_filter_reasons({"crypto_share": 0.8, "crypto_share_known": 0.95}, scr) == []
    r = hard_filter_reasons({"crypto_share": 0.2, "crypto_share_known": 1.0}, scr)
    assert len(r) == 1 and "not mainly a Crypto trader" in r[0]
    assert "unknown: 60%" in hard_filter_reasons({"crypto_share": 0.9, "crypto_share_known": 0.6}, scr)[0]
    assert "unknown: n/a" in hard_filter_reasons({}, scr)[0]
    assert hard_filter_reasons({}, {}) == []                                     # filter off without the key
    m = _metrics()
    m.loc[m["wallet"] == "0xgood2", "crypto_share"] = 0.1
    s = score_wallets(m, cfg.with_overrides({"screening.min_crypto_share": 0.5}))[0].set_index("wallet")
    assert s.loc["0xgood1", "passed_filters"] and not s.loc["0xgood2", "passed_filters"]


def test_pnl_gap_beyond_the_allowed_share_fails_verification():
    def rows(w, diff, api, field="total_pnl_fifo+open_position_fees"):
        return [{"wallet": w, "api_field": "user_stats.economic_pnl", "computed_field": field, "comparable": True,
                 "diff": diff, "api_value": api, "scope_note": ""}]
    recon = pd.DataFrame(rows("0xok", 4_000, 100_000) + rows("0xfar", 20_500, 100_000)
                         + rows("0xsmall", 900, 3_000)                                  # 30%, but 900 USDC
                         + rows("0xplain", 9_000, 100_000, "total_pnl_fifo")
                         + rows("0xplain", 1_000, 100_000)[:0])
    v = verification_status(recon, 0.05, 1000)
    assert v["0xok"] == (True, "") and v["0xsmall"] == (True, "")
    assert not v["0xfar"][0] and "+20.5%" in v["0xfar"][1] and "allowed 5%" in v["0xfar"][1]
    assert not v["0xplain"][0]                                    # falls back to the plain total row
    # API convention preferred: plain total off by 9%, total + open-position fees off by 1%
    both = pd.DataFrame(rows("0xw", 9_000, 100_000, "total_pnl_fifo") + rows("0xw", 1_000, 100_000))
    assert verification_status(both, 0.05, 0)["0xw"] == (True, "")
    assert verification_status(recon)["0xfar"] == (True, "")    # no gap limit: comparability only
