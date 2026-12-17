"""Public Polygon Blockscout REST API (base URL configurable; layout verified: false).

Used as a no-key cross-check for token transfers of a wallet (USDC/pUSD in/out, ERC-1155 movements),
e.g. to separate deposits/withdrawals/wallet-to-wallet transfers from trading flows.
"""

from __future__ import annotations

import pandas as pd

from pmresearch.collectors import naive_utc, to_float
from pmresearch.config import Config
from pmresearch.http import ApiClient


def normalize_transfer(item: dict, wallet: str) -> dict:
    tok = item.get("token") or {}
    total = item.get("total") or {}
    decimals = int(total.get("decimals") or tok.get("decimals") or 0)
    raw = to_float(total.get("value"))
    frm = ((item.get("from") or {}).get("hash") or "").lower()
    to = ((item.get("to") or {}).get("hash") or "").lower()
    return {
        "wallet": wallet.lower(), "tx_hash": item.get("transaction_hash") or item.get("tx_hash"),
        "log_index": item.get("log_index"), "ts": naive_utc(item.get("timestamp")),
        "token_address": (tok.get("address") or tok.get("address_hash") or "").lower(),
        "token_symbol": tok.get("symbol"), "token_type": tok.get("type"),
        "token_id": total.get("token_id"), "from_addr": frm, "to_addr": to,
        "direction": "in" if to == wallet.lower() else ("out" if frm == wallet.lower() else "other"),
        "amount": (raw / 10 ** decimals) if raw is not None else None, "source": "blockscout",
        "ts_unix": _unix(item.get("timestamp")),
        "fetched_at_utc": pd.Timestamp.now(tz="UTC").tz_localize(None),
    }


def _unix(v):
    t = naive_utc(v)
    return None if t is None else int((pd.Timestamp(t) - pd.Timestamp("1970-01-01")) // pd.Timedelta(seconds=1))


class BlockscoutCollector:
    def __init__(self, cfg: Config, client: ApiClient, storage=None):
        self.cfg, self.client, self.storage = cfg, client, storage

    def token_transfers(self, wallet: str, token_type: str | None = None, max_pages: int | None = 5,
                        mode: str = "resume") -> pd.DataFrame:
        """Newest-first pages (Blockscout order; every run starts at the newest page). Append-type: unless
        mode == 'force', paging stops (recorded as complete) once a page reaches transfers older than the newest
        stored one minus incremental.overlap_seconds. Rows are stored per page in wallet_transfers (key wallet,
        tx_hash, log_index, token_id), so the overlap is de-duplicated. A page cap on the first run leaves older
        history out (fetch_log status 'capped'); run once with --force and a larger --max-pages to backfill."""
        ep = self.cfg.endpoint("blockscout", "token_transfers")
        wallet = wallet.lower()
        stop_before = None
        if mode != "force" and self.storage is not None:
            from pmresearch.storage import max_value
            top = max_value(self.storage, "wallet_transfers", "ts_unix", "wallet = ?", [wallet])
            if top is not None:
                stop_before = int(top) - int(self.cfg.get("incremental.overlap_seconds", 3600))
        frames = []
        for page in self.client.paginate(ep, {"type": token_type}, max_pages=max_pages,
                                         path_vars={"address": wallet}, ts_field="timestamp",
                                         checkpoint={"_wallet": wallet}, stop_before=stop_before):
            df = pd.DataFrame([normalize_transfer(it, wallet) for it in page.items])
            if not df.empty:
                df["log_index"] = df["log_index"].fillna(-1)
                df["token_id"] = df["token_id"].fillna("").astype(str)
                frames.append(df)
                if self.storage is not None:
                    self.storage.ingest("wallet_transfers", df, "blockscout")
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
