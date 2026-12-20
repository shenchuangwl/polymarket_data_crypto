"""Read-only Polygon JSON-RPC log collector (eth_getLogs) with adaptive block chunking.

- Event topics are computed at runtime with a pure-Python keccak256 from the signatures in config.yaml.
  Signatures are copied from official Polymarket sources (repo @ commit, path):
    Polymarket/ctf-exchange-v2 @ccc0596074f4dfd62c944fbca4de252893b82b4b
      src/exchange/interfaces/ITrading.sol      OrderFilled (V2), OrdersMatched (V2)
      src/exchange/interfaces/IFees.sol         FeeCharged(address indexed receiver, uint256 amount)
      src/adapters/interfaces/IConditionalTokens.sol  TransferSingle, TransferBatch, PositionSplit,
                                                PositionsMerge, PayoutRedemption
      src/test/BaseExchangeTest.sol             Transfer(address indexed from, address indexed to, uint256 value)
                                                (ERC-20 event as emitted by pUSD = CollateralToken, a Solady ERC20)
    Polymarket/ctf-exchange @ed5c7708b7be3aa98bf5f0c6602b57cc498e2ef4 (V1, historical)
      src/exchange/interfaces/ITrading.sol      OrderFilled (V1), OrdersMatched (V1)
      src/exchange/interfaces/IFees.sol         FeeCharged(address indexed receiver, uint256 tokenId, uint256 amount)
    Polymarket/conditional-tokens-contracts @a927b5a52cf9ace712bf1b5fe1d92bf76399e692
      contracts/ConditionalTokens.sol           PositionSplit / PositionsMerge / PayoutRedemption (same layout)
- Only allow-listed read methods can be sent (eth_chainId, eth_blockNumber, eth_getLogs, eth_getBlockByNumber).
- Decoding of OrderFilled into BUY/SELL + price is an INFERENCE from the order struct semantics
  (makerAmount = what the order's maker gives); verify against a few known transactions before relying on it.
- Fees: in V2 `OrderFilled.fee` is the fee charged to that order's maker (the order's funder address), always in
  collateral (pUSD); `FeeCharged.receiver` is the fee RECEIVER, not the payer, so FeeCharged is used only to
  cross-check per-transaction totals (sum of OrderFilled.fee in a tx == sum of FeeCharged in that tx, Trading.sol).
  In V1 the fee is charged in the asset the order's maker receives (shares when buying, collateral when selling).
- Collection is incremental: windows are anchored in fetch_log (range_unit 'block'), walked newest-first in
  chunks, resumed after interruption, and refreshed from the newest covered block minus an overlap.
"""

from __future__ import annotations

import json
from typing import Iterator

import pandas as pd

from pmresearch.config import Config
from pmresearch.http import ApiClient, HttpError
from pmresearch.log import get_logger, log_event

log = get_logger("chain")

# ------------------------------------------------------------------------------ keccak256 (pure python)
_MASK = (1 << 64) - 1


def _round_constants() -> list[int]:
    rcs, lfsr = [], 1
    for _ in range(24):
        rc = 0
        for j in range(7):
            if lfsr & 1:
                rc |= 1 << ((1 << j) - 1)
            lfsr = ((lfsr << 1) ^ 0x71) & 0xFF if lfsr & 0x80 else lfsr << 1
        rcs.append(rc)
    return rcs


