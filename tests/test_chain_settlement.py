"""classify_settlement (scripts/wallet_chain_settlement.py) on synthetic decoded logs. No network."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("wcs", ROOT / "scripts" / "wallet_chain_settlement.py")
wcs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wcs)

W, X, ROUTER = "0x" + "11" * 20, "0x" + "22" * 20, "0x" + "33" * 20
ZERO = "0x" + "00" * 20
USDC, PUSD, CTF, PM = "0x" + "aa" * 20, "0x" + "bb" * 20, "0x" + "cc" * 20, "0x" + "dd" * 20
ADAPTER, RESERVE, MODULE = "0x" + "ee" * 20, "0x" + "ef" * 20, "0x" + "f0" * 20
COLL, TOK, WRAP = {USDC, PUSD}, {CTF, PM}, {PUSD, RESERVE}


def coll(token, frm, to, v):
    return {"event_name": "erc20_transfer", "address": token, "from_": frm, "to": to, "value": v}


def batch(contract, frm, to, ids, vals):
    return {"event_name": "transfer_batch", "address": contract, "from_": frm, "to": to,
            "token_ids": ids, "values": vals}


def single(contract, frm, to, tid, v):
    return {"event_name": "transfer_single", "address": contract, "from_": frm, "to": to, "token_id": tid, "value": v}


def cls(logs):
    return wcs.classify_settlement(logs, W, COLL, TOK, WRAP, PUSD)


def test_direct_ctf_merge_and_batched_merges_in_two_markets():
    one = [batch(CTF, W, ZERO, ["1", "2"], [230.0, 230.0]), coll(USDC, CTF, W, 230.0),
           {"event_name": "positions_merge", "address": CTF, "stakeholder": W, "amount": 230.0}]
    assert cls(one)["kind"] == "merge" and cls(one)["net_collateral"] == pytest.approx(230.0)
    # neg-risk merges in two markets in one transaction: unequal amounts across markets
    two = [batch(CTF, W, ADAPTER, ["1", "2"], [636.0, 636.0]), coll(USDC, X, W, 636.0),
           {"event_name": "negrisk_positions_merge", "address": ADAPTER, "stakeholder": W, "amount": 636.0},
           batch(CTF, W, ADAPTER, ["3", "4"], [555.0, 555.0]), coll(USDC, X, W, 555.0),
           {"event_name": "negrisk_positions_merge", "address": ADAPTER, "stakeholder": W, "amount": 555.0},
           {"event_name": "positions_merge", "address": CTF, "stakeholder": ADAPTER, "amount": 636.0}]
    r = cls(two)
    assert r["kind"] == "merge" and r["top_payer"] == X and "positions_merge@other" in r["events"]


def test_v3_merge_and_redeem_from_token_flows_only():
    merge = [single(PM, W, MODULE, "1", 3000.0), single(PM, W, MODULE, "2", 3000.0), coll(PUSD, ZERO, W, 3000.0)]
    assert cls(merge)["kind"] == "merge"
    redeem = [single(PM, W, MODULE, "1", 120.0), coll(PUSD, ZERO, W, 120.0)]
    assert cls(redeem)["kind"] == "redeem"
    worthless = [single(PM, W, MODULE, "2", 50.0)]
    assert cls(worthless)["kind"] == "redeem" and cls(worthless)["net_collateral"] == 0


def test_split_convert_and_trade():
    split = [coll(USDC, W, CTF, 100.0), batch(CTF, ZERO, W, ["1", "2"], [100.0, 100.0])]
    assert cls(split)["kind"] == "split" and cls(split)["net_collateral"] == pytest.approx(-100.0)
    convert = [single(CTF, W, ADAPTER, "9", 10.0), batch(CTF, ADAPTER, W, ["3", "5"], [10.0, 10.0])]
    assert cls(convert)["kind"] == "convert"
    trade = [{"event_name": "order_filled_v2", "address": X, "maker": W, "taker": X},
             single(CTF, X, W, "1", 5.0), coll(USDC, W, X, 2.0)]
    assert cls(trade)["kind"] == "trade"


def test_deposit_as_pusd_mint_paid_by_a_router_and_unwrap_paid_to_someone_else():
    dep = [coll(USDC, ROUTER, PUSD, 5000.0), coll(PUSD, ZERO, W, 5000.0), coll(USDC, PUSD, RESERVE, 5000.0)]
    r = cls(dep)
    assert r["kind"] == "wrap_or_transfer" and r["mint_funded_ext"] == pytest.approx(5000.0)
    self_wrap = [coll(USDC, W, PUSD, 10.0), coll(PUSD, ZERO, W, 10.0), coll(USDC, PUSD, RESERVE, 10.0)]
    assert cls(self_wrap)["mint_funded_ext"] == 0
    unwrap = [coll(PUSD, W, PUSD, 700.0), coll(USDC, RESERVE, X, 700.0)]
    assert cls(unwrap)["burn_paid_ext"] == pytest.approx(700.0)
    # settlement mints are not deposits even if someone else paid the adapter
    merge = [single(PM, W, MODULE, "1", 3.0), single(PM, W, MODULE, "2", 3.0), coll(USDC, ROUTER, PUSD, 3.0),
             coll(PUSD, ZERO, W, 3.0)]
    assert cls(merge)["mint_funded_ext"] == 0


def test_held_value_counts_each_token_once():
    # the OPEN query also returns the MERGEABLE / REDEEMABLE rows: the same token must not be counted twice
    open_rows = [{"token_id": "1", "outcome_index": 0, "current_value": 30000.0},
                 {"token_id": "2", "outcome_index": 1, "current_value": 0.0},
                 {"token_id": "3", "outcome_index": 0, "current_value": 500.0}]
    mergeable = [{"token_id": "1", "outcome_index": 0, "current_value": 30000.0}]
    redeemable = [{"token_id": "3", "outcome_index": 0, "current_value": 500.0}]
    assert wcs.held_value(open_rows + redeemable + mergeable) == pytest.approx(30500.0)
    assert wcs.held_value([]) == 0.0


def test_income_roles_disperse_and_labels():
    import pandas as pd
    disperse, ops, dist, stranger = "0x" + "d1" * 20, "0x" + "0b" * 20, "0x" + "0c" * 20, "0x" + "0e" * 20
    ext = pd.DataFrame([
        # refund from an ops sender through Disperse, no API income row -> unlabelled ops income
        {"direction": "in", "cp": disperse, "payer": ops, "tx_hash": "0xa1", "cls": "transfer", "value": 88534.1},
        # rebate through Disperse with a TAKER_REBATE row -> labelled
        {"direction": "in", "cp": disperse, "payer": ops, "tx_hash": "0xa2", "cls": "transfer", "value": 634.79},
        # someone else using Disperse -> a deposit, not income
        {"direction": "in", "cp": disperse, "payer": stranger, "tx_hash": "0xa3", "cls": "unclassified", "value": 560.3},
        # a distributor paying 10+ addresses per tx, no row -> other income
        {"direction": "in", "cp": dist, "payer": dist, "tx_hash": "0xa4", "cls": "transfer", "value": 20.0},
        # plain transfer out -> withdrawal; a fill -> trade; small unread -> unclassified
        {"direction": "out", "cp": stranger, "payer": stranger, "tx_hash": "0xa5", "cls": "transfer", "value": 1e5},
        {"direction": "in", "cp": stranger, "payer": stranger, "tx_hash": "0xa6", "cls": "trade", "value": 50.0},
        {"direction": "in", "cp": stranger, "payer": stranger, "tx_hash": "0xa7", "cls": "unclassified", "value": 5.0},
        # Disperse leg whose receipt could not be read: sender unknown -> unclassified, not a deposit
        {"direction": "in", "cp": disperse, "payer": disperse, "tx_hash": "0xa8", "cls": "transfer", "value": 70.0},
    ])
    roles = wcs.income_roles(ext, labelled={"0xa2"}, ops={ops}, payers={dist, disperse}, disperse=disperse)
    assert roles.tolist() == ["income_ops", "income_labelled", "funding", "income_other", "funding", "trade",
                              "unclassified", "unclassified"]
