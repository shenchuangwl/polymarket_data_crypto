"""Wallet research, stage W3: market-wide tests of the candidate strategies on the tapes from wallet_w3_fetch.py.

Every row of a tape is one taker fill (/v2/trades, all wallets). A fill moves exposure between two parties: the taker
and the resting maker. In a binary market, long outcome 0 at p is the same exposure as short outcome 1 at 1 - p, so
each fill is read from the side of whoever GAINED exposure to the favourite (the outcome priced >= 0.5 in that fill):
  fav_price  = max(y, 1 - y), y = the fill's price of outcome 0 (price, or 1 - price for an outcome-1 fill);
  fav_won    = the favourite of that fill is the winning outcome;
  role       = taker if the taker gained favourite exposure (bought the favourite or sold the longshot), else maker
               (the resting order, including mint matches where the maker bought the favourite while the taker
               bought the longshot);
  fee_ps     = taker fee per share, rate * p * (1 - p) (power model, exponent 1), only for the taker role. Ladders use
               the market's Gamma fee schedule when fees are enabled (a fetch-time snapshot); up/down rounds use the
               dated schedule of config fees.schedule (UNVERIFIED values, as in the backtest). Maker rebates: none.
  edge       = fav_won - fav_price - fee_ps per share; return = edge / price per USDC.
Standard errors are clustered (ladders: by resolution day, since every strike and asset of a day moves together;
rounds: by round end time) with a ratio estimator. A cell with no loss has a tiny standard error that says nothing
about the tail, so `lost_markets` and a Wilson bound on the per-market win rate are shown too.

Tests
  P2  ladders: favourite price band x hours to the end; the P2 cell is 0.90-0.97 and 24-96 h. Compared with the P2
      wallets' own buys in the same cells (activity table, daily "above" markets). A one-trade-per-strike proxy rule
      (first print in the cell buys 100 USDC at the print price) gives daily PnL, worst day and drawdown.
  L1  post-end: fills in the first 300 s after an up/down round ended, by seconds after the end, favourite price and
      role, per month; the pre-end minute for comparison.
  P1/P3 touch-fill pairs: at the window start, read the outcome-0 price y0 from the first fill, rest bids at y0 - d on
      outcome 0 and (1 - y0) - d on outcome 1 (pair cost 1 - 2d). A bid fills when a later fill in the window prices
      that outcome strictly below the bid with the taker on the selling side of it (no queue model: an upper bound on
      fills, but a one-sided fill keeps its real outcome, so adverse selection is in). Both legs: +2d per pair; one
      leg: won - bid; none: 0. Rounds: window from the start + 5 s to 240 s before the end (P3); ladders: 72 h to
      1 h before the end, strikes with 0.15 <= y0 <= 0.85 (P1).

Writes CSV tables to --out (default reports/generated/wallet_research/w3) and the Markdown evidence file
docs/wallet_research/W3_evidence.md. Read-only; the DuckDB file is opened read-only once for the wallet comparison and
the fee schedule needs only the config.

    .venv/bin/python scripts/wallet_w3_tests.py [--data data/w3]
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

from pmresearch.backtest.models import FeeModel, market_family
from pmresearch.config import load_config
from pmresearch.ladder_model import parse_strike
from pmresearch.market_calibration import wilson_lower

FAV_BANDS = [0.5, 0.7, 0.8, 0.85, 0.9, 0.93, 0.95, 0.97, 0.99, 1.0001]
HOUR_BANDS = [0, 1, 6, 24, 48, 96, 1e9]
HOUR_LABELS = ["0-1h", "1-6h", "6-24h", "24-48h", "48-96h", ">96h"]
POST_FAV = [0.5, 0.9, 0.95, 0.98, 0.99, 0.995, 1.0001]
POST_SECS = [-60, 0, 10, 30, 60, 120, 300]
POST_LABELS = ["pre 60-0s", "0-10s", "10-30s", "30-60s", "60-120s", "120-300s"]
CADENCE_S = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400}
TAPE_COLS = ["trade_uid", "condition_id", "wallet", "side", "outcome_index", "price", "size", "ts_unix"]
DAILY_ABOVE = re.compile(r"above \$?[\d,\.]+ on [A-Z][a-z]+ \d{1,2}(, \d{4})?\?$")


# ------------------------------------------------------------------------------------------------------- helpers
def load_tapes(d: Path) -> pd.DataFrame:
    fs = sorted(d.glob("*.parquet"))
    if not fs:
        return pd.DataFrame(columns=TAPE_COLS)
    t = pd.concat([pd.read_parquet(f, columns=TAPE_COLS) for f in fs], ignore_index=True)
    t = t[t["trade_uid"].notna()].drop_duplicates("trade_uid")
    t["side"] = t["side"].astype(str).str.upper()
    t["outcome_index"] = pd.to_numeric(t["outcome_index"], errors="coerce")
    t = t[t["side"].isin(["BUY", "SELL"]) & t["outcome_index"].isin([0, 1]) & (t["size"] > 0)
          & (t["price"] > 0) & (t["price"] < 1)]
    t["outcome_index"] = t["outcome_index"].astype(int)
    t["ts_unix"] = t["ts_unix"].astype("int64")
    return t.reset_index(drop=True)


def exposure_view(t: pd.DataFrame) -> pd.DataFrame:
    """Adds y (outcome-0 price), fav_price, fav_won, role, taker_dir (+1 when the taker gained outcome-0 exposure)."""
    oi0 = t["outcome_index"].to_numpy() == 0
    buy = t["side"].to_numpy() == "BUY"
    y = np.where(oi0, t["price"], 1 - t["price"])
    fav0 = y >= 0.5
    w = t["winning_outcome_index"].astype(int).to_numpy()
    taker_gains0 = (oi0 & buy) | (~oi0 & ~buy)
    t = t.assign(y=y, fav_price=np.where(fav0, y, 1 - y), fav_won=np.where(fav0, w == 0, w == 1).astype(float),
                 role=np.where(taker_gains0 == fav0, "taker", "maker"), taker_dir=np.where(taker_gains0, 1, -1))
    return t


def cell_stats(x: pd.DataFrame, by: list[str], cluster: str) -> pd.DataFrame:
    x = x.assign(pnl=x["size"] * (x["fav_won"] - x["fav_price"] - x["fee_ps"]), cost=x["size"] * x["fav_price"],
                 wsh=x["size"] * x["fav_won"], fee=x["size"] * x["fee_ps"])
    rows = []
    for key, g in x.groupby(by, observed=True, sort=True):
        W = g["size"].sum()
        if W <= 0:
            continue
        e = g["pnl"].sum() / W
        c = g.groupby(cluster).agg(S=("pnl", "sum"), W=("size", "sum"))
        G = len(c)
        se = float(np.sqrt(((c["S"] - e * c["W"]) ** 2).sum() * G / (G - 1)) / W) if G > 1 else np.nan
        pm = g.groupby("condition_id").agg(won=("fav_won", "max"), lost=("fav_won", "min"))
        n_m = len(pm)
        wins = int((pm["lost"] > 0).sum())          # markets where every fill in the cell was on a winning favourite
        rows.append({**dict(zip(by, key if isinstance(key, tuple) else (key,))),
                     "fills": len(g), "markets": n_m, "clusters": G, "usdc": round(g["cost"].sum()),
                     "avg_price": g["cost"].sum() / W, "win_rate": g["wsh"].sum() / W,
                     "fee_c": 100 * g["fee"].sum() / W, "edge_c": 100 * e, "se_c": 100 * se if se == se else np.nan,
                     "t": e / se if se == se and se > 1e-5 else np.nan, "ret_per_usdc": g["pnl"].sum() / g["cost"].sum(),
                     "lost_markets": n_m - wins, "market_win_lb95": wilson_lower(wins, n_m)})
    return pd.DataFrame(rows)


def md(df: pd.DataFrame, cols: list[str] | None = None, fmt: dict | None = None) -> str:
    if df is None or df.empty:
        return "(no rows)"
    d = df[cols] if cols else df
    fmt = fmt or {}
    out = ["| " + " | ".join(d.columns) + " |", "|" + "|".join("---" for _ in d.columns) + "|"]
    for r in d.itertuples(index=False):
        cells = []
        for c, v in zip(d.columns, r):
            if isinstance(v, (float, np.floating)):
                f = fmt.get(c, "{:.3f}" if abs(v) < 10 else "{:,.0f}")
                cells.append("" if pd.isna(v) else f.format(v))
            elif isinstance(v, (int, np.integer)):
                cells.append(f"{v:,}")
            else:
                cells.append(str(v))
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


FMT = {"avg_price": "{:.3f}", "win_rate": "{:.3f}", "fee_c": "{:.2f}", "edge_c": "{:+.2f}", "se_c": "{:.2f}",
       "t": "{:+.1f}", "ret_per_usdc": "{:+.3f}", "market_win_lb95": "{:.3f}", "usdc": "{:,.0f}",
       "mean_c": "{:+.2f}", "both_rate": "{:.2f}", "one_rate": "{:.2f}", "one_win": "{:.2f}",
       "usdc_per_round": "{:,.0f}", "d": "{:.2f}", "pnl": "{:+,.0f}", "worst_day": "{:+,.0f}",
       "max_dd": "{:,.0f}", "trade_win": "{:.3f}", "ret": "{:+.3f}"}


# ---------------------------------------------------------------------------------------------------------- P2
def ladder_fills(data: Path) -> pd.DataFrame:
    lm = pd.read_parquet(data / "ladder_markets.parquet")
    lm = lm[lm["winning_outcome_index"].notna()].copy()
    lm["strike"] = lm["question"].map(parse_strike)      # re-parsed: early files missed the "K" in "$112K"
    lm["end_unix"] = pd.to_datetime(lm["end_date"], utc=True).map(lambda x: int(x.timestamp()))
    lm["fee_coef"] = np.where(lm["fees_enabled"].fillna(False), pd.to_numeric(lm["fee_rate"], errors="coerce").fillna(0), 0.0)
    t = load_tapes(data / "ladder_trades")
    t = t.merge(lm[["condition_id", "winning_outcome_index", "end_unix", "asset", "day", "event_slug", "fee_coef",
                    "strike"]], on="condition_id")
    t = exposure_view(t)
    t["hours_to_end"] = (t["end_unix"] - t["ts_unix"]) / 3600
    t = t[t["hours_to_end"] > 0]
    t["fee_ps"] = np.where(t["role"] == "taker", t["fee_coef"] * t["fav_price"] * (1 - t["fav_price"]), 0.0)
    t["fav_band"] = pd.cut(t["fav_price"], FAV_BANDS, right=False)
    t["h_band"] = pd.cut(t["hours_to_end"], HOUR_BANDS, labels=HOUR_LABELS, right=False)
    t["month"] = pd.to_datetime(t["end_unix"], unit="s").dt.strftime("%Y-%m")
    t["quarter"] = pd.to_datetime(t["end_unix"], unit="s").dt.to_period("Q").astype(str)
    return t


def wallet_names(labels: str, sample: Path, code: str) -> dict[str, str]:
    """Wallets labelled `code` in the W2 labels file, with their names from the W1 sample table."""
    lab = pd.read_csv(labels)
    smp = pd.read_csv(sample, usecols=["wallet", "name"])
    names = dict(zip(smp["wallet"], smp["name"]))
    return {w: str(names.get(w, w[:10])) for w in lab.loc[lab["code"] == code, "wallet"]}


def wallet_cells(db: str, wallets: dict[str, str]) -> pd.DataFrame:
    """The given wallets' own buys in daily 'above' markets, read in the favourite view of their fill."""
    con = duckdb.connect(db, read_only=True)
    w = con.execute("""SELECT a.wallet, a.condition_id, a.outcome_index, a.price, a.size, a.ts_unix, m.question,
                              epoch(m.end_date)::BIGINT AS end_unix, m.winning_outcome_index
                       FROM activity a JOIN markets m USING (condition_id)
                       WHERE a.wallet IN (SELECT unnest(?)) AND a.type = 'TRADE' AND a.side = 'BUY'
                         AND m.winning_outcome_index IS NOT NULL AND a.price > 0 AND a.price < 1""",
                    [list(wallets)]).df()
    con.close()
    w = w[w["question"].str.contains(DAILY_ABOVE)].copy()
    w["side"] = "BUY"
    w["outcome_index"] = w["outcome_index"].astype(int)
    w = exposure_view(w)
    w = w[w["role"] == "taker"]                       # the wallet itself bought the favourite (role is from its side)
    w["hours_to_end"] = (w["end_unix"] - w["ts_unix"]) / 3600
    w = w[w["hours_to_end"] > 0]
    w["fee_ps"] = 0.0
    w["fav_band"] = pd.cut(w["fav_price"], FAV_BANDS, right=False)
    w["h_band"] = pd.cut(w["hours_to_end"], HOUR_BANDS, labels=HOUR_LABELS, right=False)
    w["day"] = pd.to_datetime(w["end_unix"], unit="s").dt.strftime("%Y-%m-%d")
    w["quarter"] = pd.to_datetime(w["end_unix"], unit="s").dt.to_period("Q").astype(str)
    w["name"] = w["wallet"].map(wallets)
    return w