def _rotations() -> list[list[int]]:
    rot = [[0] * 5 for _ in range(5)]
    x, y = 1, 0
    for t in range(24):
        rot[x][y] = ((t + 1) * (t + 2) // 2) % 64
        x, y = y, (2 * x + 3 * y) % 5
    return rot


_RC, _ROT = _round_constants(), _rotations()


def _rol(v: int, n: int) -> int:
    n %= 64
    return ((v << n) | (v >> (64 - n))) & _MASK if n else v


def _keccak_f(a: list[list[int]]) -> list[list[int]]:
    for rc in _RC:
        c = [a[x][0] ^ a[x][1] ^ a[x][2] ^ a[x][3] ^ a[x][4] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rol(c[(x + 1) % 5], 1) for x in range(5)]
        a = [[a[x][y] ^ d[x] for y in range(5)] for x in range(5)]
        b = [[0] * 5 for _ in range(5)]
        for x in range(5):
            for y in range(5):
                b[y][(2 * x + 3 * y) % 5] = _rol(a[x][y], _ROT[x][y])
        a = [[b[x][y] ^ ((~b[(x + 1) % 5][y] & _MASK) & b[(x + 2) % 5][y]) for y in range(5)] for x in range(5)]
        a[0][0] ^= rc
    return a


def keccak256(data: bytes) -> bytes:
    rate = 136
    msg = bytearray(data) + b"\x01"
    while len(msg) % rate:
        msg += b"\x00"
    msg[-1] |= 0x80
    a = [[0] * 5 for _ in range(5)]
    for off in range(0, len(msg), rate):
        block = msg[off:off + rate]
        for i in range(rate // 8):
            x, y = i % 5, i // 5
            a[x][y] ^= int.from_bytes(block[8 * i:8 * i + 8], "little")
        a = _keccak_f(a)
    out = b"".join(a[i % 5][i // 5].to_bytes(8, "little") for i in range(rate // 8))
    return out[:32]


def event_topic(signature: str) -> str:
    return "0x" + keccak256(signature.encode()).hex()


# ------------------------------------------------------------------------------ ABI helpers
def _words(data_hex: str) -> list[int]:
    h = data_hex[2:] if data_hex.startswith("0x") else data_hex
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def _addr(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def _uint_array(words: list[int], offset_bytes: int) -> list[int]:
    i = offset_bytes // 32
    n = words[i]
    return words[i + 1:i + 1 + n]


TRANSFER_EVENTS = {"pusd_transfer", "erc20_transfer", "usdc_e_transfer"}


def decode_log(log_obj: dict, topic_map: dict[str, str], collateral_scale: float = 1e6,
               token_scale: float = 1e6, exchanges: set[str] | None = None) -> dict:
    """Decode a raw log dict from eth_getLogs into a flat record. Unknown topics -> {'event_name': 'unknown'}."""
    topics = log_obj.get("topics") or []
    t0 = topics[0].lower() if topics else ""
    name = topic_map.get(t0, "unknown")
    w = _words(log_obj.get("data", "0x"))
    out: dict = {"event_name": name}
    if name == "order_filled_v1" and len(w) >= 5:
        maker_asset, taker_asset, maker_amt, taker_amt, fee = w[:5]
        maker_buys = maker_asset == 0  # asset id 0 = collateral
        token = taker_asset if maker_buys else maker_asset
        usdc = maker_amt if maker_buys else taker_amt
        shares = taker_amt if maker_buys else maker_amt
        out.update(order_hash=topics[1], maker=_addr(topics[2]), taker=_addr(topics[3]), token_id=str(token),
                   maker_side="BUY" if maker_buys else "SELL", usdc=usdc / collateral_scale,
                   shares=shares / token_scale, price=(usdc / shares) if shares else None, fee_raw=fee)
        # V1: fee is taken in the asset the order's maker RECEIVES (takerAssetId): shares when buying
        out["fee_in"] = "shares" if maker_buys else "collateral"
        out["fee_usdc"] = (fee / collateral_scale) if not maker_buys else None
        out["fee_shares"] = (fee / token_scale) if maker_buys else None
    elif name == "order_filled_v2" and len(w) >= 7:
        side, token, maker_amt, taker_amt, fee, builder, metadata = w[:7]
        buy = side == 0  # Structs.sol: enum Side { BUY, SELL }
        usdc = maker_amt if buy else taker_amt
        shares = taker_amt if buy else maker_amt
        out.update(order_hash=topics[1], maker=_addr(topics[2]), taker=_addr(topics[3]), token_id=str(token),
                   maker_side="BUY" if buy else "SELL", usdc=usdc / collateral_scale, shares=shares / token_scale,
                   price=(usdc / shares) if shares else None, fee_raw=fee, builder=hex(builder))
        out["fee_usdc"] = fee / collateral_scale    # V2 fees are always collateral (pUSD), charged to `maker`
    elif name == "orders_matched_v2" and len(w) >= 4:
        side, token, maker_amt, taker_amt = w[:4]
        buy = side == 0
        out.update(taker_order_hash=topics[1], taker_order_maker=_addr(topics[2]), token_id=str(token),
                   taker_side="BUY" if buy else "SELL",
                   usdc=(maker_amt if buy else taker_amt) / collateral_scale,
                   shares=(taker_amt if buy else maker_amt) / token_scale)
    elif name == "orders_matched_v1" and len(w) >= 4:
        maker_asset, taker_asset, maker_amt, taker_amt = w[:4]
        buy = maker_asset == 0
        out.update(taker_order_hash=topics[1], taker_order_maker=_addr(topics[2]),
                   token_id=str(taker_asset if buy else maker_asset), taker_side="BUY" if buy else "SELL",
                   usdc=(maker_amt if buy else taker_amt) / collateral_scale,
                   shares=(taker_amt if buy else maker_amt) / token_scale)
    elif name == "fee_charged_v2" and len(w) >= 1:
        out.update(receiver=_addr(topics[1]), fee_usdc=w[0] / collateral_scale)
    elif name == "fee_charged_v1" and len(w) >= 2:
        token, amount = w[:2]
        out.update(receiver=_addr(topics[1]), token_id=str(token), fee_raw=amount,
                   fee_in="collateral" if token == 0 else "shares")
    elif name == "transfer_single" and len(w) >= 2:
        out.update(operator=_addr(topics[1]), from_=_addr(topics[2]), to=_addr(topics[3]), token_id=str(w[0]),
                   value=w[1] / token_scale)
    elif name == "transfer_batch" and len(w) >= 2:
        ids, vals = _uint_array(w, w[0]), _uint_array(w, w[1])
        out.update(operator=_addr(topics[1]), from_=_addr(topics[2]), to=_addr(topics[3]),
                   token_ids=[str(i) for i in ids], values=[v / token_scale for v in vals])
    elif name in ("position_split", "positions_merge") and len(w) >= 3 and len(topics) >= 4:
        out.update(stakeholder=_addr(topics[1]), collateral_token=_addr(f"{w[0]:064x}"),
                   parent_collection_id=topics[2], condition_id=topics[3],
                   partition=_uint_array(w, w[1]), amount=w[2] / collateral_scale)
    elif name == "payout_redemption" and len(w) >= 3 and len(topics) >= 4:
        out.update(redeemer=_addr(topics[1]), collateral_token=_addr(topics[2]), parent_collection_id=topics[3],
                   condition_id="0x" + f"{w[0]:064x}", index_sets=_uint_array(w, w[1]), payout=w[2] / collateral_scale)
    elif name == "fee_refunded_v1" and len(w) >= 2 and len(topics) >= 4:
        # exchange-fee-module: refund of the part of an order's fee above the operator's intent (id 0 = collateral)
        out.update(order_hash=topics[1], to=_addr(topics[2]), fee_charged_raw=int(topics[3], 16), token_id=str(w[0]),
                   refund_raw=w[1], refund_in="collateral" if w[0] == 0 else "shares")
    elif name in ("negrisk_position_split", "negrisk_positions_merge") and len(w) >= 1 and len(topics) >= 3:
        out.update(stakeholder=_addr(topics[1]), condition_id=topics[2], amount=w[0] / collateral_scale)
    elif name == "negrisk_positions_converted" and len(w) >= 1 and len(topics) >= 4:
        out.update(stakeholder=_addr(topics[1]), market_id=topics[2], index_set=int(topics[3], 16),
                   amount=w[0] / collateral_scale)
    elif name == "negrisk_payout_redemption" and len(w) >= 2 and len(topics) >= 3:
        out.update(redeemer=_addr(topics[1]), condition_id=topics[2], payout=w[1] / collateral_scale)
    elif name in TRANSFER_EVENTS and len(w) >= 1 and len(topics) >= 3:
        out.update(from_=_addr(topics[1]), to=_addr(topics[2]), value=w[0] / collateral_scale)
    if exchanges and out.get("taker") in exchanges:
        out["taker_is_exchange"] = True  # V1: the taker order's own fill names the exchange as taker
    return out


# ------------------------------------------------------------------------------ collector
class ChainCollector:
    def __init__(self, cfg: Config, client: ApiClient, storage=None, rpc_url: str | None = None):
        self.cfg, self.client, self.storage = cfg, client, storage
        self.rpc_url = rpc_url or cfg.env(cfg.get("chain.rpc_url_env", "POLYGON_RPC_URL"))
        self.allowed = set(cfg.get("chain.allowed_methods", []))
        self.contracts = {k: v for k, v in (cfg.get("chain.contracts") or {}).items()}
        self.events = cfg.get("chain.events") or {}
        self.topic_map = {event_topic(e["signature"]).lower(): name for name, e in self.events.items()}
        self._id = 0

    def rpc(self, method: str, params: list):
        if method not in self.allowed:
            raise PermissionError(f"JSON-RPC method {method} is not in the read-only allow-list")
        if not self.rpc_url:
            raise RuntimeError("POLYGON_RPC_URL is not set (see .env.example)")
        self._id += 1
        res = self.client.request("POST", self.rpc_url, json_body={"jsonrpc": "2.0", "id": self._id,
                                                                   "method": method, "params": params},
                                  rate_group="rpc", source="rpc", endpoint=method, archive=(method == "eth_getLogs"))
        body = res.payload or {}
        if "error" in body:
            raise HttpError(f"rpc error: {body['error']}", url=self.rpc_url, body=json.dumps(body["error"])[:300])
        return body.get("result")

    def block_number(self) -> int:
        return int(self.rpc("eth_blockNumber", []), 16)

    def addresses_for(self, event_name: str) -> list[str]:
        names = self.events[event_name].get("contracts", [])
        out = []
        for n in names:
            c = self.contracts.get(n)
            if c:
                if not c.get("verified", False):
                    log_event(log, "using UNVERIFIED contract address", contract=n, address=c["address"])
                out.append(c["address"])
        return out

    def iter_logs(self, event_name: str, from_block: int, to_block: int, extra_topics: list | None = None) -> Iterator[dict]:
        """Adaptive chunking: halve the range on 'too many results' style errors, grow it when sparse."""
        c = self.cfg.get("chain", {})
        chunk = int(c.get("initial_chunk_blocks", 2000))
        lo_lim, hi_lim = int(c.get("min_chunk_blocks", 10)), int(c.get("max_chunk_blocks", 20000))
        grow, target = float(c.get("grow_factor", 1.5)), int(c.get("target_logs_per_chunk", 5000))
        topic0 = event_topic(self.events[event_name]["signature"])
        addresses = self.addresses_for(event_name)
        start = from_block
        while start <= to_block:
            end = min(to_block, start + chunk - 1)
            flt = {"fromBlock": hex(start), "toBlock": hex(end), "address": addresses,
                   "topics": [topic0] + (extra_topics or [])}
            try:
                logs = self.rpc("eth_getLogs", [flt]) or []
            except HttpError as exc:
                msg = (str(exc) + exc.body).lower()
                if chunk > lo_lim and any(k in msg for k in ("too many", "limit", "range", "exceed", "timeout", "10000")):
                    chunk = max(lo_lim, chunk // 2)
                    log_event(log, "shrinking chunk", event=event_name, chunk=chunk)
                    continue
                raise
            for lg in logs:
                yield lg
            if len(logs) < target / 4:
                chunk = min(hi_lim, int(chunk * grow))
            elif len(logs) > target:
                chunk = max(lo_lim, chunk // 2)
            start = end + 1

    def _rows(self, logs: list[dict], block_ts: dict[int, int] | None = None) -> pd.DataFrame:
        dec = self.cfg.get("chain.decimals", {}) or {}
        exchanges = {str(v["address"]).lower() for k, v in self.contracts.items() if "exchange" in k and v.get("address")}
        rows = []
        for lg in logs:
            d = decode_log(lg, self.topic_map, 10 ** dec.get("collateral", 6), 10 ** dec.get("ctf_token", 6), exchanges)
            bn = int(lg["blockNumber"], 16)
            ts = lg.get("blockTimestamp")
            ts = int(ts, 16) if isinstance(ts, str) and ts.startswith("0x") else (to_int_or_none(ts) or
                                                                                 (block_ts or {}).get(bn))
            rows.append({"block_number": bn, "tx_hash": lg["transactionHash"],
                         "log_index": int(lg["logIndex"], 16), "address": lg["address"].lower(),
                         "event_name": d.pop("event_name"), "topic0": lg["topics"][0],
                         "decoded_json": json.dumps(d, default=str), "source": "rpc",
                         "fetched_at_utc": pd.Timestamp.now(tz="UTC").tz_localize(None), "block_ts_unix": ts})
        return pd.DataFrame(rows)

    def collect(self, event_name: str, from_block: int, to_block: int, extra_topics: list | None = None) -> pd.DataFrame:
        """One-shot collection of [from_block, to_block] (no checkpointing). See collect_window for resumable runs."""
        df = self._rows(list(self.iter_logs(event_name, from_block, to_block, extra_topics)))
        if self.storage is not None and not df.empty:
            self.storage.ingest("chain_logs", df, "rpc")
        return df

    # ------------------------------------------------------------------ incremental windows
    def wallet_topic_filters(self, event_name: str, wallet: str | None) -> list[list | None]:
        """eth_getLogs topic filters (after topic0) that select logs where `wallet` sits in an indexed address slot.
        Positions come from config chain.events.<name>.wallet_topics (1-based topic index). None = no wallet filter."""
        if not wallet:
            return [None]
        pos = self.events[event_name].get("wallet_topics") or []
        pad = "0x" + "0" * 24 + wallet.lower().removeprefix("0x")
        out = []
        for p_ in pos:
            f = [None] * (int(p_) - 1) + [pad]
            out.append(f)
        return out

    def block_timestamps(self, blocks: set[int]) -> dict[int, int]:
        out = {}
        for b in sorted(blocks):
            blk = self.rpc("eth_getBlockByNumber", [hex(b), False]) or {}
            if blk.get("timestamp"):
                out[b] = int(blk["timestamp"], 16)
        return out

    def resolve_from_block(self, spec: str | int | None, head: int) -> int:
        """'123456' -> block; '7d' / '12h' -> head minus an ESTIMATED block count (chain.blocks_per_day, an
        approximation recorded in the run row); None -> head - chain.default_lookback_blocks."""
        if spec is None or spec == "":
            return max(0, head - int(self.cfg.get("chain.default_lookback_blocks", 43200)))
        s = str(spec).strip()
        if s.isdigit():
            return int(s)
        if s.startswith("-") and s[1:].isdigit():
            return max(0, head - int(s[1:]))
        from pmresearch.incremental import resolve_since
        secs = 1_000_000 - resolve_since(s, 1_000_000)
        bpd = float(self.cfg.get("chain.blocks_per_day", 43200))
        return max(0, head - int(secs / 86400 * bpd))

    def collect_window(self, event_name: str, *, since: str | int | None = None, to_block: int | None = None,
                       wallet: str | None = None, mode: str = "resume", max_chunks: int | None = None,
                       with_timestamps: bool = False) -> dict:
        """Resumable, newest-first collection of one event. The resolved absolute block window is stored in
        fetch_log on the first run (row_kind='run', range_unit='block') and reused on resume; `refresh` adds a run
        from the newest covered block minus chain.overlap_blocks up to the head."""
        from pmresearch.incremental import make_job_key
        if event_name not in self.events:
            raise KeyError(f"unknown chain event {event_name!r}; configured: {sorted(self.events)}")
        filters = self.wallet_topic_filters(event_name, wallet)
        if wallet and not filters:
            log_event(log, "event has no indexed wallet slot; skipped for wallet filter", event=event_name)
            return {"event": event_name, "rows": 0, "runs": [], "skipped": "no wallet topic"}
        flog = self.client.fetch_log
        head = to_block if to_block is not None else self.block_number() - int(self.cfg.get("chain.confirmations", 5))
        job = make_job_key("rpc", f"eth_getLogs:{event_name}", {"wallet": wallet.lower() if wallet else None}, since)
        overlap = int(self.cfg.get("chain.overlap_blocks", 200))
        stored = [] if mode == "force" else flog.runs(job)
        todo = []
        if not stored:
            ws = self.resolve_from_block(since, head)
            todo.append({"window_start": ws, "window_end": head, "covered_from": None, "covered_to": None,
                         "kind": "base"})
        else:
            if mode == "refresh":
                tops = [int(r["covered_to"]) for r in stored if r.get("covered_to") is not None]
                top = max(tops) if tops else max(int(r["window_start"]) for r in stored)
                ws = max(0, top - overlap)
                if head > ws:
                    todo.append({"window_start": ws, "window_end": head, "covered_from": None, "covered_to": None,
                                 "kind": "incremental"})
            for r in sorted(stored, key=lambda r: -int(r["window_end"])):
                if r["status"] != "run_complete":
                    todo.append({"window_start": int(r["window_start"]), "window_end": int(r["window_end"]),
                                 "covered_from": _opt_int(r.get("covered_from")),
                                 "covered_to": _opt_int(r.get("covered_to")),
                                 "kind": json.loads(r.get("params_json") or "{}").get("kind", "base")})
        summary = {"event": event_name, "job_key": job, "rows": 0, "runs": [], "head": head,
                   "skipped": "already complete" if (stored and not todo) else None}
        budget = [max_chunks]
        for run in todo:
            if budget[0] is not None and budget[0] <= 0:
                break
            summary["rows"] += self._run_window(event_name, job, run, filters, budget, with_timestamps)
            summary["runs"].append(run)
        return summary

    def _record_run(self, event_name: str, job: str, run: dict, status: str, rows: int, chunks: int,
                    error: str | None = None) -> None:
        from pmresearch.http import params_hash
        rid = params_hash("run:" + job, {"window_start": run["window_start"], "window_end": run["window_end"]})
        self.client.fetch_log.record(
            source="rpc", endpoint=f"eth_getLogs:{event_name}", params_hash=rid,
            params_json=json.dumps({"job_key": job, "kind": run["kind"], "window_start": run["window_start"],
                                    "window_end": run["window_end"]}, sort_keys=True),
            page=chunks, cursor="", rows=rows, status=status, error=error, row_kind="run", job_key=job,
            window_start=run["window_start"], window_end=run["window_end"], covered_from=run["covered_from"],
            covered_to=run["covered_to"], truncated=status != "run_complete", range_unit="block")

    def _run_window(self, event_name: str, job: str, run: dict, filters: list, budget: list,
                    with_timestamps: bool) -> int:
        c = self.cfg.get("chain", {})
        chunk = int(c.get("initial_chunk_blocks", 2000))
        lo_lim, hi_lim = int(c.get("min_chunk_blocks", 10)), int(c.get("max_chunk_blocks", 20000))
        grow, target = float(c.get("grow_factor", 1.5)), int(c.get("target_logs_per_chunk", 5000))
        topic0 = event_topic(self.events[event_name]["signature"])
        addresses = self.addresses_for(event_name)
        ws, we = run["window_start"], run["window_end"]
        hi = (run["covered_from"] - 1) if run["covered_from"] is not None else we
        if run["covered_from"] is None:
            self._record_run(event_name, job, run, "run_start", 0, 0)    # anchor the absolute window first
        rows = chunks = 0
        try:
            while hi >= ws:
                if budget[0] is not None and budget[0] <= 0:
                    break
                lo = max(ws, hi - chunk + 1)
                logs: list[dict] = []
                try:
                    for f in filters:
                        flt = {"fromBlock": hex(lo), "toBlock": hex(hi), "address": addresses,
                               "topics": [topic0] + (f or [])}
                        logs.extend(self.rpc("eth_getLogs", [flt]) or [])
                except HttpError as exc:
                    msg = (str(exc) + exc.body).lower()
                    if chunk > lo_lim and any(k in msg for k in ("too many", "limit", "range", "exceed", "timeout",
                                                                 "10000")):
                        chunk = max(lo_lim, chunk // 2)
                        log_event(log, "shrinking chunk", event=event_name, chunk=chunk)
                        continue
                    raise
                ts = None
                if with_timestamps and logs and not any("blockTimestamp" in lg for lg in logs):
                    ts = self.block_timestamps({int(lg["blockNumber"], 16) for lg in logs})
                df = self._rows(logs, ts)
                if self.storage is not None and not df.empty:
                    self.storage.ingest("chain_logs", df, "rpc")
                rows += len(df)
                chunks += 1
                if budget[0] is not None:
                    budget[0] -= 1
                run["covered_to"] = we if run["covered_to"] is None else max(run["covered_to"], hi)
                run["covered_from"] = lo
                self._record_run(event_name, job, run, "run_start", rows, chunks)   # checkpoint after every chunk
                if len(logs) < target / 4:
                    chunk = min(hi_lim, int(chunk * grow))
                elif len(logs) > target:
                    chunk = max(lo_lim, chunk // 2)
                hi = lo - 1
        except Exception as exc:
            self._record_run(event_name, job, run, "run_error", rows, chunks, f"{type(exc).__name__}: {str(exc)[:200]}")
            raise
        done = hi < ws
        self._record_run(event_name, job, run, "run_complete" if done else "run_capped", rows, chunks)
        log_event(log, "chain window", event=event_name, status="complete" if done else "capped", rows=rows,
                  chunks=chunks, window=[ws, we], covered=[run["covered_from"], run["covered_to"]])
        return rows


def _opt_int(v):
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None


def to_int_or_none(v):
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
