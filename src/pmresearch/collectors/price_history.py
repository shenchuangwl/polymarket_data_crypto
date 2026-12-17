"""Incremental token price history from the Data API (v2 prices-history) or the CLOB (/prices-history).

Append-type: each run continues from the newest stored point of (token, source) minus incremental.overlap_seconds
(duplicates are ignored by the price_history key token_id, ts_unix, source) up to now, in slices of at most
incremental.price_history_slice_days days (the Data API rejects windows over 15 days: py-sdk
`_internal/actions/data.py`). Slices run oldest -> newest so that an interrupted run resumes from the newest stored
point without leaving holes. `force` ignores stored points and refetches the whole --since window.
"""

from __future__ import annotations

import time

import pandas as pd

from pmresearch.config import Config
from pmresearch.http import ApiClient
from pmresearch.incremental import resolve_since
from pmresearch.log import get_logger, log_event

log = get_logger("price_history")

SOURCES = ("data", "clob")


def history_slices(start: int, end: int, slice_days: float) -> list[tuple[int, int]]:
    size = max(1, int(slice_days * 86400))
    out, s = [], int(start)
    while s < end:
        e = min(int(end), s + size)
        out.append((s, e))
        s = e
    return out


def fetch_price_history(cfg: Config, client: ApiClient, storage, token_id: str, source: str = "data",
                        since: str | int | None = "30d", mode: str = "resume", now: int | None = None,
                        fidelity: int | None = None) -> dict:
    if source not in SOURCES:
        raise ValueError(f"source must be one of {SOURCES}")
    now = int(now or time.time())
    start = resolve_since(since, now)
    if start == 0:          # 'all' is not meaningful for a 15-day-window endpoint: fall back to 30 days
        start = now - 30 * 86400
    if source == "data":
        from pmresearch.collectors.data_api import DataApiCollector
        col = DataApiCollector(cfg, client, storage)
        src_tag = col.source
    else:
        from pmresearch.collectors.clob import ClobCollector
        col = ClobCollector(cfg, client, storage)
        src_tag = "clob"
    resumed_from = None
    if mode != "force" and storage is not None:
        from pmresearch.storage import max_value
        top = max_value(storage, "price_history", "ts_unix", "token_id = ? AND source = ?", [str(token_id), src_tag])
        if top is not None:
            resumed_from = int(top)
            start = max(start, int(top) - int(cfg.get("incremental.overlap_seconds", 3600)))
    slices = history_slices(start, now, float(cfg.get("incremental.price_history_slice_days", 15) or 15))
    rows = 0
    for s, e in slices:
        if source == "data":
            df = col.prices_history(str(token_id), start=s, end=e, force=True)
        else:
            df = col.prices_history(str(token_id), start_ts=s, end_ts=e, fidelity=fidelity)
        rows += 0 if df is None else len(df)
    out = {"token_id": str(token_id), "source": src_tag, "window_start": start, "window_end": now,
           "slices": len(slices), "rows": rows, "resumed_from": resumed_from}
    log_event(log, "price history fetched", **out)
    return out


def recent_crypto_markets(storage, n: int, now: pd.Timestamp | None = None, updown_only: bool = True,
                          lookback_hours: float = 48, horizon_hours: float = 48) -> pd.DataFrame:
    """The n crypto markets with the latest end date inside [now - lookback, now + horizon] that have started,
    newest end date first (condition_id, token_ids). updown_only keeps up/down markets only; the window keeps out
    long-dated markets and stale listings that never traded."""
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now)
    if now.tzinfo is not None:
        now = now.tz_convert("UTC").tz_localize(None)
    lo = now - pd.Timedelta(hours=float(lookback_hours))
    hi = now + pd.Timedelta(hours=float(horizon_hours))
    q = ("SELECT condition_id, token_ids FROM markets WHERE COALESCE(is_crypto, FALSE) "
         + ("AND COALESCE(is_updown, FALSE) " if updown_only else "")
         + "AND (start_date IS NULL OR start_date <= ?) AND end_date BETWEEN ? AND ? "
         "ORDER BY end_date DESC LIMIT ?")
    return storage.df(q, [now.to_pydatetime(), lo.to_pydatetime(), hi.to_pydatetime(), int(n)])


def recent_market_tokens(storage, n: int, now: pd.Timestamp | None = None, updown_only: bool = True,
                         lookback_hours: float = 48, horizon_hours: float = 48) -> list[str]:
    """Token ids of recent_crypto_markets (both outcomes of each market)."""
    import json
    out: list[str] = []
    df = recent_crypto_markets(storage, n, now, updown_only, lookback_hours, horizon_hours)
    for t in df["token_ids"]:
        out += [str(x) for x in (json.loads(t) if t else [])]
    return out
