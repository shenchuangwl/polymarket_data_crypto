# SYNTHETIC TEST FIXTURE — not real Polymarket data (fake RPC / Binance / Blockscout / Data API responses)
"""Chain logs, fees, exclusions, DQ truncation/freshness, scheduler dependencies, dated fee schedule, staged
order books, new CLI commands. No test touches the network: HTTP goes through httpx.MockTransport and the offline
CLI config points every base URL at a closed local port."""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pandas as pd
import pytest

from fixtures.synthetic import T0_UNIX, W1, W2, activity
from pmresearch.backtest.models import FeeModel, TakerDelayModel, market_family
from pmresearch.books import merge_books, stage_dir, write_stage
from pmresearch.clean import excluded_addresses
from pmresearch.cli import build_parser, main
from pmresearch.collectors.binance import BinanceCollector, interval_ms
from pmresearch.collectors.blockscout import BlockscoutCollector
from pmresearch.collectors.chain import ChainCollector, decode_log, event_topic
from pmresearch.collectors.gamma import GammaCollector
from pmresearch.collectors.price_history import fetch_price_history, history_slices
from pmresearch.collectors.ws_recorder import WsRecorder
from pmresearch.dq import (check_freshness, check_reconciliation, check_truncation, coverage_checks,
                           fetched_history, summarize, wallet_coverage)
from pmresearch.report import write_table
from pmresearch.http import ApiClient, MemoryFetchLog
from pmresearch.pnl import build_events, chain_fee_rows, history_scope, reconcile, run_ledger
from pmresearch.scheduler import Scheduler
from pmresearch.storage import DuckFetchLog, Storage

ROOT = Path(__file__).resolve().parents[1]
CID, UP, DOWN = "cond-1", "cond-1-up", "cond-1-down"


def _w(v: int) -> str:
    return f"{v:064x}"


def _pad(addr: str) -> str:
    return "0x" + "0" * 24 + addr.lower().removeprefix("0x")


def _client(cfg, handler, flog=None):
    return ApiClient(cfg, transport=httpx.MockTransport(handler), fetch_log=flog or MemoryFetchLog(),
                     sleep=lambda s: None)


# ----------------------------------------------------------------------------- chain: signatures and decoding
def test_event_topics_match_known_values(cfg):
    ev = cfg.get("chain.events")
    # ERC-1155 standard topics and the V2 OrderFilled topic seen in a real receipt (reports/08)
    assert event_topic(ev["transfer_single"]["signature"]) == \
        "0xc3d58168c5ae7397731d063d5bbf3d657854427343f4c083240f7aacaa2d0f62"
    assert event_topic(ev["transfer_batch"]["signature"]) == \
        "0x4a39dc06d4c0dbc64b70af90fd698a233a518aa5d07e595d983b8c0526c8f7fb"
    assert event_topic(ev["order_filled_v2"]["signature"]) == \
        "0xd543adfd945773f1a62f74f0ee55a5e3b9b1a28262980ba90b1a89f2ea84d8ee"
    assert event_topic(ev["pusd_transfer"]["signature"]) == \
        "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    for name, e in ev.items():                    # every configured event cites its official source
        assert "source" in e and ("Polymarket/" in e["source"] or "same as" in e["source"]), name


