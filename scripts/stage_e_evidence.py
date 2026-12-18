"""Stage E evidence tables, from the outputs of `pmresearch profile` and `pmresearch market-calibration`.

    python scripts/stage_e_evidence.py --profiles reports/generated/profiles/stage_d \
        --calibration reports/generated/market_calibration/dec10_17 [more dirs] --verified <prefixes> \
        --out docs/strategy/evidence_stage_e.md

Every number is computed from those files; nothing is typed in by hand. Read-only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from pmresearch.profile import BUCKETS, _md

PAIR_BINS = [0, 0.90, 0.95, 0.97, 0.99, 1.0, 1.01, 1.03, 2.0]


def _load(profiles_dir: Path) -> tuple[list[dict], pd.DataFrame]:
    profiles = json.loads((profiles_dir / "profiles.json").read_text(encoding="utf-8"))
    pms = [pd.read_parquet(f).assign(w=f.stem.split("_")[-1][:8]) for f in sorted(profiles_dir.glob("markets_*.parquet"))]
    return profiles, (pd.concat(pms, ignore_index=True) if pms else pd.DataFrame())


def _ppu(g: pd.DataFrame) -> pd.DataFrame:
    g["pnl_per_usdc"] = g["pnl"] / g["buy_usdc"].where(g["buy_usdc"] > 0)
    return g


def pair_tables(pm: pd.DataFrame, wallets: list[str]) -> dict[str, pd.DataFrame]:
    pr = pm[(pm["bucket"] == "pair") & pm["w"].isin(wallets)].copy()
    pr["pair_cost_band"] = pd.cut(pr["pair_cost"], PAIR_BINS).astype(str)
    pr["month"] = pd.to_datetime(pr["first_fill"], unit="s").dt.strftime("%Y-%m")
    pr["updown"] = pr["market_type"].str.startswith("updown")
    pr["role"] = pd.cut(pr["taker_share"], [-0.01, 0.5, 1.01], labels=["mostly_maker", "mostly_taker"], right=False)
    pr["leg_gap"] = pd.cut(pr["leg_gap_secs"], [-1, 0, 60, 600, 3600, 1e12],
                           labels=["same second", "1-60s", "1-10m", "10-60m", ">1h"])
    agg = dict(markets=("pnl", "size"), wallets=("w", "nunique"), buy_usdc=("buy_usdc", "sum"), pnl=("pnl", "sum"))
    out = {}
    for name, by in (("pair_cost_band", ["pair_cost_band"]), ("pair_cost_band_updown", ["updown", "pair_cost_band"]),
                     ("pair_updown_by_wallet", ["updown", "w"]), ("pair_cost_band_by_wallet", ["w", "pair_cost_band"]),
                     ("pair_role", ["role"]), ("pair_leg_gap", ["leg_gap"]), ("pair_month", ["month"])):
        g = _ppu(pr.groupby(by, observed=True).agg(**agg).reset_index())
        if name in ("pair_leg_gap", "pair_role"):
            g = g.merge(pr.groupby(by, observed=True)["pair_cost"].median().rename("pair_cost_median").reset_index(), on=by)
        out[name] = g
    ud = pr[pr["market_type"].str.startswith("updown")].copy()
    # old route-A notes: buy the cheap side first (<= ~0.35), complete >= 60 s before the end; tested here
    mins = ud["cadence"].map({"5m": 5, "15m": 15, "1h": 60, "4h": 240, "daily": 1440})
    ud["first_leg_band"] = pd.cut(ud["first_leg_vwap"], [0, 0.35, 0.45, 0.55, 0.65, 1.0]).astype(str)
    ud["completed_secs_to_end"] = pd.cut(mins * 60 - ud["entry_secs_from_start"] - ud["leg_gap_secs"],
                                         [-1e12, 0, 60, 300, 900, 1e12]).astype(str)
    for name, col in (("pair_updown_first_leg", "first_leg_band"), ("pair_updown_completed_to_end", "completed_secs_to_end")):
        g = ud.groupby(col).agg(**agg, pair_cost_median=("pair_cost", "median"),
                                share_cost_le_095=("pair_cost", lambda x: float((x <= 0.95).mean()))).reset_index()
        out[name] = _ppu(g)
    out["pair_updown_timing"] = ud.groupby("cadence").agg(
        markets=("pnl", "size"), wallets=("w", "nunique"), entry_secs_from_start_median=("entry_secs_from_start", "median"),
        leg_gap_secs_median=("leg_gap_secs", "median"), first_leg_vwap_median=("first_leg_vwap", "median"),
        pair_cost_median=("pair_cost", "median"), merged_share=("merge_qty", "sum")).reset_index()
    qty = ud.groupby("cadence")["pair_qty"].sum()
    out["pair_updown_timing"]["merged_share"] = (out["pair_updown_timing"]["merged_share"]
                                                 / out["pair_updown_timing"]["cadence"].map(qty)).round(3)
    return out


def bucket_tables(profiles: list[dict], verified: list[str]) -> dict[str, pd.DataFrame]:
    rows = [{"w": p["wallet"][:8], "bucket": b, **{k: v.get(k) for k in ("markets", "buy_usdc", "pnl", "pnl_per_usdc",
                                                                        "avg_main_vwap", "main_win_rate")}}
            for p in profiles if p["wallet"][:8] in verified for b, v in (p.get("buckets") or {}).items()]
    d = pd.DataFrame(rows)
    tot = d.groupby("bucket").agg(wallets=("w", "nunique"), markets=("markets", "sum"), buy_usdc=("buy_usdc", "sum"),
                                  pnl=("pnl", "sum")).reset_index()
    tot["wallets_positive"] = tot["bucket"].map(d[d["pnl"] > 0].groupby("bucket")["w"].nunique()).fillna(0).astype(int)
    tot = _ppu(tot)
    tot["bucket"] = pd.Categorical(tot["bucket"], BUCKETS, ordered=True)
    fav = d[d["bucket"].isin(["favorite", "late_fav"])].sort_values(["bucket", "w"])
    return {"buckets_pooled": tot.sort_values("bucket"), "favorite_by_wallet": fav}


def updown_favorite_table(pm: pd.DataFrame, verified: list[str]) -> pd.DataFrame:
    """Favorite / late-favorite positions in up/down rounds, by inferred role and time to the end, and by wallet."""
    x = pm[pm["w"].isin(verified) & pm["market_type"].str.startswith("updown")
           & pm["bucket"].isin(["favorite", "late_fav"])].copy()
    x["role"] = pd.cut(x["taker_share"], [-0.01, 0.5, 1.01], labels=["mostly_maker", "mostly_taker"], right=False)
    x["to_end"] = pd.cut(x["buy_secs_to_end_median"], [-1e9, 300, 900, 3600, 1e12],
                         labels=["<=5m", "5-15m", "15-60m", ">1h"])
    x["main_won_f"] = x["main_won"].map(lambda v: np.nan if v is None or (isinstance(v, float) and np.isnan(v)) else float(v))
    g = x.groupby(["to_end", "role", "w", "cadence"], observed=True).agg(
        markets=("pnl", "size"), buy_usdc=("buy_usdc", "sum"), pnl=("pnl", "sum"),
        vwap_median=("main_vwap", "median"), main_win_rate=("main_won_f", "mean")).reset_index()
    return _ppu(g)


def bots_table(profiles: list[dict], bots: list[str]) -> pd.DataFrame:
    """Ledger PnL of the 5-minute maker bots: per-market sum in ledger terms vs plain cash flow (the gap is sale
    proceeds of shares whose acquisition the activity feed does not list)."""
    return pd.DataFrame([{"w": p["wallet"][:8], "markets": p.get("markets"), "buy_usdc": p.get("buy_usdc"),
                          "pnl_markets_ledger": p.get("pnl_markets"), "pnl_markets_cash": p.get("pnl_cash_markets"),
                          "ledger_total_pnl_fifo": p.get("total_pnl_fifo"), "income": p.get("income"),
                          "taker_share": p.get("taker_share_fills")} for p in profiles if p["wallet"][:8] in bots])


def capacity_table(cal_dirs: list[str]) -> pd.DataFrame:
    """USDC traded per round at 0.80-0.95 in the last 5 minutes, by role and cadence (all wallets' fills)."""
    parts = []
    for c in cal_dirs:
        f = Path(c) / "fills.parquet"
        if not f.exists():
            continue
        x = pd.read_parquet(f, columns=["condition_id", "cadence", "role", "price", "size", "secs_to_end"])
        n_mk = x.groupby("cadence")["condition_id"].nunique()
        x = x[x["price"].between(0.80, 0.95) & x["secs_to_end"].between(0, 300)]
        x = x.assign(usdc=x["size"] * x["price"])
        per = x.groupby(["role", "cadence", "condition_id"])["usdc"].sum().reset_index()
        g = per.groupby(["role", "cadence"])["usdc"].agg(rounds_with_fills="size", median_usdc="median",
                                                         p90_usdc=lambda v: v.quantile(0.9)).reset_index()
        g["rounds_in_sample"] = g["cadence"].map(n_mk)
        parts.append(g.assign(sample=Path(c).name))
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()


def sizing_table(profiles: list[dict], verified: list[str]) -> pd.DataFrame:
    return pd.DataFrame([{"w": p["wallet"][:8], "bucket": b, **v} for p in profiles if p["wallet"][:8] in verified
                         for b, v in (p.get("sizing") or {}).items() if b in ("pair", "favorite", "late_fav")])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profiles", required=True)
    ap.add_argument("--calibration", nargs="+", required=True, help="one or more market-calibration output dirs")
    ap.add_argument("--verified", nargs="+", required=True, help="8-character wallet prefixes that pass the 5% check")
    ap.add_argument("--pair-wallets", nargs="+", default=["0xcc500c", "0xa1637e", "0xa19cba", "0xab155a", "0x6916cc"])
    ap.add_argument("--bots", nargs="*", default=["0x3798bd", "0x61d77b", "0x217d1e", "0x5bf678", "0x976dcf",
                                                  "0xcc39a5", "0xda4ef9", "0xe802a4"])
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    profiles, pm = _load(Path(a.profiles))
    md = ["# Stage E evidence tables", "",
          f"Generated by `scripts/stage_e_evidence.py` from `{a.profiles}` and {', '.join(f'`{c}`' for c in a.calibration)}. Wallet tables use "
          f"the verified wallets only ({len(a.verified)}); pair tables use {', '.join(a.pair_wallets)}.", ""]
    for name, t in {**bucket_tables(profiles, a.verified), **pair_tables(pm, a.pair_wallets)}.items():
        md += [f"## {name}", "", _md(t.round(4)), ""]
    md += ["## updown_favorite_by_role_and_time", "", _md(updown_favorite_table(pm, a.verified).round(4)), ""]
    md += ["## sizing_per_market (USDC bought per market)", "", _md(sizing_table(profiles, a.verified)), ""]
    md += ["## maker_bots_ledger", "", "pnl_markets_ledger: per-market PnL in ledger terms (realized FIFO - fees + "
           "open value - cost); pnl_markets_cash: plain cash flow, which counts proceeds of shares the feed shows no "
           "acquisition for as profit.", "", _md(bots_table(profiles, a.bots).round(2)), ""]
    md += ["## capacity_last_5m_080_095", "", "USDC per round traded at 0.80-0.95 in the last 5 minutes, all wallets; "
           "maker_buy = resting bids that were sold into, taker_buy = buys at the ask.", "",
           _md(capacity_table(a.calibration).round(1)), ""]
    keep = ["role", "price_band", "period", "cadence", "rule", "to_end", "windows", "markets", "fills", "usdc",
            "avg_price", "win_rate", "windows_lost", "fee_per_share", "edge_after_fee", "t", "eq_edge", "eq_t",
            "eq_edge_lb95"]
    for c in a.calibration:
        cal = Path(c)
        for name in ("by_price_band", "by_price_band_period", "favorite_rules_period", "favorite_rules_cadence"):
            f = cal / f"{name}.parquet"
            if f.exists():
                t = pd.read_parquet(f)
                md += [f"## market_{name} ({cal.name})", "", _md(t[[k for k in keep if k in t]].round(4)), ""]
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text("\n".join(md), encoding="utf-8")
    print(f"written: {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
