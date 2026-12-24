"""ledger_by_condition, positions_by_condition and classify_conditions (scripts/wallet_chain_markets.py) on
synthetic rows. No network."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("wcm", ROOT / "scripts" / "wallet_chain_markets.py")
wcm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wcm)


def _act():
    return pd.DataFrame([
        # c1: bought 100 Yes for 40, redeemed at 1 -> +60; official books the same
        {"type": "TRADE", "side": "BUY", "usdc_size": 40.0, "size": 100.0, "condition_id": "c1", "outcome": "Yes", "event_slug": "e1"},
        {"type": "REDEEM", "side": "", "usdc_size": 100.0, "size": 100.0, "condition_id": "c1", "outcome": "Yes", "event_slug": "e1"},
        # c2: bought 200 No for 180, sold 200 for 185 -> +5; official says it bought 190 shares
        {"type": "TRADE", "side": "BUY", "usdc_size": 180.0, "size": 200.0, "condition_id": "c2", "outcome": "No", "event_slug": "e2"},
        {"type": "TRADE", "side": "SELL", "usdc_size": 185.0, "size": 200.0, "condition_id": "c2", "outcome": "No", "event_slug": "e2"},
        # c3: traded, official has no row
        {"type": "TRADE", "side": "BUY", "usdc_size": 10.0, "size": 20.0, "condition_id": "c3", "outcome": "Up", "event_slug": "e3"},
        {"type": "REDEEM", "side": "", "usdc_size": 20.0, "size": 20.0, "condition_id": "c3", "outcome": "Up", "event_slug": "e3"},
        # c4 and c5 in one event with a conversion recorded on c4: c5 must not count as a share mismatch
        {"type": "CONVERSION", "side": "", "usdc_size": 0.0, "size": 5.0, "condition_id": "c4", "outcome": "", "event_slug": "e4"},
        {"type": "TRADE", "side": "BUY", "usdc_size": 3.0, "size": 5.0, "condition_id": "c5", "outcome": "No", "event_slug": "e4"},
        {"type": "REWARD", "side": "", "usdc_size": 7.0, "size": 0.0, "condition_id": None, "outcome": "", "event_slug": None},
    ])


def _pos():
    rows = [("t1", "c1", "Yes", 100.0, 60.0, 0.0, 0.0, "CLOSED", "e1"),
            ("t2", "c2", "No", 190.0, -10.0, 0.0, 0.0, "CLOSED", "e2"),
            ("t5", "c5", "No", 0.0, 1.0, 0.0, 0.0, "CLOSED", "e4"),
            # an open position listed twice (OPEN and MERGEABLE): counted once
            ("t6", "c6", "Yes", 10.0, 0.0, 2.0, 7.0, "OPEN", "e6"),
            ("t6", "c6", "Yes", 10.0, 0.0, 2.0, 7.0, "MERGEABLE", "e6")]
    return pd.DataFrame([dict(token_id=t, condition_id=c, outcome=o, total_size=ts, realized_pnl=rp, unrealized_pnl=up,
                              current_value=cv, q_status=st, event_slug=ev, negative_risk=False, title=c, end_date=None)
                         for t, c, o, ts, rp, up, cv, st, ev in rows])


def test_ledger_and_positions_by_condition():
    led = wcm.ledger_by_condition(_act())
    assert led.loc["c1", "ledger_cf"] == pytest.approx(60.0)
    assert led.loc["c2", "ledger_cf"] == pytest.approx(5.0)
    assert led.loc["c4", "conversions"] == 1
    off = wcm.positions_by_condition(_pos())
    assert off.loc["c6", "held"] == pytest.approx(7.0) and off.loc["c6", "off_unrealized"] == pytest.approx(2.0)


def test_classify_conditions():
    act, pos = _act(), _pos()
    off = wcm.positions_by_condition(pos)
    m = wcm.ledger_by_condition(act).join(off, how="outer")
    m["rows"] = m["rows"].fillna(0)
    m["in_activity"] = m["rows"] > 0
    m["in_positions"] = m.index.isin(off.index)
    m["diff"] = m["ledger_cf"].fillna(0) - m["off_realized"].fillna(0)
    m = m.reset_index().rename(columns={"index": "condition_id"})
    cause = dict(zip(m["condition_id"], wcm.classify_conditions(m, act, pos, min_diff=10.0)))
    assert cause["c1"] == "other"                      # shares agree
    assert cause["c2"] == "share_mismatch"             # 190 official vs 200 bought, PnL 5 vs -10
    assert cause["c3"] == "no_official_rows"           # traded, no official row
    assert cause["c5"] == "other"                      # its event has a conversion
    # a share gap without a PnL gap is not flagged
    assert dict(zip(m["condition_id"], wcm.classify_conditions(m, act, pos, min_diff=100.0)))["c2"] == "other"


def test_official_zero_shares():
    act = pd.DataFrame([{"type": "TRADE", "side": "SELL", "usdc_size": 50.0, "size": 100.0, "condition_id": "k",
                         "outcome": "Yes", "event_slug": "ek"}])
    pos = pd.DataFrame([dict(token_id="tk", condition_id="k", outcome="Yes", total_size=0.0, realized_pnl=-49.0,
                             unrealized_pnl=0.0, current_value=0.0, q_status="CLOSED", event_slug="ek",
                             negative_risk=False, title="k", end_date=None)])
    off = wcm.positions_by_condition(pos)
    m = wcm.ledger_by_condition(act).join(off, how="outer").reset_index().rename(columns={"index": "condition_id"})
    m["in_activity"], m["in_positions"] = True, True
    m["diff"] = m["ledger_cf"] - m["off_realized"]
    assert wcm.classify_conditions(m, act, pos).tolist() == ["official_zero_shares"]
