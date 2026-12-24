"""carry_terms and parse_ts (scripts/wallet_chain_carry.py) on synthetic legs. No network."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("wcc", ROOT / "scripts" / "wallet_chain_carry.py")
wcc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wcc)


def test_parse_ts_gamma_and_iso():
    assert wcc.parse_ts("2025-07-26 19:16:32+00") == pytest.approx(1753557392.0)
    assert wcc.parse_ts("2025-07-26T19:16:32.000Z") == pytest.approx(1753557392.0)
    assert wcc.parse_ts(None) is None and wcc.parse_ts("") is None


def test_carry_terms_pre_and_post_close():
    legs = pd.DataFrame([
        # A -> B before close: cost moves at A's avg (0.999 x 1000)
        {"sender": "A", "receiver": "B", "plain": True, "phase": "pre", "carry_value": 999.0, "payout_value": 1000.0},
        # B -> C after close: B was the holder at close and is settled; C's redemption is not official
        {"sender": "B", "receiver": "C", "plain": True, "phase": "post", "carry_value": 999.0, "payout_value": 1000.0},
        # a fill is not a plain transfer and is ignored
        {"sender": "A", "receiver": "C", "plain": False, "phase": "pre", "carry_value": 5.0, "payout_value": 5.0},
        # unknown close time counts as pre
        {"sender": "C", "receiver": "A", "plain": True, "phase": "unknown", "carry_value": 10.0, "payout_value": 0.0},
    ])
    t = wcc.carry_terms(legs).set_index("wallet")
    assert t.loc["A", "predicted_cash_minus_official"] == pytest.approx(-999.0 + 10.0)
    assert t.loc["B", "predicted_cash_minus_official"] == pytest.approx(999.0 - 1000.0)
    assert t.loc["C", "predicted_cash_minus_official"] == pytest.approx(1000.0 - 10.0)
    # transfers inside a group cancel
    assert t["predicted_cash_minus_official"].sum() == pytest.approx(0.0)
