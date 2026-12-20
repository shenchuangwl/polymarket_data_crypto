"""Wallet research, stage W1: which wallets form the sample, and why.

Reads the candidate list (reports/generated/wallet_research/sample_candidates.csv, made from the all-time Crypto PnL
leaderboard and official user-stats), the official daily PnL series (user_pnl_daily.parquet) and the local database
(reconciliation of the local ledger against the official all-time PnL, wallet metrics over the whole history).
Writes sample.csv next to the inputs and, with --tables, the markdown tables of the W1 report. Read-only; no network.

Rules (fixed before looking at strategies):
  tier A  full history fetched; in the sample when
            - official all-time Crypto leaderboard PnL >= 100k USDC and official economic PnL >= 100k,
            - the history is complete (reconciliation comparable) and the local ledger is within
              max(5% of the official figure, 1,000 USDC) of it (screening.max_pnl_gap_pct / _usd),
            - Crypto share of traded volume >= 0.5 (screening.min_crypto_share), counted with the stored market
              classification OR the wider keyword list EXTRA_CRYPTO below (see the note there).
          Wallets that miss only the ledger tolerance, by at most WATCH_GAP_PCT, are labelled "watch list": profiled
          with that caveat, not in the sample.
  tier B  millions of fills: a 3-day window in the middle of the profitable period (the 3 days up to the day the
          official cumulative PnL first reached half its final value); PnL from the official API only, so these are
          "profiled, not reconciled".

Observables (all from /v2/activity and /v2/trades rows; tier A over the whole history, tier B inside its window):
  fills, volume, markets, buy share, MERGE / SPLIT / REDEEM / CONVERSION volume over fill volume, up/down share,
  5m+15m share, median buy price, and taker_share_est = /v2/trades rows / /v2/activity fills. The last one assumes
  /v2/trades returns taker fills only (the API default; the fetch sends no taker_only parameter), so it is an estimate.

    .venv/bin/python scripts/wallet_sample.py --tables docs/wallet_research/W1_tables.md
"""
from __future__ import annotations

import argparse
from pathlib import Path

import duckdb
import pandas as pd

OUT = Path("reports/generated/wallet_research")

# Added 2026-12-20 after the first run of this script: the stored classifier (config crypto_filter) only knows
# BTC/ETH/SOL/XRP by keyword or the Gamma "crypto" tag, and markets fetched by condition id carry no tags, so BNB,
# Dogecoin, Hyperliquid, "Ripple above $x", token public sales, FDV-after-launch and similar markets, which the
# official leaderboard counts as Crypto, were counted as non-Crypto. The stored classification (and with it the paper
# runs' market universe) is left unchanged; this list is used for the sample's Crypto share only. Bare "doge" and
# "coinbase" are left out on purpose (DOGE the US department; Coinbase the stock).
EXTRA_CRYPTO = (r"\b(bitcoin|btc|ethereum|eth|solana|sol|xrp|ripple|bnb|dogecoin|hyperliquid|hype|monad|crypto|fdv|"
                r"airdrop|zachxbt|memecoin|stablecoin|tether|usdt|binance|microstrategy|megaeth|pump\.fun|"
                r"public sale)\b")
WATCH_GAP_PCT = 10.0


