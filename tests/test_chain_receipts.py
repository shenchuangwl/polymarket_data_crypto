"""Receipt decoding for wallet roles (maker / taker), counterparties and fees. No network: synthetic receipts built
from the event layouts in ctf-exchange (V1) and ctf-exchange-v2 (V2), and a mocked JSON-RPC endpoint."""
from __future__ import annotations

import json

import httpx
import pytest

from pmresearch.chain_receipts import (ChainReader, VIEW_SELECTORS, classify_code, exchange_addresses,
                                       wallet_fills_from_decoded)
from pmresearch.collectors.chain import event_topic
from pmresearch.http import ApiClient, MemoryFetchLog

W = "0x" + "11" * 20          # the wallet under study
A = "0x" + "22" * 20          # another trader
B = "0x" + "33" * 20          # a third trader
TOKEN = 1234
OTHER_TOKEN = 5678


def _w(v: int) -> str:
    return f"{v:064x}"


def _pad(addr: str) -> str:
    return "0x" + "0" * 24 + addr.lower().removeprefix("0x")


def _sig(cfg, name):
    return event_topic(cfg.get("chain.events")[name]["signature"])


def _v2_filled(cfg, exchange, order_hash, maker, taker, side, token, maker_amt, taker_amt, fee, idx):
    data = "0x" + _w(side) + _w(token) + _w(maker_amt) + _w(taker_amt) + _w(fee) + _w(0) + _w(0)
    return {"address": exchange, "logIndex": hex(idx), "data": data,
            "topics": [_sig(cfg, "order_filled_v2"), "0x" + _w(order_hash), _pad(maker), _pad(taker)]}


def _v2_matched(cfg, exchange, order_hash, taker_maker, side, token, maker_amt, taker_amt, idx):
    data = "0x" + _w(side) + _w(token) + _w(maker_amt) + _w(taker_amt)
    return {"address": exchange, "logIndex": hex(idx), "data": data,
            "topics": [_sig(cfg, "orders_matched_v2"), "0x" + _w(order_hash), _pad(taker_maker)]}


def _v1_filled(cfg, exchange, order_hash, maker, taker, maker_asset, taker_asset, maker_amt, taker_amt, fee, idx):
    data = "0x" + _w(maker_asset) + _w(taker_asset) + _w(maker_amt) + _w(taker_amt) + _w(fee)
    return {"address": exchange, "logIndex": hex(idx), "data": data,
            "topics": [_sig(cfg, "order_filled_v1"), "0x" + _w(order_hash), _pad(maker), _pad(taker)]}


def _v1_matched(cfg, exchange, order_hash, taker_maker, maker_asset, taker_asset, maker_amt, taker_amt, idx):
    data = "0x" + _w(maker_asset) + _w(taker_asset) + _w(maker_amt) + _w(taker_amt)
    return {"address": exchange, "logIndex": hex(idx), "data": data,
            "topics": [_sig(cfg, "orders_matched_v1"), "0x" + _w(order_hash), _pad(taker_maker)]}


def _reader(cfg, tmp_path, handler=None):
    client = ApiClient(cfg, transport=httpx.MockTransport(handler or (lambda r: httpx.Response(500))),
                       fetch_log=MemoryFetchLog(), sleep=lambda s: None)
    return ChainReader(cfg, client, cache_dir=tmp_path / "rc", rpc_url="http://127.0.0.1:9/rpc")