def p2_rule(t: pd.DataFrame, lo: float, hi: float, h_lo: float, h_hi: float, stake: float, slip: float) -> pd.DataFrame:
    """One trade per strike: the first fill with the favourite in [lo, hi) between h_hi and h_lo hours before the
    end buys `stake` USDC of the favourite at that fill's price + slip (no fee)."""
    c = t[(t["fav_price"] >= lo) & (t["fav_price"] < hi) & (t["hours_to_end"] >= h_lo) & (t["hours_to_end"] < h_hi)]
    first = c.sort_values("ts_unix").groupby("condition_id", as_index=False).first()
    px = (first["fav_price"] + slip).clip(upper=0.999)
    first["pnl"] = stake / px * first["fav_won"] - stake
    return first


def prior_change(t: pd.DataFrame, secs: int) -> pd.Series:
    """Favourite price of each fill minus the share-weighted price of the same strike over the previous `secs`
    seconds (fills strictly before it); NaN when there was none."""
    t = t.sort_values(["condition_id", "ts_unix"])
    gid = t["condition_id"].astype("category").cat.codes.astype(np.int64).to_numpy()
    key = gid * 10_000_000_000 + t["ts_unix"].to_numpy()
    c1 = np.concatenate([[0], np.cumsum(t["size"].to_numpy())])
    c2 = np.concatenate([[0], np.cumsum((t["y"] * t["size"]).to_numpy())])
    i = np.arange(len(t))
    st = np.searchsorted(key, key - secs, side="left")
    s1, s2 = c1[i] - c1[st], c2[i] - c2[st]
    vw = np.where(s1 > 0, s2 / np.where(s1 > 0, s1, 1), np.nan)
    y = t["y"].to_numpy()
    return pd.Series(np.where(y >= 0.5, y - vw, vw - y), index=t.index)


