"""Wallet research, stage W4: replay of strategy P2 with a spot-price model (pmresearch.ladder_model).

Simulation only. Inputs: the W3 ladder tapes (data/w3, from wallet_w3_fetch.py), the P2 wallets' own fills (DuckDB,
read-only) and a spot price file. No spot file is fetched here: this machine cannot reach Binance (HTTP 451) and has
no RPC endpoint; see docs/wallet_research/W4_design.md for the spot data this needs.

  selfcheck  SYNTHETIC data only: the pipeline must find a planted 5-cent mispricing and must not find an edge in
             fairly priced fills. Writes reports/generated/wallet_research/w4/selfcheck.csv.
  run        --spot FILE [FILE ...] (Parquet or CSV[.gz] with asset, ts_unix, price): basis check against the strikes each
             ladder resolved to, walk-forward model calibration (model vs market log loss on the same points), the
             rule replay by quarter against the market cell, the P2 wallets' model edge, and the acceptance verdict.
             Writes CSV tables and docs/wallet_research/W4_evidence.md.

    .venv/bin/python scripts/wallet_w4_p2.py selfcheck
    .venv/bin/python scripts/wallet_w4_p2.py run --spot chainlink_5m.csv.gz chainlink_noon_window.csv.gz
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wallet_w3_tests import FMT, cell_stats, ladder_fills, md, wallet_cells, wallet_names  # noqa: E402

from pmresearch import ladder_model as L  # noqa: E402

ASSET_WORDS = {"bitcoin": "BTC", "ethereum": "ETH", "solana": "SOL", "xrp": "XRP"}
THETAS = (0.01, 0.02, 0.03, 0.05)
HALF_LIVES = (6.0, 24.0, 72.0)
CELLS = {"P2 cell 0.90-0.97, 24-96h": (0.90, 0.97, 24, 96), "wide 0.85-0.98, 6-96h": (0.85, 0.98, 6, 96)}


def selfcheck(out: Path) -> pd.DataFrame:
    rows = []
    for mis in (0.0, 0.25):
        spot, _, f = L.synthetic(days=120, assets=("BTC", "ETH"), mispriced_share=mis, seed=5, fills_per_strike=40)
        s1 = L.resample_spot(spot)
        f = L.attach_spot(f, s1, L.ewma_sigma(s1, 24))
        q = L.prob_above(f["s"], f["strike"], (f["end_unix"] - f["ts_unix"]) / L.YEAR_S, f["sigma"])
        f["q_fav"] = np.where(f["fav_is_yes"], q, 1 - q)
        f = f.dropna(subset=["q_fav"])
        cell = f[(f["fav_price"] >= 0.90) & (f["fav_price"] < 0.97) & (f["hours_to_end"] >= 24)
                 & (f["hours_to_end"] < 96)]
        for th in (0.01, 0.03):
            tr = L.rule_trades(f, th, maker_only=False)
            m, se, t = L.day_clustered(tr["edge_c"], tr["day"])
            rows.append({"mispriced_share": mis, "theta": th, "cell_edge_c": 100 * (cell["fav_won"] - cell["fav_price"]).mean(),
                         "trades": len(tr), "rule_edge_c": m, "se_c": se, "t": t,
                         "mispriced_in_trades": tr["mispriced"].mean()})
    d = pd.DataFrame(rows)
    out.mkdir(parents=True, exist_ok=True)
    d.to_csv(out / "selfcheck.csv", index=False)
    return d


def load_spot(paths: list[str]) -> pd.DataFrame:
    """One or more files with asset, ts_unix, price (Parquet or CSV[.gz]); a point repeated across files counts once."""
    s = pd.concat([pd.read_parquet(p) if p.endswith(".parquet") else pd.read_csv(p) for p in paths], ignore_index=True)
    s = s[["asset", "ts_unix", "price"]].dropna().drop_duplicates(["asset", "ts_unix"], keep="last")
    s["asset"] = s["asset"].str.upper()
    s["ts_unix"] = s["ts_unix"].astype("int64")
    return s[s["price"] > 0]


def parse_wallet_fills(w: pd.DataFrame) -> pd.DataFrame:
    w = w.copy()
    q = w["question"].str.lower()
    w["asset"] = None
    for word, a in ASSET_WORDS.items():
        w.loc[q.str.contains(word), "asset"] = a
    w["strike"] = w["question"].map(L.parse_strike)
    return w.dropna(subset=["asset", "strike"])


def with_q(rows: pd.DataFrame, s1, sigs: dict, params: pd.DataFrame, hl: float) -> pd.DataFrame:
    """Attach spot and sigma (half-life hl), then q_yes with each quarter's walk-forward parameters."""
    r = L.attach_spot(rows, s1, sigs[hl])
    r["q_yes"] = np.nan
    for p in params.dropna(subset=["kappa"]).itertuples():
        m = r["quarter"] == p.quarter
        if m.any():
            r.loc[m, "q_yes"] = L.model_q(r[m], {"kappa": p.kappa, "w": p.w, "lam": p.lam})
    if "y" in r:
        r["q_fav"] = np.where(r["y"] >= 0.5, r["q_yes"], 1 - r["q_yes"])
    return r