def official_activity(series: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for w, g in series.groupby("wallet"):
        g = g.sort_values("timestamp").reset_index(drop=True)
        traded = g[g["trade_count"].diff().fillna(g["trade_count"]) > 0]   # first point: change from 0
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


def _f(v, fmt: str = "{:,.0f}") -> str:
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else fmt.format(v)


def _table(head: list[str], rows: list[list[str]]) -> str:
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


def _name(r) -> str:
    n = str(r.name)
    return "" if n.lower().startswith(r.wallet[:10].lower()) else n[:28]


def write_tables(s: pd.DataFrame, path: Path) -> None:
    """The W1 report tables, generated from sample.csv's columns (nothing typed by hand)."""
    a = s[s["tier"] == "A"].sort_values("rank_all")
    b = s[s["tier"] == "B"].sort_values("rank_all")
    t1 = [[_f(r.rank_all), _name(r), f"`{r.wallet}`", _f(r.economic_pnl), _f(r.local_total_pnl),
           _f(r.gap_pct, "{:+.1f}%"), _f(r.crypto_share, "{:.2f}") + " / " + _f(r.crypto_share_ext, "{:.2f}"),
           f"{str(r.first_fill)[:10]} .. {str(r.last_fill)[:10]}", _f(r.active_days_official),
           _f(r.pnl_last_30d), r.status] for r in a.itertuples()]
    t2 = [[_f(r.rank_all), _name(r), r.wallet[:10], r.tier, _f(r.fills), _f(r.fill_volume), _f(r.markets),
           _f(r.taker_share_est, "{:.2f}"), _f(r.buy_share, "{:.2f}"), _f(r.merge_ratio, "{:.2f}"),
           _f(r.split_ratio, "{:.2f}"), _f(r.redeem_ratio, "{:.2f}"), _f(r.conversion_ratio, "{:.2f}"),
           _f(r.updown_share_ext, "{:.2f}"), _f(r.m5_15_share, "{:.2f}"), _f(r.median_buy_price, "{:.2f}"),
           _f(r.reward_usdc), _f(r.maker_rebate_usdc)]
          for r in pd.concat([a[a["status"] == "in sample"], a[a["status"] != "in sample"], b]).itertuples()]
    t3 = [[_f(r.rank_all), _name(r), f"`{r.wallet}`", _f(r.economic_pnl), r.window, _f(r.activity_rows),
           _f(r.fills), "yes" if r.page_cap_hit else "no", f"{r.first_trade_day} .. {r.last_trade_day}",
           _f(r.pnl_last_30d)] for r in b.itertuples()]
    n = s.groupby(["tier", "status"]).size()
    text = "\n\n".join([
        "# W1 tables (generated by scripts/wallet_sample.py; do not edit by hand)",
        "Counts: " + "; ".join(f"{t} / {st}: {c}" for (t, st), c in n.items()),
        "## Table 1. Tier A: reconciliation and the sample rule",
        "PnL in USDC. Local = the local ledger over the full fetched history; gap = local vs official economic PnL. "
        "Crypto share = stored classification / with the wider keyword list. First and last fill from /v2/activity; "
        "active days and 30-day PnL from the official daily PnL series.",
        _table(["rank", "name", "wallet", "official economic PnL", "local ledger", "gap", "Crypto share",
                "first .. last fill", "active days", "PnL last 30d", "status"], t1),
        "## Table 2. Observables (tier A: whole history; tier B: its 3-day window)",
        "Ratios are USDC over fill volume. taker = /v2/trades rows over /v2/activity fills (estimate, see the "
        "script's docstring). up/down and 5m+15m are shares of fill volume. Rewards and maker rebates: REWARD and "
        "MAKER_REBATE activity rows, USDC.",
        _table(["rank", "name", "wallet", "tier", "fills", "fill volume", "markets", "taker (est.)", "buy share",
                "merge", "split", "redeem", "conversion", "up/down", "5m+15m", "median buy price", "rewards USDC",
                "maker rebates USDC"], t2),
        "## Table 3. Tier B: windows",
        _table(["rank", "name", "wallet", "official economic PnL", "window (UTC)", "activity rows", "fills",
                "page cap hit", "first .. last trading day (official)", "PnL last 30d"], t3)])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n")
    print(f"tables written to {path}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/pmresearch.duckdb")
    ap.add_argument("--gap-pct", type=float, default=0.05)
    ap.add_argument("--gap-usd", type=float, default=1000.0)
    ap.add_argument("--min-crypto-share", type=float, default=0.5)
    ap.add_argument("--tables", help="also write the report tables (markdown) to this path")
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
    win = pd.read_csv(OUT / "tierB_windows.csv")[["wallet", "start", "end"]]
    con.register("cand", cand[["wallet", "tier"]])
    con.register("win", win)
    fills = con.execute(f"""
        with x as (
          select x.*, m.condition_id as m_cid, coalesce(m.is_crypto, false) as is_crypto,
                 coalesce(m.is_updown, false) as is_updown, coalesce(m.cadence, '') as cadence,
                 lower(concat_ws(' ', m.question, m.slug, m.event_slug, m.series_slug)) as mtext
          from activity x join cand c using (wallet) left join win w using (wallet)
               left join markets m using (condition_id)
          where c.tier = 'A' or (x.ts_unix >= w.start and x.ts_unix < w."end")),
        f as (select * from x where type = 'TRADE')
        select wallet, count(*) as activity_rows, count(*) filter (where type = 'TRADE') as fills,
          min(ts) filter (where type = 'TRADE') as first_fill, max(ts) filter (where type = 'TRADE') as last_fill,
          sum(usdc_size) filter (where type = 'TRADE') as fill_volume,
          count(distinct condition_id) filter (where type = 'TRADE') as markets,
          sum(usdc_size) filter (where type = 'TRADE' and m_cid is not null)
            / sum(usdc_size) filter (where type = 'TRADE') as market_known_share,
          sum(usdc_size) filter (where type = 'TRADE' and (is_crypto or regexp_matches(mtext, '{EXTRA_CRYPTO}')))
            / sum(usdc_size) filter (where type = 'TRADE') as crypto_share_ext,
          sum(usdc_size) filter (where type = 'TRADE' and (is_updown or mtext like '%up or down%'))
            / sum(usdc_size) filter (where type = 'TRADE') as updown_share_ext,
          sum(usdc_size) filter (where type = 'TRADE' and cadence in ('5m', '15m'))
            / sum(usdc_size) filter (where type = 'TRADE') as m5_15_share,
          sum(usdc_size) filter (where type = 'TRADE' and side = 'BUY')
            / sum(usdc_size) filter (where type = 'TRADE') as buy_share,
          median(price) filter (where type = 'TRADE' and side = 'BUY') as median_buy_price,
          coalesce(sum(usdc_size) filter (where type = 'MERGE'), 0)
            / sum(usdc_size) filter (where type = 'TRADE') as merge_ratio,
          coalesce(sum(usdc_size) filter (where type = 'SPLIT'), 0)
            / sum(usdc_size) filter (where type = 'TRADE') as split_ratio,
          coalesce(sum(usdc_size) filter (where type = 'REDEEM'), 0)
            / sum(usdc_size) filter (where type = 'TRADE') as redeem_ratio,
          coalesce(sum(usdc_size) filter (where type = 'CONVERSION'), 0)
            / sum(usdc_size) filter (where type = 'TRADE') as conversion_ratio,
          coalesce(sum(usdc_size) filter (where type = 'REWARD'), 0) as reward_usdc,
          coalesce(sum(usdc_size) filter (where type = 'MAKER_REBATE'), 0) as maker_rebate_usdc
        from x group by wallet""").df()
    taker = con.execute("""
        select t.wallet, count(*) as taker_fills from trades t join cand c using (wallet) left join win w using (wallet)
        where c.tier = 'A' or (t.ts_unix >= w.start and t.ts_unix < w."end") group by t.wallet""").df()
    fills = fills.merge(taker, on="wallet", how="left")
    fills["taker_fills"] = fills["taker_fills"].fillna(0)
    fills["taker_share_est"] = fills["taker_fills"] / fills["fills"]
    series = pd.read_parquet(OUT / "user_pnl_daily.parquet")
    act = official_activity(series)
    s = (cand.merge(rec, on="wallet", how="left").merge(met, on="wallet", how="left")
         .merge(fills, on="wallet", how="left").merge(act, on="wallet", how="left"))
    gap = s["local_total_pnl"] - s["official_economic_pnl"]
    s["gap_pct"] = gap / s["official_economic_pnl"].abs() * 100
    tol = pd.concat([a.gap_pct * s["official_economic_pnl"].abs(), pd.Series(a.gap_usd, index=s.index)], axis=1).max(axis=1)
    s["reconciled"] = s["comparable"].fillna(False).astype(bool) & (gap.abs() <= tol)
    s["crypto_ok"] = (s["crypto_share"] >= a.min_crypto_share) | (s["crypto_share_ext"] >= a.min_crypto_share)
    s["in_sample"] = (s["tier"] == "A") & s["reconciled"] & s["crypto_ok"]
    reason = []
    for r in s.itertuples():
        if r.tier == "B":
            reason.append("tier B: profiled on a window, PnL official only")
        elif pd.isna(r.local_total_pnl):
            reason.append("not reconciled (no ledger)")
        elif not r.comparable:
            reason.append("history incomplete")
        elif not r.crypto_ok:
            reason.append(f"Crypto share {max(r.crypto_share, r.crypto_share_ext):.2f}")
        elif not r.reconciled:
            watch = " (watch list)" if abs(r.gap_pct) <= WATCH_GAP_PCT else ""
            reason.append(f"ledger off by {r.gap_pct:+.1f}%{watch}")
        else:
            reason.append("in sample")
    s["status"] = reason
    s["window"] = s["wallet"].map(win.set_index("wallet").apply(
        lambda r: f"{pd.Timestamp(r.start, unit='s'):%Y-%m-%d} .. {pd.Timestamp(r.end, unit='s'):%Y-%m-%d}", axis=1))
    s["page_cap_hit"] = s["activity_rows"] >= 500_000
    s.to_csv(OUT / "sample.csv", index=False)
    print(s.groupby(["tier", "status"]).size().to_string())
    if a.tables:
        write_tables(s, Path(a.tables))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
