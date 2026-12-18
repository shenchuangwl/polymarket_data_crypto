"""Trade-replay backtest: run the strategy engine over the cached market-wide taker trades of resolved Crypto
up/down markets (written by `pmresearch market-calibration` into data/market_trades).

What the replay can and cannot see:
- prices come from taker prints only (no recorded order book), so best bid / ask are the last prices at which
  takers sold / bought (core.Book); between prints they are stale (R5 stale_price_s);
- maker fills follow core.SimBroker (through-price prints fill, prints at our price fill `queue_share`); our own
  orders do not change what other traders did (no market impact);
- the sample is the markets that `market-calibration` fetched (8 per asset, cadence and UTC day by default), not
  every round, so totals scale with the sample; per-round and per-share figures do not;
- outcomes are used only at settlement (end + settle_delay_s), never by the rules.
"""

from __future__ import annotations

import glob
from pathlib import Path

import numpy as np
import pandas as pd

from pmresearch.backtest.models import market_family
from pmresearch.strategy.core import MarketMeta
from pmresearch.strategy.engine import StrategyEngine
from pmresearch.strategy.params import CADENCE_SECONDS, StrategyParams

PRINT, TICK, SETTLE = 0, 1, 2


def load_markets_parquet(parquet_dir: str | Path) -> pd.DataFrame:
    """Latest row per condition of the markets Parquet files (no DuckDB lock)."""
    import duckdb
    g = str(Path(parquet_dir) / "markets" / "**" / "*.parquet").replace("'", "''")
    con = duckdb.connect(":memory:")
    try:
        return con.execute(
            "SELECT condition_id, end_date, start_date, is_crypto, is_updown, cadence, crypto_asset, token_ids, "
            "outcomes, winning_outcome_index, question FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY condition_id "
            f"ORDER BY fetched_at_utc DESC NULLS LAST) rn FROM read_parquet('{g}', union_by_name=true, "
            "hive_partitioning=1)) WHERE rn = 1 AND is_updown").df()
    finally:
        con.close()


def load_trades(trades_dir: str | Path, condition_ids: set | None = None) -> pd.DataFrame:
    """Cached taker prints. Files written for markets without trades hold only `condition_id`; they are read with
    union_by_name and dropped (no trade_uid)."""
    import duckdb
    cols = ["trade_uid", "condition_id", "side", "outcome_index", "price", "size", "ts_unix"]
    if not glob.glob(str(Path(trades_dir) / "*.parquet")):
        return pd.DataFrame(columns=cols)
    g = str(Path(trades_dir) / "*.parquet").replace("'", "''")
    con = duckdb.connect(":memory:")
    try:
        t = con.execute(f"SELECT {', '.join(cols)} FROM read_parquet('{g}', union_by_name=true) "
                        "WHERE trade_uid IS NOT NULL").df()
    finally:
        con.close()
    if condition_ids is not None:
        t = t[t["condition_id"].isin(condition_ids)]
    return t.drop_duplicates("trade_uid").reset_index(drop=True)


def market_metas(markets: pd.DataFrame) -> dict[str, MarketMeta]:
    import json
    out = {}
    for r in markets.itertuples(index=False):
        end = pd.Timestamp(r.end_date)
        if pd.isna(end):
            continue
        end_ts = (end - pd.Timestamp("1970-01-01")).total_seconds()
        secs = CADENCE_SECONDS.get(r.cadence)
        toks = json.loads(r.token_ids) if isinstance(r.token_ids, str) else list(r.token_ids or [])
        outs = json.loads(r.outcomes) if isinstance(r.outcomes, str) else list(r.outcomes or ["Up", "Down"])
        out[r.condition_id] = MarketMeta(
            condition_id=r.condition_id, token_ids=toks, end_ts=end_ts,
            start_ts=(end_ts - secs) if secs else None, cadence=r.cadence, asset=r.crypto_asset,
            family=market_family(True, r.crypto_asset, True, r.cadence), question=r.question or "", outcomes=outs)
    return out


def select(markets: pd.DataFrame, trades: pd.DataFrame, start: str, end: str, cadences: set, assets: list) -> pd.DataFrame:
    m = markets.copy()
    m["end_date"] = pd.to_datetime(m["end_date"])
    keep = (m["winning_outcome_index"].notna() & (m["end_date"] >= pd.Timestamp(start))
            & (m["end_date"] < pd.Timestamp(end)) & m["cadence"].isin(cadences)
            & (m["crypto_asset"].isin(assets) if assets else True) & m["condition_id"].isin(set(trades["condition_id"])))
    return m[keep].reset_index(drop=True)


def build_events(trades: pd.DataFrame, metas: dict[str, MarketMeta], winners: dict[str, int],
                 params: StrategyParams) -> pd.DataFrame:
    """Time-ordered events: prints, a clock tick every tick_s while a market can be traded, and settlement."""
    ex = params.execution
    t = trades[trades["condition_id"].isin(metas)].copy()
    t["kind"] = PRINT
    t["ts"] = t["ts_unix"].astype(float)
    ticks, sets = [], []
    span = max(params.favorite.window_s, params.mid.window_s)
    for cid, m in metas.items():
        # ticks cover the round and the longest "last N seconds" window of the leader rules
        lo = m.end_ts - max(span, (m.end_ts - m.start_ts) if m.start_ts is not None else 0.0)
        grid = np.arange(np.floor(lo / ex.tick_s) * ex.tick_s, m.end_ts + ex.tick_s, ex.tick_s)
        ticks.append(pd.DataFrame({"condition_id": cid, "ts": grid, "kind": TICK}))
        sets.append({"condition_id": cid, "ts": m.end_ts + ex.settle_delay_s, "kind": SETTLE,
                     "winner": winners.get(cid)})
    ev = pd.concat([t[["condition_id", "ts", "kind", "side", "outcome_index", "price", "size"]],
                    *ticks, pd.DataFrame(sets)], ignore_index=True)
    return ev.sort_values(["ts", "kind"], kind="stable").reset_index(drop=True)


def run_replay(params: StrategyParams, markets: pd.DataFrame, trades: pd.DataFrame, fee_model=None,
               delay_model=None, progress=None) -> StrategyEngine:
    metas = market_metas(markets)
    winners = {r.condition_id: int(r.winning_outcome_index) for r in markets.itertuples(index=False)
               if pd.notna(r.winning_outcome_index)}
    eng = StrategyEngine(params, fee_model, delay_model, live=False)
    for m in metas.values():
        eng.add_market(m)
    ev = build_events(trades, metas, winners, params)
    cids = ev["condition_id"].to_numpy()
    kinds = ev["kind"].to_numpy()
    ts = ev["ts"].to_numpy(dtype=float)
    side = ev["side"].to_numpy()
    oi = ev["outcome_index"].to_numpy()
    px = ev["price"].to_numpy(dtype=float)
    sz = ev["size"].to_numpy(dtype=float)
    win = ev["winner"].to_numpy() if "winner" in ev else np.full(len(ev), np.nan)
    n = len(ev)
    step = max(1, n // 200)
    for i in range(n):
        k = kinds[i]
        if k == PRINT:
            o = oi[i]
            if o == o and str(side[i]).upper() in ("BUY", "SELL"):
                eng.on_print(cids[i], int(o), str(side[i]).upper(), float(px[i]), float(sz[i]), ts[i])
        elif k == TICK:
            eng.on_tick(ts[i], [cids[i]])
        else:
            w = win[i]
            eng.settle(cids[i], None if w != w else int(w), ts[i])
        if progress is not None and i % step == 0:
            progress(i, n)
    return eng
