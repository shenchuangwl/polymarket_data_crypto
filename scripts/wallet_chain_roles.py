"""Wallet research, on-chain check 1: was each fill a maker or a taker fill? (read-only)

W1 and W2 tagged a fill 'taker' when it is also in the wallet's /v2/trades feed, which (checked here: same rows as
taker_only=true) lists only taker fills, and 'maker' otherwise. That is an inference about the API. This script
measures the role on-chain for a random sample of fills and compares:

  1. For each wallet, sample units: tier A, up to --days random UTC days between its first and last fill (days
     without fills are skipped); tier B, --b-hours random hours of its W1 window.
  2. For each day, read every fill (/v2/activity type TRADE) and the taker-only feed (/v2/trades), at most --max-pages
     pages each. When a feed is truncated, only fills newer than the oldest row both feeds reached are used.
  3. Draw --per-day fills at random (seeded) and read their transaction receipts. The wallet's own OrderFilled event
     for that token and side gives the role (pmresearch/chain_receipts.py: taker = the exchange contract -> its order
     was the taker order), the fee charged to its order and the counterparties.

Writes --out/roles_fills.parquet (one row per sampled fill) and roles_summary.csv (one row per wallet): agreement of
the inferred and on-chain role; on-chain taker share by count and by USDC, fill-weighted (weight = fills in the unit
/ fills drawn from it) with a 95% interval that treats units as clusters; W1's whole-history estimate; net fees per
role over the on-chain notional.

    POLYGON_RPC_URL=... .venv/bin/python scripts/wallet_chain_roles.py [--wallets 0x...] [--days 10 --per-day 25]
"""
from __future__ import annotations

import argparse
import math
import random
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from wallet_chain_common import OUT, data_rows, fill_key, load_wallets, reader


def day_unix(d: str) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=timezone.utc).timestamp())


def candidate_days(w: dict, n: int, rng: random.Random) -> list[str]:
    a, b = datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])
    days = [(a + timedelta(days=i)).date().isoformat() for i in range((b - a).days + (0 if w["tier"] == "B" else 1))]
    if w["tier"] == "B":
        return days
    rng.shuffle(days)
    return days[: max(n * 4, n)]          # extra candidates: inactive days are skipped


def sample_units(w: dict, a, rng: random.Random) -> list[tuple[str, int, int]]:
    """(unit id, start, end): tier A, candidate UTC days; tier B, --b-hours random hours of the W1 window (its days
    hold 50k-120k fills, so a whole-day fetch capped at --max-pages would only reach the last hour or two)."""
    if w["tier"] == "A":
        return [(d, day_unix(d), day_unix(d) + 86400) for d in candidate_days(w, a.days, rng)]
    s, e = day_unix(w["start"]), day_unix(w["end"])
    hours = list(range(s, e, 3600))
    rng.shuffle(hours)
    return [(datetime.fromtimestamp(h, timezone.utc).strftime("%Y-%m-%dT%H"), h, h + 3600) for h in hours]


def sample_wallet(client, w: dict, a, seed: int) -> pd.DataFrame:
    rng = random.Random(f"{seed}:{w['wallet']}")
    out, used = [], 0
    n_units = a.days if w["tier"] == "A" else a.b_hours
    for d, s, e in sample_units(w, a, rng):
        if used >= n_units:
            break
        p = {"user": w["wallet"], "start": s, "end": e}
        act, act_trunc = data_rows(client, "/v2/activity", {**p, "type": "TRADE", "sort_direction": "DESC"},
                                   a.max_pages, "data_activity")
        act = [r for r in act if str(r.get("type", "TRADE")).upper() == "TRADE"]
        if not act:
            continue
        tk, tk_trunc = data_rows(client, "/v2/trades", p, a.max_pages, "data_trades")
        lo = s - 1
        if act_trunc:
            lo = max(lo, min(int(r["timestamp"]) for r in act))
        if tk_trunc and tk:
            lo = max(lo, min(int(r["timestamp"]) for r in tk))
        elig = [r for r in act if int(r["timestamp"]) > lo]
        if not elig:
            continue
        used += 1
        taker_keys = {fill_key(r) for r in tk}
        per_day = a.per_day if w["tier"] == "A" else a.per_hour_b
        pick = rng.sample(elig, min(per_day, len(elig)))
        n_tk = sum(1 for r in elig if fill_key(r) in taker_keys)
        for r in pick:
            out.append({"wallet": w["wallet"], "name": w["name"], "tier": w["tier"], "code": w["code"], "day": d,
                        "ts": int(r["timestamp"]), "tx_hash": str(r["transaction_hash"]).lower(),
                        "token_id": str(r["token_id"]), "side": str(r["side"]).upper(),
                        "size": float(r.get("size") or 0), "price": float(r.get("price") or 0),
                        "usdc": float(r.get("usdc_size") or 0), "condition_id": r.get("condition_id"),
                        "title": r.get("title"), "inferred": "taker" if fill_key(r) in taker_keys else "maker",
                        "day_fills": len(elig), "day_taker_inferred": n_tk,
                        "day_truncated": bool(act_trunc or tk_trunc), "unit_start": s, "unit_end": e,
                        "unit_covered_from": lo + 1})
    return pd.DataFrame(out)


