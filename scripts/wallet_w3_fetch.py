"""Wallet research, stage W3: fetch market-wide public trade tapes for the three candidate strategies.

Read-only: Gamma events and Data API /v2/trades (taker side, all wallets). No keys, no orders, no signing.

  ladders  daily "<asset> above <strike> on <date>?" ladders (Gamma event per asset and date), every strike's taker
           trades from --lookback-days before the end to one hour after it. Tests P2 (buying deep in-the-money
           strikes days before the end).
  postend  resolved up/down rounds (from the local market catalogue), taker trades from --before seconds before the
           round end to --after seconds after it. Tests L1 (buying the decided winner after the end).
  rounds   resolved up/down rounds, full taker tapes from two minutes before the round start to one minute after the
           end, in the layout of data/market_trades so `pmresearch strategy-backtest --trades-dir` can replay them.
           Tests P1/P3 (two-sided bids) in the months when the pairing wallets were active.

The local catalogue (DuckDB `markets`) is complete only for 2026-11 onward; earlier months hold the markets that
sampled wallets touched, so `postend` and `rounds` sample from what is catalogued (selection by wallet activity, not
by outcome). `ladders` reads Gamma directly, so its ladders are complete.

Output goes to --out (default data/w3, not in git). Each run skips markets already cached there.

    .venv/bin/python scripts/wallet_w3_fetch.py ladders --start 2025-08-01 --end 2026-12-19 --every-days 4
    .venv/bin/python scripts/wallet_w3_fetch.py postend --start 2025-10-01 --end 2026-12-19 --per-month 80
    .venv/bin/python scripts/wallet_w3_fetch.py rounds --start 2025-10-01 --end 2026-11-01 --per-month 30
"""

from __future__ import annotations

import argparse
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from pmresearch.cli import Ctx
from pmresearch.collectors.data_api import DataApiCollector

ASSETS = {"bitcoin": "BTC", "ethereum": "ETH", "solana": "SOL", "xrp": "XRP"}
TAPE_COLS = ["trade_uid", "wallet", "side", "token_id", "condition_id", "outcome", "outcome_index", "size", "price",
             "usdc_value", "fee_usdc", "role", "ts", "ts_unix", "title", "slug", "event_slug", "tx_hash", "source",
             "fetched_at_utc", "raw_ref"]
CADENCE_S = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}


def client_and_collector():
    ctx = Ctx(argparse.Namespace(config=None, log_level="WARNING", no_progress=True))
    client = ctx.light_client()
    if client.archive is not None:          # one hourly archive file is shared: serialise its writes
        lock, write = threading.Lock(), client.archive.write

        def locked_write(*args, **kw):
            with lock:
                return write(*args, **kw)
        client.archive.write = locked_write
    return ctx, client, DataApiCollector(ctx.cfg, client, storage=None)


def cached_ids(d: Path) -> set[str]:
    have: set[str] = set()
    for f in d.glob("*.parquet"):
        have |= set(pd.read_parquet(f, columns=["condition_id"])["condition_id"])
    return have


