# SYNTHETIC TEST FIXTURE — not real Polymarket data
"""Hand-made fixtures for unit tests. Every wallet, token id, condition id, price and timestamp below is
invented. Field names follow the shapes the collectors normalise to (see sql/schema.sql)."""

from __future__ import annotations

import json

import pandas as pd

T0 = pd.Timestamp("2026-03-02 12:00:00")          # synthetic reference time (naive UTC)
T0_UNIX = int(T0.timestamp())
W1 = "0x" + "a1" * 20                               # synthetic wallets
W2 = "0x" + "b2" * 20
W3 = "0x" + "c3" * 20


def trade(wallet, cid, token, outcome_index, side, size, price, ts, tx=None, role="unknown", fee=None):
    return {"trade_uid": f"{wallet[:6]}-{token}-{side}-{ts}-{size}-{price}", "wallet": wallet, "side": side,
            "token_id": token, "condition_id": cid, "outcome": "Up" if outcome_index == 0 else "Down",
            "outcome_index": outcome_index, "size": float(size), "price": float(price),
            "usdc_value": float(size) * float(price), "fee_usdc": fee, "role": role,
            "ts": pd.to_datetime(ts, unit="s"), "ts_unix": int(ts), "tx_hash": tx or f"0xtx{ts}{token}{side}",
            "event_slug": f"ev-{cid}", "source": "synthetic"}


def activity(wallet, typ, ts, cid=None, token=None, side=None, size=0.0, usdc=0.0, price=None, oi=None):
    return {"activity_uid": f"{wallet[:6]}-{typ}-{ts}-{token}-{size}-{usdc}", "wallet": wallet, "type": typ,
            "side": side, "token_id": token, "condition_id": cid, "outcome_index": oi, "size": float(size),
            "usdc_size": float(usdc), "price": price, "ts_unix": int(ts), "ts": pd.to_datetime(ts, unit="s"),
            "tx_hash": f"0xact{ts}", "source": "synthetic"}


def updown_market(cid, start, minutes=15, winner=None, asset="BTC", closed=None, fee_rate=None, neg_risk=False):
    toks = [f"{cid}-up", f"{cid}-down"]
    end = start + pd.Timedelta(minutes=minutes)
    return {"condition_id": cid, "question": f"{asset} Up or Down (synthetic {cid})", "event_slug": f"ev-{cid}",
            "outcomes": json.dumps(["Up", "Down"]), "token_ids": json.dumps(toks), "neg_risk": neg_risk,
            "start_date": start, "end_date": end, "closed_time": end if winner is not None else None,
            "closed": bool(closed if closed is not None else winner is not None),
            "winning_outcome_index": winner, "is_crypto": True, "crypto_asset": asset, "is_updown": True,
            "cadence": f"{minutes}m", "cadence_minutes": minutes, "fee_rate": fee_rate,
            "fee_exponent": 1.0 if fee_rate is not None else None, "fee_taker_only": True}


def tokens_for(markets: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for m in markets.to_dict("records"):
        for i, (t, o) in enumerate(zip(json.loads(m["token_ids"]), json.loads(m["outcomes"]))):
            w = m.get("winning_outcome_index")
            rows.append({"token_id": t, "condition_id": m["condition_id"], "outcome": o, "outcome_index": i,
                         "is_winner": None if w is None or pd.isna(w) else bool(int(w) == i)})
    return pd.DataFrame(rows)


def book_rows(token, ts_ms, bids, asks):
    return {"recv_ts_utc": pd.to_datetime(ts_ms, unit="ms"), "recv_ns": int(ts_ms) * 1_000_000, "exchange_ts_ms": ts_ms,
            "event_type": "book", "asset_id": token, "bids_json": json.dumps(bids), "asks_json": json.dumps(asks),
            "seq_gap": False, "source": "synthetic"}


def pair_books(cid, start, seconds, step=10, ask_up=0.47, ask_down=0.48, depth=100.0):
    """Two-token book stream where ask_up + ask_down < 1 (a pair-cost opportunity)."""
    rows = []
    t0 = int(start.value // 1_000_000)
    for s in range(0, seconds, step):
        ts = t0 + s * 1000
        rows.append(book_rows(f"{cid}-up", ts, [[ask_up - 0.01, depth]], [[ask_up, depth], [ask_up + 0.02, depth]]))
        rows.append(book_rows(f"{cid}-down", ts + 1, [[ask_down - 0.01, depth]], [[ask_down, depth], [ask_down + 0.02, depth]]))
    return rows