def test_v2_wallet_as_maker_is_filled_by_another_traders_taker_order(cfg, tmp_path):
    ex = cfg.get("chain.contracts")["ctf_exchange_v2"]["address"]
    r = _reader(cfg, tmp_path)
    # A's taker order (BUY) fills W's resting SELL at 0.40: W gives 100 shares, receives 40 pUSD.
    logs = [_v2_filled(cfg, ex, 1, W, A, 1, TOKEN, 100_000_000, 40_000_000, 0, 0),
            _v2_filled(cfg, ex, 2, A, ex, 0, TOKEN, 40_000_000, 100_000_000, 700_000, 1),
            _v2_matched(cfg, ex, 2, A, 0, TOKEN, 40_000_000, 100_000_000, 2)]
    rows = wallet_fills_from_decoded(r.decoded_logs({"logs": logs}), W, r.exchanges)
    assert len(rows) == 1
    f = rows[0]
    assert f["role"] == "maker" and f["counterparties"] == [A.lower()] and not f["direct_fill"]
    assert f["side"] == "SELL" and f["shares"] == 100 and f["price"] == pytest.approx(0.40) and f["fee_usdc"] == 0
    # the same transaction seen from A: A was the taker, paid 0.70 fee, its counterparty is W
    fa = wallet_fills_from_decoded(r.decoded_logs({"logs": logs}), A, r.exchanges)
    assert [x["role"] for x in fa] == ["taker"] and fa[0]["counterparties"] == [W.lower()]
    assert fa[0]["fee_usdc"] == pytest.approx(0.70) and fa[0]["side"] == "BUY"


def test_v2_wallet_as_taker_against_two_makers_including_a_mint(cfg, tmp_path):
    ex = cfg.get("chain.contracts")["negrisk_exchange_v2"]["address"]
    r = _reader(cfg, tmp_path)
    # W BUYs TOKEN as taker; A sells TOKEN (complementary), B buys OTHER_TOKEN (mint): both makers name W as taker
    logs = [_v2_filled(cfg, ex, 10, A, W, 1, TOKEN, 50_000_000, 20_000_000, 0, 0),
            _v2_filled(cfg, ex, 11, B, W, 0, OTHER_TOKEN, 30_000_000, 50_000_000, 0, 1),
            _v2_filled(cfg, ex, 12, W, ex, 0, TOKEN, 40_000_000, 100_000_000, 1_000_000, 2),
            _v2_matched(cfg, ex, 12, W, 0, TOKEN, 40_000_000, 100_000_000, 3)]
    rows = wallet_fills_from_decoded(r.decoded_logs({"logs": logs}), W, r.exchanges)
    assert len(rows) == 1 and rows[0]["role"] == "taker"
    assert rows[0]["counterparties"] == sorted([A.lower(), B.lower()]) and rows[0]["n_counterparties"] == 2
    assert rows[0]["price"] == pytest.approx(0.40) and rows[0]["token_id"] == str(TOKEN)
    assert not rows[0]["self_match"]
    amt = {x["cp"]: (x["usdc"], x["shares"]) for x in rows[0]["counterparty_amounts"]}
    assert amt[A.lower()] == (pytest.approx(20.0), pytest.approx(50.0))          # A sold 50 shares for 20
    assert amt[B.lower()] == (pytest.approx(30.0), pytest.approx(50.0))          # B bought 50 of the other side


def test_v1_roles_fee_asset_and_direct_operator_fill(cfg, tmp_path):
    ex = cfg.get("chain.contracts")["ctf_exchange_v1"]["address"]
    r = _reader(cfg, tmp_path)
    # V1: W's BUY order rests (makerAsset 0 = collateral) and is filled by A's taker order; fee in shares
    logs = [_v1_filled(cfg, ex, 1, W, A, 0, TOKEN, 38_000_000, 100_000_000, 2_000_000, 0),
            _v1_filled(cfg, ex, 2, A, ex, TOKEN, 0, 100_000_000, 38_000_000, 0, 1),
            _v1_matched(cfg, ex, 2, A, TOKEN, 0, 100_000_000, 38_000_000, 2)]
    f = wallet_fills_from_decoded(r.decoded_logs({"logs": logs}), W, r.exchanges)[0]
    assert f["role"] == "maker" and f["side"] == "BUY" and f["price"] == pytest.approx(0.38)
    assert f["fee_shares"] == pytest.approx(2.0) and f["fee_usdc"] is None and not f["direct_fill"]
    # fillOrder by an operator: no OrdersMatched names the operator -> maker, flagged direct_fill
    op = "0x" + "44" * 20
    f2 = wallet_fills_from_decoded(r.decoded_logs({"logs": [_v1_filled(cfg, ex, 3, W, op, 0, TOKEN, 1, 2, 0, 0)]}),
                                   W, r.exchanges)[0]
    assert f2["role"] == "maker" and f2["direct_fill"] and f2["counterparties"] == [op]


