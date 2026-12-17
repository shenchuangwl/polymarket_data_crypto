# SYNTHETIC TEST FIXTURE — not real Polymarket data (payloads are hand-made in the documented field shapes)
from __future__ import annotations

import json

import pandas as pd

from pmresearch.clean import clean_trades
from pmresearch.collectors.chain import decode_log, event_topic, keccak256
from pmresearch.collectors.clob import normalize_book
from pmresearch.collectors.data_api import normalize_trade
from pmresearch.collectors.gamma import CryptoClassifier
from pmresearch.collectors.ws_recorder import SequenceTracker, flatten_message
from fixtures.synthetic import T0_UNIX, W1, trade


def test_keccak_known_vectors():
    assert keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert event_topic("Transfer(address,address,uint256)") == \
        "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def _word(v: int) -> str:
    return f"{v:064x}"


def test_decode_v2_order_filled():
    topic = event_topic("OrderFilled(bytes32,address,address,uint8,uint256,uint256,uint256,uint256,bytes32,bytes32)")
    maker, taker = "0x" + "11" * 20, "0x" + "22" * 20
    log = {"topics": [topic, "0x" + "ab" * 32, "0x" + "0" * 24 + maker[2:], "0x" + "0" * 24 + taker[2:]],
           "data": "0x" + "".join(_word(v) for v in (0, 123, 470_000, 1_000_000, 0, 0, 0))}
    out = decode_log(log, {topic: "order_filled_v2"})
    assert out["maker_side"] == "BUY" and out["token_id"] == "123"
    assert out["usdc"] == 0.47 and out["shares"] == 1.0 and abs(out["price"] - 0.47) < 1e-12
    assert out["maker"] == maker and out["taker"] == taker


def test_normalize_v2_trade_snake_case():
    t = {"proxy_wallet": W1.upper().replace("0X", "0x"), "side": "buy", "token_id": "999", "condition_id": "0xc1",
         "size": "12.5", "price": "0.42", "timestamp": T0_UNIX, "outcome": "Up", "outcome_index": 0,
         "transaction_hash": "0xdead"}
    r = normalize_trade(t, "data_v2")
    assert r["wallet"] == W1 and r["side"] == "BUY" and r["ts_unix"] == T0_UNIX
    assert abs(r["usdc_value"] - 5.25) < 1e-12 and r["role"] == "unknown"
    assert normalize_trade(t, "data_v2")["trade_uid"] == r["trade_uid"]          # deterministic id


def test_book_is_sorted_explicitly():
    b = normalize_book({"bids": [{"price": "0.40", "size": "5"}, {"price": "0.45", "size": "1"}],
                        "asks": [{"price": "0.60", "size": "5"}, {"price": "0.55", "size": "2"}]})
    assert b["bids"][0][0] == 0.45 and b["asks"][0][0] == 0.55


def test_sequence_tracker_and_flatten():
    tr = SequenceTracker()
    assert tr.check("a", "e1", 5, is_snapshot=True) is False
    assert tr.check("a", "e1", 6) is False
    assert tr.check("a", "e1", 6) is False          # duplicate delivery
    assert tr.check("a", "e1", 8) is True           # skipped 7
    assert tr.check("a", "e2", 9) is True           # new epoch
    msg = {"event_type": "price_change", "market": "0xc1", "timestamp": "1700000000000",
           "price_changes": [{"asset_id": "a", "side": "BUY", "price": "0.5", "size": "10", "epoch": "e2", "seq": 10},
                             {"asset_id": "b", "side": "SELL", "price": "0.51", "size": "0", "epoch": "e2", "seq": 10}]}
    rows = flatten_message(msg, 1_700_000_000_000_000_000, tr)
    assert [r["asset_id"] for r in rows] == ["a", "b"] and rows[0]["seq_gap"] is False


def test_crypto_classifier():
    c = CryptoClassifier.__new__(CryptoClassifier)
    from pmresearch.config import load_config
    CryptoClassifier.__init__(c, load_config())
    r = c.classify("Bitcoin Up or Down - 15m", "btc-updown-15m-1765000000")
    assert r["is_crypto"] and r["crypto_asset"] == "BTC" and r["is_updown"] and r["cadence_minutes"] == 15
    assert not c.classify("Will it rain in Paris?")["is_crypto"]


def test_clean_trades_rules(cfg):
    exch = cfg.get("chain.contracts.ctf_exchange_v2.address").lower()
    t = pd.DataFrame([trade(W1, "c1", "t1", 0, "BUY", 10, 0.5, T0_UNIX, tx="0x1"),
                      trade(W1, "c1", "t1", 0, "BUY", 10, 0.5, T0_UNIX, tx="0x1"),        # duplicate fill
                      trade(W1, "c1", "t1", 0, "BUY", 1, 0.5, T0_UNIX + 9, tx="0x2"),      # dust (< $1)
                      trade(exch, "c1", "t1", 0, "BUY", 10, 0.5, T0_UNIX, tx="0x3"),       # protocol contract
                      trade(W1, "c1", "t1", 0, "BUY", 10, 1.5, T0_UNIX, tx="0x4")])        # invalid price
    t.loc[1, "trade_uid"] = "dup"
    clean, log = clean_trades(t, cfg)
    assert len(clean) == 2 and bool(clean["flag_dust"].sum() == 1)
    assert set(log["rule"]) >= {"duplicate_fill", "dust", "excluded_address", "invalid_price"}