def test_decode_fee_split_merge_redeem_and_transfers(cfg):
    ev = cfg.get("chain.events")
    tmap = {event_topic(e["signature"]).lower(): n for n, e in ev.items()}
    t = {n: event_topic(e["signature"]) for n, e in ev.items()}
    recv = "0x" + "fe" * 20
    out = decode_log({"topics": [t["fee_charged_v2"], _pad(recv)], "data": "0x" + _w(12_345)}, tmap)
    assert out["event_name"] == "fee_charged_v2" and out["receiver"] == recv and out["fee_usdc"] == 0.012345
    # OrderFilled V2: fee charged to the order's maker, in collateral
    of = decode_log({"topics": [t["order_filled_v2"], "0x" + "ab" * 32, _pad(W1), _pad(W2)],
                     "data": "0x" + "".join(_w(v) for v in (1, 77, 5_000_000, 2_500_000, 30_000, 0, 0))}, tmap)
    assert of["maker_side"] == "SELL" and of["fee_usdc"] == 0.03 and of["maker"] == W1
    # OrderFilled V1 BUY: fee taken in shares
    v1 = decode_log({"topics": [t["order_filled_v1"], "0x" + "cd" * 32, _pad(W1), _pad(W2)],
                     "data": "0x" + "".join(_w(v) for v in (0, 77, 400_000, 1_000_000, 10_000))}, tmap)
    assert v1["fee_in"] == "shares" and v1["fee_shares"] == 0.01 and v1["fee_usdc"] is None
    # PositionSplit(stakeholder idx, collateralToken, parentCollectionId idx, conditionId idx, partition[], amount)
    cond = "0x" + "c0" * 32
    data = _w(int("aa" * 20, 16)) + _w(0x60) + _w(3_000_000) + _w(2) + _w(1) + _w(2)
    sp = decode_log({"topics": [t["position_split"], _pad(W1), "0x" + "00" * 32, cond], "data": "0x" + data}, tmap)
    assert sp["stakeholder"] == W1 and sp["condition_id"] == cond and sp["partition"] == [1, 2] and sp["amount"] == 3.0
    # PayoutRedemption(redeemer idx, collateralToken idx, parentCollectionId idx, conditionId, indexSets[], payout)
    data = _w(int("c0" * 32, 16)) + _w(0x60) + _w(7_500_000) + _w(1) + _w(1)
    pr = decode_log({"topics": [t["payout_redemption"], _pad(W1), _pad("0x" + "11" * 20), "0x" + "00" * 32],
                     "data": "0x" + data}, tmap)
    assert pr["redeemer"] == W1 and pr["condition_id"] == cond and pr["index_sets"] == [1] and pr["payout"] == 7.5
    # TransferBatch with two ids
    data = _w(0x40) + _w(0xa0) + _w(2) + _w(5) + _w(6) + _w(2) + _w(1_000_000) + _w(2_000_000)
    tb = decode_log({"topics": [t["transfer_batch"], _pad(W2), _pad(W1), _pad(W2)], "data": "0x" + data}, tmap)
    assert tb["token_ids"] == ["5", "6"] and tb["values"] == [1.0, 2.0] and tb["from_"] == W1
    pu = decode_log({"topics": [t["pusd_transfer"], _pad(W1), _pad(W2)], "data": "0x" + _w(2_500_000)}, tmap)
    assert pu["from_"] == W1 and pu["to"] == W2 and pu["value"] == 2.5


class FakeRpc:
    """eth_blockNumber + eth_getLogs over an in-memory list of logs, honouring block range and topic filters."""

    def __init__(self, logs, head):
        self.logs, self.head, self.calls = logs, head, []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        self.calls.append(body["method"])
        if body["method"] == "eth_blockNumber":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": hex(self.head)})
        f = body["params"][0]
        lo, hi = int(f["fromBlock"], 16), int(f["toBlock"], 16)
        out = []
        for lg in self.logs:
            if not lo <= int(lg["blockNumber"], 16) <= hi:
                continue
            if all(want is None or (i < len(lg["topics"]) and lg["topics"][i].lower() == want.lower())
                   for i, want in enumerate(f["topics"])):
                out.append(lg)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": out})


def _ts_log(cfg, block, to, idx):
    t0 = event_topic(cfg.get("chain.events")["transfer_single"]["signature"])
    return {"address": cfg.get("chain.contracts")["ctf"]["address"], "blockNumber": hex(block),
            "transactionHash": "0x" + f"{block:064x}", "logIndex": hex(idx),
            "topics": [t0, _pad("0x" + "99" * 20), _pad("0x" + "88" * 20), _pad(to)],
            "data": "0x" + _w(42) + _w(1_000_000)}


def test_chain_window_resume_refresh_and_dedup(cfg):
    cfg = cfg.with_overrides({"chain.initial_chunk_blocks": 100, "chain.max_chunk_blocks": 100,
                              "chain.grow_factor": 1.0, "chain.overlap_blocks": 200})
    st = Storage(cfg)
    rpc = FakeRpc([_ts_log(cfg, 1950, W1, 0), _ts_log(cfg, 1050, W1, 1), _ts_log(cfg, 1500, W2, 2)], head=1999)
    c = ChainCollector(cfg, _client(cfg, rpc, DuckFetchLog(st)), st, rpc_url="http://127.0.0.1:9/rpc")
    r1 = c.collect_window("transfer_single", since="1000", to_block=1999, wallet=W1, max_chunks=4)
    assert r1["rows"] == 1 and st.count("chain_logs") == 1          # newest-first: only block 1950 so far
    runs = c.client.fetch_log.runs(r1["job_key"])
    assert runs[0]["status"] == "run_capped" and runs[0]["window_start"] == 1000
    assert runs[0]["covered_from"] == 1600 and runs[0]["covered_to"] == 1999 and runs[0]["range_unit"] == "block"
    r2 = c.collect_window("transfer_single", since="1000", to_block=1999, wallet=W1)
    assert r2["rows"] == 1 and st.count("chain_logs") == 2          # resumed below block 1600, found block 1050
    assert c.client.fetch_log.runs(r1["job_key"])[0]["status"] == "run_complete"
    assert c.collect_window("transfer_single", since="1000", to_block=1999, wallet=W1)["skipped"] == "already complete"
    rpc.logs.append(_ts_log(cfg, 2400, W1, 3))
    r4 = c.collect_window("transfer_single", since="1000", to_block=2499, wallet=W1, mode="refresh")
    assert r4["runs"][0]["window_start"] == 1999 - 200 and r4["runs"][0]["window_end"] == 2499
    assert st.count("chain_logs") == 3                              # overlap re-read block 1950: de-duplicated
    fee = c.collect_window("fee_charged_v2", since="1000", to_block=2499, wallet=W1)
    assert fee["skipped"] == "no wallet topic"                       # FeeCharged names the receiver, not the payer
    st.close()


