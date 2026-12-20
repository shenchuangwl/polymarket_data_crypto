"""Wallet research, stage W1: which wallets form the sample, and why.

Reads the candidate list (reports/generated/wallet_research/sample_candidates.csv, made from the all-time Crypto PnL
leaderboard and official user-stats), the official daily PnL series (user_pnl_daily.parquet) and the local database
(reconciliation of the local ledger against the official all-time PnL, wallet metrics over the whole history).
Writes sample.csv and sample.md next to the inputs. Read-only; no network.

Rules (fixed before looking at strategies):
  tier A  full history fetched; in the sample when
            - official all-time Crypto leaderboard PnL >= 100k USDC and official economic PnL >= 100k,
            - the history is complete (reconciliation comparable) and the local ledger is within
              max(5% of the official figure, 1,000 USDC) of it (screening.max_pnl_gap_pct / _usd),
            - Crypto share of traded volume >= 0.5 (screening.min_crypto_share).
  tier B  millions of fills: a 3-day window in the middle of the profitable period (the 3 days up to the day the
          official cumulative PnL first reached half its final value); PnL from the official API only, so these are
          "profiled, not reconciled".

    .venv/bin/python scripts/wallet_sample.py
"""
from __future__ import annotations

import argparse
from pathlib import Path

import duckdb
import pandas as pd

OUT = Path("reports/generated/wallet_research")


def official_activity(series: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for w, g in series.groupby("wallet"):
        g = g.sort_values("timestamp").reset_index(drop=True)
        traded = g[g["trade_count"].diff() > 0]
        tmax = g["timestamp"].max()

        def chg(days: int) -> float:
            x = g[g["timestamp"] >= tmax - days * 86400]
            return float(x["economic_pnl"].iloc[-1] - x["economic_pnl"].iloc[0])

        rows.append({"wallet": w,
                     "first_trade_day": str(traded["date"].min()) if len(traded) else None,
                     "last_trade_day": str(traded["date"].max()) if len(traded) else None,
                     "active_days_official": int(len(traded)),
                     "pnl_last_30d": chg(30), "pnl_last_90d": chg(90),
                     "peak_economic_pnl": float(g["economic_pnl"].max()),
                     "below_peak": float(g["economic_pnl"].iloc[-1] - g["economic_pnl"].max())})
    return pd.DataFrame(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/pmresearch.duckdb")
    ap.add_argument("--gap-pct", type=float, default=0.05)
    ap.add_argument("--gap-usd", type=float, default=1000.0)
    ap.add_argument("--min-crypto-share", type=float, default=0.5)
    a = ap.parse_args()
    cand = pd.read_csv(OUT / "sample_candidates.csv")
    con = duckdb.connect(a.db, read_only=True)
    rec = con.execute("""
        select wallet, computed_value as local_total_pnl, api_value as official_economic_pnl, comparable,
               scope_note, computed_at_utc
        from pnl_reconciliation
        where computed_field = 'total_pnl_fifo+open_position_fees' and api_field = 'user_stats.economic_pnl'
        qualify row_number() over (partition by wallet order by computed_at_utc desc) = 1""").df()
    met = con.execute("""
        select wallet, crypto_share, crypto_updown_share, markets_traded, trade_count as local_fills,
               volume_usdc as local_volume, history_days, maker_ratio
        from wallet_metrics where window_name = 'all'
        qualify row_number() over (partition by wallet order by computed_at_utc desc) = 1""").df()
    fills = con.execute("select wallet, count(*) as window_fills, min(ts) as first_fill, max(ts) as last_fill "
                        "from activity where type = 'TRADE' group by wallet").df()
    series = pd.read_parquet(OUT / "user_pnl_daily.parquet")
    act = official_activity(series)
    s = (cand.merge(rec, on="wallet", how="left").merge(met, on="wallet", how="left")
         .merge(fills, on="wallet", how="left").merge(act, on="wallet", how="left"))
    gap = s["local_total_pnl"] - s["official_economic_pnl"]
    s["gap_pct"] = gap / s["official_economic_pnl"].abs() * 100
    tol = pd.concat([a.gap_pct * s["official_economic_pnl"].abs(), pd.Series(a.gap_usd, index=s.index)], axis=1).max(axis=1)
    s["reconciled"] = s["comparable"].fillna(False).astype(bool) & (gap.abs() <= tol)
    s["crypto_ok"] = s["crypto_share"] >= a.min_crypto_share
    s["in_sample"] = (s["tier"] == "A") & s["reconciled"] & s["crypto_ok"]
    reason = []
    for r in s.itertuples():
        if r.tier == "B":
            reason.append("tier B: profiled on a window, PnL official only")
        elif pd.isna(r.local_total_pnl):
            reason.append("not reconciled (no ledger)")
        elif not r.comparable:
            reason.append("history incomplete")
        elif not r.reconciled:
            reason.append(f"ledger off by {r.gap_pct:+.1f}%")
        elif not r.crypto_ok:
            reason.append(f"Crypto share {r.crypto_share:.2f}")
        else:
            reason.append("in sample")
    s["status"] = reason
    s.to_csv(OUT / "sample.csv", index=False)
    print(s.groupby(["tier", "status"]).size().to_string())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
