"""Wallet research, stage W2: when, relative to a market's end, did a wallet buy, and how did those buys do?

Every BUY fill (tier A: whole history; tier B: inside its window) gets secs_to_end = market end (Gamma end date) minus
the fill time. Up/down rounds and other markets are kept apart. Per wallet and bucket of secs_to_end:
  after_end (<= 0 s), 1-10 s, 11-60 s, 61-240 s, > 240 s
the share of buy USDC, the VWAP paid, the share of shares that won, and PnL per share (won - price; resolved markets
only, fees not included).

A buy after the end of an up/down round is made when the deciding price is already printed but the market has not
resolved yet; a high win rate at prices far from 1 there points to trading on the known outcome against quotes left
in the book (inference: the order book itself is not public history).

Reads the database once (read-only). Writes reports/generated/wallet_research/fill_timing.csv.

    .venv/bin/python scripts/wallet_fill_timing.py --wallets 0x... 0x...
"""
from __future__ import annotations

import argparse
from pathlib import Path

import duckdb
import pandas as pd

OUT = Path("reports/generated/wallet_research")
BINS = [-10**9, 0, 10, 60, 240, 10**12]
LABELS = ["after_end", "1-10s", "11-60s", "61-240s", ">240s"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallets", nargs="+", required=True)
    ap.add_argument("--db", default="data/pmresearch.duckdb")
    a = ap.parse_args()
    wpath = OUT / "tierB_windows.csv"
    win = pd.read_csv(wpath)[["wallet", "start", "end"]] if wpath.exists() else pd.DataFrame(
        columns=["wallet", "start", "end"])
    con = duckdb.connect(a.db, read_only=True)
    con.register("w", pd.DataFrame({"wallet": [x.lower() for x in a.wallets]}))
    con.register("win", win)
    b = con.execute("""
        select x.wallet, x.price, x.size, x.usdc_size, x.ts_unix,
               epoch(m.end_date) - x.ts_unix as secs_to_end,
               lower(m.question) like '%up or down%' as updown,
               case when m.winning_outcome_index is null then null
                    else (x.outcome_index = m.winning_outcome_index)::int end as won
        from activity x join w using (wallet) left join win using (wallet) join markets m using (condition_id)
        where x.type = 'TRADE' and upper(x.side) = 'BUY' and m.end_date is not null
          and (win.start is null or (x.ts_unix >= win.start and x.ts_unix < win."end"))""").df()
    con.close()
    b["bucket"] = pd.cut(b["secs_to_end"], BINS, labels=LABELS)
    rows = []
    for (w, ud), g in b.groupby(["wallet", "updown"]):
        tot = g["usdc_size"].sum()
        for bk, x in g.groupby("bucket", observed=True):
            r = x[x["won"].notna()]
            rows.append({"wallet": w, "updown": bool(ud), "bucket": bk, "fills": len(x),
                         "usdc_share": x["usdc_size"].sum() / tot if tot else None,
                         "vwap": (x["price"] * x["size"]).sum() / x["size"].sum(),
                         "won_share": (r["won"] * r["size"]).sum() / r["size"].sum() if len(r) else None,
                         "pnl_per_share": ((r["won"] - r["price"]) * r["size"]).sum() / r["size"].sum() if len(r) else None,
                         "pnl": ((r["won"] - r["price"]) * r["size"]).sum() if len(r) else None})
    out = pd.DataFrame(rows)
    out.to_csv(OUT / "fill_timing.csv", index=False)
    print(f"{len(b):,} buy fills of {b['wallet'].nunique()} wallets; written {OUT / 'fill_timing.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
