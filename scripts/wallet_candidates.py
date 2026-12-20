"""Wallet research, stage W1, step 1: the candidate list and the inputs of scripts/wallet_sample.py.

Read-only public Data API calls only (no keys). Writes to --out (default reports/generated/wallet_research):
  leaderboard_crypto_<date>.parquet  all-time and 30-day Crypto PnL leaderboards (1,000 rows each)
  user_stats_top<N>_<date>.parquet   official user-stats of every all-time wallet with Crypto PnL >= 100k
  sample_candidates.csv              tier A and tier B candidates (rules below)
  user_pnl_daily.parquet             official daily PnL series (/v2/user-pnl, interval all, fidelity 1d)
  tierB_windows.csv                  3-day window per tier B wallet

Rules (as used on 2026-12-20):
  eligible  official economic PnL >= 100k, all-time Crypto leaderboard PnL >= 100k, and the leaderboard Crypto PnL is
            at least half of the economic PnL (crypto_ratio >= 0.5).
  tier A    the first 40 eligible wallets by all-time Crypto rank with <= 450k official trades (full history is
            fetched), plus the wallets of the earlier 30-day sample that are in the all-time list (--previous).
  tier B    the 10 eligible wallets with > 450k trades and the highest economic PnL (wallets already in tier A
            excluded); profiled on the 3 days up to the day their official cumulative PnL first reached half of its
            final value.

The database is not written (the leaderboard command would overwrite the wallets table's 30-day ranks).

    .venv/bin/python scripts/wallet_candidates.py [--out DIR]
then fetch (pmresearch fetch-wallet for tier A, scripts/fetch_wallet_window.py for tier B), run pnl and metrics for
tier A, and scripts/wallet_sample.py.
"""
from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from pmresearch.cli import Ctx
from pmresearch.collectors.data_api import DataApiCollector

PREVIOUS = ["0x6916cc00aa1c3e75ecf4081df7cae7d2f3592fd4", "0xa1637e689a20a163ff07daab425c610c5ea44dd3",
            "0xbc0a6581980c9285c8ed1e2bc9c5efd3302135cd", "0x861f4149171db053c73382c40d2c7e5408fd177d",
            "0x027e587a1086809d1a00f22216bef6a808f1c97f", "0xab155a20ff29debee4128e9dd1ea6ab8541c46e5"]
STAT_FIELDS = ["economic_pnl", "realized_pnl", "unrealized_pnl", "trade_count", "volume_usdc", "wallet_income",
               "fees_paid"]
PNL_FIELDS = ("timestamp", "economic_pnl", "realized_pnl", "trade_count", "volume_usdc", "wallet_income")