# ----------------------------------------------------------------------------- fees in the PnL ledger
def test_fees_booked_from_chain_and_api_when_activity_exists():
    a1 = {**activity(W1, "TRADE", T0_UNIX + 10, CID, UP, "BUY", size=10, usdc=4.0, price=0.4), "fee_usdc": 0.9}
    a2 = {**activity(W1, "TRADE", T0_UNIX + 20, CID, UP, "BUY", size=10, usdc=5.0, price=0.5), "fee_usdc": 0.02}
    a3 = {**activity(W1, "TRADE", T0_UNIX + 30, CID, UP, "SELL", size=5, usdc=3.0, price=0.6), "fee_usdc": None}
    act = pd.DataFrame([activity(W1, "DEPOSIT", T0_UNIX, usdc=100), a1, a2, a3])
    logs = pd.DataFrame([{"event_name": "order_filled_v2", "tx_hash": a1["tx_hash"], "log_index": 0,
                          "block_ts_unix": None,
                          "decoded_json": json.dumps({"maker": W1, "fee_usdc": 0.05, "token_id": UP})},
                         {"event_name": "order_filled_v2", "tx_hash": "0xunknown", "log_index": 1,
                          "block_ts_unix": None,
                          "decoded_json": json.dumps({"maker": W1, "fee_usdc": 0.5, "token_id": UP})}])
    fees = chain_fee_rows(logs, None, act)
    assert fees.loc[fees["tx_hash"] == a1["tx_hash"], "ts_unix"].iloc[0] == T0_UNIX + 10   # time from activity
    ev = build_events(act, None, chain_fees=fees)
    assert set(ev.loc[ev["kind"] == "FEE", "subtype"]) == {"FEE:chain_v2", "FEE:api_activity"}
    s = run_ledger(ev, {CID: [UP, DOWN]}, {}, {UP: 0.6}).summary.iloc[0]
    assert abs(s["fees"] - 0.07) < 1e-9                    # chain 0.05 wins over the API 0.9 for the same tx
    assert abs(s["fees_chain"] - 0.05) < 1e-9 and abs(s["fees_api"] - 0.02) < 1e-9
    # a3 has no fee field but usdc == size * price, i.e. an implied fee of 0: known, so coverage is complete
    assert s["fee_basis"] == "chain+api" and abs(s["fee_coverage"] - 1.0) < 1e-9
    assert abs(s["fees_unplaced"] - 0.5) < 1e-9            # fee with no time: reported, never booked silently
    assert abs(s["total_pnl_fifo"] - (s["total_pnl_gross_fifo"] - s["fees"])) < 1e-9


def test_fee_inside_activity_usdc_is_booked_once():
    """Live /v2/activity has no fee field and its usdc_size includes the fee (BUY pays more, SELL receives less)."""
    b = activity(W1, "TRADE", T0_UNIX + 10, CID, UP, "BUY", size=10, usdc=4.2, price=0.4)        # fee 0.20
    s_ = {**activity(W1, "TRADE", T0_UNIX + 20, CID, UP, "SELL", size=10, usdc=5.7, price=0.6),   # fee 0.30
          "tx_hash": "0xsell"}
    act = pd.DataFrame([activity(W1, "DEPOSIT", T0_UNIX, usdc=100), b, s_])
    ev = build_events(act)
    trades = ev[ev["kind"].isin(["TRADE_BUY", "TRADE_SELL"])]
    assert list(trades["usdc"].round(9)) == [4.0, 6.0]                      # booked at size * price
    assert sorted(ev.loc[ev["kind"] == "FEE", "usdc"].round(9)) == [0.2, 0.3]
    s = run_ledger(ev, {CID: [UP, DOWN]}, {}, {}).summary.iloc[0]
    assert abs(s["realized_fifo"] - 2.0) < 1e-9 and abs(s["fees"] - 0.5) < 1e-9
    assert abs(s["total_pnl_fifo"] - (5.7 - 4.2)) < 1e-9                   # net cash flow unchanged
    # a chain fee for the BUY transaction replaces the implied one instead of adding to it
    chain = pd.DataFrame([{"wallet": W1, "tx_hash": b["tx_hash"], "log_index": 0, "fee_usdc": 0.2,
                           "ts_unix": T0_UNIX + 10, "token_id": UP, "source": "chain_v2"}])
    s2 = run_ledger(build_events(act, None, chain_fees=chain), {CID: [UP, DOWN]}, {}, {}).summary.iloc[0]
    assert abs(s2["fees"] - 0.5) < 1e-9 and abs(s2["fees_chain"] - 0.2) < 1e-9
    # the API's realized_pnl is net of fees and fees_paid is negative
    rec = reconcile(s.to_frame().T, user_stats={W1: {"all_time_pnl": {"realized_pnl": 1.5, "fees_paid": -0.5}}})
    assert rec.set_index("computed_field")["within_tolerance"].all()


