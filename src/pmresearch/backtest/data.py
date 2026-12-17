"""Turn recorded data into a time-ordered replay event stream.

Sources (any subset):
  * orderbook_snapshots (WS 'book' / REST 'book_rest' full books, 'price_change' level updates,
    'last_trade_price' prints) -> real depth;
  * price_history (token_id, ts_unix, price) -> synthetic top of book with NO depth
    (bid/ask = price -/+ synthetic_half_spread, an explicit assumption in config);
  * trades (wallet trade tape) -> prints for the maker-fill heuristic.

Survivorship guard: the market universe is chosen only from start/end times, never from outcomes, and both
resolved and unresolved markets are kept. Resolution info is attached to markets but the engine reveals it to
nobody before the settlement time.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from pmresearch.backtest.models import market_family

KIND_RANK = {"book": 0, "delta": 1, "trade": 2}


@dataclass
class Event:
    ts_ms: int
    kind: str                      # book | delta | trade
    token_id: str
    bids: list | None = None       # [(price, size|None)] descending
    asks: list | None = None       # ascending
    has_depth: bool = True
    side: str | None = None        # delta: 'bid'|'ask'; trade: 'BUY'|'SELL'|None
    price: float | None = None
    size: float | None = None


@dataclass
class MarketMeta:
    condition_id: str
    token_ids: list[str]
    outcomes: list[str]
    start_ts_ms: int | None
    end_ts_ms: int | None
    settle_ts_ms: int | None          # when the outcome becomes known (closed_time, else end_date)
    winner_token: str | None          # hidden from strategies until settle_ts_ms
    fee_rate: float | None = None
    fee_exponent: float | None = None
    fee_taker_only: bool | None = None
    neg_risk: bool = False
    family: str = "other"             # crypto_updown_<asset>_<cadence> | crypto_<asset> | other (fee/delay schedules)


@dataclass
class BacktestData:
    markets: dict[str, MarketMeta]
    events: list[Event]
    token_to_cid: dict[str, str] = field(default_factory=dict)
    source: str = ""

    def window(self, start_ms: int | None, end_ms: int | None) -> "BacktestData":
        ev = [e for e in self.events if (start_ms is None or e.ts_ms >= start_ms) and (end_ms is None or e.ts_ms <= end_ms)]
        mk = {c: m for c, m in self.markets.items()
              if (start_ms is None or m.end_ts_ms is None or m.end_ts_ms >= start_ms)
              and (end_ms is None or m.start_ts_ms is None or m.start_ts_ms <= end_ms)}
        return BacktestData(mk, ev, {t: c for t, c in self.token_to_cid.items() if c in mk}, self.source)

    def span_ms(self) -> tuple[int | None, int | None]:
        if not self.events:
            return None, None
        return self.events[0].ts_ms, self.events[-1].ts_ms


def _ms(v) -> int | None:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    try:
        ts = pd.Timestamp(v)
    except (ValueError, TypeError):
        return None
    if pd.isna(ts):
        return None
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    return int(ts.value // 1_000_000)


def _levels(js, side: str) -> list[tuple[float, float]]:
    if js is None or (isinstance(js, float) and np.isnan(js)):
        return []
    raw = json.loads(js) if isinstance(js, str) else js
    out = []
    for lv in raw or []:
        if isinstance(lv, dict):
            p, s = lv.get("price"), lv.get("size")
        else:
            p, s = lv[0], lv[1]
        out.append((float(p), float(s)))
    return sorted(out, key=lambda x: -x[0]) if side == "bid" else sorted(out, key=lambda x: x[0])


def _b(v) -> bool:
    return bool(v) if v is not None and not (isinstance(v, float) and pd.isna(v)) else False


def _s(v):
    return None if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)


def markets_meta(markets: pd.DataFrame, tokens: pd.DataFrame | None = None) -> dict[str, MarketMeta]:
    out: dict[str, MarketMeta] = {}
    for m in markets.to_dict("records"):
        cid = m["condition_id"]
        tids = json.loads(m["token_ids"]) if isinstance(m.get("token_ids"), str) else list(m.get("token_ids") or [])
        outs = json.loads(m["outcomes"]) if isinstance(m.get("outcomes"), str) else list(m.get("outcomes") or [])
        if tokens is not None and not tokens.empty and not tids:
            t = tokens[tokens["condition_id"] == cid].sort_values("outcome_index")
            tids, outs = [str(x) for x in t["token_id"]], list(t["outcome"])
        tids = [str(x) for x in tids]
        win = m.get("winning_outcome_index")
        winner = tids[int(win)] if win is not None and not pd.isna(win) and 0 <= int(win) < len(tids) else None
        end = _ms(m.get("end_date"))
        settle = _ms(m.get("closed_time")) or end
        out[cid] = MarketMeta(cid, tids, [str(o) for o in outs], _ms(m.get("start_date")), end,
                              settle if winner else None, winner,
                              m.get("fee_rate") if m.get("fee_rate") is not None and not pd.isna(m.get("fee_rate")) else None,
                              m.get("fee_exponent") if m.get("fee_exponent") is not None and not pd.isna(m.get("fee_exponent")) else None,
                              m.get("fee_taker_only") if m.get("fee_taker_only") is not None and not pd.isna(m.get("fee_taker_only")) else None,
                              bool(m.get("neg_risk")) if m.get("neg_risk") is not None and not pd.isna(m.get("neg_risk")) else False,
                              market_family(_b(m.get("is_crypto")), _s(m.get("crypto_asset")), _b(m.get("is_updown")),
                                            _s(m.get("cadence"))))
    return out


def events_from_snapshots(snap: pd.DataFrame, allowed: list[str] | None = None) -> list[Event]:
    allowed = allowed or ["book", "book_rest", "price_change", "last_trade_price"]
    ev: list[Event] = []
    if snap is None or snap.empty:
        return ev
    s = snap[snap["event_type"].isin(allowed)].copy()
    s["_ms"] = [int(r) // 1_000_000 if r is not None and not pd.isna(r) else (_ms(t) or 0)
                for r, t in zip(s["recv_ns"], s["recv_ts_utc"])]
    for r in s.to_dict("records"):
        et, tok = r["event_type"], str(r["asset_id"])
        if et in ("book", "book_rest"):
            ev.append(Event(r["_ms"], "book", tok, bids=_levels(r.get("bids_json"), "bid"),
                            asks=_levels(r.get("asks_json"), "ask"), has_depth=True))
        elif et == "price_change":
            side = "bid" if str(r.get("side", "")).upper() == "BUY" else "ask"
            ev.append(Event(r["_ms"], "delta", tok, side=side, price=float(r["price"]), size=float(r["size"] or 0.0)))
        elif et == "last_trade_price" and r.get("price") is not None and not pd.isna(r.get("price")):
            ev.append(Event(r["_ms"], "trade", tok, side=r.get("side"), price=float(r["price"]),
                            size=float(r["size"]) if r.get("size") is not None and not pd.isna(r.get("size")) else 0.0))
    return ev


def events_from_price_history(ph: pd.DataFrame, half_spread: float) -> list[Event]:
    ev: list[Event] = []
    if ph is None or ph.empty:
        return ev
    for r in ph.sort_values(["token_id", "ts_unix"]).to_dict("records"):
        p = float(r["price"])
        bid, ask = max(0.001, p - half_spread), min(0.999, p + half_spread)
        ev.append(Event(int(r["ts_unix"]) * 1000, "book", str(r["token_id"]), bids=[(bid, None)], asks=[(ask, None)],
                        has_depth=False))
    return ev


def events_from_trades(trades: pd.DataFrame) -> list[Event]:
    if trades is None or trades.empty:
        return []
    t = trades.drop_duplicates(subset=[c for c in ("tx_hash", "token_id", "price", "size") if c in trades.columns])
    return [Event(int(r["ts_unix"]) * 1000, "trade", str(r["token_id"]), side=r.get("side"), price=float(r["price"]),
                  size=float(r["size"])) for r in t.to_dict("records")]


def build_data(markets: pd.DataFrame, tokens: pd.DataFrame | None = None, snapshots: pd.DataFrame | None = None,
               price_history: pd.DataFrame | None = None, trades: pd.DataFrame | None = None,
               half_spread: float = 0.005, allowed: list[str] | None = None) -> BacktestData:
    """Prefer recorded books; use price history only for tokens with no recorded book."""
    meta = markets_meta(markets, tokens)
    tok2cid = {t: c for c, m in meta.items() for t in m.token_ids}
    ev = events_from_snapshots(snapshots, allowed)
    booked = {e.token_id for e in ev if e.kind in ("book", "delta")}
    src = ["orderbook_snapshots"] if ev else []
    if price_history is not None and not price_history.empty:
        ph = price_history[~price_history["token_id"].astype(str).isin(booked)]
        pe = events_from_price_history(ph, half_spread)
        if pe:
            src.append("price_history(synthetic top-of-book, no depth)")
        ev += pe
    te = events_from_trades(trades)
    if te:
        src.append("trades(tape)")
    ev += te
    ev = [e for e in ev if e.token_id in tok2cid]
    ev.sort(key=lambda e: (e.ts_ms, KIND_RANK[e.kind]))
    return BacktestData(meta, ev, tok2cid, "+".join(src))


def universe_report(data: BacktestData, end_ms: int | None = None) -> dict:
    """Counts used by the survivorship guard."""
    end_ms = end_ms if end_ms is not None else (data.span_ms()[1] or 0)
    resolved = sum(1 for m in data.markets.values() if m.settle_ts_ms is not None and m.settle_ts_ms <= end_ms)
    return {"markets": len(data.markets), "resolved_in_window": resolved,
            "unresolved_in_window": len(data.markets) - resolved}