def implied_distance(t: pd.DataFrame) -> pd.Series:
    """|ln(strike / S)| / sqrt(days to the end), S = the ladder's own implied spot: per event and 15-minute bin, the
    strike where the last outcome-0 prices of neighbouring strikes cross 0.5 (linear interpolation), taken from an
    earlier bin than the fill (up to 2 hours back)."""
    t = t.assign(bin=t["ts_unix"] // 900)
    last = t.sort_values("ts_unix").groupby(["event_slug", "bin", "strike"], as_index=False)["y"].last()

    def cross(g: pd.DataFrame) -> float:
        g = g.sort_values("strike")
        k, y = g["strike"].to_numpy(), g["y"].to_numpy()
        for j in range(len(k) - 1):
            if y[j] >= 0.5 >= y[j + 1] and y[j] > y[j + 1]:
                return k[j] + (y[j] - 0.5) / (y[j] - y[j + 1]) * (k[j + 1] - k[j])
        return np.nan
    s = last.groupby(["event_slug", "bin"]).apply(cross, include_groups=False).rename("S").reset_index().dropna()
    s["bin"] = s["bin"] + 1
    m = pd.merge_asof(t.reset_index().sort_values("bin"), s.sort_values("bin"), on="bin", by="event_slug",
                      direction="backward", tolerance=8).set_index("index")
    return (np.abs(np.log(m["strike"] / m["S"])) / np.sqrt(m["hours_to_end"] / 24)).reindex(t.index)


def rule_summary(tr: pd.DataFrame, by: str | None) -> pd.DataFrame:
    rows = []
    groups = [("all", tr)] if by is None else list(tr.groupby(by))
    for k, g in groups:
        daily = g.groupby("day")["pnl"].sum().sort_index()
        eq = daily.cumsum()
        rows.append({"group": k, "trades": len(g), "days": len(daily), "trade_win": g["fav_won"].mean(),
                     "pnl": g["pnl"].sum(), "ret": g["pnl"].sum() / (100 * len(g)), "worst_day": daily.min(),
                     "lost_trades": int((g["fav_won"] == 0).sum()), "max_dd": float((eq.cummax() - eq).max())})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------------------------------------- L1
def postend_fills(data: Path, cfg) -> pd.DataFrame:
    pm = pd.read_parquet(data / "postend_markets.parquet")
    pm["end_unix"] = pd.to_datetime(pm["end_date"]).map(lambda x: int(pd.Timestamp(x).tz_localize(None).timestamp()))
    t = load_tapes(data / "postend_trades")
    t = t.merge(pm[["condition_id", "winning_outcome_index", "end_unix", "cadence", "crypto_asset"]], on="condition_id")
    t = exposure_view(t)
    t["secs_after"] = t["ts_unix"] - t["end_unix"]
    t = t[(t["secs_after"] > -60) & (t["secs_after"] <= 300)]
    fm = FeeModel.from_config(cfg)
    t["family"] = [market_family(True, a, True, c) for a, c in zip(t["crypto_asset"], t["cadence"])]
    t["dkey"] = t["ts_unix"] // 86400
    coef = {}
    for fam, dk in t[["family", "dkey"]].drop_duplicates().itertuples(index=False):
        s = fm.scheduled(int(dk) * 86400 * 1000 + 43_200_000, fam)
        coef[(fam, dk)] = float(s.get("taker_coefficient") or 0) if s else 0.0
    t["fee_coef"] = [coef[(f, d)] for f, d in zip(t["family"], t["dkey"])]
    t["fee_ps"] = np.where(t["role"] == "taker", t["fee_coef"] * t["fav_price"] * (1 - t["fav_price"]), 0.0)
    t["s_band"] = pd.cut(t["secs_after"], POST_SECS, labels=POST_LABELS, right=True)
    t["fav_band"] = pd.cut(t["fav_price"], POST_FAV, right=False)
    t["month"] = pd.to_datetime(t["end_unix"], unit="s").dt.strftime("%Y-%m")
    return t, pm


PERIODS = [("A 2025-10..2026-04", "2025-01", "2026-04"), ("B 2026-05..2026-10", "2026-05", "2026-10"),
           ("C 2026-11..2026-12", "2026-11", "2026-12")]


def period_of(month: pd.Series) -> pd.Series:
    out = pd.Series("", index=month.index)
    for name, lo, hi in PERIODS:
        out[(month >= lo) & (month <= hi)] = name
    return out


def resolution_delay(db: str) -> pd.DataFrame:
    """Median minutes from the round end to the market's closed time (Gamma closedTime), up/down rounds in the
    local catalogue, by month and cadence."""
    con = duckdb.connect(db, read_only=True)
    d = con.execute("""SELECT strftime(end_date, '%Y-%m') AS month, cadence,
                              median(epoch(closed_time) - epoch(end_date)) / 60 AS delay_min, count(*) AS rounds
                       FROM markets WHERE is_updown AND is_crypto AND closed_time IS NOT NULL
                         AND cadence IN ('5m', '15m', '1h', '4h') AND end_date >= '2025-09-01'
                       GROUP BY 1, 2 ORDER BY 1, 2""").df()
    con.close()
    return d.pivot(index="month", columns="cadence", values="delay_min").reset_index()


def postend_wallets(db: str, wallets: dict[str, str]) -> pd.DataFrame:
    """Seconds after the round end of the L1 / L2 wallets' buys made after the end, by cadence."""
    con = duckdb.connect(db, read_only=True)
    d = con.execute("""SELECT a.wallet, m.cadence, a.ts_unix - epoch(m.end_date) AS secs_after, a.usdc_size
                       FROM activity a JOIN markets m USING (condition_id)
                       WHERE a.wallet IN (SELECT unnest(?)) AND a.type = 'TRADE' AND a.side = 'BUY' AND m.is_updown
                         AND a.ts_unix > epoch(m.end_date)""", [list(wallets)]).df()
    con.close()
    d["name"] = d["wallet"].map(wallets)
    return d.groupby(["name", "cadence"]).agg(fills=("usdc_size", "size"), usdc=("usdc_size", "sum"),
                                              p50_s=("secs_after", "median"),
                                              p90_s=("secs_after", lambda x: x.quantile(0.9))).reset_index()


# ------------------------------------------------------------------------------------------------------ pairs
def touch_pairs(t: pd.DataFrame, win: pd.DataFrame, ds: list[float], y_lo: float, y_hi: float) -> pd.DataFrame:
    """win: condition_id, t0, t1, won0 (outcome 0 won), month. One row per (market, d)."""
    x = t.merge(win, on="condition_id")
    x = x[(x["ts_unix"] >= x["t0"]) & (x["ts_unix"] <= x["t1"])].sort_values(["condition_id", "ts_unix"])
    anchor = x.groupby("condition_id", as_index=False).first()[["condition_id", "y", "ts_unix"]]
    anchor = anchor.rename(columns={"y": "y0", "ts_unix": "ta"})
    anchor = anchor[(anchor["y0"] >= y_lo) & (anchor["y0"] <= y_hi)]
    x = x.merge(anchor, on="condition_id")
    x = x[x["ts_unix"] > x["ta"]]
    sell0 = x[x["taker_dir"] == -1].groupby("condition_id")["y"].min()   # lowest outcome-0 price a seller hit
    buy0 = x[x["taker_dir"] == 1].groupby("condition_id")["y"].max()     # highest outcome-0 price a buyer paid
    a = anchor.merge(win, on="condition_id")
    a["min_y_sell"] = a["condition_id"].map(sell0)
    a["max_y_buy"] = a["condition_id"].map(buy0)
    rows = []
    for d in ds:
        b0 = a["y0"] - d
        b1 = (1 - a["y0"]) - d
        f0 = (a["min_y_sell"] < b0).fillna(False)
        f1 = ((1 - a["max_y_buy"]) < b1).fillna(False)
        both = f0 & f1
        pnl = np.where(both, 2 * d, np.where(f0, a["won0"] - b0, np.where(f1, (1 - a["won0"]) - b1, 0.0)))
        cap = np.where(f0, b0, 0) + np.where(f1, b1, 0)
        one = f0 ^ f1
        one_won = np.where(f0 & ~f1, a["won0"], np.where(f1 & ~f0, 1 - a["won0"], np.nan))
        rows.append(a.assign(d=d, both=both, one=one, one_won=one_won, pnl=pnl, cap=cap)[
            ["condition_id", "month", "end_unix", "d", "y0", "both", "one", "one_won", "pnl", "cap"]])
    return pd.concat(rows, ignore_index=True)


def pair_summary(r: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    rows = []
    for k, g in r.groupby(by, sort=True):
        c = g.groupby("end_unix")["pnl"].agg(["sum", "count"])
        n = len(g)
        m = g["pnl"].mean()
        G = len(c)
        se = float(np.sqrt(((c["sum"] - m * c["count"]) ** 2).sum() * G / (G - 1)) / n) if G > 1 else np.nan
        rows.append({**dict(zip(by, k if isinstance(k, tuple) else (k,))), "markets": n,
                     "both_rate": g["both"].mean(), "one_rate": g["one"].mean(),
                     "one_win": g.loc[g["one"], "one_won"].mean(), "mean_c": 100 * m,
                     "se_c": 100 * se, "t": m / se if se else np.nan,
                     "ret": g["pnl"].sum() / g["cap"].sum() if g["cap"].sum() > 0 else np.nan})
    return pd.DataFrame(rows)


def r1_by_month(vdir: Path) -> pd.DataFrame:
    """Stage F rule R1 (pmresearch strategy-backtest, variant r1_maker) replayed on the W3 round tapes: first legs
    filled, completed sets and PnL per month and cadence (same split as strategy.report.pair_breakdown)."""
    o, st = pd.read_parquet(vdir / "orders.parquet"), pd.read_parquet(vdir / "settlements.parquet")
    l1 = o[o["tag"] == "pair_leg1"].groupby("cid").agg(q1=("filled", "sum"), c1=("cost", "sum"))
    l2 = o[o["tag"] == "pair_leg2"].groupby("cid").agg(q2=("filled", "sum"), c2=("cost", "sum"))
    d = l1.join(l2, how="left").fillna(0.0)
    d = d[d["q1"] > 0]
    pnl = st[st["rule"] == "R1"].groupby("cid").agg(pnl=("pnl", "sum"), cost=("cost", "sum"),
                                                    end_ts=("end_ts", "first"), cadence=("cadence", "first"))
    d = d.join(pnl, how="inner")
    d["done"] = (d["q1"] - np.minimum(d["q1"], d["q2"])) <= 1e-9
    d["month"] = pd.to_datetime(d["end_ts"], unit="s").dt.strftime("%Y-%m")
    rows = []
    for (cad, mo), g in d.groupby(["cadence", "month"]):
        sd = g["pnl"].std()
        rows.append({"cadence": cad, "month": mo, "rounds_first_leg": len(g), "completion_rate": g["done"].mean(),
                     "pnl": g["pnl"].sum(), "mean_c": 100 * g["pnl"].mean(),
                     "t": g["pnl"].mean() / (sd / np.sqrt(len(g))) if len(g) > 1 and sd > 0 else np.nan,
                     "ret": g["pnl"].sum() / g["cost"].sum() if g["cost"].sum() > 0 else np.nan})
    return pd.DataFrame(rows)


# ------------------------------------------------------------------------------------------ cross-comparison
def persistence(series: pd.DataFrame, labels: pd.DataFrame, as_of: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Per wallet, from the official cumulative economic PnL series (/v2/user-pnl, 1 d fidelity, fetched in W1):
    months traded, share of those months with a gain, worst peak-to-trough fall as a share of the highest cumulative
    PnL, annualised
    ratio of mean to standard deviation of daily changes between the first and last day traded, change over the last 90 and 30 days. Then per strategy code
    (median across its wallets, sums for PnL)."""
    s = series.copy()
    s["date"] = pd.to_datetime(s["date"])
    s = s.sort_values(["wallet", "date"])
    end = pd.Timestamp(as_of)
    rows = []
    for w, g in s.groupby("wallet"):
        cum = g.set_index("date")["economic_pnl"].astype(float)
        daily = cum.diff().fillna(cum.iloc[0])
        tc = g.set_index("date")["trade_count"].astype(float).ffill().fillna(0)
        traded = tc.diff().fillna(tc.iloc[0]).clip(lower=0)      # the series is cumulative
        mon = daily.groupby(daily.index.to_period("M")).sum()
        mtr = traded.groupby(traded.index.to_period("M")).sum()
        mon = mon[mtr > 0]
        dd = float((cum.cummax() - cum).max() / cum.max()) if cum.max() > 0 else np.nan
        act = traded[traded > 0].index
        span = daily[(daily.index >= act.min()) & (daily.index <= act.max())] if len(act) else daily
        sd = span.std()
        rows.append({"wallet": w, "first": g["date"].min().date().isoformat(), "last_trade":
                     traded[traded > 0].index.max().date().isoformat() if (traded > 0).any() else "",
                     "final_pnl": float(cum.iloc[-1]), "months": len(mon), "pos_month_share": float((mon > 0).mean()),
                     "worst_month": float(mon.min()) if len(mon) else np.nan, "max_dd_share": dd,
                     "daily_ratio_ann": float(span.mean() / sd * np.sqrt(365)) if sd and sd > 0 else np.nan,
                     "chg_90d": float(cum.iloc[-1] - cum[cum.index <= end - pd.Timedelta(days=90)].iloc[-1])
                     if (cum.index <= end - pd.Timedelta(days=90)).any() else float(cum.iloc[-1]),
                     "chg_30d": float(cum.iloc[-1] - cum[cum.index <= end - pd.Timedelta(days=30)].iloc[-1])
                     if (cum.index <= end - pd.Timedelta(days=30)).any() else float(cum.iloc[-1])})
    pw = pd.DataFrame(rows).merge(labels[["wallet", "code"]], on="wallet", how="left")
    pc = pw.groupby("code").agg(wallets=("wallet", "size"), final_pnl=("final_pnl", "sum"),
                                months_med=("months", "median"), pos_month_share_med=("pos_month_share", "median"),
                                max_dd_share_med=("max_dd_share", "median"),
                                daily_ratio_ann_med=("daily_ratio_ann", "median"), chg_90d=("chg_90d", "sum"),
                                chg_30d=("chg_30d", "sum")).reset_index()
    return pw, pc


# ------------------------------------------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data/w3")
    ap.add_argument("--db", default="data/pmresearch.duckdb")
    ap.add_argument("--out", default="reports/generated/wallet_research/w3")
    ap.add_argument("--md", default="docs/wallet_research/W3_evidence.md")
    ap.add_argument("--wallet-research", default="reports/generated/wallet_research",
                    help="W1 outputs (user_pnl_daily*.parquet)")
    ap.add_argument("--labels", default="docs/wallet_research/w2_labels.csv")
    ap.add_argument("--as-of", default="2026-12-20")
    ap.add_argument("--r1-replay", default="reports/generated/wallet_research/w3/r1_replay",
                    help="output dir of strategy-backtest --variants r1_maker on data/w3/round_trades")
    a = ap.parse_args()
    data, out = Path(a.data), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    cfg = load_config(None)
    doc = ["# W3 evidence: market-wide tests (generated by scripts/wallet_w3_tests.py)", "",
           "Data: public taker fills of all wallets (/v2/trades), fetched by scripts/wallet_w3_fetch.py. Read the "
           "docstring of wallet_w3_tests.py for the exposure view, fees and clustering. Prices are per share; "
           "edge_c = cents per share after the taker fee; se_c = clustered standard error; ret_per_usdc = edge per "
           "1 USDC spent. lost_markets = markets in the cell where a favourite bought there lost.", ""]

    # ---- P2
    if (data / "ladder_markets.parquet").exists():
        t = ladder_fills(data)
        t["cluster"] = t["day"]
        lm = pd.read_parquet(data / "ladder_markets.parquet")
        doc += ["## P2: daily 'above' ladders", "",
                f"{lm['event_slug'].nunique()} ladder events (strikes per asset: {lm['asset'].value_counts().to_dict()}), "
                f"{t['condition_id'].nunique():,} resolved strikes with fills, {len(t):,} fills, resolution days "
                f"{t['day'].min()} to {t['day'].max()}.", ""]
        grid = cell_stats(t[t["fav_price"] >= 0.8], ["fav_band", "h_band"], "cluster")
        grid.to_csv(out / "p2_grid.csv", index=False)
        cols = ["fav_band", "h_band", "fills", "markets", "clusters", "usdc", "avg_price", "win_rate", "fee_c",
                "edge_c", "se_c", "t", "ret_per_usdc", "lost_markets"]
        doc += ["### Favourite price x hours to the end (all fills, both roles)", "", md(grid, cols, FMT), ""]
        cell = t[(t["fav_price"] >= 0.90) & (t["fav_price"] < 0.97) & (t["hours_to_end"] >= 24)
                 & (t["hours_to_end"] < 96)].copy()
        cell["band"] = "0.90-0.97, 24-96h"
        for by, name in ((["quarter"], "quarter"), (["asset"], "asset"), (["role"], "role"),
                         (["role", "quarter"], "role_quarter")):
            s = cell_stats(cell, by, "cluster")
            s.to_csv(out / f"p2_cell_by_{name}.csv", index=False)
            doc += [f"### P2 cell (favourite 0.90-0.97, 24-96 h before the end) by {name}", "",
                    md(s, by + cols[2:], FMT), ""]
        late = t[(t["fav_price"] >= 0.90) & (t["fav_price"] < 0.97) & (t["hours_to_end"] >= 6)
                 & (t["hours_to_end"] < 24)]
        s = cell_stats(late, ["quarter"], "cluster")
        s.to_csv(out / "p2_late_by_quarter.csv", index=False)
        doc += ["### Late cell (favourite 0.90-0.97, 6-24 h before the end) by quarter", "",
                md(s, ["quarter"] + cols[2:], FMT), ""]
        # wallets vs market, same cells
        try:
            w = wallet_cells(a.db, wallet_names(a.labels, Path(a.wallet_research) / "sample.csv", "P2"))
            w["cluster"] = w["day"]
            ws = cell_stats(w[(w["fav_price"] >= 0.8)], ["name", "fav_band", "h_band"], "cluster")
            ws = ws[ws["fills"] >= 30]
            ws.to_csv(out / "p2_wallet_cells.csv", index=False)
            wc = w[(w["fav_price"] >= 0.90) & (w["fav_price"] < 0.97) & (w["hours_to_end"] >= 24)
                   & (w["hours_to_end"] < 96)]
            wq = cell_stats(wc, ["name", "quarter"], "cluster")
            wq.to_csv(out / "p2_wallet_cell_by_quarter.csv", index=False)
            doc += ["### P2 wallets' own buys of the favourite in the same cell (0.90-0.97, 24-96 h), by quarter",
                    "", "All their buys in daily 'above' markets, not only the sampled ladder days.", "",
                    md(wq, ["name", "quarter"] + cols[2:], FMT), "",
                    "### P2 wallets' own buys by favourite price x hours (cells with >= 30 fills)", "",
                    md(ws, ["name"] + cols, FMT), ""]
            wc = wc.assign(wd=pd.to_datetime(wc["end_unix"], unit="s").dt.day_name().str[:3])
        except duckdb.Error as exc:
            wc = None
            doc += [f"(wallet comparison skipped: {exc})", ""]
        # conditional tests: what could the wallets select on?
        t["chg_6h"] = prior_change(t, 6 * 3600)
        t["dist"] = implied_distance(t)
        cell = t[(t["fav_price"] >= 0.90) & (t["fav_price"] < 0.97) & (t["hours_to_end"] >= 24)
                 & (t["hours_to_end"] < 96)].copy()
        cell["chg_bin"] = pd.cut(cell["chg_6h"], [-1, -0.03, -0.01, 0.01, 0.03, 1],
                                 labels=["dip >3c", "dip 1-3c", "flat", "rise 1-3c", "rise >3c"])
        cell["dist_q"] = pd.qcut(cell["dist"], 4, labels=["q1 near", "q2", "q3", "q4 far"])
        cell["wd"] = pd.to_datetime(cell["end_unix"], unit="s").dt.day_name().str[:3]
        a1 = cell_stats(cell.dropna(subset=["chg_bin"]), ["chg_bin", "role"], "cluster")
        a2 = cell_stats(cell.dropna(subset=["dist_q"]), ["dist_q"], "cluster")
        a3 = cell_stats(cell, ["wd"], "cluster")
        for df, name in ((a1, "p2_cond_change"), (a2, "p2_cond_distance"), (a3, "p2_cond_weekday")):
            df.to_csv(out / f"{name}.csv", index=False)
        cc = ["fills", "markets", "clusters", "avg_price", "win_rate", "edge_c", "se_c", "t", "lost_markets"]
        doc += ["### Conditional tests inside the P2 cell (market-wide fills)", "",
                "Change = the fill's favourite price minus the strike's share-weighted price over the previous 6 h. "
                "Distance = |ln(strike / S)| / sqrt(days to the end), S = the ladder's own implied spot (the strike "
                "where neighbouring strikes' last prices cross 0.5, from an earlier 15-minute bin); quartiles of "
                "the cell's fills.", "", md(a1, ["chg_bin", "role"] + cc, FMT), "",
                md(a2, ["dist_q"] + cc, FMT), "", md(a3, ["wd"] + cc, FMT), ""]
        if wc is not None and len(wc):
            ww = cell_stats(wc, ["wd"], "cluster")
            u = wc.assign(u=wc["size"] * wc["fav_price"]).groupby("wd")["u"].sum()
            ww["usdc_share"] = ww["wd"].map(u / u.sum())
            ww.to_csv(out / "p2_wallets_weekday.csv", index=False)
            doc += ["P2 wallets' own buys in the cell by weekday of the resolution day:", "",
                    md(ww, ["wd", "usdc_share"] + cc, {**FMT, "usdc_share": "{:.3f}"}), ""]
        # proxy rule
        tr, tr1 = (p2_rule(t, 0.90, 0.97, 24, 96, 100.0, slip) for slip in (0.0, 0.01))
        rs = pd.concat([rule_summary(tr, None).assign(price="print"), rule_summary(tr1, None).assign(price="print+0.01"),
                        rule_summary(tr, "quarter").assign(price="print"),
                        rule_summary(tr1, "quarter").assign(price="print+0.01")], ignore_index=True)
        rs.to_csv(out / "p2_rule.csv", index=False)
        late = []
        for slip in (0.0, 0.01):
            tl = p2_rule(t, 0.97, 0.99, 0, 1, 100.0, slip)
            tl["quarter"] = pd.to_datetime(tl["end_unix"], unit="s").dt.to_period("Q").astype(str)
            n, w_ = len(tl), int(tl["fav_won"].sum())
            late.append(pd.concat([rule_summary(tl, None), rule_summary(tl, "quarter")]).assign(
                price="print" if slip == 0 else "print+0.01", win_lb95=wilson_lower(w_, n),
                breakeven=float((tl["fav_price"] + slip).mean())))
        late = pd.concat(late, ignore_index=True)
        late.to_csv(out / "p2_rule_last_hour.csv", index=False)
        tr.to_csv(out / "p2_rule_trades.csv", index=False)
        doc += ["### Proxy rule: per strike, the first fill with the favourite at 0.90-0.97 between 96 and 24 h "
                "before the end buys 100 USDC at that price (and at +0.01)", "",
                md(rs, ["price", "group", "trades", "days", "trade_win", "lost_trades", "pnl", "ret", "worst_day",
                        "max_dd"], FMT), ""]
        doc += ["### Side check: the same one-trade-per-strike rule in the last hour (favourite 0.97-0.99)", "",
                "win_lb95 = Wilson 95% lower bound on the share of trades won (all quarters); breakeven = mean price "
                "paid, the win rate needed to break even.", "",
                md(late, ["price", "group", "trades", "days", "trade_win", "lost_trades", "pnl", "ret", "worst_day",
                          "max_dd", "win_lb95", "breakeven"], {**FMT, "win_lb95": "{:.4f}", "breakeven": "{:.4f}",
                                                                "trade_win": "{:.4f}"}), ""]
        # P1 proxy on ladders: touch pairs
        win = lm[lm["winning_outcome_index"].notna()][["condition_id", "end_date", "winning_outcome_index"]].copy()
        win["end_unix"] = pd.to_datetime(win["end_date"], utc=True).map(lambda x: int(x.timestamp()))
        win["t0"], win["t1"] = win["end_unix"] - 72 * 3600, win["end_unix"] - 3600
        win["won0"] = (win["winning_outcome_index"] == 0).astype(float)
        win["month"] = pd.to_datetime(win["end_unix"], unit="s").dt.to_period("Q").astype(str)
        pr = touch_pairs(t[["condition_id", "ts_unix", "y", "taker_dir"]], win[["condition_id", "t0", "t1", "won0", "month", "end_unix"]].rename(columns={"end_unix": "end_unix"}),
                         [0.01, 0.02, 0.03, 0.05], 0.15, 0.85)
        ps = pair_summary(pr, ["d", "month"])
        ps_all = pair_summary(pr, ["d"])
        ps.to_csv(out / "p1_ladder_pairs.csv", index=False)
        doc += ["## P1 proxy: two-sided bids on near-the-money ladder strikes (72 h to 1 h before the end)", "",
                "Bids at y0 - d and (1 - y0) - d from the first fill of the window; 0.15 <= y0 <= 0.85. "
                "mean_c = cents per market and one share a side; ret = PnL per USDC filled. The `month` column "
                "holds the quarter.", "",
                md(ps_all, ["d", "markets", "both_rate", "one_rate", "one_win", "mean_c", "se_c", "t", "ret"], FMT), "",
                md(ps, ["d", "month", "markets", "both_rate", "one_rate", "one_win", "mean_c", "se_c", "t", "ret"], FMT), ""]

    # ---- L1
    if (data / "postend_markets.parquet").exists():
        t, pm = postend_fills(data, cfg)
        t["cluster"] = t["end_unix"]
        rounds = t.groupby(["month", "cadence"])["condition_id"].nunique()
        doc += ["## L1: fills around the end of up/down rounds", "",
                f"{pm['condition_id'].nunique():,} sampled rounds ({pm['cadence'].value_counts().to_dict()}), "
                f"{t['condition_id'].nunique():,} with fills in the window, {len(t):,} fills from 60 s before to "
                "300 s after the end.", ""]
        cols = ["fills", "markets", "clusters", "usdc", "avg_price", "win_rate", "fee_c", "edge_c", "se_c", "t",
                "lost_markets", "market_win_lb95"]
        g = cell_stats(t[t["fav_price"] >= 0.9], ["role", "s_band", "fav_band"], "cluster")
        g.to_csv(out / "l1_grid.csv", index=False)
        doc += ["### Role x seconds after the end x favourite price (all months)", "",
                md(g, ["role", "s_band", "fav_band"] + cols, FMT), ""]
        c = t[(t["secs_after"] > 0) & (t["secs_after"] <= 120) & (t["fav_price"] >= 0.95)]
        mm = cell_stats(c, ["cadence", "month", "role"], "cluster")
        hi = c.assign(u=c["size"] * c["fav_price"], hi=c["fav_price"] >= 0.995)
        hs = hi[hi["hi"]].groupby(["cadence", "month", "role"])["u"].sum() / hi.groupby(["cadence", "month", "role"])["u"].sum()
        mm["share_ge_0995"] = [hs.get(k, 0.0) for k in zip(mm["cadence"], mm["month"], mm["role"])]
        mm["rounds"] = [rounds.get((m, cd), np.nan) for m, cd in zip(mm["month"], mm["cadence"])]
        mm["usdc_per_round"] = mm["usdc"] / mm["rounds"]
        mm.to_csv(out / "l1_cell_by_month.csv", index=False)
        doc += ["### L1 cell (0-120 s after the end, favourite at 0.95 or more) by cadence, month and role", "",
                "rounds = sampled rounds with any fill in the window; usdc_per_round = favourite bought in the cell "
                "per such round; share_ge_0995 = share of that USDC bought at 0.995 or more (sub-cent prices: the "
                "edge per share there is at most 0.5 cents). A cell without a loss has no usable t (blank).", "",
                md(mm, ["cadence", "month", "role", "rounds", "fills", "markets", "usdc", "usdc_per_round",
                        "share_ge_0995", "avg_price", "win_rate", "fee_c", "edge_c", "se_c", "t", "lost_markets"],
                   {**FMT, "share_ge_0995": "{:.2f}"}), ""]
        sel = c[c["role"] == "maker"].groupby(["cadence", "month"])["wallet"].nunique().rename("sellers")
        sel = sel.reset_index()
        sel.to_csv(out / "l1_sellers.csv", index=False)
        doc += ["Distinct taker wallets that sold the favourite into the L1 cell (maker buys), per month:", "",
                md(sel.pivot(index="month", columns="cadence", values="sellers").reset_index(), None,
                   {"15m": "{:,.0f}", "5m": "{:,.0f}"}), ""]
        try:
            rd = resolution_delay(a.db)
            rd.to_csv(out / "resolution_delay.csv", index=False)
            lab = pd.read_csv(a.labels)
            lw = lab[lab["code"].isin(["L1", "L2"])]
            smp = pd.read_csv(Path(a.wallet_research) / "sample.csv", usecols=["wallet", "name"])
            names = dict(zip(smp["wallet"], smp["name"]))
            pw_ = postend_wallets(a.db, {w: f"{names.get(w, w[:10])} ({c})" for w, c in zip(lw["wallet"], lw["code"])})
            pw_.to_csv(out / "l1_wallet_timing.csv", index=False)
            doc += ["### Minutes from the round end to the market's closed time (median, local catalogue)", "",
                    md(rd, None, {c_: "{:.1f}" for c_ in rd.columns if c_ != "month"}), "",
                    "### When the L1 / L2 wallets bought after the end (their own fills, W1/W2 data)", "",
                    md(pw_, None, {"usdc": "{:,.0f}", "p50_s": "{:.0f}", "p90_s": "{:.0f}"}), ""]
        except duckdb.Error as exc:
            doc += [f"(resolution delay and wallet timing skipped: {exc})", ""]
        flow = t.assign(post=t["secs_after"] > 0, usd=t["size"] * t["price"]).groupby(
            ["cadence", "month", "post"])["usd"].sum().unstack("post").fillna(0)
        flow.columns = ["pre_60s_usdc", "post_300s_usdc"] if flow.shape[1] == 2 else flow.columns
        flow = flow.reset_index()
        flow["rounds"] = [rounds.get((m, cd), np.nan) for m, cd in zip(flow["month"], flow["cadence"])]
        flow["post_usdc_per_round"] = flow["post_300s_usdc"] / flow["rounds"]
        flow.to_csv(out / "l1_flow.csv", index=False)
        doc += ["### Taker volume in the last 60 s and the first 300 s after the end, per round", "",
                md(flow, None, {"pre_60s_usdc": "{:,.0f}", "post_300s_usdc": "{:,.0f}", "rounds": "{:,.0f}",
                                "post_usdc_per_round": "{:,.0f}"}), ""]

    # ---- P3 touch pairs on rounds
    if (data / "round_markets.parquet").exists():
        rm = pd.read_parquet(data / "round_markets.parquet")
        rm["end_unix"] = pd.to_datetime(rm["end_date"]).map(lambda x: int(pd.Timestamp(x).tz_localize(None).timestamp()))
        rt = load_tapes(data / "round_trades").merge(rm[["condition_id", "winning_outcome_index"]], on="condition_id")
        rt = exposure_view(rt)
        win = rm[["condition_id", "end_unix", "cadence", "winning_outcome_index"]].copy()
        win["t0"] = win["end_unix"] - win["cadence"].map(CADENCE_S) + 5
        win["t1"] = win["end_unix"] - 240
        win["won0"] = (win["winning_outcome_index"] == 0).astype(float)
        win["month"] = pd.to_datetime(win["end_unix"], unit="s").dt.strftime("%Y-%m")
        res = []
        for cad, wc in win.groupby("cadence"):
            r = touch_pairs(rt[["condition_id", "ts_unix", "y", "taker_dir"]],
                            wc[["condition_id", "t0", "t1", "won0", "month", "end_unix"]], [0.01, 0.02, 0.03, 0.05],
                            0.0, 1.0)
            res.append(r.assign(cadence=cad))
        pr = pd.concat(res, ignore_index=True)
        pr["period"] = period_of(pr["month"])
        pp = pair_summary(pr, ["cadence", "d", "period"])
        pp.to_csv(out / "p3_round_pairs_by_period.csv", index=False)
        ps = pair_summary(pr, ["cadence", "d", "month"])
        ps.to_csv(out / "p3_round_pairs.csv", index=False)
        doc += ["## P3 proxy: two-sided bids in up/down rounds (start + 5 s to 240 s before the end)", "",
                f"{pr['condition_id'].nunique():,} rounds with a fill in the window "
                f"({rm['cadence'].value_counts().to_dict()} sampled).", "",
                md(pair_summary(pr, ["cadence", "d"]), ["cadence", "d", "markets", "both_rate", "one_rate", "one_win",
                                                        "mean_c", "se_c", "t", "ret"], FMT), "",
                md(pp, ["cadence", "d", "period", "markets", "both_rate", "one_rate", "one_win", "mean_c", "se_c",
                        "t", "ret"], FMT), "",
                md(ps[ps["d"].isin([0.02, 0.03])], ["cadence", "d", "month", "markets", "both_rate", "one_rate",
                                                     "one_win", "mean_c", "se_c", "t", "ret"], FMT), ""]

    # ---- stage F R1 replay on the round tapes
    r1 = Path(a.r1_replay) / "r1_maker"
    if (r1 / "orders.parquet").exists():
        rb = r1_by_month(r1)
        rb.to_csv(out / "r1_replay_by_month.csv", index=False)
        rp = rb.assign(period=period_of(rb["month"])).groupby("period").agg(
            rounds_first_leg=("rounds_first_leg", "sum"), pnl=("pnl", "sum")).reset_index()
        rp["mean_c"] = 100 * rp["pnl"] / rp["rounds_first_leg"]
        doc += ["## Stage F rule R1 (two-sided maker bids) replayed on the W3 round tapes, by month", "",
                "`pmresearch strategy-backtest --variants r1_maker --trades-dir data/w3/round_trades` (one round's PnL "
                "is one observation; t = mean / standard error; ret = PnL per USDC of settled cost). Rounds with no "
                "first-leg fill are not counted.", "",
                md(rp, None, {"pnl": "{:+,.2f}", "mean_c": "{:+.1f}"}), "",
                md(rb, None, {"completion_rate": "{:.2f}", "pnl": "{:+,.2f}", "mean_c": "{:+.1f}", "t": "{:+.1f}",
                              "ret": "{:+.3f}"}), ""]

    # ---- persistence per strategy code
    wr = Path(a.wallet_research)
    if (wr / "user_pnl_daily.parquet").exists() and Path(a.labels).exists():
        series = pd.concat([pd.read_parquet(wr / f) for f in ("user_pnl_daily.parquet", "user_pnl_daily_tierB.parquet")
                            if (wr / f).exists()], ignore_index=True).drop_duplicates(["wallet", "date"], keep="last")
        labels = pd.read_csv(a.labels)
        series = series[series["wallet"].isin(set(labels["wallet"]))]
        pw, pc = persistence(series, labels, a.as_of)
        pw.to_csv(out / "persistence_wallets.csv", index=False)
        pc.to_csv(out / "persistence_codes.csv", index=False)
        doc += ["## Persistence per strategy code (official cumulative PnL series)", "",
                "Tier B wallets: their series as fetched in W1 (about a year). final_pnl and chg_* are sums over the "
                "code's wallets; the rest are medians. pos_month_share = months with a gain among months traded; "
                "max_dd_share = worst fall from a peak as a share of the highest cumulative PnL; daily_ratio_ann = mean / standard "
                "deviation of daily changes x sqrt(365), between the first and last day traded.", "",
                md(pc.sort_values("final_pnl", ascending=False), None,
                   {"final_pnl": "{:,.0f}", "months_med": "{:.1f}", "pos_month_share_med": "{:.2f}",
                    "max_dd_share_med": "{:.2f}", "daily_ratio_ann_med": "{:.1f}", "chg_90d": "{:+,.0f}",
                    "chg_30d": "{:+,.0f}"}), ""]

    Path(a.md).write_text("\n".join(doc) + "\n", encoding="utf-8")
    print(f"written {a.md} and tables in {out}")


if __name__ == "__main__":
    main()