def test_wallet_absent_and_self_match(cfg, tmp_path):
    ex = cfg.get("chain.contracts")["ctf_exchange_v2"]["address"]
    r = _reader(cfg, tmp_path)
    logs = [_v2_filled(cfg, ex, 1, A, B, 1, TOKEN, 1, 1, 0, 0)]
    assert wallet_fills_from_decoded(r.decoded_logs({"logs": logs}), W, r.exchanges) == []
    logs = [_v2_filled(cfg, ex, 1, W, W, 1, TOKEN, 10, 4, 0, 0),
            _v2_filled(cfg, ex, 2, W, ex, 0, TOKEN, 4, 10, 0, 1),
            _v2_matched(cfg, ex, 2, W, 0, TOKEN, 4, 10, 2)]
    rows = wallet_fills_from_decoded(r.decoded_logs({"logs": logs}), W, r.exchanges)
    assert sorted(x["role"] for x in rows) == ["maker", "taker"] and all(x["self_match"] for x in rows)


def test_receipt_is_cached_and_only_allowed_methods_and_selectors_are_sent(cfg, tmp_path):
    ex = cfg.get("chain.contracts")["ctf_exchange_v2"]["address"]
    sent = []
    rcpt = {"transactionHash": "0x" + "ab" * 32, "blockNumber": "0x10", "status": "0x1", "from": A, "to": ex,
            "logs": [_v2_filled(cfg, ex, 1, W, A, 1, TOKEN, 100, 40, 0, 0)]}

    def handler(req):
        body = json.loads(req.content)
        sent.append((body["method"], body["params"]))
        if body["method"] == "eth_getTransactionReceipt":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": rcpt})
        if body["method"] == "eth_call" and body["params"][0]["data"] == VIEW_SELECTORS["getOwners()"]:
            res = "0x" + _w(32) + _w(1) + _w(int(B, 16))
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": res})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": "0x"})

    r = _reader(cfg, tmp_path, handler)
    tx = rcpt["transactionHash"]
    assert r.wallet_fills(tx, W)[0]["block_number"] == 16
    assert r.wallet_fills(tx, W)[0]["role"] == "maker"
    assert [m for m, _ in sent].count("eth_getTransactionReceipt") == 1          # second read from the disk cache
    assert r.owners(W) == [B.lower()]
    with pytest.raises(KeyError):
        r.view(W, "transfer(address,uint256)")                                  # not a read-only selector
    with pytest.raises(PermissionError):
        r.rpc("eth_sendRawTransaction", ["0x00"])
    assert set(exchange_addresses(cfg).values()) == {"ctf_exchange_v2", "negrisk_exchange_v2", "exchange_v3",
                                                      "ctf_exchange_v1", "negrisk_exchange_v1"}


def test_classify_code():
    assert classify_code("0x") == "eoa"
    assert classify_code("0xef0100" + "63" * 20) == "eoa_7702"
    assert classify_code("0x363d3d373d3d3d363d73" + "44" * 20 + "5af43d82803e903d91602b57fd5bf3") \
        == "eip1167_proxy:0x" + "44" * 20
    assert classify_code("0x6080604052600080546001600160a01b031681526020") == "gnosis_safe_proxy"
    assert classify_code("0x363d3d373d3d363d602036600436635c60da1b60e01b36527f"
                         "a3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50545a") == "erc1967_beacon_proxy"


