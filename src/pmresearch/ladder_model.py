"""Stage W4: a spot-price model for the daily "<asset> above <strike> on <date>?" ladders (strategy P2) and its replay.

Simulation and research only: inputs are a spot price series and the public ladder fills fetched in W3; nothing here
places, signs or sizes a real order.

Resolution (Gamma market description, checked 2026-12-20): YES if the Binance <ASSET>/USDT 1-minute candle closing at
12:00 ET on the date has a close above the strike. The market's end_date is that minute in UTC (16:00 or 17:00).
Any other spot source (for example a Chainlink <ASSET>/USD feed) carries a basis against Binance USDT pairs;
`bracket_check` measures it against the strikes each ladder resolved to.

Model (no drift):
    q_yes = P(S_T > K | S_t, sigma) = (1 - w) * Phi(d(kappa * sigma)) + w * Phi(d(lam * kappa * sigma))
    d(s)  = (ln(S_t / K) - s^2 tau / 2) / (s sqrt(tau)),  tau in years
sigma is an EWMA of squared 5-minute log returns (half-life `half_life_h`), annualised, known at time t (no
look-ahead). kappa scales it; w and lam add a fat-tailed second component. These parameters are chosen per quarter
from earlier quarters only (`walk_forward`), by log loss on spot-only calibration points (each strike's model
probability at fixed hours before the end), so the fills being tested never choose the parameters.

Rule (`rule_trades`): in the P2 cell (favourite price in [lo, hi), h_lo-h_hi hours before the end), the first fill per
strike where the model's probability for the favourite exceeds the fill price by at least theta buys a fixed stake at
that price (+ slip); `maker_only` keeps only fills where a taker SOLD the favourite (a resting bid would have been hit).
"""

from __future__ import annotations

import math
import re

import numpy as np
import pandas as pd

YEAR_S = 365.0 * 86400.0
BAR_S = 300


STRIKE_RE = re.compile(r"above \$?([\d,]+(?:\.\d+)?)\s*([kKmM])?(?![\w])")
_MULT = {"k": 1e3, "m": 1e6}


def parse_strike(question: str) -> float | None:
    """Strike of an "above" question: "$112,000", "112,000", "$112K" (thousands) or "$1.2M" (millions)."""
    m = STRIKE_RE.search(str(question))
    if not m:
        return None
    return float(m.group(1).replace(",", "")) * _MULT.get((m.group(2) or "").lower(), 1.0)


# ------------------------------------------------------------------------------------------------- normal CDF
def norm_cdf(x: np.ndarray) -> np.ndarray:
    """Standard normal CDF via erfc (Numerical Recipes erfcc, fractional error < 1.2e-7 everywhere)."""
    x = np.asarray(x, dtype=float)
    z = np.abs(x) / math.sqrt(2.0)
    t = 1.0 / (1.0 + 0.5 * z)
    poly = (-z * z - 1.26551223 + t * (1.00002368 + t * (0.37409196 + t * (0.09678418 + t * (-0.18628806 + t * (
        0.27886807 + t * (-1.13520398 + t * (1.48851587 + t * (-0.82215223 + t * 0.17087277)))))))))
    erfc = t * np.exp(poly)
    return np.where(x >= 0, 1.0 - 0.5 * erfc, 0.5 * erfc)


def prob_above(s, k, tau_years, sigma, kappa: float = 1.0, w: float = 0.0, lam: float = 2.5) -> np.ndarray:
    """P(S_T > K) under a driftless lognormal (or a two-component mixture when w > 0)."""
    s, k = np.asarray(s, dtype=float), np.asarray(k, dtype=float)
    tau = np.maximum(np.asarray(tau_years, dtype=float), 1e-9)

    def one(sig):
        sig = np.maximum(np.asarray(sig, dtype=float), 1e-6)
        st = sig * np.sqrt(tau)
        return norm_cdf((np.log(s / k) - 0.5 * st * st) / st)
    base = one(kappa * np.asarray(sigma, dtype=float))
    if w <= 0:
        return base
    return (1 - w) * base + w * one(lam * kappa * np.asarray(sigma, dtype=float))


