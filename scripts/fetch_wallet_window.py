"""Fetch trades and activity of wallets inside a fixed UTC window [start, end) (read-only public Data API).

Used for wallets whose whole history is too large to fetch (millions of fills): their behaviour is profiled on a
window and their PnL is taken from the official API only. Input: a CSV with columns wallet, start, end (unix seconds).

    .venv/bin/python scripts/fetch_wallet_window.py reports/generated/wallet_research/tierB_windows.csv
"""
from __future__ import annotations

import argparse
import sys

import pandas as pd

from pmresearch.cli import Ctx
from pmresearch.collectors.data_api import DataApiCollector


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("windows_csv")
    ap.add_argument("--max-pages", type=int, default=1000)
    a = ap.parse_args()
    ctx = Ctx(argparse.Namespace(config=None, log_level="INFO", no_progress=True))
    d = DataApiCollector(ctx.cfg, ctx.client, ctx.storage)
    w = pd.read_csv(a.windows_csv)
    failed = 0
    for r in w.itertuples():
        try:
            out = d.fetch_wallet(r.wallet, start=int(r.start), now=int(r.end), max_pages=a.max_pages)
        except Exception as exc:  # noqa: BLE001 - one wallet must not stop the batch; re-run to continue it
            failed += 1
            print(f"{r.wallet}: FAILED {type(exc).__name__}: {str(exc)[:160]}", flush=True)
            continue
        trunc = [k for k in ("trades_window", "activity_window") if getattr(out.get(k), "truncated", False)]
        print(f"{r.wallet}: window {pd.Timestamp(int(r.start), unit='s')} .. {pd.Timestamp(int(r.end), unit='s')} "
              f"trades={len(out['trades'])} activity={len(out['activity'])}"
              + (f" TRUNCATED: {trunc}" if trunc else ""), flush=True)
    return 1 if failed == len(w) else 0


if __name__ == "__main__":
    sys.exit(main())