def test_taker_rule_uses_the_emitting_contract_even_for_an_unlisted_exchange(cfg, tmp_path):
    r = _reader(cfg, tmp_path)
    new_ex = "0x" + "e3" * 20                    # an exchange that is not in chain.contracts
    logs = [_v2_filled(cfg, new_ex, 1, A, W, 1, TOKEN, 50, 20, 0, 0),
            _v2_filled(cfg, new_ex, 2, W, new_ex, 0, TOKEN, 20, 50, 1, 1),
            _v2_matched(cfg, new_ex, 2, W, 0, TOKEN, 20, 50, 2)]
    rows = wallet_fills_from_decoded(r.decoded_logs({"logs": logs}), W, r.exchanges)
    assert [(x["role"], x["known_exchange"], x["direct_fill"]) for x in rows] == [("taker", False, False)]
    v3 = cfg.get("chain.contracts")["exchange_v3"]["address"]
    logs = [_v2_filled(cfg, v3, 2, W, v3, 0, TOKEN, 20, 50, 1, 0), _v2_matched(cfg, v3, 2, W, 0, TOKEN, 20, 50, 1)]
    rows = wallet_fills_from_decoded(r.decoded_logs({"logs": logs}), W, r.exchanges)
    assert rows[0]["role"] == "taker" and rows[0]["known_exchange"]


def test_receipt_waits_out_a_throughput_limit(cfg, tmp_path):
    calls = []

    def handler(req):
        body = json.loads(req.content)
        calls.append(body["method"])
        if len(calls) <= 7:                      # the client's own 6 attempts, then one patient retry
            return httpx.Response(429, json={"error": "rate"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"logs": [],
                                         "transactionHash": "0x" + "cd" * 32, "blockNumber": "0x1"}})
    r = _reader(cfg, tmp_path, handler)
    assert r.receipt("0x" + "cd" * 32)["blockNumber"] == "0x1"


def test_v1_fee_module_refund_is_netted_per_order(cfg, tmp_path):
    ex = cfg.get("chain.contracts")["ctf_exchange_v1"]["address"]
    fm = cfg.get("chain.contracts")["fee_module_v1"]["address"]
    r = _reader(cfg, tmp_path)
    t_ref = _sig(cfg, "fee_refunded_v1")
    # W's maker BUY of 11.324323 shares at 0.63, signed at 1000 bps: charged 0.665079 shares, refunded in full;
    # A's taker SELL charged 0.5 pUSD, refunded 0.2 (net 0.3)
    logs = [_v1_filled(cfg, ex, 1, W, A, 0, TOKEN, 7_134_324, 11_324_323, 665_079, 0),
            _v1_filled(cfg, ex, 2, A, ex, TOKEN, 0, 11_324_323, 7_134_324, 500_000, 1),
            _v1_matched(cfg, ex, 2, A, TOKEN, 0, 11_324_323, 7_134_324, 2),
            {"address": fm, "logIndex": hex(3), "data": "0x" + _w(TOKEN) + _w(665_079),
             "topics": [t_ref, "0x" + _w(1), _pad(W), "0x" + _w(665_079)]},
            {"address": fm, "logIndex": hex(4), "data": "0x" + _w(0) + _w(200_000),
             "topics": [t_ref, "0x" + _w(2), _pad(A), "0x" + _w(500_000)]}]
    dec = r.decoded_logs({"logs": logs})
    w = wallet_fills_from_decoded(dec, W, r.exchanges)[0]
    assert w["role"] == "maker" and w["fee_shares"] == pytest.approx(0.665079)
    assert w["fee_refund_shares"] == pytest.approx(0.665079) and w["fee_net_usd"] == pytest.approx(0.0)
    a = wallet_fills_from_decoded(dec, A, r.exchanges)[0]
    assert a["role"] == "taker" and a["fee_usdc"] == pytest.approx(0.5) and a["fee_refund_usdc"] == pytest.approx(0.2)
    assert a["fee_net_usd"] == pytest.approx(0.3)
