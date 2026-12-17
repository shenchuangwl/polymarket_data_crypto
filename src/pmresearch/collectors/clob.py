"""CLOB public (unauthenticated) read endpoints only: book, midpoint, price, spread, tick size, neg-risk,
market info (incl. fee info 'fd' {r, e}), prices-history. No order, auth or signing endpoints exist here."""

from __future__ import annotations

import json

import pandas as pd

from pmresearch.collectors import naive_utc, to_float, to_int
from pmresearch.config import Config
from pmresearch.http import ApiClient


def _levels(levels) -> list[tuple[float, float]]:
    out = []
    for lv in levels or []:
        if isinstance(lv, dict):
            p, s = to_float(lv.get("price")), to_float(lv.get("size"))
        else:
            p, s = to_float(lv[0]), to_float(lv[1])
        if p is not None and s is not None:
            out.append((p, s))
    return out


def normalize_book(payload: dict) -> dict:
    """Sort explicitly: py-sdk documents bids ascending and asks *descending* on the wire, so never rely on
    wire order. Returns bids best-first (desc) and asks best-first (asc)."""
    bids = sorted(_levels(payload.get("bids")), key=lambda x: -x[0])
    asks = sorted(_levels(payload.get("asks")), key=lambda x: x[0])
    return {
        "asset_id": str(payload.get("asset_id") or payload.get("token_id") or ""),
        "condition_id": payload.get("market"),
        "exchange_ts_ms": to_int(payload.get("timestamp")),
        "bids": bids, "asks": asks,
        "best_bid": bids[0][0] if bids else None, "best_ask": asks[0][0] if asks else None,
        "tick_size": to_float(payload.get("tick_size")), "min_order_size": to_float(payload.get("min_order_size")),
        "neg_risk": payload.get("neg_risk"),
    }


class ClobCollector:
    def __init__(self, cfg: Config, client: ApiClient, storage=None):
        self.cfg, self.client, self.storage = cfg, client, storage

    def _get(self, name: str, params: dict | None = None, path_vars: dict | None = None):
        return self.client.get_json(self.cfg.endpoint("clob", name), params, path_vars).payload

    def book(self, token_id: str) -> dict:
        return normalize_book(self._get("book", {"token_id": token_id}))

    def midpoint(self, token_id: str) -> float | None:
        p = self._get("midpoint", {"token_id": token_id})
        return to_float(p.get("mid") if isinstance(p, dict) else p)

    def price(self, token_id: str, side: str) -> float | None:
        p = self._get("price", {"token_id": token_id, "side": side})
        return to_float(p.get("price") if isinstance(p, dict) else p)

    def tick_size(self, token_id: str):
        return self._get("tick_size", {"token_id": token_id})

    def neg_risk(self, token_id: str):
        return self._get("neg_risk", {"token_id": token_id})

    def market_info(self, condition_id: str) -> dict:
        """/clob-markets/{condition_id}; fee info lives under 'fd' {'r': rate, 'e': exponent} (py-sdk)."""
        p = self._get("clob_market", path_vars={"condition_id": condition_id})
        fd = (p or {}).get("fd") or {}
        return {"raw": p, "fee_rate": to_float(fd.get("r")), "fee_exponent": to_float(fd.get("e"))}

    def prices_history(self, token_id: str, start_ts: int | None = None, end_ts: int | None = None,
                       interval: str | None = None, fidelity: int | None = None) -> pd.DataFrame:
        """CLOB /prices-history (params market,startTs,endTs,fidelity,interval per clob-client-v2).
        Response handled both as a bare list of {t,p} and as {'history': [...]}."""
        if interval is None and (start_ts is None or end_ts is None):
            raise ValueError("need interval or both start_ts and end_ts")
        res = self.client.get_json(self.cfg.endpoint("clob", "prices_history"),
                                   {"market": token_id, "startTs": start_ts, "endTs": end_ts,
                                    "interval": interval, "fidelity": fidelity})
        pts = res.payload.get("history", []) if isinstance(res.payload, dict) else (res.payload or [])
        df = pd.DataFrame([{"token_id": str(token_id), "ts": naive_utc(p.get("t")), "ts_unix": to_int(p.get("t")),
                            "price": to_float(p.get("p")), "resolution_seconds": fidelity * 60 if fidelity else None,
                            "source": "clob", "fetched_at_utc": res.fetched_at_utc.replace(tzinfo=None)}
                           for p in pts])
        if self.storage is not None and not df.empty:
            self.storage.ingest("price_history", df, "clob")
        return df

    def book_snapshot_rows(self, token_ids: list[str]) -> pd.DataFrame:
        """REST book snapshots in orderbook_snapshots layout (useful when the websocket is not running)."""
        rows = []
        now = pd.Timestamp.now(tz="UTC").tz_localize(None)
        for tid in token_ids:
            b = self.book(tid)
            rows.append({"recv_ts_utc": now, "recv_ns": int(now.value), "exchange_ts_ms": b["exchange_ts_ms"],
                         "event_type": "book_rest", "asset_id": b["asset_id"] or tid,
                         "condition_id": b["condition_id"], "best_bid": b["best_bid"], "best_ask": b["best_ask"],
                         "bids_json": json.dumps(b["bids"]), "asks_json": json.dumps(b["asks"]), "source": "clob_rest"})
        df = pd.DataFrame(rows)
        if self.storage is not None and not df.empty:
            self.storage.ingest("orderbook_snapshots", df, "clob_rest", mode="append")
        return df