def test_v1_buy_fee_in_shares_is_valued_at_fill_price():
    logs = pd.DataFrame([{"event_name": "order_filled_v1", "tx_hash": "0xv1", "log_index": 0, "block_ts_unix": T0_UNIX,
                          "decoded_json": json.dumps({"maker": W1, "fee_shares": 0.5, "price": 0.4,
                                                      "fee_usdc": None})}])
    f = chain_fee_rows(logs)
    assert f.iloc[0]["fee_usdc"] == 0.2 and f.iloc[0]["source"] == "chain_v1_shares_valued"


# ----------------------------------------------------------------------------- exclusions
def test_exclusion_list_covers_v2_contracts_csv(cfg):
    excl = {x.lower() for x in excluded_addresses(cfg)}
    with open(ROOT / "tests" / "fixtures" / "ctf_exchange_v2_deployed_contracts.csv", encoding="utf-8") as fh:
        rows = list(csv.DictReader(line for line in fh if not line.startswith("#")))
    assert len(rows) >= 9
    for r in rows:
        assert r["address_polygon"].lower() in excl, r["contract"]
    adapter = next(r["address_polygon"] for r in rows if r["contract"] == "CtfCollateralAdapter")
    assert cfg.get("chain.contracts")["collateral_adapter"]["address"] == adapter
    for legacy in ("ctf_exchange_v1", "negrisk_exchange_v1"):         # legacy contracts stay excluded
        c = cfg.get("chain.contracts").get(legacy)
        if c:
            assert c["address"].lower() in excl


# ----------------------------------------------------------------------------- data quality
def _runs(rows):
    base = {"source": "data", "endpoint": "/v2/trades", "params_json": "{}", "cursor": "", "rows": 1,
            "http_status": None, "error": None, "archive_path": None, "row_kind": "run", "range_unit": "s",
            "snapshot_id": None, "page": 0, "fetched_at_utc": pd.Timestamp("2026-12-01")}
    return pd.DataFrame([{**base, **r} for r in rows])


def test_dq_reports_truncation_and_honest_coverage(tmp_path):
    as_of = pd.Timestamp("2026-12-01")
    end = int(as_of.timestamp())
    job = f"data:/v2/trades|user={W1}|since=30d"
    fl = _runs([{"params_hash": "r1", "job_key": job, "status": "run_capped", "window_start": end - 30 * 86400,
                 "window_end": end, "covered_from": end - 10 * 86400, "covered_to": end, "truncated": True}])
    t = check_truncation(fl)
    assert t[0]["status"] == "warn" and t[0]["value"] == 1
    assert "covered 2026-11-21" in t[1]["detail"] and "window 2026-11-01" in t[1]["detail"]
    cov = wallet_coverage(pd.DataFrame(), fl, [W1], ["30d"], as_of)
    assert abs(cov.iloc[0]["coverage"] - 1 / 3) < 1e-3 and cov.iloc[0]["truncated"]
    chk = coverage_checks(cov, 0.95)[0]
    assert chk["status"] == "fail" and "TRUNCATED" in chk["detail"]
    # status strings ('run_capped') sit next to numeric values: the summary must still be writable as Parquet
    df = summarize(t + [chk])
    paths = write_table(df, tmp_path, "dq", {"source": "test"})
    back = pd.read_parquet([x for x in paths if x.suffix == ".parquet"][0])
    assert "run_capped" in set(back["value"]) and len(back) == len(df)


def test_coverage_tolerates_nullable_int_ranges():
    """DuckDB returns BIGINT columns as nullable Int64, so a run with no covered range yet holds pd.NA (not NaN)."""
    as_of = pd.Timestamp("2026-12-01")
    end = int(as_of.timestamp())
    fl = _runs([{"params_hash": "r1", "job_key": f"data:/v2/trades|user={W1}|since=30d", "status": "run_complete",
                 "window_start": end - 30 * 86400, "window_end": end, "covered_from": end - 30 * 86400,
                 "covered_to": end, "truncated": False},
                {"params_hash": "r2", "job_key": f"data:/v2/activity|user={W1}|since=30d", "endpoint": "/v2/activity",
                 "status": "run_start", "window_start": end - 30 * 86400, "window_end": end, "covered_from": None,
                 "covered_to": None, "truncated": False}])
    fl = fl.astype({"covered_from": "Int64", "covered_to": "Int64", "window_start": "Int64", "window_end": "Int64"})
    cov = wallet_coverage(pd.DataFrame(), fl, [W1], ["30d"], as_of)
    by_ep = json.loads(cov.iloc[0]["coverage_by_endpoint"])
    assert by_ep["/v2/trades"] == 1.0 and by_ep["/v2/activity"] == 0.0 and cov.iloc[0]["truncated"]


