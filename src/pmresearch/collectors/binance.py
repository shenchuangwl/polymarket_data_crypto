"""Binance public market data (external spot/perp reference for latency / oracle-lag studies). No keys."""

from __future__ import annotations

import pandas as pd

from pmresearch.collectors import to_float, to_int
from pmresearch.config import Config
from pmresearch.http import ApiClient

KLINE_COLS = ["open_time_ms", "open", "high", "low", "close", "volume", "close_time_ms", "quote_volume",
              "n_trades", "taker_buy_base", "taker_buy_quote", "ignore"]


def normalize_klines(rows: list, symbol: str, market: str, interval: str) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=KLINE_COLS[: len(rows[0])] if rows else KLINE_COLS)
    if df.empty:
        return df
    for c in ["open", "high", "low", "close", "volume", "quote_volume"]:
        df[c] = df[c].map(to_float)
    for c in ["open_time_ms", "close_time_ms", "n_trades"]:
        df[c] = df[c].map(to_int)
    df["symbol"], df["market"], df["interval"], df["source"] = symbol, market, interval, f"binance_{market}"
    df["fetched_at_utc"] = pd.Timestamp.now(tz="UTC").tz_localize(None)
    return df.drop(columns=[c for c in ["taker_buy_base", "taker_buy_quote", "ignore"] if c in df.columns])


_UNIT_MS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 7 * 86_400_000}


def interval_ms(interval: str) -> int:
    """'1m' -> 60000, '4h' -> 14400000 ... ('1M' months are not supported here)."""
    n, u = int(interval[:-1]), interval[-1]
    if u not in _UNIT_MS:
        raise ValueError(f"unsupported kline interval {interval!r}")
    return n * _UNIT_MS[u]


class BinanceCollector:
    def __init__(self, cfg: Config, client: ApiClient, storage=None):
        self.cfg, self.client, self.storage = cfg, client, storage

    def klines(self, symbol: str, interval: str, start_ms: int, end_ms: int, market: str = "spot",
               limit: int = 1000, max_requests: int | None = None) -> pd.DataFrame:
        """Klines over [start_ms, end_ms]; every response is stored immediately (an interruption keeps progress)."""
        ep = self.cfg.endpoint("binance", f"{market}_klines")
        frames, cur, n = [], start_ms, 0
        while cur < end_ms:
            if max_requests is not None and n >= max_requests:
                break
            res = self.client.get_json(ep, {"symbol": symbol, "interval": interval, "startTime": cur,
                                            "endTime": end_ms, "limit": limit})
            n += 1
            rows = res.payload or []
            if not rows:
                break
            df = normalize_klines(rows, symbol, market, interval)
            frames.append(df)
            if self.storage is not None and not df.empty:
                self.storage.ingest("binance_klines", df, f"binance_{market}")
            nxt = int(rows[-1][6]) + 1
            if nxt <= cur:
                break
            cur = nxt
            if len(rows) < limit:
                break
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def klines_incremental(self, symbol: str, interval: str, market: str = "spot", since: str | int | None = "30d",
                           mode: str = "resume", now_ms: int | None = None,
                           max_requests: int | None = None) -> pd.DataFrame:
        """Append-type: continue from the newest stored open_time minus klines_overlap_bars bars (duplicates are
        ignored by the table key); `force` (or an empty table) starts at --since."""
        from pmresearch.incremental import resolve_since
        now_ms = now_ms or int(pd.Timestamp.now(tz="UTC").timestamp() * 1000)
        start = resolve_since(since, now_ms // 1000) * 1000
        if mode != "force" and self.storage is not None:
            from pmresearch.storage import max_value
            top = max_value(self.storage, "binance_klines", "open_time_ms", "symbol=? AND market=? AND interval=?",
                            [symbol, market, interval])
            if top is not None:
                bars = int(self.cfg.get("incremental.klines_overlap_bars", 2))
                start = max(start, int(top) - bars * interval_ms(interval))
        return self.klines(symbol, interval, start, now_ms, market, max_requests=max_requests)

    def agg_trades(self, symbol: str, start_ms: int, end_ms: int, market: str = "spot",
                   limit: int = 1000) -> pd.DataFrame:
        """aggTrades over [start, end]; paginates by time (Binance caps a startTime/endTime span at 1h)."""
        ep = self.cfg.endpoint("binance", f"{market}_aggtrades")
        out, cur = [], start_ms
        while cur < end_ms:
            hi = min(end_ms, cur + 3_600_000 - 1)
            res = self.client.get_json(ep, {"symbol": symbol, "startTime": cur, "endTime": hi, "limit": limit})
            rows = res.payload or []
            out.extend({"symbol": symbol, "market": market, "agg_id": r.get("a"), "price": to_float(r.get("p")),
                        "qty": to_float(r.get("q")), "ts_ms": to_int(r.get("T")), "buyer_is_maker": r.get("m")}
                       for r in rows)
            cur = (int(rows[-1]["T"]) + 1) if len(rows) >= limit else hi + 1
        df = pd.DataFrame(out)
        if self.storage is not None and not df.empty:
            self.storage.write_parquet("binance_aggtrades", df, f"binance_{market}")
        return df
