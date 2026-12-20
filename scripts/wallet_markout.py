"""Wallet research, stage W2: what happened to the price right after a wallet traded (markouts).

For a random sample of each wallet's fills (tier B: inside its window), the market's public trade tape for the next
few minutes is fetched (/v2/trades for the market, taker side, read-only) and the price of the outcome the wallet
traded is read at fixed horizons after the fill:
  markout_<h>s  = (last tape price of that outcome in (t, t + h]) - fill price, for a BUY; the sign is flipped for a
                  SELL. Trades of the other outcome count as 1 - price. No trade in the interval: missing.
  markout_end   = (1 if the outcome won else 0) - fill price (BUY), the realized edge per share.
Fills are tagged taker when they appear in the wallet's taker-only /v2/trades feed (inference, as in profile.py).

How to read it (inference): takers who keep buying just before the price rises (positive short markouts) trade on
something the book has not priced yet (news, a faster price feed, or order flow); makers usually see negative short
markouts (adverse selection) and earn the spread instead; a positive markout_end with flat short markouts is a
pricing edge that only shows at resolution.

Reads the database once at the start (then closes it). Writes --out/markout_fills.parquet and markout_summary.csv.

    .venv/bin/python scripts/wallet_markout.py --wallets 0x... [--per-wallet 150]
"""
from __future__ import annotations

import argparse
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from pmresearch.cli import Ctx
from pmresearch.collectors.data_api import DataApiCollector

OUT = Path("reports/generated/wallet_research")
HORIZONS = (10, 60, 300)