def test_reconciliation_compares_all_time_values_only_with_complete_history():
    """user-stats values are all-time: a ledger is comparable only when its fetch is complete back to join_date."""
    end = int(pd.Timestamp("2026-12-01").timestamp())
    join_late, join_early = end - 60 * 86400, end - 900 * 86400
    hist = lambda cf, trunc=False: {"endpoint": "/v2/activity", "covered_from": cf, "truncated": trunc}  # noqa: E731
    assert history_scope({"join_date": join_late}, hist(end - 180 * 86400))[0]
    assert not history_scope({"join_date": join_early}, hist(end - 180 * 86400))[0]          # joined before window
    assert "page cap" in history_scope({"join_date": join_late}, hist(end - 180 * 86400, True))[1]
    assert not history_scope({"join_date": join_late}, None)[0]
    assert not history_scope({}, hist(end - 180 * 86400))[0]                                  # join unknown
    assert history_scope({}, hist(0)) == (True, "/v2/activity fetched from the start")         # since=all: complete
    assert not history_scope({}, hist(0, True))[0]                                            # ... unless capped
    summ = pd.DataFrame([{"wallet": w, "realized_fifo": 10.0, "settlement_unredeemed_fifo": 0.0, "unrealized_fifo": 0.0,
                          "income": 0.0, "total_pnl_fifo": 9.0, "fees": 1.0} for w in (W1, W2)])
    stats = {W1: {"join_date": join_late, "all_time_pnl": {"realized_pnl": 9.0, "fees_paid": -1.0}},
             W2: {"join_date": join_early, "all_time_pnl": {"realized_pnl": 500.0, "fees_paid": -40.0}}}
    pos = pd.DataFrame([{"wallet": W1, "total_pnl": -300.0, "entry_fees_usdc": 0.2}])
    rec = reconcile(summ, pos, stats, history={W1: hist(end - 180 * 86400), W2: hist(end - 180 * 86400)})
    c = rec[rec["comparable"]]
    assert set(c["wallet"]) == {W1} and c["within_tolerance"].all()
    assert not rec[rec["api_field"].str.startswith("positions")]["comparable"].any()      # current positions only
    assert not rec[rec["wallet"] == W2]["within_tolerance"].any()                         # mismatches, but ...
    rows = check_reconciliation(rec, 0.8)
    top = rows[0]
    assert top["status"] == "pass" and top["value"] == 1.0 and "not comparable" in top["detail"]   # ... not counted
    scope = {r["scope"]: r for r in rows if r["check"] == "pnl_reconciliation_scope"}
    assert set(scope) == {W1, W2} and "joined" in scope[W2]["detail"]
    only_bad = check_reconciliation(rec[rec["wallet"] == W2], 0.8)[0]
    assert only_bad["status"] == "warn" and only_bad["value"] is None                       # nothing comparable


def test_api_realized_includes_resolved_unredeemed_positions():
    """user-stats realized_pnl counts resolved positions that were not redeemed (its unrealized_pnl leaves them out)."""
    summ = pd.DataFrame([{"wallet": W1, "realized_fifo": 120.0, "settlement_unredeemed_fifo": -50.0,
                          "unrealized_fifo": -30.0, "income": 0.0, "total_pnl_fifo": 30.0, "fees": 10.0}])
    rec = reconcile(summ, None, {W1: {"all_time_pnl": {"realized_pnl": 60.0, "unrealized_pnl": -30.0}}})
    r = rec.set_index("computed_field")
    assert r.loc["realized_net+unredeemed_fifo", "computed_value"] == 60.0          # 120 - 10 fees - 50 unredeemed
    assert r["within_tolerance"].all()


