"""Backtest / paper results: frames, per-rule summaries and the R1 breakdown.

Definitions (written into every report):
- pnl: payout at resolution - cost - fees (fees: taker fee from the dated schedule, UNVERIFIED; maker 0);
- cents_per_share = 100 * pnl / shares bought;  pnl_per_usdc = pnl / USDC spent on fills (return on the money put in);
- per round: PnL of each round (market) with at least one fill; mean, standard error clustered by round end time
  (rounds of different assets that end together move together), t = mean / se;
- fill_rate = rounds with a fill / rounds where the rule placed an order;
- max_drawdown: largest fall of cumulative PnL, in settlement order.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def frames(eng) -> dict[str, pd.DataFrame]:
    b = eng.broker
    orders = pd.DataFrame([{k: getattr(o, k) for k in ("oid", "cid", "outcome", "price", "size", "order_type", "rule",
                                                          "tag", "placed_ts", "filled", "cost", "fees", "status",
                                                          "first_fill_ts")} for o in b.orders.values()])
    markets = pd.DataFrame([{"cid": c, "end_ts": m.end_ts, "cadence": m.cadence, "asset": m.asset,
                             "settled": c in b.settled} for c, m in eng.markets.items()])
    return {"orders": orders, "fills": pd.DataFrame(b.fills), "settlements": pd.DataFrame(b.settlements),
            "journal": pd.DataFrame(eng.journal), "markets": markets}


def _clustered(values: pd.Series, clusters: pd.Series) -> tuple[float, float, float]:
    n = len(values)
    if n == 0:
        return np.nan, np.nan, np.nan
    mean = float(values.mean())
    if n < 2:
        return mean, np.nan, np.nan
    g = pd.DataFrame({"v": values.to_numpy(), "c": clusters.to_numpy()}).groupby("c")["v"].agg(["sum", "size"])
    k = len(g)
    if k < 2:
        return mean, np.nan, np.nan
    se = float(np.sqrt(k / (k - 1) * np.sum((g["sum"] - mean * g["size"]) ** 2)) / n)
    return mean, se, (mean / se if se > 0 else np.nan)


def _drawdown(pnl_sorted: pd.Series) -> float:
    if pnl_sorted.empty:
        return 0.0
    cum = pnl_sorted.cumsum()
    return float((cum.cummax().clip(lower=0) - cum).max())


def summarize(fr: dict, split_ts: float | None = None, label: str = "") -> pd.DataFrame:
    orders, st = fr["orders"], fr["settlements"]
    if orders.empty:
        return pd.DataFrame()
    rows = []
    rounds = (st.groupby(["rule", "cid"]).agg(pnl=("pnl", "sum"), qty=("qty", "sum"), cost=("cost", "sum"),
                                              fees=("fees", "sum"), end_ts=("end_ts", "first"), ts=("ts", "max"))
              .reset_index()) if not st.empty else pd.DataFrame(columns=["rule", "cid", "pnl", "qty", "cost", "fees",
                                                                         "end_ts", "ts"])
    placed = orders.groupby(["rule", "cid"]).agg(filled=("filled", "sum")).reset_index()
    mk = fr.get("markets", pd.DataFrame())
    if not mk.empty:
        mk = mk[mk["settled"]]                          # resolved markets only (paper: still-open ones are left out)
        ends = mk.set_index("cid")["end_ts"]
    else:
        ends = st.groupby("cid")["end_ts"].first() if not st.empty else pd.Series(dtype=float)

    def period_of(end_ts):
        if split_ts is None:
            return "all"
        return np.where(end_ts >= split_ts, "in_sample", "out_of_sample")
    rounds["period"] = period_of(rounds["end_ts"].astype(float)) if len(rounds) else []
    placed["end_ts"] = placed["cid"].map(ends)
    placed = placed[placed["end_ts"].notna()]           # markets that settled (resolved) only
    placed["period"] = period_of(placed["end_ts"].astype(float)) if len(placed) else []
    periods = ["all"] if split_ts is None else ["out_of_sample", "in_sample", "all"]
    for rule in sorted(set(placed["rule"])):
        for per in periods:
            pl = placed[(placed["rule"] == rule) & ((placed["period"] == per) if per != "all" else True)]
            rd = rounds[(rounds["rule"] == rule) & ((rounds["period"] == per) if per != "all" else True)]
            if pl.empty:
                continue
            mean, se, t = _clustered(rd["pnl"], rd["end_ts"])
            day = pd.to_datetime(rd["ts"], unit="s").dt.strftime("%Y-%m-%d")
            daily = rd.groupby(day)["pnl"].sum()
            shares, cost, pnl = float(rd["qty"].sum()), float(rd["cost"].sum()), float(rd["pnl"].sum())
            rows.append({"variant": label, "rule": rule, "period": per, "rounds_ordered": int(pl["cid"].nunique()),
                         "rounds_filled": int(len(rd)), "fill_rate": len(rd) / max(pl["cid"].nunique(), 1),
                         "shares": shares, "usdc": cost, "fees": float(rd["fees"].sum()), "pnl": pnl,
                         "cents_per_share": 100 * pnl / shares if shares else np.nan,
                         "pnl_per_usdc": pnl / cost if cost else np.nan,
                         "per_round_mean": mean, "per_round_se": se, "t": t,
                         "round_win_rate": float((rd["pnl"] > 0).mean()) if len(rd) else np.nan,
                         "max_drawdown": _drawdown(rd.sort_values("ts")["pnl"]),
                         "days": int(daily.size), "worst_day": float(daily.min()) if daily.size else np.nan,
                         "positive_days": float((daily > 0).mean()) if daily.size else np.nan})
    return pd.DataFrame(rows)


def pair_breakdown(fr: dict, split_ts: float | None = None) -> pd.DataFrame:
    """R1: completed sets vs unhedged first legs, per period."""
    o, st = fr["orders"], fr["settlements"]
    if o.empty or "tag" not in o or not (o["tag"] == "pair_leg1").any():
        return pd.DataFrame()
    l1 = o[o["tag"] == "pair_leg1"].groupby("cid").agg(q1=("filled", "sum"), c1=("cost", "sum"), f1=("fees", "sum"))
    l2 = o[o["tag"] == "pair_leg2"].groupby("cid").agg(q2=("filled", "sum"), c2=("cost", "sum"), f2=("fees", "sum"))
    d = l1.join(l2, how="left").fillna(0.0)
    d = d[d["q1"] > 0]
    if d.empty:
        return pd.DataFrame()
    pnl = st[st["rule"] == "R1"].groupby("cid").agg(pnl=("pnl", "sum"), end_ts=("end_ts", "first"))
    d = d.join(pnl, how="inner")
    d["sets"] = np.minimum(d["q1"], d["q2"])
    p1, p2 = d["c1"] / d["q1"], (d["c2"] / d["q2"]).where(d["q2"] > 0, 0.0)
    d["set_cost"] = (p1 + p2).where(d["q2"] > 0)
    d["pnl_sets"] = d["sets"] * (1 - p1 - p2) - (d["f1"] * d["sets"] / d["q1"]) - d["f2"]
    d["pnl_unhedged"] = d["pnl"] - d["pnl_sets"]
    d["unhedged"] = d["q1"] - d["sets"]
    d["period"] = "all" if split_ts is None else np.where(d["end_ts"] >= split_ts, "in_sample", "out_of_sample")
    out = []
    for per, g in [("all", d)] + ([] if split_ts is None else list(d.groupby("period"))):
        done = g[g["unhedged"] <= 1e-9]
        open_ = g[g["unhedged"] > 1e-9]
        out.append({"period": per, "rounds_first_leg_filled": len(g), "rounds_completed": len(done),
                    "completion_rate": len(done) / len(g), "set_cost_median": float(done["set_cost"].median())
                    if len(done) else np.nan, "pnl_completed_sets": float(g["pnl_sets"].sum()),
                    "rounds_unhedged": len(open_), "unhedged_shares": float(g["unhedged"].sum()),
                    "unhedged_first_leg_price_median": float((g["c1"] / g["q1"])[g["unhedged"] > 1e-9].median())
                    if len(open_) else np.nan,
                    "pnl_unhedged": float(g["pnl_unhedged"].sum()), "pnl_total": float(g["pnl"].sum())})
    return pd.DataFrame(out)


def rejections(fr: dict) -> pd.DataFrame:
    j = fr["journal"]
    if j.empty:
        return pd.DataFrame()
    r = j[j["action"] == "reject"].copy()
    if r.empty:
        return pd.DataFrame()
    from pmresearch.strategy.engine import reason_kind
    r["why"] = r["reason"].map(reason_kind)
    return (r.groupby(["rule", "why"]).agg(count=("cid", "size"), markets=("cid", "nunique")).reset_index()
            .sort_values("count", ascending=False))