def daily_series(cl, d: DataApiCollector, wallets: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for r in wallets.itertuples():
        p = cl.get_json(d.ep("user_pnl"), {"user": r.wallet, "interval": "all", "fidelity": "1d"}).payload
        for pt in (p.get("data") or p).get("points") or []:
            rows.append({"wallet": r.wallet, "name": r.name, **{k: pt.get(k) for k in PNL_FIELDS}})
    s = pd.DataFrame(rows)
    s["date"] = pd.to_datetime(s["timestamp"], unit="s").dt.date
    return s


def mid_windows(series: pd.DataFrame, days: int = 3) -> pd.DataFrame:
    out = []
    for w, g in series.sort_values(["wallet", "timestamp"]).groupby("wallet"):
        g = g.reset_index(drop=True)
        final = g["economic_pnl"].iloc[-1]
        i = g.index[g["economic_pnl"] >= 0.5 * final][0]
        end = int(g["timestamp"].iloc[i]) + 86400          # end of the midpoint day
        start = end - days * 86400
        j = max(i - days, 0)
        out.append({"wallet": w, "name": str(g["name"].iloc[0])[:28], "mid_day": g["date"].iloc[i],
                    "start": start, "end": end, "start_utc": pd.Timestamp(start, unit="s"),
                    "end_utc": pd.Timestamp(end, unit="s"),
                    "trades_3d": int(g["trade_count"].iloc[i] - g["trade_count"].iloc[j]),
                    "official_pnl_3d": round(g["economic_pnl"].iloc[i] - g["economic_pnl"].iloc[j])})
    return pd.DataFrame(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="reports/generated/wallet_research")
    ap.add_argument("--min-pnl", type=float, default=1e5)
    ap.add_argument("--max-trades-a", type=int, default=450_000)
    ap.add_argument("--n-a", type=int, default=40)
    ap.add_argument("--n-b", type=int, default=10)
    ap.add_argument("--previous", nargs="*", default=PREVIOUS)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    ctx = Ctx(argparse.Namespace(config=None, log_level="WARNING", no_progress=True))
    cl = ctx.light_client()
    d = DataApiCollector(ctx.cfg, cl, None)

    lb = pd.concat([d.leaderboard(win, "crypto", "PNL", max_pages=2, force=True) for win in ("all", "30d")])
    lb.to_parquet(out / f"leaderboard_crypto_{day}.parquet")
    top = lb[(lb["window_name"] == "all") & (lb["pnl"] >= a.min_pnl)].sort_values("rank")
    print(f"leaderboards: {lb.groupby('window_name').size().to_dict()}; all-time Crypto PnL >= {a.min_pnl:,.0f}: "
          f"{len(top)}", flush=True)

    rows = []
    for r in top.itertuples():
        try:
            s = d.user_stats(r.wallet)
        except Exception as exc:  # noqa: BLE001 - one wallet must not stop the list; it is kept with no stats
            s = {"_err": str(exc)[:100]}
        atp = s.get("all_time_pnl") or {}
        rows.append({"rank_all": r.rank, "wallet": r.wallet, "name": r.name, "lb_crypto_pnl": r.pnl,
                     "lb_crypto_volume": r.volume, "trades": s.get("trades"), "join_date": s.get("join_date"),
                     "biggest_win": s.get("biggest_win"), "stats_json": json.dumps(s, default=str),
                     **{k: atp.get(k) for k in STAT_FIELDS}})
    u = pd.DataFrame(rows)
    u.to_parquet(out / f"user_stats_top{len(u)}_{day}.parquet")

    u["crypto_ratio"] = u["lb_crypto_pnl"] / u["economic_pnl"]
    elig = u[(u["economic_pnl"] >= a.min_pnl) & (u["lb_crypto_pnl"] >= a.min_pnl) & (u["crypto_ratio"] >= 0.5)]
    elig = elig.sort_values("rank_all")
    tier_a = elig[elig["trade_count"] <= a.max_trades_a].head(a.n_a).assign(
        tier="A", rule=f"top {a.n_a} by all-time Crypto PnL rank, <={a.max_trades_a // 1000}k trades")
    prev = u[u["wallet"].isin(a.previous) & ~u["wallet"].isin(tier_a["wallet"])].assign(
        tier="A", rule="earlier sample (30-day leaderboard), full history already fetched")
    hf = elig[(elig["trade_count"] > a.max_trades_a) & ~elig["wallet"].isin(prev["wallet"])]
    tier_b = hf.sort_values("economic_pnl", ascending=False).head(a.n_b).assign(
        tier="B", rule=f"top {a.n_b} by official all-time PnL among >{a.max_trades_a // 1000}k trades: 3-day window "
                       "in the middle of the profitable period")
    cand = pd.concat([tier_a, prev, tier_b], ignore_index=True)
    cols = ["tier", "rule", "rank_all", "wallet", "name", "lb_crypto_pnl", "economic_pnl", "crypto_ratio",
            "trade_count", "volume_usdc"]
    cand[cols].to_csv(out / "sample_candidates.csv", index=False)
    print(f"user-stats: {len(u)}; economic >= {a.min_pnl:,.0f}: {(u['economic_pnl'] >= a.min_pnl).sum()}; "
          f"eligible: {len(elig)} ({(elig['trade_count'] <= a.max_trades_a).sum()} with <= {a.max_trades_a:,} "
          f"trades); candidates: {cand.groupby('tier').size().to_dict()}; previous not in the all-time list: "
          f"{sorted(set(a.previous) - set(u['wallet']))}", flush=True)

    series = daily_series(cl, d, cand)
    series.to_parquet(out / "user_pnl_daily.parquet")
    mid_windows(series[series["wallet"].isin(tier_b["wallet"])]).to_csv(out / "tierB_windows.csv", index=False)
    print(f"daily series: {series['wallet'].nunique()} wallets; tier B windows written", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