def test_fetched_history_from_run_rows():
    end = int(pd.Timestamp("2026-12-01").timestamp())
    fl = _runs([{"params_hash": "a1", "job_key": f"data:/v2/activity|user={W1}|since=180d", "endpoint": "/v2/activity",
                 "status": "run_complete", "window_start": end - 180 * 86400, "window_end": end,
                 "covered_from": end - 180 * 86400, "covered_to": end, "truncated": False},
                {"params_hash": "a2", "job_key": f"data:/v2/activity|user={W1}|since=180d", "endpoint": "/v2/activity",
                 "status": "run_complete", "window_start": end - 3600, "window_end": end + 86400,
                 "covered_from": end - 3600, "covered_to": end + 86400, "truncated": False},
                {"params_hash": "t2", "job_key": f"data:/v2/trades|user={W2}|since=180d", "endpoint": "/v2/trades",
                 "status": "run_capped", "window_start": end - 180 * 86400, "window_end": end,
                 "covered_from": end - 9 * 86400, "covered_to": end, "truncated": True}])
    h = fetched_history(fl)
    assert h[W1] == {"endpoint": "/v2/activity", "covered_from": end - 180 * 86400, "truncated": False}
    assert h[W2]["endpoint"] == "/v2/trades" and h[W2]["truncated"]                      # no activity: trades
    # a later complete since=all run covers what an older capped run missed
    fl2 = pd.concat([fl, _runs([{"params_hash": "t3", "job_key": f"data:/v2/trades|user={W2}|since=all",
                                  "endpoint": "/v2/trades", "status": "run_complete", "window_start": 0,
                                  "window_end": end + 600, "covered_from": 0, "covered_to": end + 600,
                                  "truncated": False}])])
    assert fetched_history(fl2)[W2] == {"endpoint": "/v2/trades", "covered_from": 0, "truncated": False}
    # a gap between runs: only the newest contiguous span counts, and the gap marks it truncated
    fl3 = _runs([{"params_hash": "g1", "job_key": f"data:/v2/activity|user={W1}|since=180d", "endpoint": "/v2/activity",
                  "status": "run_complete", "window_start": end - 180 * 86400, "window_end": end - 90 * 86400,
                  "covered_from": end - 180 * 86400, "covered_to": end - 90 * 86400, "truncated": False},
                 {"params_hash": "g2", "job_key": f"data:/v2/activity|user={W1}|since=180d", "endpoint": "/v2/activity",
                  "status": "run_complete", "window_start": end - 10 * 86400, "window_end": end,
                  "covered_from": end - 10 * 86400, "covered_to": end, "truncated": False}])
    assert fetched_history(fl3)[W1] == {"endpoint": "/v2/activity", "covered_from": end - 10 * 86400, "truncated": True}


def test_freshness_check(cfg):
    now = pd.Timestamp("2026-12-16 12:00:00")
    spec = cfg.get("dq.freshness")
    latest = {t: None for t in spec}
    latest["trades"] = now - pd.Timedelta(hours=30)
    latest["activity"] = now - pd.Timedelta(hours=80)
    latest["markets"] = now - pd.Timedelta(hours=1)
    latest["binance_klines"] = int((now - pd.Timedelta(hours=100)).timestamp() * 1000)    # unit ms
    st = {r["scope"]: r["status"] for r in check_freshness(latest, spec, now)}
    assert st["markets"] == "pass" and st["trades"] == "warn" and st["activity"] == "fail"
    assert st["binance_klines"] == "warn"       # stale, no fail threshold configured
    assert st["chain_logs"] == "pass"           # optional source not collected -> not a warning
    assert st["positions"] == "warn"            # required table empty


# ----------------------------------------------------------------------------- scheduler
def test_scheduler_after_dependency_and_disabled_jobs(cfg):
    jobs = [{"name": "scoring", "args": ["score"], "at_utc": "02:30"},
            {"name": "dq_daily", "args": ["dq"], "after": "scoring"},
            {"name": "report_daily", "args": ["report"], "after": "dq_daily"},
            {"name": "off", "args": ["holders"], "at_utc": "00:00", "enabled": False}]
    calls, rcs = [], {"score": 0}
    s = Scheduler(cfg.with_overrides({"jobs": jobs}), runner=lambda a: calls.append(a[0]) or rcs.get(a[0], 0))
    now = datetime(2026, 12, 16, 2, 40, tzinfo=timezone.utc)
    assert [n for n, _ in s.run_due(now)] == ["scoring", "dq_daily", "report_daily"]
    assert s.run_due(now) == [] and "holders" not in calls
    rcs["score"] = 1                                       # next day scoring fails: dq and report wait
    nxt = datetime(2026, 12, 17, 2, 40, tzinfo=timezone.utc)
    assert [n for n, _ in s.run_due(nxt)] == ["scoring"]


def test_config_jobs_parse_and_report_follows_dq(cfg):
    p = build_parser()
    jobs = {j["name"]: j for j in cfg.get("jobs")}
    for j in jobs.values():
        p.parse_args([str(x) for x in j["args"]])          # every job is a valid CLI invocation
    assert jobs["report_daily"]["args"] == ["report"] and jobs["report_daily"]["after"] == "dq_daily"
    assert all("--refresh" in jobs[n]["args"] for n in ("markets_daily", "wallets_daily", "fetch_sample"))


