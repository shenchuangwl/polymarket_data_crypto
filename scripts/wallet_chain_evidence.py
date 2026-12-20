"""Wallet research, chain evidence: check on Polygon what stage W2 inferred from the public Data API. Read-only.

What it measures, per wallet (all from eth_getLogs, decoded with pmresearch.collectors.chain):
  - maker or taker, per fill. In every exchange version seen on chain (V1 0x4bFb.. / 0xC5d5.., V2 0xE111.. / 0xe222..,
    and the newer 0xe333..), a taker order's own OrderFilled names the exchange contract itself as `taker`, and each
    resting order it hits gets an OrderFilled with `maker` = that order's owner and `taker` = the taker order's owner.
    So: OrderFilled(maker=wallet, taker=emitting contract) is a taker order of the wallet; OrderFilled(maker=wallet,
    taker=someone else) is a resting (maker) order of the wallet that was filled. Checked on raw transactions first
    (see the report); not an inference from the Data API.
  - splits, merges, redemptions and conversions the wallet did itself: CTF PositionSplit / PositionsMerge /
    PayoutRedemption with stakeholder = wallet, and the NegRiskAdapter's own events with stakeholder = wallet.
    Splits and merges the exchange does inside a match (MINT / MERGE match types) name the exchange as stakeholder.
  - collateral flows (USDC.e, pUSD, USDC) and outcome-token transfers that do not go through the exchange.

Two modes:
  window  one contiguous block range (a time window), 3 calls per 10 blocks (wallet in topic 1, 2 or 3, no address or
          event filter, so contracts not in config.yaml are still seen). Compared with /v2/activity and the taker-only
          /v2/trades feed for the same window.
  sample  random /v2/activity rows across the wallet's history (trades, merges, splits, redemptions, conversions),
          each located on chain by its timestamp; the block range around it is read with the same 3 wallet queries
          plus one query for OrdersMatched / PositionSplit / PositionsMerge of any address (to tell the match type).

RPC: only eth_chainId, eth_blockNumber, eth_getLogs, eth_getBlockByNumber are sent (chain.allowed_methods). The
endpoint comes from the environment variable named in config chain.rpc_url_env and is never printed or written.
The provider used for this run limits eth_getLogs to a 10-block range, so every range is 10 blocks.

Outputs go to reports/generated/wallet_research/chain/ (local, not committed): <label>_<mode>.json (summary),
<label>_<mode>_fills.parquet, block_ts.json (block timestamp cache).

    .venv/bin/python scripts/wallet_chain_evidence.py window --wallet 0x... --label gabagool22 \
        --start 2025-12-30T18:00:00 --end 2025-12-30T19:00:00
    .venv/bin/python scripts/wallet_chain_evidence.py sample --wallet 0x... --label coinman2 --trades 60 \
        --first 2024-11-29 --last 2026-12-20
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pandas as pd

from pmresearch.collectors.chain import decode_log, event_topic
from pmresearch.config import load_config

OUT = Path("reports/generated/wallet_research/chain")
DATA_API = "https://data-api.polymarket.com"
RANGE = 10  # blocks per eth_getLogs call (provider limit)

# Event signatures not in config.yaml. NegRiskAdapter events: Polymarket/neg-risk-ctf-adapter src/interfaces/
# INegRiskAdapter.sol (PositionSplit / PositionsMerge / PositionsConverted / PayoutRedemption with stakeholder
# indexed); their topic0 is checked against live logs of the adapter before use (see the report).
EXTRA_EVENTS = {
    "nr_position_split": "PositionSplit(address,bytes32,uint256)",
    "nr_positions_merge": "PositionsMerge(address,bytes32,uint256)",
    "nr_positions_converted": "PositionsConverted(address,bytes32,uint256,uint256)",
    "nr_payout_redemption": "PayoutRedemption(address,bytes32,uint256[],uint256)",
    "approval": "Approval(address,address,uint256)",
    "approval_for_all": "ApprovalForAll(address,address,bool)",
    # fee refunds to orders charged the maximum fee rate (topic0 0xb608d2bf.., seen from 0xe3f18acc.. on V1 fills)
    "fee_refunded": "FeeRefunded(bytes32,address,uint256,uint256,uint256)",
}
# Contracts seen on chain that are not in config.yaml (found by reading raw logs of recent blocks, 2026-12-20).
EXTRA_CONTRACTS = {
    "0xe3333700ca9d93003f00f0f71f8515005f6c00aa": "exchange_e333",     # emits OrderFilled/OrdersMatched (V2 layout)
    "0x006f54f7f9a22e0000cc2ab60031000000ae9fef": "erc1155_006f",      # outcome-token TransferSingle in its trades
    "0x1000008dd9001b968442c1000017eae6e0da00ba": "minter_1000",       # mints outcome tokens for 0xe333 matches
    "0xe3f18acc55091e2c48d883fc8c8413319d4ab7b0": "fee_module_e3f1",   # emits FeeRefunded, pays refunds (V1 era)
    "0x3a3bd7bb9528e159577f7c2e685cc81a765002e2": "negrisk_wrapped_collateral",  # pays USDC.e on adapter merges
    "0xc417fd8e9661c0d2120b64a04bb3278c17e99db1": "pusd_reserve_c417",  # USDC.e behind pUSD: pays out when pUSD is burned
}
# Addresses that only move value inside a split / merge / redemption / wrap; not outside counterparties.
PLUMBING = ("adapter", "wrapped_collateral", "auto_redeem", "minter", "ramp", "pusd", "fee_module", "reserve")
COLLATERAL = {"usdc_e", "pusd", "usdc_native"}
ZERO = "0x" + "0" * 40


# ------------------------------------------------------------------------------------------------ RPC (read-only)
class Rpc:
    def __init__(self, url: str, allowed: set[str], min_gap: float = 0.2):
        self._url, self.allowed = url, allowed
        self.gap, self.min_gap = min_gap, min_gap
        self._last = 0.0
        self.calls = 0
        self.retries = 0
        self.cli = httpx.Client(timeout=90)

    def _scrub(self, s: str) -> str:
        return s.replace(self._url, "<rpc>") if self._url else s

    def call(self, method: str, params: list, tries: int = 10):
        if method not in self.allowed:
            raise PermissionError(f"{method} is not in the read-only allow-list")
        for i in range(tries):
            wait = self.gap - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            self.calls += 1
            try:
                r = self.cli.post(self._url, json={"jsonrpc": "2.0", "id": self.calls, "method": method,
                                                   "params": params})
            except httpx.HTTPError as exc:
                self.retries += 1
                time.sleep(min(30, 1.5 * (i + 1)))
                last = self._scrub(f"{type(exc).__name__}")
                continue
            if r.status_code == 429 or r.status_code >= 500:
                self.retries += 1
                self.gap = min(2.0, self.gap * 1.5)
                time.sleep(min(30, 0.5 * 2 ** i))
                last = f"HTTP {r.status_code}"
                continue
            body = r.json()
            if "error" in body:
                raise RuntimeError(self._scrub(f"{method}: {str(body['error'])[:300]}"))
            self.gap = max(self.min_gap, self.gap * 0.97)
            return body["result"]
        raise RuntimeError(f"{method}: gave up after {tries} tries ({last})")

    def logs(self, lo: int, hi: int, topics: list) -> list[dict]:
        return self.call("eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hi), "topics": topics}]) or []


class BlockClock:
    """Block <-> unix time, with a JSON cache. block_at(t) = first block whose timestamp >= t."""

    def __init__(self, rpc: Rpc, path: Path):
        self.rpc, self.path = rpc, path
        self.cache: dict[int, int] = {}
        if path.exists():
            self.cache = {int(k): int(v) for k, v in json.loads(path.read_text()).items()}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({str(k): v for k, v in sorted(self.cache.items())}))

    def ts(self, b: int) -> int:
        if b not in self.cache:
            blk = self.rpc.call("eth_getBlockByNumber", [hex(b), False])
            self.cache[b] = int(blk["timestamp"], 16)
        return self.cache[b]

    def head(self) -> int:
        return int(self.rpc.call("eth_blockNumber", []), 16)

    def block_at(self, t: int) -> int:
        if not self.cache:
            self.ts(self.head())
            self.ts(60_000_000)
        ks = sorted(self.cache)
        lo = max([k for k in ks if self.cache[k] < t], default=None)
        hi = min([k for k in ks if self.cache[k] >= t], default=None)
        if lo is None:
            lo = 1
            self.ts(lo)
        if hi is None:
            hi = self.head()
            if self.ts(hi) < t:
                return hi + 1
        # interpolation search, then bisection
        for _ in range(60):
            if hi - lo <= 1:
                return hi
            tl, th = self.cache[lo], self.cache[hi]
            guess = lo + int((t - tl) * (hi - lo) / max(1, th - tl))
            guess = min(hi - 1, max(lo + 1, guess))
            if hi - lo < 64:
                guess = (lo + hi) // 2
            if self.ts(guess) >= t:
                hi = guess
            else:
                lo = guess
        return hi


# ------------------------------------------------------------------------------------------------ decoding
class Decoder:
    def __init__(self, cfg):
        ev = dict(cfg.get("chain.events") or {})
        self.topic_map = {event_topic(e["signature"]).lower(): n for n, e in ev.items()}
        # pusd_transfer and erc20_transfer share a signature: one name for all ERC-20 Transfers
        self.topic_map[event_topic("Transfer(address,address,uint256)").lower()] = "erc20_transfer"
        for n, sig in EXTRA_EVENTS.items():
            self.topic_map[event_topic(sig).lower()] = n
        self.names = {v["address"].lower(): k for k, v in (cfg.get("chain.contracts") or {}).items()}
        self.names.update(EXTRA_CONTRACTS)
        self.topic = {n: t for t, n in self.topic_map.items()}

    def name(self, addr: str) -> str:
        return self.names.get(addr.lower(), addr.lower())

    def decode(self, lg: dict) -> dict:
        t0 = (lg.get("topics") or [""])[0].lower()
        name = self.topic_map.get(t0, "unknown")
        d = {"event": name, "address": lg["address"].lower(), "contract": self.name(lg["address"]),
             "block": int(lg["blockNumber"], 16), "tx": lg["transactionHash"].lower(),
             "log_index": int(lg["logIndex"], 16), "topic0": t0}
        topics = lg.get("topics") or []
        data = lg.get("data", "0x")[2:]
        words = [int(data[i:i + 64], 16) for i in range(0, len(data), 64)]
        if name in ("nr_position_split", "nr_positions_merge") and len(topics) >= 3 and words:
            d.update(stakeholder="0x" + topics[1][-40:].lower(), condition_id=topics[2].lower(),
                     amount=words[0] / 1e6)
        elif name == "nr_positions_converted" and len(topics) >= 4 and words:
            d.update(stakeholder="0x" + topics[1][-40:].lower(), market_id=topics[2].lower(),
                     index_set=int(topics[3], 16), amount=words[0] / 1e6)
        elif name == "nr_payout_redemption" and len(topics) >= 3 and len(words) >= 2:
            d.update(redeemer="0x" + topics[1][-40:].lower(), condition_id=topics[2].lower(), payout=words[1] / 1e6)
        elif name in ("approval", "approval_for_all"):
            pass
        elif name == "fee_refunded" and len(topics) >= 3:
            vals = words + [int(t, 16) for t in topics[3:]]       # indexed or not, the order is id, refund, fee
            d.update(order_hash=topics[1].lower(), to="0x" + topics[2][-40:].lower())
            if len(vals) >= 3:
                d.update(id=str(vals[0]), refund=vals[1] / 1e6, fee_charged=vals[2] / 1e6)
        elif name == "erc20_transfer" and len(topics) >= 3 and words:
            d.update(from_="0x" + topics[1][-40:].lower(), to="0x" + topics[2][-40:].lower(), value=words[0] / 1e6)
        elif name != "unknown":
            raw = decode_log(lg, self.topic_map)
            raw.pop("event_name", None)
            d.update(raw)
        else:
            d["topics"] = [t.lower() for t in topics[1:]]
        return d


# ------------------------------------------------------------------------------------------------ Data API (GET)
class DataApi:
    def __init__(self):
        self.cli = httpx.Client(timeout=60)
        self.calls = 0

    def get_all(self, path: str, params: dict, max_pages: int = 100, limit: int = 1000) -> list[dict]:
        out, cursor = [], None
        for _ in range(max_pages):
            p = {k: v for k, v in params.items() if v is not None}
            p["limit"] = limit
            if cursor:
                p["cursor"] = cursor
            for i in range(8):
                self.calls += 1
                r = self.cli.get(DATA_API + path, params=p)
                if r.status_code in (429, 500, 502, 503, 504):
                    time.sleep(1.5 * (i + 1))
                    continue
                r.raise_for_status()
                break
            body = r.json()
            out.extend(body.get("data") or [])
            pg = body.get("pagination") or {}
            cursor = pg.get("next_cursor")
            if not pg.get("has_more") or not cursor:
                break
        return out


# ------------------------------------------------------------------------------------------------ chain reading
def pad(wallet: str) -> str:
    return "0x" + "0" * 24 + wallet.lower().removeprefix("0x")


def wallet_logs(rpc: Rpc, lo: int, hi: int, wallet: str) -> list[dict]:
    """Every log in [lo, hi] (<= RANGE blocks) with the wallet in indexed topic 1, 2 or 3, any contract, any event."""
    w = pad(wallet)
    out, seen = [], set()
    for topics in ([None, w], [None, None, w], [None, None, None, w]):
        for lg in rpc.logs(lo, hi, topics):
            k = (lg["transactionHash"], lg["logIndex"])
            if k not in seen:
                seen.add(k)
                out.append(lg)
    return out


def classify(dec: Decoder, logs: list[dict], wallet: str) -> dict:
    """Turn decoded wallet logs into fills, CTF operations, token and collateral transfers."""
    w = wallet.lower()
    exchanges = {a for a, n in dec.names.items() if "exchange" in n}
    fills, cp_fills, ops, tok, col, refunds, other = [], [], [], [], [], [], Counter()
    for lg in logs:
        d = dec.decode(lg)
        e = d["event"]
        if e.startswith("order_filled"):
            exchanges.add(d["address"])
            if d.get("maker") == w:
                role = "taker" if d.get("taker") == d["address"] else "maker"
                fee = d.get("fee_usdc") if d.get("fee_usdc") is not None else 0.0
                fills.append({"block": d["block"], "tx": d["tx"], "log_index": d["log_index"],
                              "exchange": d["contract"], "role": role, "side": d.get("maker_side"),
                              "token_id": d.get("token_id"), "usdc": d.get("usdc"), "shares": d.get("shares"),
                              "price": d.get("price"), "fee_usdc": fee, "fee_shares": d.get("fee_shares") or 0.0,
                              "counterparty": d.get("taker") if role == "maker" else None})
            elif d.get("taker") == w:
                cp_fills.append({"block": d["block"], "tx": d["tx"], "exchange": d["contract"],
                                 "maker": d.get("maker"), "maker_side": d.get("maker_side"),
                                 "token_id": d.get("token_id"), "usdc": d.get("usdc"), "shares": d.get("shares")})
        elif e.startswith("orders_matched"):
            pass  # the wallet's taker orders are already counted from their own OrderFilled
        elif e in ("position_split", "positions_merge", "payout_redemption", "nr_position_split",
                   "nr_positions_merge", "nr_positions_converted", "nr_payout_redemption"):
            who = d.get("stakeholder") or d.get("redeemer")
            if who == w:
                amt = d.get("amount") if d.get("amount") is not None else d.get("payout")
                ops.append({"block": d["block"], "tx": d["tx"], "event": e, "contract": d["contract"],
                            "condition_id": d.get("condition_id") or d.get("market_id"), "amount": amt,
                            "collateral": dec.name(d["collateral_token"]) if d.get("collateral_token") else None})
            else:
                other[f"{e}:{d['contract']}:stakeholder_other"] += 1
        elif e in ("transfer_single", "transfer_batch"):
            frm, to, op = d.get("from_"), d.get("to"), d.get("operator")
            via = dec.name(op) if op else None
            if e == "transfer_single":
                vals = [(d.get("token_id"), d.get("value"))]
            else:
                vals = list(zip(d.get("token_ids") or [], d.get("values") or []))
            for tid, v in vals:
                tok.append({"block": d["block"], "tx": d["tx"], "contract": d["contract"], "operator": via,
                            "from": dec.name(frm) if frm else None, "to": dec.name(to) if to else None,
                            "token_id": tid, "value": v})
        elif e == "fee_refunded":
            if d.get("to") == w:
                refunds.append({"block": d["block"], "tx": d["tx"], "contract": d["contract"],
                                "asset": "collateral" if d.get("id") == "0" else "shares",
                                "refund": d.get("refund"), "fee_charged": d.get("fee_charged")})
        elif e == "erc20_transfer":
            if d["contract"] in COLLATERAL:
                col.append({"block": d["block"], "tx": d["tx"], "token": d["contract"],
                            "from": dec.name(d["from_"]), "to": dec.name(d["to"]), "value": d.get("value")})
            else:
                other[f"erc20_transfer:{d['contract'][:10]}"] += 1
        else:
            other[f"{e}:{d['contract'] if e != 'unknown' else d['contract'][:10] + ':' + d['topic0'][:10]}"] += 1
    return {"fills": fills, "cp_fills": cp_fills, "ops": ops, "tokens": tok, "collateral": col,
            "refunds": refunds, "other": dict(other.most_common(25))}


def fee_summary(f: pd.DataFrame, rf: pd.DataFrame) -> dict:
    """Fees taken in OrderFilled (shares for V1 buys, collateral otherwise), refunds paid back by the fee module
    (FeeRefunded: refund + fee_charged = the fee taken), and the net fee. Net shares are valued at the wallet's
    average fill price in the window (USDC per share)."""
    if f.empty:
        return {}
    ch_s, ch_u = float(f["fee_shares"].fillna(0).sum()), float(f["fee_usdc"].fillna(0).sum())
    rf_s = float(rf.loc[rf.asset == "shares", "refund"].sum()) if not rf.empty else 0.0
    rf_u = float(rf.loc[rf.asset == "collateral", "refund"].sum()) if not rf.empty else 0.0
    px = float(f["usdc"].sum() / f["shares"].sum()) if f["shares"].sum() else 0.0
    net_s, net_u = ch_s - rf_s, ch_u - rf_u
    by_role = {}
    for role, g in f.groupby("role"):
        by_role[role] = round(float(g["fee_usdc"].fillna(0).sum() + g["fee_shares"].fillna(0).sum() * px), 2)
    return {"fee_charged_shares": round(ch_s, 2), "fee_charged_usdc": round(ch_u, 2),
            "fee_refund_shares": round(rf_s, 2), "fee_refund_usdc": round(rf_u, 2),
            "fee_net_shares": round(net_s, 2), "fee_net_usdc": round(net_u, 2),
            "fee_charged_usdc_equiv": round(ch_u + ch_s * px, 2), "fee_charged_by_role_usdc_equiv": by_role,
            "fee_net_usdc_equiv": round(net_u + net_s * px, 2),
            "fee_net_over_fill_usdc": round((net_u + net_s * px) / float(f["usdc"].sum()), 5) if f["usdc"].sum() else None}


def summarize_chain(c: dict, wallet: str, sample_wallets: dict[str, str]) -> dict:
    f = pd.DataFrame(c["fills"])
    s: dict = {}
    if f.empty:
        s["fills"] = 0
    else:
        s["fills"] = int(len(f))
        g = f.groupby(["role", "side"]).agg(n=("usdc", "size"), usdc=("usdc", "sum")).reset_index()
        s["by_role_side"] = g.round(2).to_dict("records")
        tot = f["usdc"].sum()
        s["maker_share_usdc"] = round(float(f.loc[f.role == "maker", "usdc"].sum() / tot), 4) if tot else None
        s["maker_share_count"] = round(float((f.role == "maker").mean()), 4)
        b = f[f.side == "BUY"]
        s["maker_share_buy_usdc"] = (round(float(b.loc[b.role == "maker", "usdc"].sum() / b["usdc"].sum()), 4)
                                     if len(b) and b["usdc"].sum() else None)
        s["fees_usdc"] = round(float(f["fee_usdc"].fillna(0).sum()), 2)
        s["fees_shares"] = round(float(f["fee_shares"].fillna(0).sum()), 2)
        s["fees_by_role"] = f.groupby("role")["fee_usdc"].sum().round(2).to_dict()
        s["exchanges"] = f.groupby("exchange")["usdc"].sum().round(0).to_dict()
        cps = Counter(f.loc[f.role == "maker", "counterparty"])
        s["n_counterparties_maker_fills"] = len(cps)
        s["top_counterparty_share"] = round(cps.most_common(1)[0][1] / max(1, sum(cps.values())), 4) if cps else None
        s["self_matched_fills"] = int((f["counterparty"] == wallet.lower()).sum())
        s["sample_wallets_as_counterparty"] = {sample_wallets[a]: n for a, n in cps.items() if a in sample_wallets}
    cp = pd.DataFrame(c["cp_fills"])
    s["counterparty_fills_against_wallet_taker_orders"] = int(len(cp))
    if not cp.empty:
        s["sample_wallets_as_resting_maker"] = {sample_wallets[a]: int(n) for a, n in
                                                Counter(cp["maker"]).items() if a in sample_wallets}
    ops = pd.DataFrame(c["ops"])
    s["ops"] = ([] if ops.empty else ops.groupby(["event", "contract"]).agg(n=("amount", "size"),
                                                                          amount=("amount", "sum"))
                .reset_index().round(2).to_dict("records"))
    tk = pd.DataFrame(c["tokens"])
    if not tk.empty:
        tk["kind"] = [_token_kind(r, wallet) for r in tk.to_dict("records")]
        s["token_transfers"] = tk.groupby("kind")["value"].agg(["size", "sum"]).round(2).reset_index().to_dict("records")
        direct = tk[tk.kind.isin(["to_other", "from_other"])]
        s["token_transfer_counterparties"] = Counter(list(direct["from"]) + list(direct["to"])).most_common(6)
    co = pd.DataFrame(c["collateral"])
    if not co.empty:
        co["dir"] = ["out" if r == wallet.lower() else "in" for r in co["from"]]
        co["cp"] = [t if d == "out" else fr for d, t, fr in zip(co["dir"], co["to"], co["from"])]
        co["cp_kind"] = [_cp_kind(x) for x in co["cp"]]
        s["collateral"] = (co.groupby(["dir", "cp_kind", "token"])["value"].agg(["size", "sum"]).round(2)
                           .reset_index().to_dict("records"))
        oth = co[co.cp_kind == "other"]
        s["collateral_other_counterparties"] = (oth.groupby(["dir", "cp"])["value"].agg(["size", "sum"]).round(2)
                                                .sort_values("sum", ascending=False).head(8).reset_index()
                                                .to_dict("records"))
    rf = pd.DataFrame(c.get("refunds") or [])
    if not rf.empty:
        s["fee_refunds"] = rf.groupby(["contract", "asset"]).agg(n=("refund", "size"), refund=("refund", "sum"),
                                                                 fee_charged=("fee_charged", "sum")) \
            .round(2).reset_index().to_dict("records")
    s.update(fee_summary(f, rf))
    s["other_events"] = c["other"]
    return s


def _token_kind(r: dict, wallet: str) -> str:
    w = wallet.lower()
    frm, to, op = str(r.get("from")), str(r.get("to")), str(r.get("operator"))
    if "exchange" in op or "exchange" in frm or "exchange" in to:
        return "via_exchange"
    if "fee_module" in frm or "fee_module" in op:
        return "fee_refund"
    if "auto_redeem" in op or "auto_redeem" in to:
        return "via_auto_redeem"
    if "adapter" in op or "adapter" in frm or "adapter" in to or op.startswith("minter") \
            or frm.startswith("minter") or to.startswith("minter"):
        return "via_adapter"
    if frm == ZERO:
        return "mint_to_wallet"
    if to == ZERO:
        return "burn_from_wallet"
    if to == w:
        return "from_other"
    if frm == w:
        return "to_other"
    return "other"


def _cp_kind(addr: str) -> str:
    a = str(addr)
    if "exchange" in a:
        return "exchange"
    if "fee_module" in a:
        return "fee_module"
    if any(k in a for k in PLUMBING):
        return "adapter_or_ramp"
    if a in ("ctf",) or a.startswith("erc1155"):
        return "ctf"
    if "adapter" in a or a.startswith("minter") or "onramp" in a or "offramp" in a or "ramp" in a:
        return "adapter_or_ramp"
    if a == ZERO:
        return "mint_burn"
    return "other"


# ------------------------------------------------------------------------------------------------ Data API compare
def compare_api(c: dict, act: list[dict], taker_feed: list[dict]) -> dict:
    f = pd.DataFrame(c["fills"])
    a = pd.DataFrame(act)
    out: dict = {"activity_rows": int(len(a)), "taker_feed_rows": int(len(taker_feed))}
    if a.empty:
        return out
    out["activity_by_type"] = a.groupby("type").agg(n=("type", "size"), usdc=("usdc_size", "sum")).round(2) \
        .reset_index().to_dict("records")
    tr = a[a.type == "TRADE"].copy()
    if tr.empty or f.empty:
        return out
    key = ["tx", "token_id", "side"]
    tr["tx"] = tr["transaction_hash"].str.lower()
    tr["token_id"] = tr["token_id"].astype(str)
    tr["side"] = tr["side"].str.upper()
    ca = f.groupby(key + ["role"]).agg(shares=("shares", "sum"), usdc=("usdc", "sum")).reset_index()
    cw = ca.pivot_table(index=key, columns="role", values="shares", aggfunc="sum").fillna(0).reset_index()
    for r in ("maker", "taker"):
        if r not in cw:
            cw[r] = 0.0
    aa = tr.groupby(key).agg(api_rows=("size", "size"), api_shares=("size", "sum"), api_usdc=("usdc_size", "sum")) \
        .reset_index()
    m = cw.merge(aa, on=key, how="outer", indicator=True)
    m["chain_shares"] = m["maker"].fillna(0) + m["taker"].fillna(0)
    out["trade_keys_both"] = int((m._merge == "both").sum())
    out["trade_keys_chain_only"] = int((m._merge == "left_only").sum())
    out["trade_keys_api_only"] = int((m._merge == "right_only").sum())
    both = m[m._merge == "both"]
    out["shares_match_within_1pct"] = round(float((abs(both.chain_shares - both.api_shares)
                                                   <= 0.01 * both.api_shares.abs() + 1e-6).mean()), 4) if len(both) else None
    out["chain_usdc"] = round(float(f["usdc"].sum()), 2)
    out["api_trade_usdc"] = round(float(tr["usdc_size"].sum()), 2)
    co = m[m._merge == "left_only"]
    out["chain_only_shares"] = round(float(co.chain_shares.sum()), 2)
    # role of the taker-only feed rows
    tf = pd.DataFrame(taker_feed)
    if not tf.empty:
        tf["tx"] = tf["transaction_hash"].str.lower()
        tf["token_id"] = tf["token_id"].astype(str)
        tf["side"] = tf["side"].str.upper()
        tk = tf.groupby(key).size().reset_index(name="feed_rows")
        mm = tk.merge(cw, on=key, how="left")
        out["feed_keys"] = int(len(mm))
        out["feed_keys_chain_taker"] = int((mm["taker"].fillna(0) > 0).sum())
        out["feed_keys_chain_maker_only"] = int(((mm["taker"].fillna(0) == 0) & (mm["maker"].fillna(0) > 0)).sum())
        out["feed_keys_not_on_chain"] = int(mm["taker"].isna().sum())
        ct = cw[cw["taker"] > 0]
        fk = set(map(tuple, tk[key].values))
        out["chain_taker_keys"] = int(len(ct))
        out["chain_taker_keys_in_feed"] = int(sum(tuple(x) in fk for x in ct[key].values))
    # W1/W2 estimator (rows of the taker feed over activity fills) vs the chain share
    out["w2_estimator_taker_share_rows"] = round(len(taker_feed) / max(1, len(tr)), 4)
    rows_role = tr.merge(cw, on=key, how="left")
    out["chain_taker_share_of_api_rows"] = round(float((rows_role["taker"].fillna(0) > 0).mean()), 4)
    return out


def pairing(c: dict, act: list[dict]) -> dict:
    """For up/down pairs: maker share of the buys of each leg, per condition (needs token -> condition from API)."""
    f = pd.DataFrame(c["fills"])
    a = pd.DataFrame(act)
    if f.empty or a.empty:
        return {}
    f = f[f.side == "BUY"].copy()
    a = a.dropna(subset=["token_id"])
    a["token_id"] = a["token_id"].astype(str)
    tok = a.drop_duplicates("token_id").set_index("token_id")
    f["condition_id"] = f["token_id"].map(tok["condition_id"])
    f["outcome_index"] = f["token_id"].map(tok["outcome_index"])
    f = f.dropna(subset=["condition_id"])
    if f.empty:
        return {}
    f["maker_usdc"] = f["usdc"].where(f["role"] == "maker", 0.0)
    per = f.groupby(["condition_id", "outcome_index"]).agg(shares=("shares", "sum"), usdc=("usdc", "sum"),
                                                          maker_usdc=("maker_usdc", "sum")).reset_index()
    both = per.groupby("condition_id").filter(lambda g: g["outcome_index"].nunique() == 2)
    out = {"conditions_bought": int(per.condition_id.nunique()),
           "conditions_both_sides": int(both.condition_id.nunique())}
    if not both.empty:
        out["both_sides_buy_usdc_share"] = round(float(both.usdc.sum() / per.usdc.sum()), 4)
        out["both_sides_maker_share_usdc"] = round(float(both.maker_usdc.sum() / both.usdc.sum()), 4)
        # cost per set on the matched quantity, VWAP per leg, within the window
        g = both.groupby("condition_id")
        sets = g["shares"].min()
        vw = both.assign(vwap=both.usdc / both.shares).pivot(index="condition_id", columns="outcome_index",
                                                             values="vwap")
        cost = vw.sum(axis=1)
        out["cost_per_set_weighted"] = round(float((cost * sets).sum() / sets.sum()), 4)
        out["cost_below_1_share_conditions"] = round(float((cost < 1).mean()), 4)
    return out


# ------------------------------------------------------------------------------------------------ modes
def iso(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def to_unix(s: str) -> int:
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return int(d.timestamp())


def run_window(args, rpc: Rpc, clock: BlockClock, dec: Decoder, api: DataApi, sample_wallets) -> dict:
    t0, t1 = to_unix(args.start), to_unix(args.end)
    b0, b1 = clock.block_at(t0), clock.block_at(t1) - 1
    clock.save()
    logs = []
    lo = b0
    n_ranges = 0
    started = time.time()
    while lo <= b1:
        hi = min(b1, lo + RANGE - 1)
        logs.extend(wallet_logs(rpc, lo, hi, args.wallet))
        n_ranges += 1
        if n_ranges % 50 == 0:
            print(f"  {args.label}: {n_ranges} ranges, block {hi}/{b1}, logs {len(logs)}, calls {rpc.calls}, "
                  f"{time.time() - started:.0f}s", flush=True)
        lo = hi + 1
    c = classify(dec, logs, args.wallet)
    act = api.get_all("/v2/activity", {"user": args.wallet.lower(), "start": t0, "end": t1 - 1,
                                       "sort_direction": "ASC"})
    feed = api.get_all("/v2/trades", {"user": args.wallet.lower(), "start": t0, "end": t1 - 1,
                                      "taker_only": "true"})
    res = {"label": args.label, "wallet": args.wallet.lower(), "mode": "window", "start_utc": iso(t0),
           "end_utc": iso(t1), "blocks": [b0, b1], "block_ts": [clock.ts(b0), clock.ts(b1)],
           "wallet_logs": len(logs), "chain": summarize_chain(c, args.wallet, sample_wallets),
           "api_compare": compare_api(c, act, feed), "pairs": pairing(c, act)}
    OUT.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(c["fills"]).to_parquet(OUT / f"{args.label}_window_fills.parquet")
    pd.DataFrame(c["ops"]).to_parquet(OUT / f"{args.label}_window_ops.parquet")
    pd.DataFrame(c["refunds"]).to_parquet(OUT / f"{args.label}_window_refunds.parquet")
    return res


def _sample_activity(api: DataApi, wallet: str, first: int, last: int, typ: str, n: int, rng: random.Random,
                     window_s: int, max_windows: int) -> list[dict]:
    """Pick up to n rows of one activity type: random time windows over [first, last], one random row per window.
    An empty window doubles the window length (up to the whole history), so sparse wallets still get samples."""
    rows: list[dict] = []
    seen: set[str] = set()
    tries = 0
    span = max(3600, last - first)
    while len(rows) < n and tries < max_windows:
        tries += 1
        w = min(window_s, span)
        t = rng.randint(first, max(first, last - w))
        got = api.get_all("/v2/activity", {"user": wallet, "type": typ, "start": t, "end": t + w,
                                           "sort_direction": "ASC"}, max_pages=1, limit=50)
        got = [g for g in got if g.get("type") == typ and (g.get("transaction_hash") or "") not in seen]
        if got:
            g = rng.choice(got)
            seen.add(g.get("transaction_hash") or "")
            rows.append(g)
        elif window_s < span:
            window_s *= 2
    return rows


def _mechanism(r: dict) -> str:
    """How a MERGE / SPLIT / REDEEM / CONVERSION row shows on chain."""
    if r.get("chain_ops"):
        return "wallet_event:" + str(r["chain_ops"])
    moves = str(r.get("token_moves") or "")
    for tag in ("collateral_adapter", "negrisk_adapter", "auto_redeem_operator", "minter", "exchange"):
        if "->" + tag in moves or tag + "->" in moves:
            return "tokens_via:" + tag
    if not r.get("wallet_logs_in_tx"):
        return "tx_not_found"
    return "other:" + moves[:60]


def run_sample(args, rpc: Rpc, clock: BlockClock, dec: Decoder, api: DataApi, sample_wallets) -> dict:
    rng = random.Random(args.seed)
    w = args.wallet.lower()
    first, last = to_unix(args.first), to_unix(args.last) + 86400
    picks = []
    for typ, n in (("TRADE", args.trades), ("MERGE", args.ops), ("SPLIT", args.ops), ("REDEEM", args.ops // 2),
                   ("CONVERSION", args.ops)):
        if n <= 0:
            continue
        win = int(args.window_hours * 3600) if typ == "TRADE" else 30 * 86400
        got = _sample_activity(api, w, first, last, typ, n, rng, win, max_windows=n * 4 if typ == "TRADE" else 10)
        picks.extend(got)
        print(f"  {args.label}: sampled {len(got)} {typ} rows", flush=True)
    om_topics = [dec.topic["orders_matched_v1"], dec.topic["orders_matched_v2"]]
    recs, fills_all = [], []
    for i, a in enumerate(picks):
        ts = int(a["timestamp"])
        tx = (a.get("transaction_hash") or "").lower()
        b = clock.block_at(ts)
        lo, hi = b - 1, b + RANGE - 2
        logs = [lg for lg in wallet_logs(rpc, lo, hi, w) if lg["transactionHash"].lower() == tx]
        c = classify(dec, logs, w)
        rec = {"type": a["type"], "ts": ts, "utc": iso(ts), "tx": tx, "token_id": str(a.get("token_id")),
               "side": a.get("side"), "size": a.get("size"), "usdc": a.get("usdc_size"), "title": a.get("title"),
               "block_guess": b, "wallet_logs_in_tx": len(logs)}
        if a["type"] == "TRADE":
            mine = [f for f in c["fills"] if f["token_id"] == str(a.get("token_id"))
                    and f["side"] == str(a.get("side")).upper()]
            roles = sorted({f["role"] for f in mine})
            rec.update(found=bool(mine), roles="+".join(roles), chain_shares=sum(f["shares"] for f in mine),
                       exchange=mine[0]["exchange"] if mine else None,
                       fee_usdc=sum(f["fee_usdc"] or 0 for f in mine), fee_shares=sum(f["fee_shares"] or 0 for f in mine))
            # match type (MINT for two buys, MERGE for two sells, else a normal swap): for a resting order of the
            # wallet, compare with the side of the taker order (OrdersMatched); for a taker order of the wallet,
            # compare with the sides of the resting orders it hit (OrderFilled with taker = wallet)
            if mine:
                blk = mine[0]["block"]
                ml = [dec.decode(lg) for lg in rpc.logs(blk, blk, [om_topics]) if lg["transactionHash"].lower() == tx]
                taker_sides = {m.get("taker_side") for m in ml if m["event"].startswith("orders_matched")}
                maker_sides = {cp.get("maker_side") for cp in c["cp_fills"]}
                rec.update(taker_sides="+".join(sorted(x for x in taker_sides if x)),
                           maker_sides_hit="+".join(sorted(x for x in maker_sides if x)))
            for f in mine:
                fills_all.append({**f, "sample_i": i})
            # taker-only feed at that second
            feed = api.get_all("/v2/trades", {"user": w, "start": ts, "end": ts, "taker_only": "true"},
                               max_pages=1, limit=100)
            rec["in_taker_feed"] = any((x.get("transaction_hash") or "").lower() == tx
                                       and str(x.get("token_id")) == str(a.get("token_id")) for x in feed)
        else:
            rec.update(found=bool(c["ops"]) or bool(c["tokens"]),
                       chain_ops="+".join(sorted({f"{o['event']}@{o['contract']}" for o in c["ops"]})),
                       chain_op_amount=sum(o["amount"] or 0 for o in c["ops"]),
                       token_moves="+".join(sorted({f"{t['from']}->{t['to']}" for t in c["tokens"]}))[:200],
                       other=";".join(f"{k}={v}" for k, v in c["other"].items())[:200])
        recs.append(rec)
        if (i + 1) % 10 == 0:
            clock.save()
            print(f"  {args.label}: {i + 1}/{len(picks)} samples, calls {rpc.calls}", flush=True)
    clock.save()
    df = pd.DataFrame(recs)
    OUT.mkdir(parents=True, exist_ok=True)
    df.to_csv(OUT / f"{args.label}_sample.csv", index=False)
    s: dict = {"label": args.label, "wallet": w, "mode": "sample", "history": [args.first, args.last],
               "rows": int(len(df))}
    t = df[df.type == "TRADE"] if not df.empty else df
    if len(t):
        s["trades"] = int(len(t))
        s["trades_found_on_chain"] = int(t.found.sum())
        tf = t[t.found]
        s["role_counts"] = tf.roles.value_counts().to_dict()
        s["maker_share_count"] = round(float((tf.roles == "maker").mean()), 4) if len(tf) else None
        s["maker_share_usdc"] = (round(float(tf.loc[tf.roles == "maker", "usdc"].sum() / tf.usdc.sum()), 4)
                                 if len(tf) and tf.usdc.sum() else None)
        s["feed_vs_chain"] = (tf.assign(feed=tf.in_taker_feed.map({True: "in_feed", False: "not_in_feed"}))
                              .groupby(["feed", "roles"]).size().to_dict())
        s["feed_vs_chain"] = {f"{k[0]}|{k[1]}": int(v) for k, v in s["feed_vs_chain"].items()}
        s["exchanges"] = tf.exchange.value_counts().to_dict()
        s["fees_usdc"] = round(float(tf.fee_usdc.sum()), 4)
        s["match"] = Counter()
        for r in tf.itertuples():
            side = str(r.side).upper()
            if r.roles == "maker":
                ref = str(r.taker_sides or "")
            elif r.roles == "taker":
                ref = str(r.maker_sides_hit or "")
            else:
                ref = ""
            kind = ("unknown" if not ref else "mint_or_merge" if side in ref.split("+") else "normal")
            s["match"][f"{r.roles}:{kind}"] += 1
        s["match"] = dict(s["match"])
        s["by_year"] = tf.assign(y=tf.utc.str[:7]).groupby("y").roles.apply(lambda x: (x == "maker").mean()) \
            .round(2).to_dict()
    o = df[df.type != "TRADE"] if not df.empty else df
    if len(o):
        o = o.assign(mechanism=[_mechanism(r) for r in o.to_dict("records")])
        s["ops"] = o.groupby(["type", "mechanism"]).agg(n=("type", "size"), usdc=("usdc", "sum")).round(2) \
            .reset_index().to_dict("records")
        s["ops_not_found"] = int((~o.found).sum())
    return s


# ------------------------------------------------------------------------------------------------ report
def _pct(x) -> str:
    return "" if x is None or (isinstance(x, float) and x != x) else f"{100 * float(x):.0f}%"


def _n(x, nd=0) -> str:
    if x is None or (isinstance(x, float) and x != x):
        return ""
    return f"{float(x):,.{nd}f}"


def _boot(label: str, n_boot: int = 2000, seed: int = 1) -> str:
    """Bootstrap 90% interval of the maker share (rows; USDC) over the sampled trades found on chain."""
    p = OUT / f"{label}_sample.csv"
    if not p.exists():
        return ""
    t = pd.read_csv(p)
    t = t[(t["type"] == "TRADE") & (t["found"] == True)]  # noqa: E712
    if len(t) < 5:
        return ""
    rng = random.Random(seed)
    mk = (t["roles"] == "maker").astype(float).tolist()
    us = t["usdc"].astype(float).tolist()
    rows, usd = [], []
    for _ in range(n_boot):
        idx = [rng.randrange(len(mk)) for _ in mk]
        rows.append(sum(mk[i] for i in idx) / len(idx))
        tot = sum(us[i] for i in idx)
        usd.append(sum(us[i] * mk[i] for i in idx) / tot if tot else 0.0)
    q = lambda v: (sorted(v)[int(0.05 * len(v))], sorted(v)[int(0.95 * len(v)) - 1])  # noqa: E731
    (a, b), (c, d) = q(rows), q(usd)
    return f"{100 * a:.0f}-{100 * b:.0f}%; {100 * c:.0f}-{100 * d:.0f}%"


def write_weights(api: "DataApi", half_window_s: int = 3 * 3600) -> None:
    """The sampler draws a random time, then one trade in that window, so quiet periods are over-represented.
    Weight of a sampled trade = number of the wallet's TRADE rows within +-3 h (one page, capped at 1000), which
    approximates 1 / P(selected) and makes the shares comparable with trade-weighted figures (W2). Data API only."""
    for p in sorted(OUT.glob("*_sample.csv")):
        t = pd.read_csv(p)
        wp = p.with_name(p.name.replace("_sample.csv", "_sample_weights.csv"))
        if wp.exists() and wp.stat().st_mtime > p.stat().st_mtime:
            continue
        js = json.loads(p.with_name(p.name.replace(".csv", ".json")).read_text())
        rows = []
        for r in t[t["type"] == "TRADE"].itertuples():
            got = api.get_all("/v2/activity", {"user": js["wallet"], "type": "TRADE", "start": int(r.ts) - half_window_s,
                                               "end": int(r.ts) + half_window_s}, max_pages=1, limit=1000)
            rows.append({"tx": r.tx, "token_id": str(r.token_id), "weight": max(1, len(got))})
        pd.DataFrame(rows).to_csv(wp, index=False)
        print(f"weights: {wp.name} ({len(rows)} rows)")


def _weighted(label: str) -> str:
    p, wp = OUT / f"{label}_sample.csv", OUT / f"{label}_sample_weights.csv"
    if not (p.exists() and wp.exists()):
        return ""
    t = pd.read_csv(p)
    t = t[(t["type"] == "TRADE") & (t["found"] == True)].copy()  # noqa: E712
    w = pd.read_csv(wp).drop_duplicates(["tx", "token_id"])
    t["token_id"] = t["token_id"].astype(str)
    w["token_id"] = w["token_id"].astype(str)
    t = t.merge(w, on=["tx", "token_id"], how="left").fillna({"weight": 1})
    mk = (t["roles"] == "maker")
    rows = (t["weight"] * mk).sum() / t["weight"].sum()
    usd = (t["weight"] * t["usdc"] * mk).sum() / (t["weight"] * t["usdc"]).sum()
    return f"{100 * rows:.0f}%; {100 * usd:.0f}%"


def _blocks(label: str) -> str:
    p = OUT / f"{label}_sample.csv"
    if not p.exists():
        return ""
    b = pd.read_csv(p)["block_guess"].dropna().astype(int)
    return f"{b.min():,} .. {b.max():,} ({len(b)} ranges)" if len(b) else ""


def _fees_for(r: dict) -> dict:
    """Fee figures of a window summary; older summaries are rebuilt from the saved fills and refund totals."""
    c = r["chain"]
    if "fee_net_shares" in c:
        return c
    fp = OUT / f"{r['label']}_window_fills.parquet"
    if not fp.exists():
        return {}
    f = pd.read_parquet(fp)
    rf = pd.DataFrame([{"asset": x["asset"], "refund": x["refund"]} for x in c.get("fee_refunds", [])])
    if rf.empty:      # oldest runs: refunds were counted as plain transfers from the fee module
        tt = {t["kind"]: t for t in c.get("token_transfers", [])}
        sh = tt.get("from_other", {}).get("sum", 0.0)
        co = sum(x["sum"] for x in c.get("collateral", []) if x["dir"] == "in" and x["cp_kind"] == "other")
        rf = pd.DataFrame([{"asset": "shares", "refund": sh}, {"asset": "collateral", "refund": co}])
    return fee_summary(f, rf)


def write_report(out_md: Path) -> None:
    """Tables from the JSON summaries in OUT (generated; the reading of them is in chain_evidence.md)."""
    wins = sorted(OUT.glob("*_window.json"))
    smps = sorted(OUT.glob("*_sample.json"))
    L = ["# Chain evidence tables (generated by scripts/wallet_chain_evidence.py report; do not edit by hand)", "",
         "All numbers from Polygon eth_getLogs (read-only) and the public Data API for the same window or rows. "
         "maker = the wallet's resting order was filled; taker = the wallet's own taker order (OrderFilled with "
         "taker = the exchange contract). Shares of USDC unless said otherwise. W2 estimate = rows of the "
         "taker-only /v2/trades feed over /v2/activity fills, the method of W1/W2.", ""]
    L += ["## Table 1. Contiguous windows (every log of the wallet in the block range)", "",
          "| label | window (UTC) | blocks | exchange | fills | fill USDC | maker share (fills) | maker share (USDC) | "
          "W2 estimate: taker share (rows) | activity vs chain | taker feed = chain taker | merges by wallet | "
          "splits by wallet | redemptions | fees charged / refunded / net (USDC eq.) | transfers outside the "
          "exchange | both-sides buys, cost per set |",
          "|" + "---|" * 17]
    for p in wins:
        r = json.loads(p.read_text())
        c, a, pr = r["chain"], r.get("api_compare", {}), r.get("pairs", {})
        ops = {(o["event"], o["contract"]): o for o in c.get("ops", [])}
        mer = sum(o["n"] for k, o in ops.items() if "merge" in k[0])
        mer_u = sum(o["amount"] for k, o in ops.items() if "merge" in k[0])
        spl = sum(o["n"] for k, o in ops.items() if "split" in k[0])
        red = sum(o["n"] for k, o in ops.items() if "redemption" in k[0])
        tt = {t["kind"]: t for t in c.get("token_transfers", [])}
        via_ad = tt.get("via_adapter", {}).get("size", 0)
        same = a.get("trade_keys_chain_only") == 0 and a.get("trade_keys_api_only") == 0
        diff = a.get("api_trade_usdc", 0) - a.get("chain_usdc", 0)
        act = ("equal" if same and abs(diff) < 1 else
               f"equal fills and shares; API USDC +{_n(diff)} (= fee, included in usdc_size)" if same else
               f"chain-only {a.get('trade_keys_chain_only')} / API-only {a.get('trade_keys_api_only')} keys")
        feed = (f"{a.get('feed_keys_chain_taker')}/{a.get('feed_keys')} feed keys are chain taker; "
                f"{a.get('chain_taker_keys_in_feed')}/{a.get('chain_taker_keys')} chain taker keys in feed"
                if a.get("feed_keys") is not None else f"feed empty; chain taker keys {a.get('chain_taker_keys', 0)}")
        if a.get("feed_keys") is None and "chain_taker_keys" not in a:
            ft = sum(x["n"] for x in c.get("by_role_side", []) if x["role"] == "taker")
            feed = f"feed empty; chain taker fills {ft}"
        fs = _fees_for(r)
        fee_s = (f"{_n(fs['fee_charged_usdc_equiv'])} / {_n(fs['fee_charged_usdc_equiv'] - fs['fee_net_usdc_equiv'])} / "
                 f"{_n(fs['fee_net_usdc_equiv'])} ({100 * (fs['fee_net_over_fill_usdc'] or 0):.2f}% of fills)"
                 if fs.get("fee_charged_usdc_equiv") else "0")
        oth = []
        tt = {k: v for k, v in tt.items()}
        for k in ("from_other", "to_other"):     # older summaries: auto-redeem moves were filed as to_other
            if k in tt and all(any(x in str(a) for x in PLUMBING) or a == r["wallet"] for a, _ in
                               c.get("token_transfer_counterparties", [])):
                tt.pop(k)
        if tt.get("from_other") or tt.get("to_other"):
            oth.append(f"tokens {tt.get('from_other', {}).get('size', 0)} in / {tt.get('to_other', {}).get('size', 0)} out")
        if tt.get("fee_refund"):
            oth.append(f"fee refunds {tt['fee_refund']['size']}")
        col_o = [x for x in c.get("collateral_other_counterparties", [])
                 if not any(k in str(x["cp"]) for k in PLUMBING) and x["cp"] not in EXTRA_CONTRACTS]
        if col_o and "exchange_e333" in c.get("exchanges", {}):
            oth.append("collateral to counterparties inside its own trades (0xe333 settles peer to peer): "
                       + _n(sum(x["sum"] for x in col_o)))
        elif col_o:
            oth.append("collateral " + ", ".join(f"{x['dir']} {str(x['cp'])[:10]} {_n(x['sum'])}" for x in col_o))
        if via_ad:
            oth.append(f"tokens via adapter {via_ad}")
        exch = ", ".join(sorted(c.get("exchanges", {})))
        pairs = (f"{_pct(pr.get('both_sides_buy_usdc_share'))} of buys, {_n(pr.get('cost_per_set_weighted'), 3)}"
                 if pr.get("cost_per_set_weighted") else "")
        L.append(f"| {r['label']} | {r['start_utc'][:16]} .. {r['end_utc'][11:16]} | {r['blocks'][0]:,}..{r['blocks'][1]:,} "
                 f"| {exch} | {_n(c.get('fills'))} | {_n(a.get('chain_usdc'))} | {_pct(c.get('maker_share_count'))} "
                 f"| {_pct(c.get('maker_share_usdc'))} | {_pct(a.get('w2_estimator_taker_share_rows'))} | {act} | {feed} "
                 f"| {mer} ({_n(mer_u)}) | {spl} | {red} | {fee_s} | {'; '.join(oth) or 'none'} | {pairs} |")
    L += ["", "## Table 2. Counterparties inside the windows", "",
          "Wallets of the W1/W2 sample seen on the other side of the wallet's fills (number of fills).", "",
          "| label | distinct takers of its resting orders | largest single taker: share of fills / of USDC | sample "
          "wallets that took its resting orders | sample wallets whose resting orders it took | fills against itself |",
          "|---|---|---|---|---|---|"]
    for p in wins:
        r = json.loads(p.read_text())
        c = r["chain"]
        f1 = ", ".join(f"{k} {v}" for k, v in sorted(c.get("sample_wallets_as_counterparty", {}).items(), key=lambda x: -x[1]))
        f2 = ", ".join(f"{k} {v}" for k, v in sorted(c.get("sample_wallets_as_resting_maker", {}).items(), key=lambda x: -x[1]))
        fp = OUT / f"{r['label']}_window_fills.parquet"
        top_usd = None
        if fp.exists():
            ff = pd.read_parquet(fp)
            mm = ff[ff["role"] == "maker"] if not ff.empty else ff
            if len(mm):
                g = mm.groupby("counterparty")["usdc"].sum()
                top_usd = float(g.max() / g.sum()) if g.sum() else None
        L.append(f"| {r['label']} | {_n(c.get('n_counterparties_maker_fills'))} | {_pct(c.get('top_counterparty_share'))} / {_pct(top_usd)} "
                 f"| {f1} | {f2} | {c.get('self_matched_fills', '')} |")
    L += ["", "## Table 3. Random rows across the whole history (sample mode)", "",
          "Each sampled /v2/activity row is located on chain by its timestamp and transaction hash. in feed = the "
          "row is in the taker-only /v2/trades feed at that second. Match type: same side as the other order = "
          "MINT (two buys) or MERGE (two sells), done by the exchange inside the match.", "",
          "| label | trades sampled | found on chain | maker share (rows) | maker share (USDC) | in feed: taker / maker "
          "| not in feed: taker / maker | match: mint or merge / normal | exchanges | merges, splits, redemptions, "
          "conversions: how they show on chain | blocks read (first .. last, 10-block ranges) | 90% interval of the "
          "maker share (rows; USDC), bootstrap | maker share weighted by trade density (rows; USDC) |",
          "|" + "---|" * 13]
    for p in smps:
        r = json.loads(p.read_text())
        fv = r.get("feed_vs_chain", {})
        mt = r.get("match", {})
        mm = sum(v for k, v in mt.items() if k.endswith("mint_or_merge"))
        nm = sum(v for k, v in mt.items() if k.endswith("normal"))
        ops = "; ".join(f"{o['type']} {o['n']}: {o['mechanism']}" for o in r.get("ops", []))
        L.append(f"| {r['label']} | {r.get('trades', 0)} | {r.get('trades_found_on_chain', 0)} "
                 f"| {_pct(r.get('maker_share_count'))} | {_pct(r.get('maker_share_usdc'))} "
                 f"| {fv.get('in_feed|taker', 0)} / {fv.get('in_feed|maker', 0)} "
                 f"| {fv.get('not_in_feed|taker', 0)} / {fv.get('not_in_feed|maker', 0)} | {mm} / {nm} "
                 f"| {', '.join(f'{k} {v}' for k, v in r.get('exchanges', {}).items())} | {ops} | {_blocks(r['label'])} | {_boot(r['label'])} | {_weighted(r['label'])} |")
    out_md.write_text("\n".join(L) + "\n")
    print(f"wrote {out_md}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="mode", required=True)
    pr = sub.add_parser("report", help="write the tables markdown from the JSON summaries (no network)")
    pr.add_argument("--out", default="docs/wallet_research/chain_evidence_tables.md")
    sub.add_parser("weights", help="trade-density weights for the sample rows (Data API only, no RPC)")
    for m in ("window", "sample"):
        p = sub.add_parser(m)
        p.add_argument("--wallet", required=True)
        p.add_argument("--label", required=True)
        p.add_argument("--min-gap", type=float, default=0.2, help="seconds between RPC calls (adapts on HTTP 429)")
        if m == "window":
            p.add_argument("--start", required=True, help="UTC, ISO format")
            p.add_argument("--end", required=True, help="UTC, ISO format (exclusive)")
        else:
            p.add_argument("--first", required=True, help="first activity day (UTC date)")
            p.add_argument("--last", required=True, help="last activity day (UTC date)")
            p.add_argument("--trades", type=int, default=60)
            p.add_argument("--ops", type=int, default=6, help="rows per MERGE / SPLIT / CONVERSION (REDEEM: half)")
            p.add_argument("--window-hours", type=float, default=6.0)
            p.add_argument("--seed", type=int, default=7)
    ap.add_argument("--labels-csv", default="docs/wallet_research/w2_labels.csv")
    args = ap.parse_args()
    if args.mode == "report":
        write_report(Path(args.out))
        return 0
    if args.mode == "weights":
        write_weights(DataApi())
        return 0
    cfg = load_config()
    env = cfg.get("chain.rpc_url_env", "POLYGON_RPC_URL")
    url = os.environ.get(env) or cfg.env(env)
    if not url:
        print(f"{env} is not set; nothing fetched")
        return 2
    rpc = Rpc(url, set(cfg.get("chain.allowed_methods") or []), min_gap=args.min_gap)
    if rpc.call("eth_chainId", []) != "0x89":
        print("not Polygon mainnet (chainId != 0x89); stopping")
        return 2
    clock = BlockClock(rpc, OUT / "block_ts.json")
    dec = Decoder(cfg)
    api = DataApi()
    lab = pd.read_csv(args.labels_csv) if Path(args.labels_csv).exists() else pd.DataFrame(columns=["wallet"])
    sample_wallets = {w.lower(): w[:10] for w in lab["wallet"]}
    started = time.time()
    try:
        res = (run_window if args.mode == "window" else run_sample)(args, rpc, clock, dec, api, sample_wallets)
    finally:
        clock.save()
    res["rpc_calls"], res["rpc_retries"], res["api_calls"] = rpc.calls, rpc.retries, api.calls
    res["seconds"] = round(time.time() - started, 1)
    res["generated_utc"] = iso(int(time.time()))
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{args.label}_{args.mode}.json"
    path.write_text(json.dumps(res, indent=1, default=str))
    print(json.dumps(res, indent=1, default=str)[:6000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
