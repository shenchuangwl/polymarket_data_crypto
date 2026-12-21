"""Shared helpers for the wallet_chain_*.py scripts (wallet research, on-chain check). Read-only.

- reader(): ChainReader on POLYGON_RPC_URL with its own JSON-RPC rate (the provider decides what is allowed; Alchemy's
  free plan accepted ~15 requests/s here), plus the light ApiClient for the public Data API.
- data_rows(): cursor-paginated /v2/activity or /v2/trades for one wallet and time range, with a page cap and the
  covered time range, so a truncated fetch is never mistaken for a complete one.
"""
from __future__ import annotations

import argparse
import csv
import threading
from pathlib import Path

from pmresearch.chain_receipts import ChainReader
from pmresearch.cli import Ctx
from pmresearch.http import TokenBucket

WALLETS_CSV = Path("docs/wallet_research/chain_wallets.csv")
OUT = Path("reports/generated/wallet_research/chain")
DATA = "https://data-api.polymarket.com"


def load_wallets(path: str | Path = WALLETS_CSV, only: list[str] | None = None) -> list[dict]:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if only:
        keep = {w.lower() for w in only}
        rows = [r for r in rows if r["wallet"].lower() in keep or r["name"] in only]
    return rows


def reader(rpc_rate: float = 12.0, data_rate: float | None = None, cache_dir: str | Path | None = None):
    ctx = Ctx(argparse.Namespace(config=None, log_level="WARNING", no_progress=True))
    client = ctx.light_client()
    client.limiters._buckets["rpc"] = TokenBucket(rpc_rate, max(1.0, rpc_rate))
    if data_rate:
        for g in ("data_activity", "data_trades"):
            client.limiters._buckets[g] = TokenBucket(data_rate, max(1.0, data_rate))
    if client.archive is not None:          # the hourly archive file is shared between threads: serialise writes
        lock, write = threading.Lock(), client.archive.write

        def locked_write(*args, **kw):
            with lock:
                return write(*args, **kw)
        client.archive.write = locked_write
    cr = ChainReader(ctx.cfg, client, cache_dir=cache_dir)
    if not cr.rpc_url:
        raise SystemExit("POLYGON_RPC_URL is not set: these scripts need a Polygon JSON-RPC endpoint")
    return ctx, client, cr


def data_rows(client, path: str, params: dict, max_pages: int, rate_group: str) -> tuple[list[dict], bool]:
    """All rows of a cursor-paginated Data API v2 list, newest first, up to max_pages pages of 1000.
    Returns (rows, truncated)."""
    rows, cursor = [], None
    if path == "/v2/activity" and "start" not in params:
        # measured 2026-12-21: without `start` (or with start=0) the endpoint silently leaves out rows older than
        # about 2023-12-23; start=1 returns them (completion: 509 vs 513 REWARD rows, 4,223 vs 4,250 REDEEM rows)
        params = {**params, "start": 1}
    for _ in range(max_pages):
        p = dict(params, limit=1000)
        if cursor:
            p["cursor"] = cursor
        res = client.request("GET", DATA + path, params=p, rate_group=rate_group, source="data", endpoint=path)
        body = res.payload if isinstance(res.payload, dict) else {}
        rows.extend(body.get("data") or [])
        pg = body.get("pagination") or {}
        cursor = pg.get("next_cursor")
        if not pg.get("has_more") or not cursor:
            return rows, False
    return rows, True


def fill_key(r: dict) -> tuple[str, str, str]:
    return (str(r.get("transaction_hash") or "").lower(), str(r.get("token_id") or ""), str(r.get("side") or "").upper())
