"""Public CLOB market-channel websocket recorder (no auth).

Protocol (from Polymarket/py-sdk _internal/streams/clob/market_protocol.py + heartbeat.py):
- connect to wss://ws-subscriptions-clob.polymarket.com/ws/market
- send {"type": "market", "assets_ids": [...], "custom_feature_enabled": false}
- send text "PING" every 10 s, expect "PONG"; treat the stream as stale after 30 s without PONG
- events carry `event_type`: book | price_change | last_trade_price | tick_size_change | best_bid_ask |
  new_market | market_resolved. Book updates may carry `epoch` + `seq` (OrderBookSequence): a changed epoch
  or a skipped seq means missed updates -> we flag seq_gap and resubscribe for a fresh snapshot.
Every row gets a local receive timestamp (time.time_ns) so latency studies are possible.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pandas as pd

from pmresearch.collectors import to_float, to_int
from pmresearch.config import Config
from pmresearch.log import get_logger, log_event

log = get_logger("ws")


class SequenceTracker:
    """Per-asset (epoch, seq) continuity check. First message with a sequence initialises the asset."""

    def __init__(self):
        self.state: dict[str, tuple[str, int]] = {}
        self.gaps = 0

    def check(self, asset_id: str, epoch: str | None, seq: int | None, is_snapshot: bool = False) -> bool:
        if not asset_id or epoch is None or seq is None:
            return False
        prev = self.state.get(asset_id)
        self.state[asset_id] = (epoch, seq)
        if prev is None or is_snapshot:
            return False
        p_epoch, p_seq = prev
        # py-sdk OrderBookSequence: each level update advances the value by one within an epoch; both outcome
        # tokens share the counter and every level update carries the same value on each token's book, so
        # per asset we expect p_seq + 1. A different epoch or a skipped value = missed updates.
        # (seq == p_seq is treated as a duplicate delivery, not a gap.)
        gap = epoch != p_epoch or seq > p_seq + 1 or seq < p_seq
        if gap:
            self.gaps += 1
        return gap


def flatten_message(msg, recv_ns: int, tracker: SequenceTracker | None = None) -> list[dict]:
    """Turn one decoded websocket message (dict or list of dicts) into orderbook_snapshots rows."""
    items = msg if isinstance(msg, list) else [msg]
    rows: list[dict] = []
    recv_ts = pd.Timestamp(recv_ns, unit="ns")
    for ev in items:
        if not isinstance(ev, dict):
            continue
        et = ev.get("event_type") or ev.get("type")
        base = {"recv_ts_utc": recv_ts, "recv_ns": recv_ns, "exchange_ts_ms": to_int(ev.get("timestamp")),
                "event_type": et, "condition_id": ev.get("market"), "source": "clob_ws"}
        if et == "book":
            asset = str(ev.get("asset_id") or "")
            epoch, seq = ev.get("epoch"), to_int(ev.get("seq"))
            gap = tracker.check(asset, epoch, seq, is_snapshot=True) if tracker else False
            bids = [(to_float(l.get("price")), to_float(l.get("size"))) for l in ev.get("bids") or []]
            asks = [(to_float(l.get("price")), to_float(l.get("size"))) for l in ev.get("asks") or []]
            bids.sort(key=lambda x: -x[0])
            asks.sort(key=lambda x: x[0])
            rows.append({**base, "asset_id": asset, "best_bid": bids[0][0] if bids else None,
                         "best_ask": asks[0][0] if asks else None, "bids_json": json.dumps(bids),
                         "asks_json": json.dumps(asks), "epoch": epoch, "seq": seq, "seq_gap": gap})
        elif et == "price_change":
            for ch in ev.get("price_changes") or [ev]:
                asset = str(ch.get("asset_id") or ev.get("asset_id") or "")
                epoch = ch.get("epoch", ev.get("epoch"))
                seq = to_int(ch.get("seq", ev.get("seq")))
                gap = tracker.check(asset, epoch, seq) if tracker else False
                rows.append({**base, "asset_id": asset, "side": ch.get("side"), "price": to_float(ch.get("price")),
                             "size": to_float(ch.get("size")), "best_bid": to_float(ch.get("best_bid")),
                             "best_ask": to_float(ch.get("best_ask")), "epoch": epoch, "seq": seq, "seq_gap": gap})
        else:
            rows.append({**base, "asset_id": str(ev.get("asset_id") or ""), "side": ev.get("side"),
                         "price": to_float(ev.get("price")), "size": to_float(ev.get("size")),
                         "best_bid": to_float(ev.get("best_bid")), "best_ask": to_float(ev.get("best_ask"))})
    return rows


class WsRecorder:
    def __init__(self, cfg: Config, storage=None, out_dir: str | Path | None = None):
        self.cfg, self.storage = cfg, storage
        ws = cfg.get("apis.clob.ws_market", {})
        self.url = ws["url"]
        self.ping_every = float(ws.get("heartbeat_interval_seconds", 10))
        self.stale_after = float(ws.get("stale_after_seconds", 30))
        self.custom = bool(ws.get("custom_feature_enabled", False))
        if out_dir is None:   # staging dir: loaded into DuckDB later by `merge-books`
            from pmresearch.books import stage_dir
            out_dir = stage_dir(cfg)
        self.out_dir = Path(out_dir)
        self.tracker = SequenceTracker()
        self.buffer: list[dict] = []
        self.rows_written = 0

    def subscribe_frame(self, token_ids: list[str]) -> dict:
        return {"type": "market", "assets_ids": list(token_ids), "custom_feature_enabled": self.custom}

    def flush(self) -> None:
        if not self.buffer:
            return
        df = pd.DataFrame(self.buffer)
        self.buffer = []
        if self.storage is not None:
            self.storage.ingest("orderbook_snapshots", df, "clob_ws", mode="append")
        else:
            # Parquet only (no DuckDB lock held while recording); `merge-books` loads these files later
            from pmresearch.books import write_stage
            write_stage(df, self.out_dir, "ws")
        self.rows_written += len(df)

    async def _session(self, token_ids: list[str], deadline: float, flush_rows: int, flush_seconds: float) -> None:
        import websockets  # imported lazily so unit tests need no network stack

        async with websockets.connect(self.url, ping_interval=None, max_size=2 ** 23) as ws:
            await ws.send(json.dumps(self.subscribe_frame(token_ids)))
            log_event(log, "subscribed", assets=len(token_ids))
            last_ping = last_pong = last_flush = time.monotonic()
            gaps_before = self.tracker.gaps
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now - last_ping >= self.ping_every:
                    await ws.send("PING")
                    last_ping = now
                if now - last_pong > self.stale_after:
                    raise ConnectionError("stale stream (no PONG)")
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    raw = None
                if raw is not None:
                    recv_ns = time.time_ns()
                    if raw == "PONG":
                        last_pong = time.monotonic()
                    else:
                        try:
                            msg = json.loads(raw)
                        except ValueError:
                            msg = None
                        if msg is not None:
                            self.buffer.extend(flatten_message(msg, recv_ns, self.tracker))
                if self.tracker.gaps > gaps_before:
                    raise ConnectionError("sequence gap -> resubscribe for fresh snapshot")
                if len(self.buffer) >= flush_rows or time.monotonic() - last_flush >= flush_seconds:
                    self.flush()
                    last_flush = time.monotonic()

    async def run(self, token_ids: list[str], duration_seconds: float, flush_rows: int = 2000,
                  flush_seconds: float = 30.0, max_backoff: float = 60.0) -> int:
        deadline = time.monotonic() + duration_seconds
        backoff = 1.0
        while time.monotonic() < deadline:
            try:
                await self._session(token_ids, deadline, flush_rows, flush_seconds)
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 - reconnect on any failure
                self.flush()
                log_event(log, "ws disconnected; reconnecting", err=str(exc)[:200], backoff=backoff)
                await asyncio.sleep(min(backoff, max(0.0, deadline - time.monotonic())))
                backoff = min(max_backoff, backoff * 2)
        self.flush()
        log_event(log, "recording finished", rows=self.rows_written, seq_gaps=self.tracker.gaps)
        return self.rows_written