# ----------------------------------------------------------------------------- backtest fee schedule / delay
def test_dated_fee_schedule_and_platform_taker_delay(cfg):
    fm = FeeModel.from_config(cfg)
    fam_btc5 = market_family(True, "BTC", True, "5m")
    fam_eth = market_family(True, "ETH", False, None)
    ms = lambda s: int(pd.Timestamp(s).value // 1_000_000)  # noqa: E731
    before, after = ms("2026-11-20 12:00"), ms("2026-11-21 00:30")
    assert fam_btc5 == "crypto_updown_btc_5m" and fam_eth == "crypto_eth"
    f_before = fm.fee(100, 0.5, ts_ms=before, family=fam_btc5)
    f_after = fm.fee(100, 0.5, ts_ms=after, family=fam_btc5)
    assert abs(f_before - 100 * 0.07 * 0.25) < 1e-9 and abs(f_after - 100 * 0.05 * 0.25) < 1e-9
    assert fm.fee(100, 0.5, ts_ms=after, family=fam_eth) == pytest.approx(100 * 0.01 * 0.25)
    assert fm.fee(100, 0.5, ts_ms=before, family=fam_eth) == 0.0          # no entry before the date: default rate 0
    assert fm.fee(100, 0.5, maker=True, ts_ms=after, family=fam_btc5) == 0.0   # maker_rebate 0 in config
    reb = FeeModel.from_config(cfg.with_overrides({"fees.schedule": [
        {"effective_from_utc": "2026-01-01", "market_family": "*", "taker_coefficient": 0.04, "maker_rebate": 0.25}]}))
    assert reb.fee(100, 0.5, maker=True, ts_ms=after, family=fam_eth) == pytest.approx(-0.25 * 100 * 0.04 * 0.25)
    d = TakerDelayModel.from_config(cfg)
    assert d.delay_ms(ms("2026-12-10"), fam_btc5) == 0
    assert d.delay_ms(ms("2026-12-15"), fam_btc5) == 150 and d.delay_ms(ms("2026-12-19"), fam_eth) == 100
    assert d.delay_ms(ms("2026-12-15"), "other") == 0
    assert TakerDelayModel.from_config(cfg, multiplier=2.0).delay_ms(ms("2026-12-15"), fam_btc5) == 300


# ----------------------------------------------------------------------------- order books: stage then merge
def _book_df(n, t):
    return pd.DataFrame([{"recv_ts_utc": pd.Timestamp(t), "recv_ns": i, "exchange_ts_ms": i, "event_type": "book",
                          "asset_id": "tok", "best_bid": 0.4, "best_ask": 0.6, "source": "clob_ws"} for i in range(n)])


def test_books_are_staged_without_duckdb_and_merged_once(cfg):
    d = stage_dir(cfg)
    rec = WsRecorder(cfg, storage=None)
    rec.buffer = _book_df(3, "2026-12-16 01:00").to_dict("records")
    rec.flush()
    write_stage(_book_df(2, "2026-12-16 02:00"), d, "rest")
    assert len(list(d.glob("*.parquet"))) == 2 and not Path(cfg.path_of("storage.duckdb_path")).exists()
    st = Storage(cfg)
    res = merge_books(st, d)
    assert res["files_merged"] == 2 and res["rows"] == 5 and st.count("orderbook_snapshots") == 5
    assert not list(d.glob("*.parquet"))                    # moved into the regular Parquet layout
    moved = list((Path(st.parquet_dir) / "orderbook_snapshots").rglob("*.parquet"))
    assert len(moved) == 2 and all("date=2026-12-16" in str(p) for p in moved)
    assert merge_books(st, d)["files_merged"] == 0 and st.count("orderbook_snapshots") == 5
    st.close()


# ----------------------------------------------------------------------------- append-type helpers
def test_klines_continue_from_newest_stored_bar(cfg):
    calls = []
    minute = interval_ms("1m")

    def h(req):
        q = req.url.params
        calls.append(int(q["startTime"]))
        s, e = int(q["startTime"]), int(q["endTime"])
        first = -(-s // minute) * minute
        rows = [[t, "1", "1", "1", "1", "1", t + minute - 1, "1", 1, "1", "1", "0"]
                for t in range(first, min(e, first + 5 * minute), minute)]
        return httpx.Response(200, json=rows)
    st = Storage(cfg)
    b = BinanceCollector(cfg, _client(cfg, h), st)
    now = 1_780_000_000_000
    b.klines_incremental("BTCUSDT", "1m", since="1d", now_ms=now)
    top = st.df("SELECT MAX(open_time_ms) AS m FROM binance_klines")["m"].iloc[0]
    assert calls[0] == now - 86_400_000
    b.klines_incremental("BTCUSDT", "1m", since="1d", now_ms=now)
    assert calls[-1] == top - 2 * minute                    # overlap of incremental.klines_overlap_bars bars
    n = st.count("binance_klines")
    assert n == len(set(st.df("SELECT open_time_ms FROM binance_klines")["open_time_ms"]))   # no duplicates
    st.close()


def test_blockscout_transfers_stop_at_stored_data(cfg):
    day = 86400
    items = [{"transaction_hash": f"0x{i:064x}", "log_index": i, "timestamp": pd.Timestamp(
        (1_780_000_000 - i * day), unit="s").isoformat() + "Z", "token": {"address": "0x" + "cc" * 20, "symbol": "pUSD",
        "type": "ERC-20", "decimals": "6"}, "total": {"value": "1000000", "decimals": "6"},
        "from": {"hash": W1}, "to": {"hash": W2}} for i in range(12)]
    calls = []

    def h(req):
        p = int(req.url.params.get("page", 0))
        calls.append(p)
        nxt = {"page": p + 1} if (p + 1) * 3 < len(items) else None
        return httpx.Response(200, json={"items": items[p * 3:(p + 1) * 3], "next_page_params": nxt})
    st = Storage(cfg)
    b = BlockscoutCollector(cfg, _client(cfg, h), st)
    assert len(b.token_transfers(W1, max_pages=2)) == 6 and st.count("wallet_transfers") == 6
    calls.clear()
    b.token_transfers(W1, max_pages=10)       # newest stored = item 0: stops after the first page
    assert calls == [0] and st.count("wallet_transfers") == 6
    st.close()


def test_price_history_slices_and_resume(cfg):
    assert history_slices(0, 40 * 86400, 15) == [(0, 15 * 86400), (15 * 86400, 30 * 86400), (30 * 86400, 40 * 86400)]
    seen = []

    def h(req):
        q = req.url.params
        s, e = int(q["start"]), int(q["end"])
        seen.append((s, e))
        assert e - s <= 15 * 86400
        pts = [{"timestamp": t, "price": 0.5} for t in range(s - s % 3600 + 3600, e, 3600)][:3]
        return httpx.Response(200, json={"data": pts, "pagination": {"has_more": False, "next_cursor": None}})
    st = Storage(cfg)
    now = 1_780_000_000
    r = fetch_price_history(cfg, _client(cfg, h), st, "tok", "data", since="40d", now=now)
    assert r["slices"] == 3 and seen[0][0] == now - 40 * 86400
    top = int(st.df("SELECT MAX(ts_unix) AS m FROM price_history")["m"].iloc[0])
    seen.clear()
    r2 = fetch_price_history(cfg, _client(cfg, h), st, "tok", "data", since="40d", now=now + 3600)
    assert r2["resumed_from"] == top and seen[0][0] == top - cfg.get("incremental.overlap_seconds")
    st.close()


def test_gamma_refresh_uses_end_date_min_with_overlap(cfg):
    st = Storage(cfg)
    st.insert("markets", pd.DataFrame([{"condition_id": "c1", "closed": True, "is_crypto": True,
                                        "end_date": pd.Timestamp("2026-12-10 00:00")}]))
    g = GammaCollector(cfg, _client(cfg, lambda r: httpx.Response(500)), st)
    params, snap = g._refresh_params(True, "refresh")
    assert params["end_date_min"].startswith("2026-12-08T00:00:00") and snap
    assert g._refresh_params(False, "refresh")[0] == {} and g._refresh_params(True, "resume") == ({}, None)
    st.close()


# ----------------------------------------------------------------------------- CLI: new commands, offline
def _offline(cfg, tmp_path):
    d = json.loads(json.dumps(cfg.data, default=str))
    for v in d["apis"].values():
        for k in list(v):
            if k.endswith("base_url"):
                v[k] = "http://127.0.0.1:9"          # closed local port: no external host is ever contacted
    d["http"]["max_retries"] = 0
    p = tmp_path / "offline.yaml"
    import yaml
    p.write_text(yaml.safe_dump(d), encoding="utf-8")
    return p


def test_new_commands_fail_gracefully_offline(cfg, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("POLYGON_RPC_URL", raising=False)
    p = str(_offline(cfg, tmp_path))
    db = Path(cfg.path_of("storage.duckdb_path"))
    assert main(["--config", p, "record-books", "--rest", "--tokens", "1", "--duration", "0"]) == 3
    assert not db.exists()                                # record-books never opens DuckDB
    assert main(["--config", p, "chain", "--wallet", W1]) == 2
    assert "POLYGON_RPC_URL is not set" in capsys.readouterr().out
    assert main(["--config", p, "chain", "--sample", "5", "--refresh", "--skip-if-unconfigured"]) == 0
    for argv in (["klines", "--symbol", "BTCUSDT", "--refresh"], ["price-history", "--token", "1"],
                 ["transfers", W1], ["holders", "--condition", "0xc1"], ["user-pnl", W1],
                 ["biggest-winners"], ["leaderboard", "--refresh"], ["fetch-wallet", W1, "--refresh"]):
        assert main(["--config", p, *argv]) == 3, argv
    monkeypatch.setenv("POLYGON_RPC_URL", "http://127.0.0.1:9/rpc")
    assert main(["--config", p, "chain", "--wallet", W1]) == 3
    assert main(["--config", p, "merge-books"]) == 0
    assert main(["--config", p, "price-history"]) == 2   # nothing to fetch -> usage error, no traceback