# ---------------------------------------------------------------------------------------------- spot series
def resample_spot(spot: pd.DataFrame, bar_s: int = 60, max_gap_bars: int = 30) -> pd.DataFrame:
    """Last price per asset and bar: `ts_unix` is the bar end t and the price is the last one at or before t;
    forward-filled for at most max_gap_bars bars."""
    out = []
    for asset, g in spot.groupby("asset"):
        g = g.sort_values("ts_unix")
        b = -(-g["ts_unix"] // bar_s) * bar_s          # bar (t - bar_s, t]: the last price at or before t
        last = g.groupby(b)["price"].last()
        idx = np.arange(last.index.min(), last.index.max() + bar_s, bar_s)
        last = last.reindex(idx).ffill(limit=max_gap_bars)
        out.append(pd.DataFrame({"asset": asset, "ts_unix": idx, "price": last.to_numpy()}))
    return pd.concat(out, ignore_index=True).dropna(subset=["price"])


def ewma_sigma(spot_1m: pd.DataFrame, half_life_h: float, bar_s: int = BAR_S, warmup_bars: int = 288) -> pd.DataFrame:
    """Annualised EWMA volatility of `bar_s` log returns, per asset, at each bar end (uses returns up to that bar).
    NaN during the warm-up."""
    out = []
    alpha = 1 - 0.5 ** (bar_s / (half_life_h * 3600.0))
    for asset, g in spot_1m.groupby("asset"):
        g = g.sort_values("ts_unix")
        b = g[g["ts_unix"] % bar_s == 0]
        r = np.log(b["price"]).diff()
        var = (r * r).ewm(alpha=alpha, adjust=False, ignore_na=True).mean()
        sig = np.sqrt(var * (YEAR_S / bar_s))
        sig.iloc[:warmup_bars] = np.nan
        out.append(pd.DataFrame({"asset": asset, "ts_unix": b["ts_unix"].to_numpy(), "sigma": sig.to_numpy()}))
    return pd.concat(out, ignore_index=True)


def attach_spot(rows: pd.DataFrame, spot_1m: pd.DataFrame, sig: pd.DataFrame, at_col: str = "ts_unix",
                lag_s: int = 60, max_age_s: int = 900) -> pd.DataFrame:
    """Adds s (last spot at or before at - lag_s, at most max_age_s old) and sigma (last estimate at or before)."""
    r = rows.assign(_t=rows[at_col].astype("int64") - lag_s, _i=np.arange(len(rows)),
                    asset=rows["asset"].astype(object))
    r = r.sort_values("_t")
    sp = spot_1m.rename(columns={"ts_unix": "_t", "price": "s"}).assign(_ts=lambda d: d["_t"],
                                                                        asset=lambda d: d["asset"].astype(object))
    sp = sp.sort_values("_t")
    sg = sig.rename(columns={"ts_unix": "_t"}).dropna(subset=["sigma"]).assign(asset=lambda d: d["asset"].astype(object))
    sg = sg.sort_values("_t")
    r = pd.merge_asof(r, sp[["asset", "_t", "s", "_ts"]], on="_t", by="asset", direction="backward")
    r = pd.merge_asof(r, sg[["asset", "_t", "sigma"]], on="_t", by="asset", direction="backward")
    r.loc[(r["_t"] - r["_ts"]) > max_age_s, "s"] = np.nan
    return r.sort_values("_i").drop(columns=["_t", "_ts", "_i"]).set_index(rows.index)


# -------------------------------------------------------------------------------------------- calibration
def calibration_points(ladders: pd.DataFrame, hours: tuple = (24, 48, 72, 96)) -> pd.DataFrame:
    """One row per resolved strike and horizon: the time `h` hours before the end, the strike, the outcome."""
    lm = ladders[ladders["winning_outcome_index"].notna()].copy()
    rows = []
    for h in hours:
        rows.append(lm.assign(h=h, ts_unix=lm["end_unix"] - int(h * 3600)))
    c = pd.concat(rows, ignore_index=True)
    c["yes_won"] = (c["winning_outcome_index"] == 0).astype(float)
    return c


def log_loss(q: np.ndarray, y: np.ndarray, eps: float = 1e-4) -> float:
    q = np.clip(np.asarray(q, dtype=float), eps, 1 - eps)
    y = np.asarray(y, dtype=float)
    return float(-(y * np.log(q) + (1 - y) * np.log(1 - q)).mean())


def model_q(df: pd.DataFrame, p: dict) -> np.ndarray:
    tau = (df["end_unix"] - df["ts_unix"]) / YEAR_S
    return prob_above(df["s"], df["strike"], tau, df["sigma"], p["kappa"], p["w"], p.get("lam", 2.5))


def param_grid() -> list[dict]:
    return [{"kappa": k, "w": w, "lam": 2.5} for k in (0.8, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0)
            for w in (0.0, 0.1, 0.2)]


def walk_forward(points: pd.DataFrame, quarters: list[str], grid: list[dict] | None = None,
                 min_points: int = 200) -> pd.DataFrame:
    """For each quarter, the grid point with the lowest log loss on calibration points of EARLIER quarters only.
    Quarters without enough earlier points get no parameters (they are burn-in)."""
    grid = grid or param_grid()
    pts = points.dropna(subset=["s", "sigma"])
    out = []
    for qtr in quarters:
        train = pts[pts["quarter"] < qtr]
        if len(train) < min_points:
            out.append({"quarter": qtr, "train_points": len(train)})
            continue
        best = min(grid, key=lambda p: log_loss(model_q(train, p), train["yes_won"]))
        out.append({"quarter": qtr, "train_points": len(train), **best,
                    "train_log_loss": log_loss(model_q(train, best), train["yes_won"])})
    return pd.DataFrame(out)


def reliability(points: pd.DataFrame, q_col: str = "q_yes", bins: tuple = (0, .03, .1, .3, .5, .7, .9, .97, 1.0001)):
    """Model probability bins against how often YES won (calibration table)."""
    d = points.dropna(subset=[q_col]).copy()
    d["bin"] = pd.cut(d[q_col], list(bins), right=False)
    return d.groupby("bin", observed=True).agg(points=("yes_won", "size"), mean_q=(q_col, "mean"),
                                               yes_rate=("yes_won", "mean")).reset_index()


# ---------------------------------------------------------------------------------------------------- rule
def rule_trades(fills: pd.DataFrame, theta: float, lo: float = 0.90, hi: float = 0.97, h_lo: float = 24,
                h_hi: float = 96, maker_only: bool = True, slip: float = 0.0, stake: float = 100.0) -> pd.DataFrame:
    """fills need fav_price, q_fav, fav_won, role, hours_to_end, condition_id, ts_unix, day. First qualifying fill per
    strike; PnL = stake / price * won - stake (no fee: maker fills pay none)."""
    c = fills[(fills["fav_price"] >= lo) & (fills["fav_price"] < hi) & (fills["hours_to_end"] >= h_lo)
              & (fills["hours_to_end"] < h_hi) & (fills["q_fav"] - fills["fav_price"] >= theta)]
    if maker_only:
        c = c[c["role"] == "maker"]
    first = c.sort_values("ts_unix").groupby("condition_id", as_index=False).first()
    px = (first["fav_price"] + slip).clip(upper=0.999)
    first["pnl"] = stake / px * first["fav_won"] - stake
    first["edge_c"] = 100 * (first["fav_won"] - px)
    return first


def day_clustered(values: pd.Series, clusters: pd.Series) -> tuple[float, float, float]:
    """Mean, clustered standard error and t of `values` (clusters = resolution days)."""
    n = len(values)
    if n < 2:
        return (float(values.mean()) if n else np.nan), np.nan, np.nan
    m = float(values.mean())
    g = pd.DataFrame({"v": values.to_numpy(), "c": clusters.to_numpy()}).groupby("c")["v"].agg(["sum", "size"])
    k = len(g)
    if k < 2:
        return m, np.nan, np.nan
    se = float(np.sqrt(k / (k - 1) * np.sum((g["sum"] - m * g["size"]) ** 2)) / n)
    return m, se, (m / se if se > 0 else np.nan)


# -------------------------------------------------------------------------------------------- basis check
def bracket_check(ladders: pd.DataFrame, spot_1m: pd.DataFrame, offsets_s: tuple = (0, -60)) -> pd.DataFrame:
    """Per (asset, day): the resolved strikes bound the resolving close (above the highest strike that resolved YES,
    at or below the lowest that resolved NO). Reads the spot source at the end minute (offset 0 = the bar ending at
    end_date, -60 = one minute earlier) and says whether it falls inside the bounds, and by how much it misses."""
    lm = ladders[ladders["winning_outcome_index"].notna()]
    yes = lm[lm["winning_outcome_index"] == 0].groupby(["asset", "day"])["strike"].max().rename("lower")
    no = lm[lm["winning_outcome_index"] == 1].groupby(["asset", "day"])["strike"].min().rename("upper")
    end = lm.groupby(["asset", "day"])["end_unix"].first()
    b = pd.concat([yes, no, end], axis=1).reset_index()
    sp = spot_1m.set_index(["asset", "ts_unix"])["price"]
    for off in offsets_s:
        key = list(zip(b["asset"], b["end_unix"] + off))
        b[f"spot_{off}"] = [sp.get(k_, np.nan) for k_ in key]
        s = b[f"spot_{off}"]
        inside = (b["lower"].isna() | (s > b["lower"])) & (b["upper"].isna() | (s <= b["upper"]))
        miss = np.where(s <= b["lower"].fillna(-np.inf), (s / b["lower"] - 1),
                        np.where(s > b["upper"].fillna(np.inf), (s / b["upper"] - 1), 0.0))
        b[f"inside_{off}"] = np.where(s.isna(), np.nan, inside.astype(float))
        b[f"miss_pct_{off}"] = np.where(s.isna(), np.nan, 100 * miss)
    return b


# ------------------------------------------------------------------------------------------- synthetic data
def synthetic(days: int = 120, assets: tuple = ("BTC", "ETH"), mispriced_share: float = 0.0, seed: int = 1,
              fills_per_strike: int = 40) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """SYNTHETIC data for self-checks, not market data: 1-minute GBM spot with two volatility regimes, one ladder per
    asset and day (strikes every 2% around the spot seven days before), and fills priced at the TRUE probability
    (true sigma) plus noise; a `mispriced_share` of fills is priced 5 cents below the true favourite probability.
    Returns (spot, ladders, fills) in the layouts used above."""
    rng = np.random.default_rng(seed)
    t0 = 1_767_225_600                      # 2026-01-01 00:00 UTC
    n = (days + 8) * 1440
    ts = t0 + 60 * np.arange(1, n + 1)
    spot_rows, ladders, fills = [], [], []
    for ai, asset in enumerate(assets):
        regime = np.repeat(rng.choice([0.45, 0.9], size=n // 4320 + 1, p=[0.7, 0.3]), 4320)[:n]
        sig_min = regime / math.sqrt(YEAR_S / 60)
        logp = np.log(50_000.0 / (ai * 20 + 1)) + np.cumsum(sig_min * rng.standard_normal(n))
        price = np.exp(logp)
        spot_rows.append(pd.DataFrame({"asset": asset, "ts_unix": ts, "price": price}))
        for d in range(8, days + 8):
            end = t0 + d * 86400 + 16 * 3600
            start = end - 7 * 86400
            i_s = int((start - t0) // 60) - 1
            i_e = int((end - t0) // 60) - 1
            s0 = price[i_s]
            for j in range(-5, 6):
                k = round(s0 * (1 + 0.02 * j), 2)
                cid = f"syn-{asset}-{d}-{j}"
                won0 = int(price[i_e] > k)
                ladders.append({"condition_id": cid, "asset": asset, "day": pd.Timestamp(end, unit="s").date().isoformat(),
                                "strike": k, "end_unix": end, "winning_outcome_index": 0 if won0 else 1})
                ft = np.sort(rng.integers(start + 3600, end - 600, size=fills_per_strike))
                idx = ((ft - t0) // 60 - 1).astype(int)
                tau = (end - ft) / YEAR_S
                q = prob_above(price[idx], k, tau, regime[idx])
                fav0 = q >= 0.5
                fav_q = np.where(fav0, q, 1 - q)
                px = np.clip(fav_q + rng.normal(0, 0.01, size=len(ft)), 0.5, 0.995)
                bad = rng.random(len(ft)) < mispriced_share
                px = np.where(bad, np.clip(fav_q - 0.05, 0.5, 0.995), px)
                won_fav = np.where(fav0, won0, 1 - won0).astype(float)
                role = np.where(rng.random(len(ft)) < 0.5, "maker", "taker")
                fills.append(pd.DataFrame({"condition_id": cid, "asset": asset, "ts_unix": ft, "end_unix": end,
                                           "strike": k, "fav_price": px, "fav_is_yes": fav0, "fav_won": won_fav,
                                           "role": role, "size": 100.0, "mispriced": bad,
                                           "day": pd.Timestamp(end, unit="s").date().isoformat()}))
    spot = pd.concat(spot_rows, ignore_index=True)
    lad = pd.DataFrame(ladders)
    f = pd.concat(fills, ignore_index=True)
    f["hours_to_end"] = (f["end_unix"] - f["ts_unix"]) / 3600
    return spot, lad, f