def load(db: str, wallets: list[str], per_wallet: int, seed: int) -> pd.DataFrame:
    wpath = OUT / "tierB_windows.csv"
    win = pd.read_csv(wpath)[["wallet", "start", "end"]] if wpath.exists() else pd.DataFrame(
        columns=["wallet", "start", "end"])
    con = duckdb.connect(db, read_only=True)
    con.register("w", pd.DataFrame({"wallet": wallets}))
    con.register("win", win)
    f = con.execute(f"""
        with x as (
          select a.wallet, a.condition_id, a.token_id, upper(a.side) as side, a.outcome_index, a.price, a.size,
                 a.usdc_size, a.ts_unix, a.tx_hash, m.question, m.end_date, m.cadence, m.winning_outcome_index
          from activity a join w using (wallet) left join win using (wallet) join markets m using (condition_id)
          where a.type = 'TRADE' and a.price > 0 and a.price < 1
            and (win.start is null or (a.ts_unix >= win.start and a.ts_unix < win."end")))
        select * from x
        qualify row_number() over (partition by wallet order by hash(ts_unix * 7919 + {seed}, tx_hash, token_id))
                <= {per_wallet}""").df()
    tk = con.execute("""select distinct t.wallet, t.tx_hash, t.token_id, upper(t.side) as side
                        from trades t join w using (wallet)""").df()
    con.close()
    keys = set(zip(tk["wallet"], tk["tx_hash"], tk["token_id"].astype(str), tk["side"]))
    f["taker"] = [(w, h, str(k), s) in keys for w, h, k, s in zip(f["wallet"], f["tx_hash"], f["token_id"], f["side"])]
    return f


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallets", nargs="+", required=True)
    ap.add_argument("--db", default="data/pmresearch.duckdb")
    ap.add_argument("--per-wallet", type=int, default=150)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--workers", type=int, default=12, help="parallel requests (each takes ~1 s; the client's rate "
                                                            "limiter still applies)")
    ap.add_argument("--max-pages", type=int, default=4,
                    help="tape pages per fill (500 trades each, newest first from t + 301 s); the endpoint does not "
                         "stop at the start time, so this bounds the cost. A busy market whose next 5 minutes hold "
                         "more trades than this misses its earliest horizons (left missing, not guessed)")
    a = ap.parse_args()
    f = load(a.db, [w.lower() for w in a.wallets], a.per_wallet, a.seed)
    print(f"{len(f):,} sampled fills of {f['wallet'].nunique()} wallets", flush=True)
    ctx = Ctx(argparse.Namespace(config=None, log_level="WARNING", no_progress=True))
    client = ctx.light_client()
    if client.archive is not None:          # one hourly archive file is shared: serialise its writes
        lock, write = threading.Lock(), client.archive.write

        def locked_write(*args, **kw):
            with lock:
                return write(*args, **kw)
        client.archive.write = locked_write
    col = DataApiCollector(ctx.cfg, client, storage=None)
    failed, done = [0], [0]

    def one(r) -> dict | None:
        t = int(r.ts_unix)
        try:
            tape = col.trades(condition_id=r.condition_id, since=t, taker_only=True, mode="force",
                              now=t + max(HORIZONS) + 1, max_pages=a.max_pages)
        except Exception as exc:  # noqa: BLE001 - one fill must not stop the sample
            failed[0] += 1
            if failed[0] <= 5:
                print(f"tape failed {r.condition_id[:10]} {t}: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
            return None
        sgn = 1.0 if r.side == "BUY" else -1.0
        out = {"wallet": r.wallet, "condition_id": r.condition_id, "question": r.question, "cadence": r.cadence,
               "side": r.side, "price": r.price, "size": r.size, "usdc": r.usdc_size, "ts": t, "taker": r.taker,
               "secs_to_end": (pd.Timestamp(r.end_date).timestamp() - t) if pd.notna(r.end_date) else np.nan}
        if not tape.empty:
            tp = tape[pd.to_numeric(tape["ts_unix"], errors="coerce") > t].copy()
            tp["ts_unix"] = tp["ts_unix"].astype(int)
            oi = pd.to_numeric(tp["outcome_index"], errors="coerce")
            px = pd.to_numeric(tp["price"], errors="coerce")
            tp["p"] = np.where(oi == r.outcome_index, px, 1 - px)
            tp = tp.sort_values("ts_unix")
            oldest = pd.to_numeric(tape["ts_unix"], errors="coerce").min()
            for h in HORIZONS:
                x = tp[tp["ts_unix"] <= t + h]
                # the pages are contiguous from t + 301 back to `oldest`: a horizon is known if t + h >= oldest
                out[f"markout_{h}s"] = (sgn * (float(x["p"].iloc[-1]) - r.price)
                                        if (len(x) and (oldest <= t or t + h >= oldest)) else np.nan)
            out["tape_reaches_fill"] = bool(oldest <= t)
            out["tape_trades_5m"] = len(tp)
        if pd.notna(r.winning_outcome_index) and pd.notna(r.outcome_index):
            won = float(int(r.outcome_index) == int(r.winning_outcome_index))
            out["markout_end"] = sgn * (won - r.price)
        done[0] += 1
        if done[0] % 250 == 0:
            print(f"{done[0]}/{len(f)} fills", flush=True)
        return out

    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        rows = [x for x in ex.map(one, f.itertuples()) if x is not None]
    failed = failed[0]
    d = pd.DataFrame(rows)
    out_dir = Path(a.out)
    d.to_parquet(out_dir / "markout_fills.parquet", index=False)
    cols = [f"markout_{h}s" for h in HORIZONS] + ["markout_end"]
    summ = []
    for (w, tk), g in d.groupby(["wallet", "taker"]):
        r = {"wallet": w, "role": "taker" if tk else "maker", "fills": len(g), "usdc": g["usdc"].sum(),
             "buy_share": float((g["side"] == "BUY").mean())}
        for c in cols:
            v = g[[c, "size"]].dropna()
            r[c] = float((v[c] * v["size"]).sum() / v["size"].sum()) if len(v) else np.nan
            r[f"{c}_n"] = len(v)
        summ.append(r)
    pd.DataFrame(summ).to_csv(out_dir / "markout_summary.csv", index=False)
    print(f"written {out_dir / 'markout_fills.parquet'} ({len(d):,} fills, {failed} failed) and markout_summary.csv",
          flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