def attach_chain(cr, f: pd.DataFrame, workers: int) -> pd.DataFrame:
    def one(r):
        try:
            rows = cr.wallet_fills(r["tx_hash"], r["wallet"])
        except Exception as exc:  # noqa: BLE001 - one receipt must not stop the run
            return {"chain_role": "error", "chain_error": f"{type(exc).__name__}: {str(exc)[:100]}"}
        same = [x for x in rows if x["token_id"] == r["token_id"] and x["side"] == r["side"]]
        if not same:
            return {"chain_role": "not_found", "chain_other_fills": len(rows)}
        # the Data API lists one row per OrderFilled: take the one this row is (shares, then USDC, closest)
        best = min(same, key=lambda x: (abs((x["shares"] or 0) - r["size"]), abs((x["usdc"] or 0) - r["usdc"])))
        mine = [best]
        roles = sorted({x["role"] for x in mine})
        fee_usdc = sum(x["fee_usdc"] or 0 for x in mine)
        fee_shares = sum(x["fee_shares"] or 0 for x in mine)
        fee_usd = sum(x["fee_usd"] or 0 for x in mine)
        fee_net = sum(x["fee_net_usd"] or 0 for x in mine)
        cps = sorted({c for x in mine for c in x["counterparties"]})
        return {"chain_role": roles[0] if len(roles) == 1 else "mixed", "chain_orders": len(same),
                "chain_match_shares_diff": abs((best["shares"] or 0) - r["size"]),
                "chain_shares": sum(x["shares"] or 0 for x in mine), "chain_usdc": sum(x["usdc"] or 0 for x in mine),
                "chain_fee_usdc": fee_usdc, "chain_fee_shares": fee_shares, "chain_fee_usd": fee_usd,
                "chain_fee_net_usd": fee_net,
                "chain_order_hashes": ",".join(sorted({x["order_hash"] for x in mine})),
                "chain_counterparties": ",".join(cps), "chain_n_counterparties": len(cps),
                "chain_direct_fill": any(x["direct_fill"] for x in mine),
                "chain_self_match": any(x["self_match"] for x in mine), "chain_event": mine[0]["event"],
                "chain_known_exchange": all(x["known_exchange"] for x in mine),
                "chain_exchange": mine[0]["exchange"], "block_number": mine[0]["block_number"],
                "chain_other_fills": len(rows) - len(mine)}

    recs = f.to_dict("records")
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(one, recs))
    return pd.concat([f.reset_index(drop=True), pd.DataFrame(res)], axis=1)