def run(a) -> None:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    spot = load_spot(a.spot)
    s1 = L.resample_spot(spot)
    sigs = {hl: L.ewma_sigma(s1, hl) for hl in HALF_LIVES}
    lm = pd.read_parquet(Path(a.data) / "ladder_markets.parquet")
    lm = lm[lm["winning_outcome_index"].notna() & lm["end_date"].notna()].copy()
    lm["strike"] = lm["question"].map(L.parse_strike)    # re-parsed: early files missed the "K" in "$112K"
    lm["end_unix"] = pd.to_datetime(lm["end_date"], utc=True).map(lambda x: int(x.timestamp()))
    doc = ["# W4 evidence: P2 with a spot-price model (generated by scripts/wallet_w4_p2.py)", "",
           f"Spot files: {', '.join(f'`{Path(x).name}`' for x in a.spot)} ({spot['asset'].value_counts().to_dict()} points, "
           f"{pd.to_datetime(spot['ts_unix'].min(), unit='s')} to {pd.to_datetime(spot['ts_unix'].max(), unit='s')} UTC). "
           "Method: `pmresearch/ladder_model.py`. Simulation only.", ""]

    # 1. basis against the resolved strikes
    b = L.bracket_check(lm, s1)
    b.to_csv(out / "bracket_check.csv", index=False)
    bs = b.groupby("asset").agg(days=("day", "size"), inside_end=("inside_0", "mean"),
                                inside_prev_min=("inside_-60", "mean"),
                                miss_p95_pct=("miss_pct_0", lambda x: x.abs().quantile(0.95))).reset_index()
    doc += ["## 1. Does the spot source agree with how the ladders resolved?", "",
            "inside_end = share of (asset, day) where the spot at the end minute lies between the highest strike that "
            "resolved YES and the lowest that resolved NO; inside_prev_min = the same one minute earlier; "
            "miss_p95_pct = 95th percentile of the distance outside that bracket, in percent.", "",
            md(bs, None, {"inside_end": "{:.3f}", "inside_prev_min": "{:.3f}", "miss_p95_pct": "{:.3f}"}), ""]

    # 2. walk-forward calibration on spot-only points, model vs market
    pts = L.calibration_points(lm)
    pts["quarter"] = pd.to_datetime(pts["end_unix"], unit="s").dt.to_period("Q").astype(str)
    quarters = sorted(pts["quarter"].unique())
    fills = ladder_fills(Path(a.data))
    last = fills[["condition_id", "ts_unix", "y"]].sort_values("ts_unix")
    pts = pd.merge_asof(pts.sort_values("ts_unix"), last.rename(columns={"y": "q_mkt", "ts_unix": "t_mkt"}).assign(
        ts_unix=lambda d: d["t_mkt"]), on="ts_unix", by="condition_id", direction="backward",
        tolerance=3 * 3600).drop(columns=["t_mkt"], errors="ignore")
    cal, params_by_hl, rel = [], {}, []
    for hl in HALF_LIVES:
        p_ = L.attach_spot(pts, s1, sigs[hl])
        wf = L.walk_forward(p_, quarters)
        params_by_hl[hl] = wf
        p_ = with_q(pts, s1, sigs, wf, hl)
        ok = p_.dropna(subset=["q_yes", "q_mkt"])
        for qtr, g in ok.groupby("quarter"):
            cal.append({"half_life_h": hl, "quarter": qtr, "points": len(g),
                        "model_log_loss": L.log_loss(g["q_yes"], g["yes_won"]),
                        "market_log_loss": L.log_loss(g["q_mkt"], g["yes_won"])})
        rel.append(L.reliability(p_.dropna(subset=["q_yes"])).assign(half_life_h=hl))
        wf.assign(half_life_h=hl).to_csv(out / f"walk_forward_hl{int(hl)}.csv", index=False)
    cal = pd.DataFrame(cal)
    cal.to_csv(out / "calibration_by_quarter.csv", index=False)
    rel = pd.concat(rel, ignore_index=True)
    rel.to_csv(out / "reliability.csv", index=False)
    tot = cal.groupby("half_life_h").apply(lambda g: pd.Series({
        "points": g["points"].sum(), "model": np.average(g["model_log_loss"], weights=g["points"]),
        "market": np.average(g["market_log_loss"], weights=g["points"])}), include_groups=False).reset_index()
    best_hl = float(tot.sort_values("model").iloc[0]["half_life_h"]) if len(tot) else HALF_LIVES[1]
    doc += ["## 2. Model calibration (parameters from earlier quarters only)", "",
            "Points: every resolved strike 24, 48, 72 and 96 h before its end, where a market price (last fill of the "
            "strike in the previous 3 h) exists. Lower log loss is better; the market column is the benchmark the "
            f"model must beat. The half-life with the lowest model loss ({best_hl:g} h) is used below.", "",
            md(tot, None, {"half_life_h": "{:.0f}", "points": "{:,.0f}", "model": "{:.4f}", "market": "{:.4f}"}), "",
            md(cal[cal["half_life_h"] == best_hl], None, {"half_life_h": "{:.0f}", "model_log_loss": "{:.4f}",
                                                         "market_log_loss": "{:.4f}"}),
            "", md(rel[rel["half_life_h"] == best_hl], ["bin", "points", "mean_q", "yes_rate"],
                   {"mean_q": "{:.3f}", "yes_rate": "{:.3f}"}), ""]

    # 3. rule replay on market fills
    f = with_q(fills, s1, sigs, params_by_hl[best_hl], best_hl).dropna(subset=["q_fav"])
    f["cluster"] = f["day"]
    rows, verdict = [], []
    for cname, (lo, hi, hlo, hhi) in CELLS.items():
        cell = f[(f["fav_price"] >= lo) & (f["fav_price"] < hi) & (f["hours_to_end"] >= hlo) & (f["hours_to_end"] < hhi)]
        base = cell_stats(cell[cell["role"] == "maker"], ["quarter"], "cluster").set_index("quarter")["edge_c"]
        for th in THETAS:
            for maker_only, slip in ((True, 0.0), (True, 0.01), (False, 0.01)):
                tr = L.rule_trades(f, th, lo, hi, hlo, hhi, maker_only=maker_only, slip=slip)
                tr["quarter"] = pd.to_datetime(tr["end_unix"], unit="s").dt.to_period("Q").astype(str)
                m, se, t = L.day_clustered(tr["edge_c"], tr["day"])
                daily = tr.groupby("day")["pnl"].sum().sort_index()
                eq = daily.cumsum()
                byq = tr.groupby("quarter")["edge_c"].mean()
                over = (byq - base.reindex(byq.index)).dropna()
                r = {"cell": cname, "theta": th, "fills": "maker only" if maker_only else "any", "slip": slip,
                     "trades": len(tr), "edge_c": m, "se_c": se, "t": t, "pnl": tr["pnl"].sum(),
                     "worst_day": daily.min() if len(daily) else np.nan,
                     "max_dd": float((eq.cummax() - eq).max()) if len(eq) else np.nan,
                     "quarters": len(byq), "quarters_pos": int((byq > 0).sum()),
                     "mean_over_market_c": over.mean() if len(over) else np.nan}
                rows.append(r)
                for qtr, g in tr.groupby("quarter"):
                    verdict.append({"cell": cname, "theta": th, "fills": r["fills"], "slip": slip, "quarter": qtr,
                                    "trades": len(g), "edge_c": g["edge_c"].mean(),
                                    "market_maker_edge_c": base.get(qtr, np.nan)})
    rr = pd.DataFrame(rows)
    rq = pd.DataFrame(verdict)
    rr.to_csv(out / "rule_summary.csv", index=False)
    rq.to_csv(out / "rule_by_quarter.csv", index=False)
    rr["accept"] = np.where((rr["mean_over_market_c"] >= 2) & (rr["quarters_pos"] >= 3) & (rr["t"] >= 2), "yes", "no")
    acc = rr[(rr["fills"] == "maker only") & (rr["slip"] == 0.01)][["cell", "theta", "accept"]]
    doc += ["## 3. Rule replay (one trade per strike, 100 USDC, held to resolution)", "",
            "edge_c = cents per share (clustered by resolution day); mean_over_market_c = mean over quarters of the "
            "rule's edge minus the market's maker edge in the same cell and quarter. Burn-in quarters (no earlier "
            "data for the parameters) have no model probability and no trades.", "",
            md(rr, ["cell", "theta", "fills", "slip", "trades", "edge_c", "se_c", "t", "pnl", "worst_day", "max_dd",
                    "quarters", "quarters_pos", "mean_over_market_c", "accept"],
               {**FMT, "theta": "{:.2f}", "slip": "{:.2f}", "mean_over_market_c": "{:+.2f}"}), "",
            md(rq[(rq["fills"] == "maker only") & (rq["slip"] == 0.0)], None,
               {"theta": "{:.2f}", "slip": "{:.2f}", "edge_c": "{:+.2f}", "market_maker_edge_c": "{:+.2f}"}), ""]

    # 4. do the P2 wallets buy where the model sees an edge?
    try:
        w = parse_wallet_fills(wallet_cells(a.db, wallet_names(a.labels, Path(a.wallet_research) / "sample.csv", "P2")))
        w = with_q(w, s1, sigs, params_by_hl[best_hl], best_hl).dropna(subset=["q_fav"])
        lo, hi, hlo, hhi = CELLS["P2 cell 0.90-0.97, 24-96h"]
        sel = lambda d: d[(d["fav_price"] >= lo) & (d["fav_price"] < hi) & (d["hours_to_end"] >= hlo)  # noqa: E731
                          & (d["hours_to_end"] < hhi)]
        wc, mc = sel(w), sel(f)
        mech = pd.concat([wc.assign(who=wc["name"]), mc.assign(who="market (all fills)")])
        mech["gap"] = mech["q_fav"] - mech["fav_price"]
        mt = mech.groupby("who").agg(fills=("gap", "size"), mean_gap_c=("gap", lambda x: 100 * x.mean()),
                                     share_gap_ge_2c=("gap", lambda x: (x >= 0.02).mean()),
                                     edge_c=("fav_won", lambda x: np.nan)).reset_index()
        for i, r in mt.iterrows():
            g = mech[mech["who"] == r["who"]]
            mt.loc[i, "edge_c"] = 100 * (g["fav_won"] - g["fav_price"]).mean()
        mt.to_csv(out / "wallet_model_gap.csv", index=False)
        doc += ["## 4. Do the P2 wallets buy where the model sees value?", "",
                "gap = model probability of the favourite minus the price paid, in the P2 cell. If the model captures "
                "the wallets' selection, their mean gap is clearly above the market's.", "",
                md(mt, None, {"mean_gap_c": "{:+.2f}", "share_gap_ge_2c": "{:.2f}", "edge_c": "{:+.2f}"}), ""]
    except Exception as exc:  # noqa: BLE001  the wallet comparison must not stop the replay
        doc += [f"(wallet comparison skipped: {type(exc).__name__}: {exc})", ""]

    doc += ["## 5. Acceptance (W3 criteria: maker fills, +0.01 price, beat the market cell by 2 cents, 3 positive "
            "quarters, t >= 2)", "", md(acc, None, {"theta": "{:.2f}"}), ""]
    Path(a.md).write_text("\n".join(doc) + "\n", encoding="utf-8")
    print(f"written {a.md} and tables in {out}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="reports/generated/wallet_research/w4")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("selfcheck")
    s.set_defaults(func=lambda a: print(selfcheck(Path(a.out)).round(3).to_string(index=False)))
    s = sub.add_parser("run")
    s.add_argument("--spot", required=True, nargs="+", help="spot files (asset, ts_unix, price)")
    s.add_argument("--data", default="data/w3")
    s.add_argument("--db", default="data/pmresearch.duckdb")
    s.add_argument("--labels", default="docs/wallet_research/w2_labels.csv")
    s.add_argument("--wallet-research", default="reports/generated/wallet_research")
    s.add_argument("--md", default="docs/wallet_research/W4_evidence.md")
    s.set_defaults(func=run)
    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