def fetch_tapes(col, jobs: list[tuple[str, int, int]], out_dir: Path, workers: int, max_pages: int,
                tag: str) -> int:
    """jobs: (condition_id, since, now). Writes batches of 100 markets to out_dir/<tag>_<stamp>_<n>.parquet.
    A market with no trades is written as a single empty-marker row (trade_uid null) so it is not fetched again."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    lock, batch, failed, done, part = threading.Lock(), [], [0], [0], [0]

    def flush() -> None:
        if batch:
            df = pd.concat(batch, ignore_index=True)
            df.to_parquet(out_dir / f"{tag}_{stamp}_{part[0]:05d}.parquet", index=False)
            part[0] += 1
            batch.clear()

    def one(job) -> None:
        cid, since, now = job
        try:
            df = col.trades(condition_id=cid, since=since, taker_only=True, mode="force", now=now,
                            max_pages=max_pages)
        except Exception as exc:  # noqa: BLE001  one market failing must not stop the sample
            with lock:
                failed[0] += 1
            print(f"failed {cid[:12]}: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
            return
        df = df[(df["ts_unix"] >= since) & (df["ts_unix"] <= now)] if len(df) else df
        if df.empty:
            df = pd.DataFrame([{"condition_id": cid}])
        df = df.reindex(columns=TAPE_COLS)
        df["condition_id"] = cid
        with lock:
            batch.append(df)
            done[0] += 1
            if done[0] % 100 == 0:
                flush()
                print(f"{done[0]}/{len(jobs)} markets", flush=True)

    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, jobs))
    flush()
    print(f"{done[0]} markets fetched, {failed[0]} failed -> {out_dir}", flush=True)
    return failed[0]


# ---------------------------------------------------------------------------------------------------------- ladders
def ladder_slugs(asset: str, day: pd.Timestamp) -> list[str]:
    base = f"{asset}-above-on-{day.strftime('%B').lower()}-{day.day}"
    return [f"{base}-{day.year}", base]


def strike_of(q: str) -> float | None:
    m = re.search(r"above \$?([\d,]+(?:\.\d+)?)", q)
    return float(m.group(1).replace(",", "")) if m else None


def winner(m: dict) -> int | None:
    try:
        prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
    except (TypeError, ValueError):
        return None
    if not m.get("closed") or len(prices) != 2 or max(prices) < 0.99:
        return None
    return int(np.argmax(prices))


def cmd_ladders(a) -> None:
    ctx, client, col = client_and_collector()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    days = pd.date_range(a.start, a.end, freq=f"{a.every_days}D", inclusive="left")
    ep = ctx.cfg.endpoint("gamma", "event_by_slug")
    lock, rows, missing = threading.Lock(), [], []

    def one(job) -> None:
        asset, day = job
        for slug in ladder_slugs(asset, day):
            try:
                ev = client.get_json(ep, path_vars={"slug": slug}).payload
            except Exception:  # noqa: BLE001  404 = no event under this slug format
                continue
            recs = []
            for m in ev.get("markets") or []:
                fs = m.get("feeSchedule") or {}
                toks = json.loads(m.get("clobTokenIds") or "[]")
                recs.append({"condition_id": m.get("conditionId"), "question": m.get("question"),
                             "event_slug": ev.get("slug"), "asset": ASSETS[asset], "day": day.date().isoformat(),
                             "strike": strike_of(m.get("question") or ""),
                             "end_date": m.get("endDate") or ev.get("endDate"),
                             "start_date": m.get("startDate") or ev.get("startDate"),
                             "closed_time": m.get("closedTime"), "winning_outcome_index": winner(m),
                             "outcomes": m.get("outcomes"), "token_yes": toks[0] if toks else None,
                             "volume": float(m.get("volume") or 0), "fees_enabled": bool(m.get("feesEnabled")),
                             "fee_rate": fs.get("rate"), "fee_exponent": fs.get("exponent"),
                             "fee_rebate_rate": fs.get("rebateRate")})
            with lock:
                rows.extend(recs)
            return
        with lock:
            missing.append(f"{asset} {day.date()}")

    jobs = [(asset, d) for d in days for asset in a.assets]
    print(f"{len(jobs)} ladder events to look up", flush=True)
    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(one, jobs))
    lm = pd.DataFrame(rows)
    path = out / "ladder_markets.parquet"
    if path.exists():
        lm = pd.concat([pd.read_parquet(path), lm], ignore_index=True).drop_duplicates("condition_id", keep="last")
    lm.to_parquet(path, index=False)
    print(f"{len(rows)} strikes in {len(jobs) - len(missing)} events; {len(missing)} events not found "
          f"(e.g. {missing[:5]}) -> {path}", flush=True)
    lm = lm[lm["winning_outcome_index"].notna() & lm["end_date"].notna()]
    have = cached_ids(out / "ladder_trades")
    jobs = []
    for r in lm.itertuples():
        if r.condition_id in have:
            continue
        end = int(pd.Timestamp(r.end_date).timestamp())
        jobs.append((r.condition_id, end - int(a.lookback_days * 86400), end + 3600))
    print(f"{len(jobs)} resolved strikes to fetch ({len(have)} cached)", flush=True)
    fetch_tapes(col, jobs, out / "ladder_trades", a.workers, a.max_pages, "ladder")


# ------------------------------------------------------------------------------------------ catalogue samples
def catalogue(db: str, start: str, end: str, cadences: list[str], assets: list[str]) -> pd.DataFrame:
    con = duckdb.connect(db, read_only=True)
    m = con.execute("""SELECT condition_id, question, end_date, closed_time, cadence, crypto_asset,
                              winning_outcome_index
                       FROM markets WHERE is_updown AND is_crypto AND winning_outcome_index IS NOT NULL
                         AND end_date >= ? AND end_date < ? AND cadence IN (SELECT unnest(?))
                         AND crypto_asset IN (SELECT unnest(?))""",
                    [start, end, cadences, assets]).df()
    con.close()
    m["end_date"] = pd.to_datetime(m["end_date"])
    return m.sort_values("end_date").reset_index(drop=True)


def sample_per_month(m: pd.DataFrame, per_month: int, seed: int) -> pd.DataFrame:
    """per_month rounds per (cadence, month), evenly spread over the month's catalogued rounds after a random
    shuffle within each asset so assets alternate."""
    m = m.copy()
    m["month"] = m["end_date"].dt.strftime("%Y-%m")
    out = []
    for _, g in m.groupby(["cadence", "month"], sort=True):
        g = g.sample(frac=1.0, random_state=seed).sort_values("end_date")
        idx = np.unique(np.linspace(0, len(g) - 1, min(per_month, len(g))).round().astype(int))
        out.append(g.iloc[idx])
    return pd.concat(out, ignore_index=True) if out else m.iloc[0:0]


def cmd_postend(a) -> None:
    _, _, col = client_and_collector()
    out = Path(a.out)
    m = sample_per_month(catalogue(a.db, a.start, a.end, a.cadence, a.asset), a.per_month, a.seed)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "postend_markets.parquet"
    allm = pd.concat([pd.read_parquet(path), m], ignore_index=True).drop_duplicates("condition_id") if path.exists() else m
    allm.to_parquet(path, index=False)
    have = cached_ids(out / "postend_trades")
    jobs = []
    for r in m.itertuples():
        if r.condition_id in have:
            continue
        end = int(r.end_date.timestamp())
        jobs.append((r.condition_id, end - a.before, end + a.after))
    print(f"{len(m)} rounds sampled ({m.groupby(['cadence']).size().to_dict()}), {len(jobs)} to fetch", flush=True)
    fetch_tapes(col, jobs, out / "postend_trades", a.workers, a.max_pages, "postend")


def cmd_rounds(a) -> None:
    _, _, col = client_and_collector()
    out = Path(a.out)
    m = sample_per_month(catalogue(a.db, a.start, a.end, a.cadence, a.asset), a.per_month, a.seed)
    out.mkdir(parents=True, exist_ok=True)
    path = out / "round_markets.parquet"
    allm = pd.concat([pd.read_parquet(path), m], ignore_index=True).drop_duplicates("condition_id") if path.exists() else m
    allm.to_parquet(path, index=False)
    have = cached_ids(out / "round_trades")
    jobs = []
    for r in m.itertuples():
        if r.condition_id in have:
            continue
        end = int(r.end_date.timestamp())
        jobs.append((r.condition_id, end - CADENCE_S[r.cadence] - 120, end + 60))
    print(f"{len(m)} rounds sampled ({m.groupby(['cadence']).size().to_dict()}), {len(jobs)} to fetch", flush=True)
    fetch_tapes(col, jobs, out / "round_trades", a.workers, a.max_pages, "round")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="data/w3")
    ap.add_argument("--db", default="data/pmresearch.duckdb")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=7)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("ladders")
    s.add_argument("--start", default="2025-08-01")
    s.add_argument("--end", default="2026-12-19")
    s.add_argument("--every-days", type=int, default=4)
    s.add_argument("--assets", nargs="+", default=list(ASSETS))
    s.add_argument("--lookback-days", type=float, default=7.0)
    s.add_argument("--max-pages", type=int, default=80)
    s.set_defaults(func=cmd_ladders)
    for name, fn, per, pages in (("postend", cmd_postend, 80, 10), ("rounds", cmd_rounds, 30, 60)):
        s = sub.add_parser(name)
        s.add_argument("--start", default="2025-10-01")
        s.add_argument("--end", default="2026-12-19")
        s.add_argument("--cadence", nargs="+", default=["5m", "15m"] if name == "postend" else ["15m", "1h"])
        s.add_argument("--asset", nargs="+", default=["BTC", "ETH", "SOL", "XRP"])
        s.add_argument("--per-month", type=int, default=per)
        s.add_argument("--max-pages", type=int, default=pages)
        if name == "postend":
            s.add_argument("--before", type=int, default=60)
            s.add_argument("--after", type=int, default=300)
        s.set_defaults(func=fn)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
