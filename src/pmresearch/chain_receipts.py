"""Per-transaction chain evidence for wallet research (read-only JSON-RPC, no keys in code, no signing).

Why receipts and not eth_getLogs: free RPC plans cap eth_getLogs at a few blocks per call (Alchemy free: 10 blocks),
so scanning a wallet's history by block range is not practical. The Data API gives each fill's transaction hash, and
one eth_getTransactionReceipt returns every log of that transaction.

What a receipt settles (measured, not inferred). Event semantics are those of the exchange source code:
  Polymarket/ctf-exchange @ed5c7708b7be3aa98bf5f0c6602b57cc498e2ef4 src/exchange/mixins/Trading.sol (V1)
    _fillMakerOrder: OrderFilled(makerOrderHash, makerOrder.maker, takerOrder.maker, ...)
    _matchOrders:    OrderFilled(takerOrderHash, takerOrder.maker, address(this), ...) + OrdersMatched(...)
    _fillOrder:      OrderFilled(orderHash, order.maker, msg.sender, ...)   (an operator fills one order directly)
  Polymarket/ctf-exchange-v2 @ccc0596074f4dfd62c944fbca4de252893b82b4b src/exchange/mixins/Trading.sol + Events.sol (V2)
    maker orders (all match types): OrderFilled(makerOrderHash, makerOrder.maker, takerOrder.maker, ...)
    taker order: _emitTakerFilledEvents -> OrderFilled(takerOrderHash, takerOrder.maker, address(this), ...)
                 + OrdersMatched(takerOrderHash, takerOrder.maker, ...)
So an OrderFilled whose `maker` is the wallet is one of the wallet's own orders. Its `taker` is the contract that
emitted the event (address(this)) when that order was the taker order of the match (role 'taker'); otherwise the
order rested on the book and was filled by the order of `taker` (role 'maker'). The rule needs no list of exchange
addresses, so it also holds for exchange_v3 (py-sdk environments.py), which emits the V2 topics; a fill on a
contract that is not in chain.contracts is flagged known_exchange=False. A maker order is filled at its own limit price, so a maker fill's price
is the order's limit price. `fee` is the fee charged to that order (V2: collateral; V1: the asset the order receives).
In V1 the operator is the FeeModule (Polymarket/exchange-fee-module @1a3c31c): orders are signed with a fee rate
(1000 bps on fee-enabled markets in 2026) and the module refunds, in the same transaction, whatever exceeds the fee it
intended (FeeRefunded(orderHash, to, id, refund, feeCharged)); fee_net_* = fee - refund is what the order paid.

Also here: collateral transfer history (alchemy_getAssetTransfers, an Alchemy read method, used only when the
endpoint supports it) and wallet ownership read with two view selectors (Safe getOwners(), owner()).
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Iterator

from pmresearch.collectors.chain import ChainCollector, decode_log
from pmresearch.config import Config
from pmresearch.http import ApiClient, HttpError

ORDER_FILLED = ("order_filled_v1", "order_filled_v2")
ORDERS_MATCHED = ("orders_matched_v1", "orders_matched_v2")
EXCHANGE_KEYS = ("ctf_exchange_v2", "negrisk_exchange_v2", "exchange_v3", "ctf_exchange_v1", "negrisk_exchange_v1")
# Only these view functions are ever sent with eth_call (read-only; selectors = first 4 bytes of keccak256(sig)).
VIEW_SELECTORS = {"getOwners()": "0xa0e67e2b", "owner()": "0x8da5cb5b"}
COLLATERAL_KEYS = ("usdc_e", "pusd", "usdc_native")


def exchange_addresses(cfg: Config) -> dict[str, str]:
    """lower-case address -> config key of the four exchange contracts (V1/V2, standard/neg-risk)."""
    cs = cfg.get("chain.contracts") or {}
    return {str(cs[k]["address"]).lower(): k for k in EXCHANGE_KEYS if k in cs}


def infra_addresses(cfg: Config) -> dict[str, str]:
    """Every configured Polymarket contract (exchanges, CTF, adapters, collateral, ramps, factories)."""
    return {str(v["address"]).lower(): k for k, v in (cfg.get("chain.contracts") or {}).items() if v.get("address")}


def collateral_addresses(cfg: Config) -> list[str]:
    cs = cfg.get("chain.contracts") or {}
    return [cs[k]["address"] for k in COLLATERAL_KEYS if k in cs]


class ChainReader(ChainCollector):
    """ChainCollector plus receipts (disk-cached), transfer history and ownership reads. Thread-safe cache."""

    def __init__(self, cfg: Config, client: ApiClient, cache_dir: str | Path | None = None,
                 rpc_url: str | None = None):
        super().__init__(cfg, client, storage=None, rpc_url=rpc_url)
        self.cache_dir = Path(cache_dir) if cache_dir else cfg.path_of("storage.root") / "chain_receipts"
        self.exchanges = exchange_addresses(cfg)
        self._sleep = client.sleep
        # each call is its own HTTP request, so a repeated JSON-RPC id across threads is harmless

    # ---------------------------------------------------------------- receipts
    def _path(self, tx: str) -> Path:
        tx = tx.lower()
        return self.cache_dir / tx[2:4] / f"{tx}.json.gz"

    def receipt(self, tx: str) -> dict | None:
        """eth_getTransactionReceipt, cached on disk (receipts of mined transactions never change)."""
        p = self._path(tx)
        if p.exists():
            with gzip.open(p, "rt", encoding="utf-8") as fh:
                return json.load(fh)
        r = self.rpc_patient("eth_getTransactionReceipt", [tx])
        if r is None:
            return None
        keep = {k: r.get(k) for k in ("transactionHash", "blockNumber", "blockHash", "status", "from", "to",
                                      "logs")}
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            json.dump(keep, fh)
        tmp.replace(p)
        return keep

    def rpc_patient(self, method: str, params: list, waits: tuple[float, ...] = (10, 30, 60, 120)):
        """rpc() that waits out a provider's throughput limit (HTTP 429 after the client's own retries)."""
        for w in (*waits, None):
            try:
                return self.rpc(method, params)
            except HttpError as exc:
                if exc.status_code != 429 or w is None:
                    raise
                self._sleep(w)

    def decoded_logs(self, receipt: dict) -> list[dict]:
        dec = self.cfg.get("chain.decimals", {}) or {}
        out = []
        for lg in receipt.get("logs") or []:
            d = decode_log(lg, self.topic_map, 10 ** dec.get("collateral", 6), 10 ** dec.get("ctf_token", 6),
                           set(self.exchanges))
            d["address"] = str(lg.get("address", "")).lower()
            d["log_index"] = int(lg["logIndex"], 16) if isinstance(lg.get("logIndex"), str) else lg.get("logIndex")
            out.append(d)
        return out

    def wallet_fills(self, tx: str, wallet: str) -> list[dict]:
        r = self.receipt(tx)
        if r is None:
            return []
        return wallet_fills_from_decoded(self.decoded_logs(r), wallet, self.exchanges, tx=r.get("transactionHash"),
                                         block=_int(r.get("blockNumber")))

    # ---------------------------------------------------------------- transfers (Alchemy Transfers API)
    def asset_transfers(self, *, from_address: str | None = None, to_address: str | None = None,
                        contracts: list[str] | None = None, category: tuple[str, ...] = ("erc20",),
                        order: str = "asc", max_pages: int | None = None,
                        from_block: int | None = None) -> Iterator[dict]:
        """alchemy_getAssetTransfers pages (1000 per page), from `from_block` (default genesis). Raises PermissionError
        if the method is not allowed."""
        params = {"fromBlock": hex(from_block or 0), "toBlock": "latest", "category": list(category), "withMetadata": True,
                  "excludeZeroValue": True, "maxCount": hex(1000), "order": order}
        if from_address:
            params["fromAddress"] = from_address
        if to_address:
            params["toAddress"] = to_address
        if contracts:
            params["contractAddresses"] = contracts
        pages = 0
        while True:
            res = self.rpc_patient("alchemy_getAssetTransfers", [params]) or {}
            for t in res.get("transfers") or []:
                yield t
            pages += 1
            key = res.get("pageKey")
            if not key or (max_pages is not None and pages >= max_pages):
                if key:
                    yield {"_truncated": True, "pageKey": key}
                return
            params = {**params, "pageKey": key}

    # ---------------------------------------------------------------- ownership
    def code_kind(self, address: str) -> str:
        code = (self.rpc_patient("eth_getCode", [address, "latest"]) or "0x").lower()
        return classify_code(code)

    def view(self, address: str, signature: str) -> str | None:
        sel = VIEW_SELECTORS[signature]          # KeyError for anything not in the read-only list
        try:
            return self.rpc("eth_call", [{"to": address, "data": sel}, "latest"])
        except HttpError:
            return None

    def owners(self, address: str) -> list[str]:
        """Safe getOwners() or owner(); [] when neither is readable (e.g. Polymarket proxy wallets, plain EOAs)."""
        r = self.view(address, "getOwners()")
        if r and len(r) > 2:
            w = _words(r)
            if len(w) >= 2:
                n = w[1]
                return ["0x" + f"{x:064x}"[-40:] for x in w[2:2 + n]]
        r = self.view(address, "owner()")
        if r and len(r) >= 66 and int(r, 16) != 0:
            return ["0x" + r[-40:].lower()]
        return []


def classify_code(code: str) -> str:
    """Rough wallet kind from runtime bytecode (patterns of well-known proxy contracts)."""
    code = code.lower()
    if code in ("0x", ""):
        return "eoa"
    if code.startswith("0xef0100") and len(code) == 48:
        return "eoa_7702"                       # EIP-7702 delegated EOA: 0xef0100 || delegate address
    if code.startswith("0x363d3d373d3d3d363d73"):
        return "eip1167_proxy:" + "0x" + code[22:62]
    if "a3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50" in code:
        return "erc1967_beacon_proxy"
    if "360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc" in code:
        return "erc1967_proxy"
    if code.startswith("0x6080604052600080546001600160a01b0316") or "a619486e" in code:
        return "gnosis_safe_proxy"
    return "contract"


def wallet_fills_from_decoded(logs: list[dict], wallet: str, exchanges: dict[str, str] | set[str],
                              tx: str | None = None, block: int | None = None) -> list[dict]:
    """One row per OrderFilled of an order whose maker is `wallet` (see the module doc for the semantics).
    counterparties: for a maker fill, the taker order's maker; for a taker fill, the makers of the orders it filled
    (OrderFilled events in the same transaction whose taker is the wallet)."""
    wallet = wallet.lower()
    exch = {a.lower() for a in exchanges}
    filled = [d for d in logs if d.get("event_name") in ORDER_FILLED]
    matched_makers = {d.get("taker_order_maker") for d in logs if d.get("event_name") in ORDERS_MATCHED}
    refunds: dict[str, int] = {}
    for d in logs:
        if d.get("event_name") == "fee_refunded_v1" and d.get("to") == wallet:
            refunds[d["order_hash"]] = refunds.get(d["order_hash"], 0) + int(d.get("refund_raw") or 0)
    used: set[str] = set()
    rows = []
    for d in filled:
        if d.get("maker") != wallet:
            continue
        taker = d.get("taker")
        emitter = d.get("address")
        if taker == emitter or taker in exch:
            role = "taker"
            legs = [e for e in filled if e.get("taker") == wallet and e is not d and e.get("address") == emitter]
            cps = sorted({e.get("maker") for e in legs})
            # each maker order it filled, in that maker's own amounts (no double counting across counterparties)
            cp_amounts = [{"cp": e.get("maker"), "usdc": e.get("usdc"), "shares": e.get("shares")} for e in legs]
            direct = False
        else:
            role = "maker"
            cps = [taker]
            cp_amounts = [{"cp": taker, "usdc": d.get("usdc"), "shares": d.get("shares")}]
            direct = taker not in matched_makers       # V1 fillOrder: no OrdersMatched names this taker
        oh = d.get("order_hash")
        ref = refunds.get(oh, 0) if oh not in used else 0      # one refund per order hash and transaction
        used.add(oh)
        fee_usdc, fee_shares = d.get("fee_usdc"), d.get("fee_shares")
        if d.get("event_name") == "order_filled_v1":
            in_shares = d.get("maker_side") == "BUY"
            fee_usdc = None if in_shares else (d.get("fee_raw") or 0) / 1e6
            fee_shares = (d.get("fee_raw") or 0) / 1e6 if in_shares else None
            ref_usdc, ref_shares = (None, ref / 1e6) if in_shares else (ref / 1e6, None)
        else:
            ref_usdc, ref_shares = (ref / 1e6 if ref else 0.0), None
        price = d.get("price") or 0.0
        fee_usd = (fee_usdc or 0.0) + (fee_shares or 0.0) * price
        ref_usd = (ref_usdc or 0.0) + (ref_shares or 0.0) * price
        rows.append({
            "tx_hash": tx, "block_number": block, "log_index": d.get("log_index"),
            "exchange": d.get("address"), "event": d.get("event_name"), "order_hash": d.get("order_hash"),
            "side": d.get("maker_side"), "token_id": d.get("token_id"), "usdc": d.get("usdc"),
            "shares": d.get("shares"), "price": d.get("price"), "fee_usdc": fee_usdc, "fee_shares": fee_shares,
            "fee_refund_usdc": ref_usdc, "fee_refund_shares": ref_shares,
            "fee_usd": fee_usd, "fee_refund_usd": ref_usd, "fee_net_usd": fee_usd - ref_usd,
            "role": role, "counterparties": cps, "counterparty_amounts": cp_amounts,
            "n_counterparties": len(cps), "self_match": wallet in cps, "direct_fill": direct,
            "known_exchange": emitter in exch,
        })
    return rows


def _words(h: str) -> list[int]:
    h = h[2:] if h.startswith("0x") else h
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def _int(x) -> int | None:
    if x is None:
        return None
    if isinstance(x, str):
        return int(x, 16) if x.startswith("0x") else int(x)
    return int(x)
