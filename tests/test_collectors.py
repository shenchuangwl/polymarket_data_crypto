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
    # row 1 is row 0 stored twice (same row key): dropped
    clean, log = clean_trades(t, cfg)
    assert len(clean) == 2 and bool(clean["flag_dust"].sum() == 1)
    assert set(log["rule"]) >= {"duplicate_fill", "dust", "excluded_address", "invalid_price"}
    # identical fields under distinct row keys are separate fills (repeats in one API response): both kept
    rep = t.iloc[[0, 1]].copy()
    rep.loc[rep.index[1], "trade_uid"] = "repeat-1"
    kept, rlog = clean_trades(rep, cfg)
    assert len(kept) == 2 and "duplicate_fill" not in set(rlog.get("rule", pd.Series(dtype=str)))


def test_activity_uid_keeps_batched_merges_apart(cfg):
    """One transaction can merge equal amounts in several markets; MERGE rows carry no token, so the key needs the
    condition (114 MERGE rows were dropped as duplicates before). Rows with a token keep their original key."""
    from pmresearch.collectors import uid
    from pmresearch.collectors.data_api import normalize_activity
    from pmresearch.storage import Storage
    base = {"proxy_wallet": "0xA1", "type": "MERGE", "transaction_hash": "0xbatch", "token_id": "", "side": "",
            "size": 4970.0, "usdc_size": 4970.0, "timestamp": 1796775661, "outcome_index": 999}
    m1, m2 = ({**base, "condition_id": "0xc1"}, {**base, "condition_id": "0xc2"})
    r1, r2 = normalize_activity(m1, "data_v2"), normalize_activity(m2, "data_v2")
    assert r1["activity_uid"] != r2["activity_uid"]
    tr = {**base, "type": "TRADE", "token_id": "111", "side": "BUY", "condition_id": "0xc1", "price": 0.5}
    assert normalize_activity(tr, "data_v2")["activity_uid"] == uid("data_v2", "0xa1", "TRADE", "0xbatch", "111", "BUY",
                                                                    4970.0, 4970.0, 1796775661)
    # an existing database: the stored row still has the old key; the migration re-keys it, so a re-fetch adds only
    # the row that had been lost instead of storing the kept one twice
    st = Storage(cfg)
    old = {**r1, "activity_uid": uid("data_v2", "0xa1", "MERGE", "0xbatch", "", "", 4970.0, 4970.0, 1796775661)}
    st.insert("activity", pd.DataFrame([old]))
    st.con.execute("DELETE FROM schema_migrations")
    st._migrate()
    assert st.df("SELECT activity_uid FROM activity")["activity_uid"].tolist() == [r1["activity_uid"]]
    st.insert("activity", pd.DataFrame([r1, r2]))
    assert st.count("activity") == 2
    assert "re-keyed 1" in st.df("SELECT detail FROM schema_migrations").iloc[0, 0]
    st._migrate()                                                          # applied once only
    assert st.count("schema_migrations") == 1
    st.close()


def test_identical_fills_in_one_response_are_all_kept(cfg):
    """Three identical fills in one response are three fills: the first keeps its key, repeats get a suffix."""
    import httpx
    from pmresearch.collectors.data_api import DataApiCollector, normalize_activity
    from pmresearch.http import ApiClient, MemoryFetchLog
    from pmresearch.storage import Storage
    fill = {"proxy_wallet": "0xa1", "type": "TRADE", "transaction_hash": "0xt", "token_id": "d1", "side": "BUY",
            "condition_id": "0xc", "size": 877.0, "usdc_size": 657.75, "price": 0.75, "timestamp": 1_780_000_000 - 60}
    other = {**fill, "size": 10.0, "usdc_size": 7.5}

    def handler(req):
        return httpx.Response(200, json={"data": [fill, fill, other, fill], "pagination": {"has_more": False}})

    st = Storage(cfg)
    client = ApiClient(cfg, transport=httpx.MockTransport(handler), fetch_log=MemoryFetchLog(), sleep=lambda s: None)
    df = DataApiCollector(cfg, client, st).activity("0xa1", since="7d", now=1_780_000_000)
    assert len(df) == 4 and df["activity_uid"].nunique() == 4
    assert normalize_activity(fill, "data_v2")["activity_uid"] in set(df["activity_uid"])     # first keeps its key
    assert st.df("SELECT SUM(size) s FROM activity").iloc[0, 0] == 877 * 3 + 10
    st.close()


def test_fetch_wallet_continues_after_one_wallet_fails(cfg, tmp_path, capsys):
    """A server error deep in one wallet's history must not stop the rest of the batch."""
    import httpx
    import yaml
    from pmresearch import cli
    from pmresearch.collectors.data_api import DataApiCollector
    calls = []

    def fake_fetch(self, w, **kw):
        calls.append(w)
        if w == "0xbad":
            raise httpx.HTTPStatusError("HTTP 503", request=httpx.Request("GET", "http://x"), response=httpx.Response(503))
        return {"trades": [], "activity": [], "positions": [], "closed_positions": [], "user_stats": {}}

    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(json.loads(json.dumps(cfg.data, default=str))), encoding="utf-8")
    orig = DataApiCollector.fetch_wallet
    DataApiCollector.fetch_wallet = fake_fetch
    try:
        rc = cli.main(["--config", str(p), "--log-level", "WARNING", "fetch-wallet", "0xbad", "0xgood"])
        out = capsys.readouterr().out
        assert rc == 0 and calls == ["0xbad", "0xgood"]
        assert "0xbad: FAILED" in out and "1 of 2 wallets failed" in out
        assert cli.main(["--config", str(p), "--log-level", "WARNING", "fetch-wallet", "0xbad"]) == 3   # all failed
    finally:
        DataApiCollector.fetch_wallet = orig
