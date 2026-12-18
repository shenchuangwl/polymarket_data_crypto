"""Stage E check on market-wide data: does buying an outcome at price p, t seconds before the end, pay off for anyone?

The Stage D profiles come from wallets chosen because they made money, so their edge is selection-biased. Here every
taker trade of a sample of resolved Crypto up/down markets is used (/v2/trades?condition_id=..., taker side, all
wallets), so the answer is what the market paid any buyer at that price and time.

Each /v2/trades row is one taker fill: the taker BUYs or SELLs `size` of one outcome token at `price`.
- taker BUY at p: the taker bought that outcome at p and paid the taker fee (estimated with the dated fee schedule
  of the backtest, `fees.schedule`, UNVERIFIED values; a fee the API reports is used instead when present);
- taker SELL at p: the resting maker order on the other side BOUGHT that outcome at p (no fee in the schedule;
  maker rebates are not modelled).
won = the outcome bought is the market's winning outcome (Gamma outcomePrices of a closed market).
edge per share = win rate - average price (- fee per share for taker buys).

Trades of one market share one outcome, and up/down rounds of BTC, ETH, SOL and XRP that end at the same moment
move together, so fills are not independent. The standard error is clustered by round end time (ratio estimator, one
term per end time; `windows` is that effective sample size). A cell where no round lost has a tiny standard error
that says nothing about the tail, so each row also carries the edge of an equal stake per round (`eq_edge`: the mean
over rounds of won share - price - fee per share, which is what a rule buying a fixed size once per round earns) and a
cautious floor on it, `eq_edge_lb95` = Wilson 95% lower bound on the share of rounds won (a round counts as won when
most of the shares bought in it won) - mean price - mean fee per share.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

PRICE_BANDS = [0.0, 0.05, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.85, 0.90, 0.95, 0.97, 0.99, 1.0001]
SECS_BANDS = [-np.inf, 0, 30, 60, 120, 300, 900, 3600, np.inf]
SECS_LABELS = ["after_end", "<=30s", "30-60s", "1-2m", "2-5m", "5-15m", "15-60m", ">60m"]


def select_markets(markets: pd.DataFrame, start: str, end: str, cadences: list[str], assets: list[str],
                   per_group: int | None) -> pd.DataFrame:
    """Resolved Crypto up/down markets ending in [start, end), `per_group` per (asset, cadence, UTC day), evenly
    spaced in time (all of them when per_group is None or 0)."""
    m = markets.copy()
    m["end_date"] = pd.to_datetime(m["end_date"])
    keep = (m["is_updown"].fillna(False).astype(bool) & m["winning_outcome_index"].notna()
            & (m["end_date"] >= pd.Timestamp(start)) & (m["end_date"] < pd.Timestamp(end))
            & m["cadence"].isin(cadences) & m["crypto_asset"].isin(assets))
    m = m[keep].sort_values("end_date")
    if not per_group:
        return m.reset_index(drop=True)
    m["day"] = m["end_date"].dt.floor("D")
    out = []
    for _, g in m.groupby(["crypto_asset", "cadence", "day"], sort=False):
        idx = np.unique(np.linspace(0, len(g) - 1, min(per_group, len(g))).round().astype(int))
        out.append(g.iloc[idx])
    return pd.concat(out, ignore_index=True).drop(columns="day") if out else m.iloc[0:0]


def _fee(fee_model, rows: pd.DataFrame) -> np.ndarray:
    from pmresearch.backtest.models import market_family
    reported = pd.to_numeric(rows.get("fee_usdc"), errors="coerce") if "fee_usdc" in rows else None
    out = np.zeros(len(rows))
    for i, r in enumerate(rows.itertuples(index=False)):
        if reported is not None and pd.notna(reported.iloc[i]) and reported.iloc[i] > 0:
            out[i] = float(reported.iloc[i])
        elif fee_model is not None:
            fam = market_family(True, r.crypto_asset, True, r.cadence)
            out[i] = fee_model.fee(float(r.size), float(r.price), maker=False, ts_ms=int(r.ts_unix) * 1000, family=fam)
    return out


def enrich(trades: pd.DataFrame, markets: pd.DataFrame, fee_model=None, split_at: str | None = None) -> pd.DataFrame:
    """One row per fill, seen from the BUYER of the outcome: role (taker_buy / maker_buy), price, size, won, fee
    (taker buys only), seconds to the end, period (before / after `split_at`)."""
    if trades is None or trades.empty:
        return pd.DataFrame()
    mk = markets.drop_duplicates("condition_id").set_index("condition_id")
    t = trades[trades["condition_id"].isin(mk.index)].copy()
    t["side"] = t["side"].astype(str).str.upper()
    t = t[t["side"].isin(["BUY", "SELL"]) & (t["size"] > 0) & t["price"].between(0, 1)]
    for c in ("winning_outcome_index", "end_date", "cadence", "crypto_asset"):
        t[c] = t["condition_id"].map(mk[c])
    t["end_unix"] = (pd.to_datetime(t["end_date"]) - pd.Timestamp("1970-01-01")) // pd.Timedelta("1s")
    t["won"] = (pd.to_numeric(t["outcome_index"], errors="coerce") == t["winning_outcome_index"]).astype(float)
    t["role"] = np.where(t["side"] == "BUY", "taker_buy", "maker_buy")
    t["fee"] = 0.0
    tb = t["role"] == "taker_buy"
    if tb.any():
        t.loc[tb, "fee"] = _fee(fee_model, t[tb])
    t["secs_to_end"] = (t["end_unix"] - t["ts_unix"]).astype(float)
    t["to_end"] = pd.cut(t["secs_to_end"], SECS_BANDS, labels=SECS_LABELS, right=True).astype(str)
    t["price_band"] = pd.cut(t["price"], PRICE_BANDS, right=False).astype(str)
    t["period"] = "all" if not split_at else np.where(
        t["ts_unix"] < int(pd.Timestamp(split_at).timestamp()), "before", "after")
    return t[["condition_id", "crypto_asset", "cadence", "period", "role", "price", "size", "won", "fee",
              "secs_to_end", "to_end", "price_band", "ts_unix", "end_unix"]]


def wilson_lower(wins: float, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return float("nan")
    p = wins / n
    return float((p + z * z / (2 * n) - z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n))


def summarize(fills: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    """Edge per share by group, with a standard error clustered by round end time and a Wilson lower bound."""
    if fills is None or fills.empty:
        return pd.DataFrame()
    f = fills.assign(cost=fills["size"] * fills["price"], won_qty=fills["size"] * fills["won"])
    if "end_unix" not in f:
        f["end_unix"] = f["condition_id"]
    agg = dict(qty=("size", "sum"), cost=("cost", "sum"), won_qty=("won_qty", "sum"), fee=("fee", "sum"),
               fills=("size", "size"))
    pw = f.groupby(by + ["end_unix"], observed=True).agg(**agg, markets=("condition_id", "nunique")).reset_index()
    rows = []
    for key, g in pw.groupby(by, observed=True):
        q = float(g["qty"].sum())
        if q <= 0:
            continue
        e_w = (g["won_qty"] - g["cost"] - g["fee"]).to_numpy()
        edge = float(e_w.sum() / q)
        n = len(g)
        se = (float(np.sqrt(n / (n - 1) * np.sum((e_w - edge * g["qty"].to_numpy()) ** 2)) / q) if n > 1 else np.nan)
        # equal stake per round: what a rule that buys a fixed size once per round would have earned
        gq = g["qty"].where(g["qty"] > 0)
        p_w, f_w, w_w = g["cost"] / gq, g["fee"] / gq, g["won_qty"] / gq
        won_windows = int((w_w > 0.5).sum())
        eq_edge = float((w_w - p_w - f_w).mean())
        eq_se = float((w_w - p_w - f_w).std(ddof=1) / np.sqrt(n)) if n > 1 else np.nan
        rows.append({**dict(zip(by, key if isinstance(key, tuple) else (key,))), "windows": n,
                     "markets": int(g["markets"].sum()), "fills": int(g["fills"].sum()), "qty": q,
                     "usdc": float(g["cost"].sum()), "avg_price": float(g["cost"].sum() / q),
                     "win_rate": float(g["won_qty"].sum() / q), "windows_lost": n - won_windows,
                     "fee_per_share": float(g["fee"].sum() / q), "edge_after_fee": edge, "se": se,
                     "t": edge / se if se and se > 0 else np.nan,
                     "eq_edge": eq_edge, "eq_t": eq_edge / eq_se if eq_se and eq_se > 0 else np.nan,
                     "eq_edge_lb95": wilson_lower(won_windows, n) - float(p_w.mean()) - float(f_w.mean())})
    out = pd.DataFrame(rows)
    out["edge_before_fee"] = out["edge_after_fee"] + out["fee_per_share"]
    return out


def favorite_rule(fills: pd.DataFrame, min_price: float, max_price: float, max_secs: float, min_secs: float = 0.0,
                  by: list[str] | None = None) -> pd.DataFrame:
    """Edge of buying the outcome priced in [min_price, max_price] within (min_secs, max_secs] of the end."""
    f = fills[fills["price"].between(min_price, max_price) & (fills["secs_to_end"] > min_secs)
              & (fills["secs_to_end"] <= max_secs)]
    return summarize(f, (by or []) + ["role"])


DEFAULT_RULES = [(0.80, 0.90, 120), (0.85, 0.95, 900), (0.90, 0.97, 60), (0.90, 0.97, 120), (0.90, 0.97, 300),
                 (0.97, 0.995, 60), (0.97, 0.995, 300)]


def calibration_tables(fills: pd.DataFrame, rules: list[tuple[float, float, float]] | None = None) -> dict:
    """The tables the report uses: by price band (overall, by period, by time to the end) and the favorite rules
    (by period, by cadence)."""
    rules = rules or DEFAULT_RULES

    def fav(by):
        parts = [favorite_rule(fills, lo, hi, s1, by=by).assign(rule=f"{lo}-{hi} last {int(s1)}s")
                 for lo, hi, s1 in rules]
        parts = [p for p in parts if len(p)]
        return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    return {"by_price_band": summarize(fills, ["role", "price_band"]),
            "by_price_band_period": summarize(fills, ["period", "role", "price_band"]),
            "by_price_band_to_end": summarize(fills, ["role", "price_band", "to_end"]),
            "favorite_rules_period": fav(["period"]),
            "favorite_rules_cadence": fav(["cadence"])}
