"""Wallet research, stage W2: one evidence card per wallet, generated from the stage D profiles.

Inputs (no network, no database):
  --profiles DIR [DIR ...]   output directories of `pmresearch profile` (profiles.json + markets_<wallet>.parquet)
  reports/generated/wallet_research/sample.csv          W1 sample (tier, status, official PnL, observables)
  reports/generated/wallet_research/markout_summary.csv (optional) scripts/wallet_markout.py
  reports/generated/wallet_research/fill_timing.csv     (optional) scripts/wallet_fill_timing.py
Writes:
  reports/generated/wallet_research/w2_wallet_features.csv   one row per wallet (for W3)
  --md (default docs/wallet_research/W2_evidence.md)         the cards, after a summary table
  --labels (default docs/wallet_research/w2_labels.csv)      hand-written strategy label per wallet (code, confidence,
                                                            note); the table puts the measured numbers next to it

Market families come from the question text (the stored Crypto flag misses BNB, DOGE, HYPE and token events):
  updown_<cadence>  "Up or Down" rounds;  above_on_date  "above / below $x on <date>";  reach_by_date  "reach / dip to /
  hit $x by <date>" (path dependent);  range  "between $x and $y";  crypto_event  other Crypto markets;  other.
Buckets, pair cost, maker/taker (inferred from the taker-only /v2/trades feed) and per-market PnL are profile.py's;
see its docstring for what is measured and what is inferred.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path("reports/generated/wallet_research")
CRYPTO_WORDS = re.compile(r"\b(bitcoin|btc|ethereum|eth|solana|sol|xrp|ripple|bnb|dogecoin|hyperliquid|hype|monad|"
                          r"crypto|fdv|airdrop|zachxbt|memecoin|stablecoin|tether|usdt|binance|microstrategy|megaeth|"
                          r"pump\.fun|public sale)\b")


def family(q: str, market_type: str, cadence) -> str:
    t = str(q).lower()
    if "up or down" in t:
        return f"updown_{cadence}" if isinstance(cadence, str) and cadence else "updown_other"
    if not CRYPTO_WORDS.search(t) and not str(market_type).startswith(("updown", "crypto")):
        return "other"
    if re.search(r"\bbetween\b", t):
        return "range"
    if re.search(r"\b(reach|dip to|hit|all time high)\b", t):
        return "reach_by_date"
    if re.search(r"\b(above|below)\b", t):
        return "above_on_date"
    return "crypto_event"


def _pct(x: float) -> str:
    return "" if x is None or pd.isna(x) else f"{x * 100:.0f}%"


def _n(x: float, f: str = "{:,.0f}") -> str:
    return "" if x is None or pd.isna(x) else f.format(x)


def _tbl(head: list[str], rows: list[list[str]]) -> str:
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
                     + ["| " + " | ".join(r) + " |" for r in rows])


def features(w: str, prof: dict, pm: pd.DataFrame) -> dict:
    pm = pm.copy()
    pm["family"] = [family(q, mt, c) for q, mt, c in zip(pm["question"], pm["market_type"], pm["cadence"])]
    buy = float(pm["buy_usdc"].sum()) or np.nan
    pnl = float(pm["pnl"].sum())
    pos = pm.loc[pm["pnl"] > 0, "pnl"].sort_values(ascending=False)
    f = {"wallet": w, "markets": len(pm), "buy_usdc": buy, "pnl_markets": pnl, "pnl_per_usdc": pnl / buy,
         "taker_share_fills": prof.get("taker_share_fills"),
         "hold_to_resolution_share": prof.get("hold_to_resolution_share"),
         "positive_days_share": prof.get("positive_days_share"),
         "top5_markets_pnl_share": float(pos.head(5).sum() / pnl) if pnl > 0 else np.nan,
         "best_market_pnl": float(pos.iloc[0]) if len(pos) else np.nan,
         "markets_won_share": float((pm["pnl"] > 0).mean()),
         "hours_top6_share": prof.get("hours_utc_top6_share")}
    for fam, x in pm.groupby("family"):
        f[f"vol_{fam}"] = float(x["buy_usdc"].sum() / buy)
        f[f"pnl_{fam}"] = float(x["pnl"].sum())
    for bk, x in pm.groupby("bucket"):
        f[f"bvol_{bk}"] = float(x["buy_usdc"].sum() / buy)
        f[f"bpnl_{bk}"] = float(x["pnl"].sum())
    pr = prof.get("pair") or {}
    for k in ("pair_cost_vwap", "share_below_1", "merged_share", "leg_gap_secs_median", "same_second_share",
              "first_leg_vwap_median", "second_leg_vwap_median", "pnl_per_usdc"):
        f[f"pair_{k}"] = pr.get(k)
    al = prof.get("after_loss") or {}
    f["after_loss_ratio"] = al.get("ratio")
    months = pd.Series(prof.get("pnl_by_month") or {}, dtype=float)
    f["months"] = len(months)
    f["months_positive_share"] = float((months > 0).mean()) if len(months) else np.nan
    f["pnl_last_3_months_local"] = float(months.sort_index().tail(3).sum()) if len(months) else np.nan
    return f, pm


def card(r: pd.Series, prof: dict, pm: pd.DataFrame, mko: pd.DataFrame | None, tim: pd.DataFrame | None) -> str:
    name = str(r.get("name") or "")
    head = f"### {name if not name.lower().startswith(r.wallet[:8]) else r.wallet[:10]} `{r.wallet}`"
    meta = (f"Tier {r.tier}, {r.status}. Official economic PnL {_n(r.economic_pnl)} USDC; "
            f"fills {_n(r.fills)}, {r.first_fill and str(r.first_fill)[:10]} .. {str(r.last_fill)[:10]}"
            + (f" (window {r.window})" if isinstance(r.get('window'), str) else "")
            + f"; taker share (est.) {_pct(prof.get('taker_share_fills'))}; merge / split / redeem over fill volume "
              f"{_n(r.merge_ratio, '{:.2f}')} / {_n(r.split_ratio, '{:.2f}')} / {_n(r.redeem_ratio, '{:.2f}')}.")
    buy = pm["buy_usdc"].sum() or np.nan
    fam = pm.groupby("family").agg(markets=("pnl", "size"), buy=("buy_usdc", "sum"), pnl=("pnl", "sum"),
                                   won=("pnl", lambda x: float((x > 0).mean())))
    fam = fam.sort_values("buy", ascending=False)
    t1 = _tbl(["family", "markets", "buy share", "PnL (ledger)", "PnL per 1 USDC bought", "markets won"],
              [[k, _n(v.markets), _pct(v.buy / buy), _n(v.pnl), _n(v.pnl / v.buy if v.buy else np.nan, "{:+.3f}"),
                _pct(v.won)] for k, v in fam.head(6).iterrows()])
    bk = pd.DataFrame(prof.get("buckets") or {}).T
    rows = []
    for k, v in bk.iterrows():
        rows.append([k, _n(v.get("markets")), _pct(v.get("buy_usdc") / buy), _n(v.get("pnl")),
                     _n(v.get("pnl_per_usdc"), "{:+.3f}"), _pct(v.get("win_rate")),
                     _n(v.get("avg_main_vwap"), "{:.3f}"), _pct(v.get("main_win_rate"))])
    t2 = _tbl(["bucket", "markets", "buy share", "PnL", "PnL per 1 USDC", "markets won", "avg price of main side",
               "main side won"], rows)
    lines = [head, meta, t1, t2]
    pr = prof.get("pair")
    if pr:
        lo, hi = pr.get("pnl_cost_below_1") or {}, pr.get("pnl_cost_at_or_above_1") or {}
        lines.append(f"Pairs: {pr.get('markets')} markets; cost per set VWAP {pr.get('pair_cost_vwap')}, median "
                     f"{pr.get('pair_cost_median')}, below 1 in {_pct(pr.get('share_below_1'))}; merged "
                     f"{_pct(pr.get('merged_share'))} of paired shares; legs: first-leg VWAP median "
                     f"{pr.get('first_leg_vwap_median')}, second {pr.get('second_leg_vwap_median')}, gap median "
                     f"{pr.get('leg_gap_secs_median')} s, same second {_pct(pr.get('same_second_share'))}; "
                     f"PnL per 1 USDC {pr.get('pnl_per_usdc')}: cost < 1 {lo.get('markets')} markets PnL "
                     f"{_n(lo.get('pnl'))}, cost >= 1 {hi.get('markets')} markets PnL {_n(hi.get('pnl'))}.")
    ue = prof.get("updown_entry") or {}
    if ue:
        bc = "; ".join(f"{c}: {v.get('markets')} markets, first buy {v.get('entry_median')} s after the start, "
                       f"median buy {v.get('to_end_median')} s before the end" for c, v in (ue.get("by_cadence") or {}).items())
        lines.append(f"Up/down timing: {bc}.")
    mt = prof.get("maker_vs_taker") or {}
    if mt:
        mk, tk = mt.get("mostly_maker") or {}, mt.get("mostly_taker") or {}
        lines.append(f"Maker vs taker (inferred, per market): mostly maker {mk.get('markets')} markets, PnL "
                     f"{_n(mk.get('pnl'))} (buy {_n(mk.get('buy_usdc'))}); mostly taker {tk.get('markets')} markets, "
                     f"PnL {_n(tk.get('pnl'))} (buy {_n(tk.get('buy_usdc'))}).")
    other = []
    if prof.get("hold_to_resolution_share") is not None:
        other.append(f"one-sided shares held to resolution {_pct(prof['hold_to_resolution_share'])}")
    if prof.get("after_loss"):
        other.append(f"size after a loss / after a win {prof['after_loss'].get('ratio')}")
    if prof.get("hours_utc_top6_share") is not None:
        other.append(f"busiest 6 UTC hours carry {_pct(prof['hours_utc_top6_share'])} of buys")
    pos = pm.loc[pm["pnl"] > 0, "pnl"].sort_values(ascending=False)
    tot = pm["pnl"].sum()
    if tot > 0:
        other.append(f"top 5 markets = {_pct(pos.head(5).sum() / tot)} of ledger PnL")
    sz = prof.get("sizing") or {}
    if sz:
        other.append("median buy per market " + ", ".join(f"{k} {_n(v.get('median_usdc'))}" for k, v in sz.items()))
    months = pd.Series(prof.get("pnl_by_month") or {}, dtype=float).sort_index()
    if len(months):
        other.append(f"months positive {int((months > 0).sum())}/{len(months)}; last 3 months "
                     + ", ".join(f"{k} {_n(v)}" for k, v in months.tail(3).items()))
    lines.append("Other: " + "; ".join(other) + ".")
    if tim is not None and len(tim):
        for ud, x in tim.groupby("updown"):
            parts = [f"{y.bucket} {_pct(y.usdc_share)} (VWAP {_n(y.vwap, '{:.3f}')}, won {_pct(y.won_share)}, "
                     f"{_n(y.pnl_per_share * 100 if pd.notna(y.pnl_per_share) else None, '{:+.1f}')} c/share)"
                     for y in x.itertuples()]
            lines.append(f"Buy timing vs the market's end ({'up/down rounds' if ud else 'other markets'}; share of buy "
                         f"USDC): " + "; ".join(parts) + ".")
    if mko is not None and len(mko):
        parts = []
        for x in mko.itertuples():
            parts.append(f"{x.role} {x.fills} fills: +10 s {_n(x.markout_10s * 100, '{:+.1f}')}, +60 s "
                         f"{_n(x.markout_60s * 100, '{:+.1f}')}, +300 s {_n(x.markout_300s * 100, '{:+.1f}')}, "
                         f"at resolution {_n(x.markout_end * 100, '{:+.1f}')}")
        lines.append("Markouts (cents per share, size-weighted, sampled fills; price of the traded outcome after the "
                     "fill minus the fill price, sign flipped for sells): " + "; ".join(parts) + ".")
    return "\n\n".join(lines)


def summary_table(fe: pd.DataFrame, s: pd.DataFrame, labels: Path) -> str:
    """Hand-written label (code, confidence) next to the measured numbers, one row per wallet."""
    lab = pd.read_csv(labels).set_index("wallet")
    rows = []
    for f in fe.itertuples():
        r = s.loc[f.wallet]
        lb = lab.loc[f.wallet] if f.wallet in lab.index else None
        fams = sorted(((getattr(f, c), c[4:]) for c in fe.columns if c.startswith("vol_")
                       and pd.notna(getattr(f, c))), reverse=True)[:2]
        pnl = f.pnl_markets

        def part(b: str) -> str:
            v = getattr(f, f"bpnl_{b}", np.nan)
            return _pct(v / pnl) if pnl and pnl > 0 and pd.notna(v) else ""
        fav = sum(v for v in (getattr(f, "bpnl_favorite", np.nan), getattr(f, "bpnl_late_fav", np.nan)) if pd.notna(v))
        name = str(r.get("name") or "")
        rows.append([_n(r.rank_all), name[:16] if not name.lower().startswith(f.wallet[:8]) else "",
                     f.wallet[:10], r.tier, lb.code if lb is not None else "", lb.confidence if lb is not None else "",
                     _n(r.economic_pnl), _n(pnl), ", ".join(f"{k} {_pct(v)}" for v, k in fams),
                     part("pair"), _pct(fav / pnl) if pnl and pnl > 0 else "", part("directional"), part("longshot"),
                     _n(f.pair_pair_cost_vwap, "{:.3f}"), _pct(f.pair_merged_share), _pct(f.taker_share_fills),
                     _pct(getattr(f, "after_end_share_updown", np.nan)), _pct(f.top5_markets_pnl_share),
                     str(r.last_fill)[:10]])
    return _tbl(["rank", "name", "wallet", "tier", "label", "confidence", "official PnL", "ledger PnL",
                 "main families (buy share)", "PnL: pair", "fav+late", "directional", "longshot", "pair cost",
                 "merged", "taker (est.)", "up/down buys after end", "top 5 markets", "last fill"], rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profiles", nargs="+", required=True)
    ap.add_argument("--md", default="docs/wallet_research/W2_evidence.md")
    ap.add_argument("--labels", default="docs/wallet_research/w2_labels.csv")
    a = ap.parse_args()
    s = pd.read_csv(OUT / "sample.csv").set_index("wallet")
    mp = OUT / "markout_summary.csv"
    mko = pd.read_csv(mp) if mp.exists() else pd.DataFrame(columns=["wallet"])
    tp = OUT / "fill_timing.csv"
    tim = pd.read_csv(tp) if tp.exists() else pd.DataFrame(columns=["wallet"])
    profs, frames = {}, {}
    for d in a.profiles:
        for p in json.loads((Path(d) / "profiles.json").read_text()):
            profs[p["wallet"]] = p
            frames[p["wallet"]] = pd.read_parquet(Path(d) / f"markets_{p['wallet'][:10]}.parquet")
    feats, cards = [], []
    order = s.loc[[w for w in s.index if w in profs]].sort_values(["tier", "rank_all"]).index
    for w in order:
        f, pm = features(w, profs[w], frames[w])
        r = s.loc[w].copy()
        r["wallet"] = w
        tw = tim[tim["wallet"] == w]
        for x in tw[tw["bucket"] == "after_end"].itertuples():
            f[f"after_end_share_{'updown' if x.updown else 'other'}"] = x.usdc_share
            f[f"after_end_pnl_{'updown' if x.updown else 'other'}"] = x.pnl
        cards.append(card(r, profs[w], pm, mko[mko["wallet"] == w], tw))
        feats.append(f)
    fe = pd.DataFrame(feats)
    fe.to_csv(OUT / "w2_wallet_features.csv", index=False)
    summary = summary_table(fe, s, Path(a.labels)) if Path(a.labels).exists() else "(no labels file)"
    Path(a.md).write_text("# W2 evidence cards (generated by scripts/wallet_w2_evidence.py; do not edit by hand)\n\n"
                          "PnL in USDC from the local ledger per market (profile.py); tier B: inside the 3-day window "
                          "only. Percentages of buy volume unless said otherwise.\n\n## Summary table\n\n" + summary
                          + "\n\n## Cards\n\n" + "\n\n".join(cards) + "\n")
    print(f"{len(cards)} cards written to {a.md}; features: {OUT / 'w2_wallet_features.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