def _ratio(ok: pd.DataFrame, num: pd.Series, den: pd.Series) -> tuple[float, float, float]:
    """Ratio estimate sum(w*num)/sum(w*den), weights w = fills in the unit / fills drawn from it (fill-weighted, as
    W1's whole-history estimate is), with a 95% interval from the between-unit variance: units (days, or hours for
    tier B) are clusters, t critical value with D-1 degrees of freedom."""
    unit = ok["unit_id"]
    w = ok["w"]
    T = (w * num).groupby(unit).sum()
    N = (w * den).groupby(unit).sum()
    if N.sum() <= 0:
        return (np.nan, np.nan, np.nan)
    p = float(T.sum() / N.sum())
    D = len(N)
    if D < 2:
        return (p, np.nan, np.nan)
    resid = T - p * N
    se = math.sqrt(D / (D - 1) * float((resid ** 2).sum())) / float(N.sum())
    tcrit = {2: 12.71, 3: 4.30, 4: 3.18, 5: 2.78, 6: 2.57, 7: 2.45, 8: 2.36, 9: 2.31, 10: 2.26}.get(D, 1.96 if D > 30 else 2.10)
    return (p, max(0.0, p - tcrit * se), min(1.0, p + tcrit * se))


def summarise(f: pd.DataFrame, wallets: list[dict]) -> pd.DataFrame:
    meta = {w["wallet"]: w for w in wallets}
    f = f.copy()
    f["unit_id"] = f["wallet"] + "|" + f["day"].astype(str)
    f["drawn"] = f.groupby("unit_id")["tx_hash"].transform("size")
    f["w"] = f["day_fills"] / f["drawn"]
    rows = []
    for wal, g in f.groupby("wallet", sort=False):
        ok = g[g["chain_role"].isin(["maker", "taker"])]
        n = len(ok)
        tk = (ok["chain_role"] == "taker").astype(float)
        one = pd.Series(1.0, index=ok.index)
        p, lo, hi = _ratio(ok, tk, one) if n else (np.nan, np.nan, np.nan)
        pu, lou, hiu = _ratio(ok, tk * ok["chain_usdc"], ok["chain_usdc"]) if n else (np.nan, np.nan, np.nan)
        fee = ok["chain_fee_net_usd"].fillna(0)       # fee charged minus the FeeModule refund, in USD
        notional = ok["chain_usdc"].fillna(0)         # on-chain notional (V2 Data API usdc includes the fee)
        m = meta.get(wal, {})
        cm = pd.crosstab(ok["inferred"], ok["chain_role"]).reindex(index=["maker", "taker"],
                                                                   columns=["maker", "taker"], fill_value=0)
        is_t, is_m = ok["chain_role"] == "taker", ok["chain_role"] == "maker"
        rows.append({
            "wallet": wal, "name": m.get("name"), "tier": m.get("tier"), "code": m.get("code"),
            "units": g["day"].nunique(), "unit": "hour" if m.get("tier") == "B" else "day",
            "units_truncated": int(g.groupby("day")["day_truncated"].first().sum()),
            "sampled": len(g), "resolved": n,
            "not_found": int((g["chain_role"] == "not_found").sum()), "errors": int((g["chain_role"] == "error").sum()),
            "mixed": int((g["chain_role"] == "mixed").sum()),
            "agree": float((ok["inferred"] == ok["chain_role"]).mean()) if n else np.nan,
            "inf_maker_chain_taker": int(cm.loc["maker", "taker"]), "inf_taker_chain_maker": int(cm.loc["taker", "maker"]),
            "taker_share_chain": p, "taker_share_chain_lo": lo, "taker_share_chain_hi": hi,
            "taker_share_unweighted": float(tk.mean()) if n else np.nan,
            "taker_usdc_share_chain": pu, "taker_usdc_share_chain_lo": lou, "taker_usdc_share_chain_hi": hiu,
            "w1_taker_est": pd.to_numeric(m.get("w1_taker_est"), errors="coerce"),
            "fee_rate_taker": float(fee[is_t].sum() / notional[is_t].sum()) if notional[is_t].sum() else np.nan,
            "fee_rate_maker": float(fee[is_m].sum() / notional[is_m].sum()) if notional[is_m].sum() else np.nan,
            "maker_fills_with_fee": int((is_m & (fee > 1e-9)).sum()),
            "fee_charged_before_refund_usd": float(ok["chain_fee_usd"].fillna(0).sum()),
            "fee_usdc_sampled": float(fee.sum()), "usdc_sampled": float(notional.sum()),
            "direct_fills": int(g.get("chain_direct_fill", pd.Series(dtype=bool)).fillna(False).astype(bool).sum()),
            "self_match": int(g.get("chain_self_match", pd.Series(dtype=bool)).fillna(False).astype(bool).sum()),
            "v2_share": float((ok["chain_event"] == "order_filled_v2").mean()) if n else np.nan,
        })
    return pd.DataFrame(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallets", nargs="*", default=None, help="addresses or names (default: all in the CSV)")
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--days", type=int, default=8, help="tier A: random active days per wallet")
    ap.add_argument("--per-day", type=int, default=25, help="tier A: fills drawn per day")
    ap.add_argument("--b-hours", type=int, default=8, help="tier B: random hours of the W1 window")
    ap.add_argument("--per-hour-b", type=int, default=30, help="tier B: fills drawn per sampled hour")
    ap.add_argument("--merge", action="store_true", help="replace only these wallets' rows in roles_fills.parquet")
    ap.add_argument("--max-pages", type=int, default=3, help="Data API pages (1000 rows) per feed and day")
    ap.add_argument("--seed", type=int, default=11)
    ap.add_argument("--rpc-rate", type=float, default=12.0)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--rechain", action="store_true", help="re-decode the saved sample (roles_fills.parquet) from "
                                                          "the receipt cache; no Data API calls")
    a = ap.parse_args()
    wallets = load_wallets(a.wallets_csv, a.wallets)
    ctx, client, cr = reader(a.rpc_rate)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    if a.rechain:
        wallets = load_wallets(a.wallets_csv)
        f = pd.read_parquet(out / "roles_fills.parquet")
        f = f[[c for c in f.columns if not c.startswith("chain_") and c != "block_number"]]
        allf = attach_chain(cr, f, a.workers)
        allf.to_parquet(out / "roles_fills.parquet", index=False)
        summarise(allf, wallets).to_csv(out / "roles_summary.csv", index=False)
        ok = allf[allf["chain_role"].isin(["maker", "taker"])]
        print(f"re-decoded {len(allf):,} fills; agreement {(ok['inferred'] == ok['chain_role']).mean():.4f}", flush=True)
        return 0
    prev = pd.read_parquet(out / "roles_fills.parquet") if (a.merge and (out / "roles_fills.parquet").exists()) else None
    frames = []
    for i, w in enumerate(wallets, 1):
        f = sample_wallet(client, w, a, a.seed)
        if f.empty:
            print(f"[{i}/{len(wallets)}] {w['name'] or w['wallet'][:10]}: no fills sampled", flush=True)
            continue
        f = attach_chain(cr, f, a.workers)
        frames.append(f)
        ok = f[f["chain_role"].isin(["maker", "taker"])]
        print(f"[{i}/{len(wallets)}] {w['name'] or w['wallet'][:10]:<28} days={f['day'].nunique()} fills={len(f)} "
              f"resolved={len(ok)} agree={(ok['inferred'] == ok['chain_role']).mean():.3f} "
              f"taker_chain={(ok['chain_role'] == 'taker').mean():.2f} "
              f"taker_inferred={(ok['inferred'] == 'taker').mean():.2f} w1={w['w1_taker_est']}", flush=True)
        part = pd.concat(frames, ignore_index=True)
        (part if prev is None else pd.concat([prev[~prev["wallet"].isin(part["wallet"])], part], ignore_index=True)
         ).to_parquet(out / "roles_fills.parquet", index=False)
    if not frames:
        return 1
    allf = pd.concat(frames, ignore_index=True)
    if a.merge and prev is not None:
        allf = pd.concat([prev[~prev["wallet"].isin(allf["wallet"])], allf], ignore_index=True)
        wallets = load_wallets(a.wallets_csv)
    allf.to_parquet(out / "roles_fills.parquet", index=False)
    s = summarise(allf, wallets)
    s.to_csv(out / "roles_summary.csv", index=False)
    ok = allf[allf["chain_role"].isin(["maker", "taker"])]
    print(f"\n{len(allf):,} sampled fills, {len(ok):,} resolved on-chain; agreement {(ok['inferred'] == ok['chain_role']).mean():.4f}; "
          f"written {out / 'roles_fills.parquet'} and roles_summary.csv", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
