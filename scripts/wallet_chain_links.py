"""Wallet research, on-chain check 5: money links of wallets whose full history is too large to read (read-only).

Tier B wallets settle millions of trades, so wallet_chain_funding.py does not read their whole collateral history.
This script finds their links without it:

  1. Pairwise: collateral transfers between the target and every known entity (the 48 sample wallets, their owner
     addresses, the private shared counterparties and withdrawal intermediaries found earlier). One targeted
     alchemy_getAssetTransfers query per direction and pair, so the size of the target's history does not matter.
     Owner to owner POL (gas) transfers are queried the same way.
  2. The target's owner addresses (Safe getOwners / owner()): their whole history (collateral and POL).
  3. Windows: every collateral transfer of the target in a window around its first and last trading day (funding
     arrives at the start and leaves at the end). Counterparties that are not Polymarket contracts and moved $1,000+
     are read from receipts (plain transfer vs trade) and profiled (private vs public, as in wallet_chain_funding.py).
  4. --profile: for wallets outside the sample (e.g. 0x06dc5182), a trading profile from the Data API (market types,
     buy share, merges, months active) and the official user-stats, to compare with the sample wallets.

Writes --out/links.csv (receipt-checked transfers between a target and a known entity), window_cps.csv,
owners.csv and profiles.csv.

    POLYGON_RPC_URL=... .venv/bin/python scripts/wallet_chain_links.py --targets <tier B names> 0x06dc5182... \\
        --profile 0x06dc5182...
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from pmresearch.chain_receipts import collateral_addresses, infra_addresses
from wallet_chain_common import DATA, OUT, data_rows, load_wallets, reader
from wallet_chain_funding import ZERO, classify_tx, cp_profile


def day_unix(d: str) -> int:
    return int(datetime.fromisoformat(d).replace(tzinfo=timezone.utc).timestamp())


def block_at(cr, ts: int, head: tuple[int, int]) -> int:
    """First block at or after unix time ts (binary search on eth_getBlockByNumber)."""
    lo, hi = 1, head[0]
    while lo < hi:
        mid = (lo + hi) // 2
        b = cr.rpc_patient("eth_getBlockByNumber", [hex(mid), False]) or {}
        if int(b.get("timestamp", "0x0"), 16) < ts:
            lo = mid + 1
        else:
            hi = mid
    return lo


def transfers(cr, contracts, max_pages, category=("erc20",), from_block=None, to_block=None, **kw) -> list[dict]:
    """Like ChainReader.asset_transfers, with an optional block window."""
    params = {"fromBlock": hex(from_block) if from_block else "0x0",
              "toBlock": hex(to_block) if to_block else "latest", "category": list(category),
              "withMetadata": True, "excludeZeroValue": True, "maxCount": hex(1000), "order": "asc"}
    if kw.get("from_address"):
        params["fromAddress"] = kw["from_address"]
    if kw.get("to_address"):
        params["toAddress"] = kw["to_address"]
    if contracts and category == ("erc20",):
        params["contractAddresses"] = contracts
    out, pages = [], 0
    while True:
        res = cr.rpc_patient("alchemy_getAssetTransfers", [params]) or {}
        for x in res.get("transfers") or []:
            out.append({"tx_hash": x["hash"].lower(), "ts": (x.get("metadata") or {}).get("blockTimestamp"),
                        "from": (x.get("from") or "").lower(), "to": (x.get("to") or "").lower(),
                        "asset": x.get("asset"), "category": x.get("category"),
                        "value": float(x.get("value") or 0)})
        pages += 1
        if not res.get("pageKey") or pages >= max_pages:
            if res.get("pageKey"):
                out.append({"truncated": True})
            return out
        params = {**params, "pageKey": res["pageKey"]}


MARKET_KINDS = [("up/down", r"up or down"), ("reach/dip by date", r"\b(reach|dip|hit)\b"),
                ("above/below on date", r"\b(above|below)\b"), ("range", r"\bbetween\b|\brange\b"),
                ("price other", r"\bprice\b|\$\d")]


def profile(client, wallet: str, max_pages: int) -> dict:
    act, trunc = data_rows(client, "/v2/activity", {"user": wallet, "sort_direction": "DESC"}, max_pages,
                           "data_activity")
    a = pd.DataFrame(act)
    out = {"wallet": wallet, "activity_rows": len(a), "activity_truncated": trunc}
    if a.empty:
        return out
    a["type"] = a["type"].str.upper()
    tr = a[a["type"] == "TRADE"].copy()
    usd = lambda x: float(pd.to_numeric(x["usdc_size"], errors="coerce").fillna(0).sum())  # noqa: E731
    vol = usd(tr)
    out.update({"first": str(pd.to_datetime(a["timestamp"].min(), unit="s"))[:10],
                "last": str(pd.to_datetime(a["timestamp"].max(), unit="s"))[:10],
                "fills": len(tr), "fill_volume": vol, "markets": tr["condition_id"].nunique(),
                "buy_share": float(usd(tr[tr["side"].str.upper() == "BUY"]) / vol) if vol else None,
                "merge_over_volume": usd(a[a["type"] == "MERGE"]) / vol if vol else None,
                "redeem_over_volume": usd(a[a["type"] == "REDEEM"]) / vol if vol else None,
                "split_over_volume": usd(a[a["type"] == "SPLIT"]) / vol if vol else None,
                "median_buy_price": float(pd.to_numeric(tr.loc[tr["side"].str.upper() == "BUY", "price"]).median())
                if len(tr) else None})
    title = tr["title"].fillna("").str.lower()
    crypto = title.str.contains(r"bitcoin|btc|ethereum|eth\b|solana|xrp|bnb|doge|hype")
    out["crypto_share"] = float(usd(tr[crypto]) / vol) if vol else None
    for k, rx in MARKET_KINDS:
        out[f"share_{k}"] = float(usd(tr[title.str.contains(rx, regex=True)]) / vol) if vol else None
    tr["month"] = pd.to_datetime(tr["timestamp"], unit="s").dt.to_period("M").astype(str)
    out["volume_by_month"] = ";".join(f"{m}:{v:,.0f}" for m, v in
                                      tr.groupby("month")["usdc_size"].apply(lambda x: pd.to_numeric(x).sum()).items())
    st = client.request("GET", DATA + "/v2/user-stats", params={"user": wallet}, rate_group="data_general",
                        source="data", endpoint="/v2/user-stats").payload
    atp = ((st or {}).get("data") or {}).get("all_time_pnl") or {}
    out["official_economic_pnl"] = atp.get("economic_pnl")
    out["official_volume"] = atp.get("volume_usdc")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", nargs="+", required=True, help="names or addresses")
    ap.add_argument("--profile", nargs="*", default=[], help="also profile these (addresses outside the sample)")
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--funding", default=str(OUT / "funding"))
    ap.add_argument("--out", default=str(OUT / "links_b"))
    ap.add_argument("--window-before", type=int, default=7, help="days before the first trading day")
    ap.add_argument("--window-after", type=int, default=30, help="days after the last trading day")
    ap.add_argument("--window-pages", type=int, default=150, help="pages (1000) per window and direction")
    ap.add_argument("--min-usd", type=float, default=1000.0)
    ap.add_argument("--rpc-rate", type=float, default=5.0)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    ctx, client, cr = reader(a.rpc_rate)
    out, fund = Path(a.out), Path(a.funding)
    out.mkdir(parents=True, exist_ok=True)
    infra = infra_addresses(ctx.cfg)
    coll = [c.lower() for c in collateral_addresses(ctx.cfg)]
    cs = ctx.cfg.get("chain.contracts") or {}
    ramps = {str(cs[k]["address"]).lower() for k in ("collateral_onramp", "collateral_offramp", "permissioned_ramp",
                                                    "pusd", "pusd_reserve_observed") if k in cs}
    allw = load_wallets(a.wallets_csv)
    names = {w["wallet"].lower(): (w["name"] or w["wallet"][:10]) for w in allw}
    by_name = {w["name"]: w["wallet"].lower() for w in allw if w["name"]}
    windows = {w["wallet"].lower(): (w["start"], w["end"]) for w in allw}
    # official trading period of tier B wallets (W1 table 3); the CSV holds their 3-day window instead
    official = {"0x63ce342161250d705dc0b16df89036c8e5f9ba9a": ("2025-12-05", "2026-08-25"),
                "0xd0d6053c3c37e727402d84c14069780d360993aa": ("2025-12-18", "2026-04-07"),
                "0xd84c2b6d65dc596f49c7b6aadd6d74ca91e407b9": ("2026-01-21", "2026-04-06"),
                "0x1979ae6b7e6534de9c4539d0c205e582ca637c9d": ("2026-02-02", "2026-03-02"),
                "0x589222a5124a96765443b97a3498d89ffd824ad2": ("2025-12-07", "2026-01-22"),
                "0x6031b6eed1c97e853c6e0f03ad3ce3529351f96d": ("2025-10-30", "2026-02-21"),
                "0xe00740bce98a594e26861838885ab310ec3b548c": ("2025-10-31", "2026-03-26"),
                "0x32ed2e546b187ca15e2841edc82b22c713cf8ec3": ("2026-02-05", "2026-12-20"),
                "0x7f69983eb28245bba0d5083502a78744a8f66162": ("2025-12-06", "2026-08-25"),
                "0x89b5cdaaa4866c1e738406712012a630b4078beb": ("2026-02-23", "2026-07-11"),
                "0x06dc51826bc524d9a83770e7de9dd7e005b04524": ("2026-03-24", "2026-12-11")}
    # known entities: sample wallets, their owners, private counterparties and intermediaries found earlier
    own = pd.concat([pd.read_csv(p) for p in (fund / "owners.csv", fund / "owners_only.csv") if p.exists()])
    owner_of = {o: r["name"] for _, r in own.iterrows() for o in str(r["owners"]).split(",") if o.startswith("0x")}
    known = dict(names)
    known.update({o: f"owner of {n}" for o, n in owner_of.items()})
    prof_p = fund / "cp_profiles.csv"
    if prof_p.exists():
        pr = pd.read_csv(prof_p)
        priv = pr[(pr["distinct_cps"] <= 40) & (pr["max_recipients_per_tx"] < 10) & (pr["transfers_read"] > 0)]
        for c in priv["cp"]:
            known.setdefault(c, f"private cp {c[:10]}")
    lk_p = fund / "lookups" / "lookups.csv"
    if lk_p.exists():
        for c in pd.read_csv(lk_p)["address"]:
            known.setdefault(c, f"lookup {c[:10]}")
    targets = [by_name.get(x, x).lower() for x in a.targets]
    head = (int(cr.rpc_patient("eth_blockNumber", []), 16), 0)

    link_rows, win_rows, own_rows, prof_rows = [], [], [], []
    for tgt in targets:
        label = names.get(tgt, tgt[:10])
        kind = cr.code_kind(tgt)
        t_owners = cr.owners(tgt) if kind != "eoa" else []
        own_rows.append({"target": tgt, "name": label, "kind": kind, "owners": ",".join(t_owners)})
        # 1. pairwise with known entities (collateral), and owner <-> owner POL
        others = [k for k in known if k != tgt and k not in t_owners]
        jobs = []
        for k in others:
            jobs += [("coll", tgt, k), ("coll", k, tgt)]
        for o in t_owners:
            for k in others:
                if k in owner_of or k in names:
                    jobs += [("pol", o, k), ("pol", k, o)]

        def q(job):
            kind_, frm, to = job
            cat = ("erc20",) if kind_ == "coll" else ("external",)
            return job, transfers(cr, coll if kind_ == "coll" else None, 20, cat, from_address=frm, to_address=to)
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            res = list(ex.map(q, jobs))
        hits = [(job, rows) for job, rows in res if any("tx_hash" in r for r in rows)]
        for (kind_, frm, to), rows in hits:
            rows = [r for r in rows if "tx_hash" in r]
            usd = sum(r["value"] for r in rows)
            txs = sorted({r["tx_hash"] for r in rows}, key=lambda h: -sum(r["value"] for r in rows if r["tx_hash"] == h))
            cls = [classify_tx(cr, h, set(coll), ramps)["tx_class"] for h in txs[:20]] if kind_ == "coll" else []
            link_rows.append({"target": label, "asset": "collateral" if kind_ == "coll" else "POL",
                              "from": known.get(frm, label if frm == tgt else (f"owner of {label}" if frm in t_owners else frm)),
                              "to": known.get(to, label if to == tgt else (f"owner of {label}" if to in t_owners else to)),
                              "n": len(rows), "value": usd, "first": min(r["ts"] for r in rows),
                              "last": max(r["ts"] for r in rows),
                              "receipt_classes": ",".join(sorted(set(cls))), "receipts_read": len(cls)})
        # 2. the target's owners: whole history (collateral and POL)
        for o in t_owners:
            for d, kw in (("in", {"to_address": o}), ("out", {"from_address": o})):
                for cat in (("erc20",), ("external",)):
                    for r in transfers(cr, coll if cat == ("erc20",) else None, 50, cat, **kw):
                        if "tx_hash" not in r:
                            continue
                        cp = r["from"] if d == "in" else r["to"]
                        win_rows.append({"target": label, "source": f"owner {o[:10]}", "direction": d,
                                         "cp": cp, "cp_known": known.get(cp, ""), "asset": r["asset"],
                                         "value": r["value"], "ts": r["ts"], "tx_hash": r["tx_hash"]})
        # 3. windows around the first and last trading day
        s_day, e_day = official.get(tgt, windows.get(tgt, (None, None)))
        if s_day:
            spans = [(day_unix(s_day) - a.window_before * 86400, day_unix(s_day) + 86400),
                     (day_unix(e_day) - 86400, day_unix(e_day) + a.window_after * 86400)]
            for lo, hi in spans:
                b_lo, b_hi = block_at(cr, lo, head), block_at(cr, min(hi, int(datetime.now(timezone.utc).timestamp()) - 60), head)
                for d, kw in (("in", {"to_address": tgt}), ("out", {"from_address": tgt})):
                    rows = transfers(cr, coll, a.window_pages, ("erc20",), b_lo, b_hi, **kw)
                    trunc = any(r.get("truncated") for r in rows)
                    for r in rows:
                        if "tx_hash" not in r:
                            continue
                        cp = r["from"] if d == "in" else r["to"]
                        if cp in infra or cp == ZERO:
                            continue
                        win_rows.append({"target": label, "source": f"window {datetime.fromtimestamp(lo, timezone.utc).date()}",
                                         "direction": d, "cp": cp, "cp_known": known.get(cp, ""), "asset": r["asset"],
                                         "value": r["value"], "ts": r["ts"], "tx_hash": r["tx_hash"],
                                         "window_truncated": trunc})
        print(f"{label:<28} kind={kind} owners={len(t_owners)} pairwise_hits={len(hits)} "
              f"window_and_owner_rows={sum(1 for r in win_rows if r['target'] == label)}", flush=True)
    win = pd.DataFrame(win_rows)
    if not win.empty:
        # classify the larger window counterparties from receipts and profile them
        big = (win[win["source"].str.startswith("window")].groupby(["target", "cp"])["value"].sum())
        big = big[big >= a.min_usd].reset_index()
        txs = win.merge(big[["target", "cp"]], on=["target", "cp"]).sort_values("value", ascending=False)
        txs = txs.groupby(["target", "cp"]).head(2)["tx_hash"].unique().tolist()
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            tc = dict((h, c["tx_class"]) for h, c in zip(txs, ex.map(lambda h: classify_tx(cr, h, set(coll), ramps), txs)))
        win["tx_class"] = win["tx_hash"].map(tc)
        cps = sorted(set(big["cp"]))
        pr_old = pd.read_csv(prof_p) if prof_p.exists() else pd.DataFrame(columns=["cp"])
        todo = [c for c in cps if c not in set(pr_old["cp"])]
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            new = list(ex.map(lambda c: cp_profile(cr, c, infra, coll, 2), todo))
        pr_all = pd.concat([pr_old, pd.DataFrame(new)], ignore_index=True) if new else pr_old
        pr_all.to_csv(prof_p, index=False)
        win = win.merge(pr_all[["cp", "distinct_cps", "max_recipients_per_tx"]], on="cp", how="left")
        win.to_csv(out / "window_cps.csv", index=False)
    pd.DataFrame(link_rows).to_csv(out / "links.csv", index=False)
    pd.DataFrame(own_rows).to_csv(out / "owners.csv", index=False)
    for p in [by_name.get(x, x).lower() for x in a.profile]:
        prof_rows.append(profile(client, p, 400))
        print("profiled", p, flush=True)
    if prof_rows:
        pd.DataFrame(prof_rows).to_csv(out / "profiles.csv", index=False)
    print(f"written {out}/links.csv ({len(link_rows)} pairs), window_cps.csv, owners.csv"
          + (", profiles.csv" if prof_rows else ""), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
