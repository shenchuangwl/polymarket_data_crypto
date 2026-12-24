"""Wallet research, on-chain check 2: who owns the wallets, where their money came from and went (read-only).

W2 inferred that some addresses are one operator (they trade the same kind of market but never the same market on
the same day) and could not test the monthly relay group at all. Money flows can: wallets of one operator usually
share deposit sources or withdrawal targets, or send money to each other.

  1. Ownership: runtime code kind (Safe, Polymarket proxy, deposit wallet, EOA ...) and owners read with getOwners() /
     owner() (pmresearch/chain_receipts.py; Polymarket proxy wallets expose no owner).
  2. Every collateral transfer (USDC.e, pUSD, native USDC) into and out of each wallet: alchemy_getAssetTransfers.
  3. Counterparties are classed: a configured Polymarket contract ('infra:<name>'), the zero address (pUSD mint/burn),
     another sample wallet or one of its owners ('entity': a wallet together with its owner addresses), or 'other'.
  4. Receipts tell a trade (the transaction has an OrderFilled: V2 settles complementary fills peer to peer) from a
     plain transfer, for every transfer between two entities and for the largest transactions of each sizeable
     'other' pair; for pUSD wraps and unwraps they give the USDC.e payer / recipient behind the pUSD contract.
  5. Links: a direct plain transfer of at least --min-link-usd between two entities; a shared owner; or a shared
     'other' counterparty that both entities exchanged plain transfers with, if that counterparty is private: at
     most --private-max distinct non-Polymarket counterparties in its own collateral history (first --profile-pages
     pages each way) and no payout to --fanout-min or more addresses in one transaction. Exchanges, bridges, DEX
     routers and reward distributors fail that test, whatever number of sample wallets they touch.

Owners' own collateral and POL transfers are read too (step 2 for each owner address).

Writes --out/: owners.csv, transfers/<address>_<in|out>.parquet, counterparties.csv, tx_class.csv, ramp_legs.csv,
pair_classes.csv, cp_profiles.csv, links.csv and groups.md.

    POLYGON_RPC_URL=... .venv/bin/python scripts/wallet_chain_funding.py [--wallets ...]
"""
from __future__ import annotations

import argparse
import itertools
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from pmresearch.chain_receipts import collateral_addresses, infra_addresses
from pmresearch.profile import _md
from wallet_chain_common import OUT, load_wallets, reader

ZERO = "0x" + "0" * 40
# Hypotheses from W2 (section 0.6 and the P1 relay group); names as in docs/wallet_research/chain_wallets.csv.
GROUPS = {
    "G1 kingofcoinflips group": ["kingofcoinflips", "easypredict", "easyclap", "getbipped"],
    "G2 BTC/ETH pair": ["02a923d2f6edbc894e76357104e6", "0xb85e5c96b0fa57aa9d5ce7ca6ea72409034b6e0f"],
    "G3 coinman2/stonksgoup": ["coinman2", "stonksgoup"],
    "G4 completion/elPolloLoco": ["completion", "elPolloLoco"],
    "R monthly relay": ["manwithahat", "0xa95bfdb", "brockthebaby", "0x9066aa36696ef7ad9efbf35ea2b2b5535197c20a",
                        "02a923d2f6edbc894e76357104e6", "0xb85e5c96b0fa57aa9d5ce7ca6ea72409034b6e0f",
                        "0x6f2628a8ac6e3f7bd857657d5316c33822ced136", "0x01542a212c9696da5b409cae879143b8966115a8",
                        "0x1461cc6e1a05e20710c416307db62c28f1d122d8", "0xde17f7144fbd0eddb2679132c10ff5e74b120988",
                        "0x6e1d5040d0ac73709b0621f620d2a60b80d2d0fa"],
}


def label(w: dict) -> str:
    return w["name"] or w["wallet"][:10]


def fetch_transfers(cr, addr: str, direction: str, out: Path, contracts: list[str], categories: tuple,
                    max_pages: int, force: bool) -> pd.DataFrame:
    p = out / "transfers" / f"{addr}_{direction}.parquet"
    if p.exists() and not force:
        return pd.read_parquet(p)
    rows, truncated = _transfer_rows(cr, addr, direction, contracts, categories, max_pages, None)
    d = pd.DataFrame(rows)
    d["truncated"] = truncated
    p.parent.mkdir(parents=True, exist_ok=True)
    d.to_parquet(p, index=False)
    return d


def _transfer_rows(cr, addr: str, direction: str, contracts: list[str], categories: tuple, max_pages: int,
                   from_block: int | None) -> tuple[list[dict], bool]:
    kw = {"to_address": addr} if direction == "in" else {"from_address": addr}
    rows, truncated = [], False
    for x in cr.asset_transfers(contracts=contracts if categories == ("erc20",) else None, category=categories,
                                max_pages=max_pages, from_block=from_block, **kw):
        if x.get("_truncated"):
            truncated = True
            break
        rc = x.get("rawContract") or {}
        rows.append({"address": addr, "direction": direction, "tx_hash": x["hash"].lower(),
                     "block": int(x["blockNum"], 16), "ts": (x.get("metadata") or {}).get("blockTimestamp"),
                     "from": (x.get("from") or "").lower(), "to": (x.get("to") or "").lower(),
                     "asset": x.get("asset"), "category": x.get("category"),
                     "contract": (rc.get("address") or "").lower(), "value": float(x.get("value") or 0),
                     "unique_id": x.get("uniqueId")})
    return rows, truncated


def refresh_transfers(cr, addr: str, direction: str, out: Path, contracts: list[str], categories: tuple,
                      max_pages: int) -> pd.DataFrame:
    """Bring a cached transfer history up to date: re-read from the newest cached block on and append the new rows
    (deduplicated by Alchemy's uniqueId). Without a cache, fetch everything."""
    p = out / "transfers" / f"{addr}_{direction}.parquet"
    if not p.exists():
        return fetch_transfers(cr, addr, direction, out, contracts, categories, max_pages, False)
    old = pd.read_parquet(p)
    start = int(old["block"].max()) if len(old) and "block" in old else 0
    rows, truncated = _transfer_rows(cr, addr, direction, contracts, categories, max_pages, start)
    if not rows:
        return old
    new = pd.DataFrame(rows)
    new["truncated"] = truncated or (bool(old["truncated"].any()) if "truncated" in old and len(old) else False)
    d = pd.concat([old, new], ignore_index=True)
    d = d.drop_duplicates("unique_id", keep="first") if "unique_id" in d else d.drop_duplicates()
    d.to_parquet(p, index=False)
    return d


def cp_profile(cr, cp: str, infra: dict, contracts: list[str], pages: int) -> dict:
    """How public a counterparty is, from its own collateral transfers (first `pages` pages each way): transfers,
    distinct counterparties that are not Polymarket contracts, and the most recipients it paid in one transaction."""
    seen, n, trunc, fan = set(), 0, False, {}
    for kw, side in (({"from_address": cp}, "to"), ({"to_address": cp}, "from")):
        for x in cr.asset_transfers(contracts=contracts, max_pages=pages, **kw):
            if x.get("_truncated"):
                trunc = True
                break
            n += 1
            o = (x.get(side) or "").lower()
            if o and o not in infra and o != ZERO:
                seen.add(o)
            if side == "to":
                fan.setdefault(x["hash"], set()).add(o)
    return {"cp": cp, "transfers_read": n, "truncated": trunc, "distinct_cps": len(seen),
            "max_recipients_per_tx": max((len(v) for v in fan.values()), default=0)}


def classify_tx(cr, tx: str, collateral: set[str], ramps: set[str]) -> dict:
    try:
        r = cr.receipt(tx)
    except Exception as exc:  # noqa: BLE001 - one receipt must not stop the run
        return {"tx_hash": tx, "tx_class": "error", "error": f"{type(exc).__name__}: {str(exc)[:100]}"}
    if r is None:
        return {"tx_hash": tx, "tx_class": "missing"}
    logs = cr.decoded_logs(r)
    has_fill = any(d.get("event_name") in ("order_filled_v1", "order_filled_v2") for d in logs)
    # USDC legs of a pUSD mint (into the onramp) or burn (out of the offramp) in the same transaction
    legs = []
    for lg, d in zip(r.get("logs") or [], logs):
        if lg["address"].lower() in collateral and d.get("event_name") in ("erc20_transfer", "pusd_transfer") \
                and (d.get("to") in ramps or d.get("from_") in ramps) and ZERO not in (d.get("to"), d.get("from_")):
            legs.append(f"{d.get('from_')}>{d.get('to')}:{d.get('value'):.2f}")
    return {"tx_hash": tx, "tx_class": "trade" if has_fill else "transfer", "tx_from": (r.get("from") or "").lower(),
            "tx_to": (r.get("to") or "").lower(), "ramp_legs": ";".join(legs)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallets", nargs="*", default=None)
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--out", default=str(OUT / "funding"))
    ap.add_argument("--max-pages", type=int, default=5000, help="transfer pages (1000) per address and direction")
    ap.add_argument("--receipts-per-pair", type=int, default=2)
    ap.add_argument("--mint-receipts", type=int, default=30, help="largest pUSD mints/burns per wallet to explain")
    ap.add_argument("--hub-degree", type=int, default=4, help="only used to report how many sample entities a "
                                                              "counterparty touches")
    ap.add_argument("--private-max", type=int, default=40, help="a counterparty with more distinct non-Polymarket "
                    "counterparties than this (in its first --profile-pages pages each way) is public, not evidence")
    ap.add_argument("--fanout-min", type=int, default=10, help="... or one that paid this many addresses in one "
                    "transaction (a payout distributor)")
    ap.add_argument("--profile-pages", type=int, default=2)
    ap.add_argument("--min-pair-usd", type=float, default=1000.0, help="classify an 'other' counterparty pair from "
                    "receipts only if it moved this much")
    ap.add_argument("--min-shared-usd", type=float, default=100.0, help="... or if it moved this much and the "
                    "counterparty touches 2+ sample wallets")
    ap.add_argument("--direct-receipts", type=int, default=300, help="receipts per pair of sample wallets (or "
                    "wallet and owner) that sent each other collateral")
    ap.add_argument("--min-link-usd", type=float, default=1000.0, help="plain transfers below this do not make a link")
    ap.add_argument("--rpc-rate", type=float, default=12.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--owners-only", action="store_true", help="step 1 only, written to owners_only.csv")
    ap.add_argument("--lookup", nargs="*", default=None, help="archive kind, owners and collateral transfers of "
                    "these addresses under --out/lookups/ (evidence quoted in the report), then stop")
    ap.add_argument("--lookup-pages", type=int, default=3)
    a = ap.parse_args()
    wallets = load_wallets(a.wallets_csv, a.wallets)
    ctx, client, cr = reader(a.rpc_rate)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    infra = infra_addresses(ctx.cfg)
    coll = [c.lower() for c in collateral_addresses(ctx.cfg)]
    cs = ctx.cfg.get("chain.contracts") or {}
    ramps = {str(cs[k]["address"]).lower() for k in ("collateral_onramp", "collateral_offramp", "permissioned_ramp",
                                                      "pusd") if k in cs}
    names = {w["wallet"].lower(): label(w) for w in wallets}            # transfers are read for these
    known = {w["wallet"].lower(): label(w) for w in load_wallets(a.wallets_csv)}   # every sample wallet is an entity

    # 1. ownership
    def own(w):
        addr = w["wallet"].lower()
        return {"wallet": addr, "name": label(w), "code": w["code"], "kind": cr.code_kind(addr),
                "owners": ",".join(cr.owners(addr))}
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        owners = pd.DataFrame(list(ex.map(own, wallets)))
    if a.lookup:
        lk_dir = out / "lookups"
        lk_dir.mkdir(parents=True, exist_ok=True)
        rows = []
        for addr in [x.lower() for x in a.lookup]:
            kind_ = cr.code_kind(addr)
            own_ = ",".join(cr.owners(addr)) if kind_ != "eoa" else ""
            rows.append({"address": addr, "kind": kind_, "owners": own_})
            tr_ = []
            for d_, kw in (("in", {"to_address": addr}), ("out", {"from_address": addr})):
                for x in cr.asset_transfers(contracts=coll, max_pages=a.lookup_pages, **kw):
                    if x.get("_truncated"):
                        tr_.append({"direction": d_, "truncated": True})
                        break
                    tr_.append({"direction": d_, "ts": (x.get("metadata") or {}).get("blockTimestamp"),
                                "tx_hash": x["hash"], "from": (x.get("from") or "").lower(),
                                "to": (x.get("to") or "").lower(), "asset": x.get("asset"),
                                "value": float(x.get("value") or 0)})
            pd.DataFrame(tr_).to_csv(lk_dir / f"{addr}.csv", index=False)
        pd.DataFrame(rows).to_csv(lk_dir / "lookups.csv", index=False)
        print(f"written {lk_dir}/lookups.csv and one transfer file per address", flush=True)
        return 0
    if a.owners_only:
        owners.to_csv(out / "owners_only.csv", index=False)
        print(f"written {out / 'owners_only.csv'}", flush=True)
        return 0
    owners.to_csv(out / "owners.csv", index=False)
    owner_of = {o: r["name"] for _, r in owners.iterrows() for o in (r["owners"].split(",") if r["owners"] else [])}
    print(owners["kind"].str.split(":").str[0].value_counts().to_string(), flush=True)

    # 2. transfers (wallets: collateral; owners: collateral + POL)
    jobs = [(w, d, ("erc20",)) for w in names for d in ("in", "out")]
    jobs += [(o, d, ("erc20", "external")) for o in owner_of for d in ("in", "out")]

    def tr(job):
        addr, d, cat = job
        try:
            return fetch_transfers(cr, addr, d, out, coll, cat, a.max_pages, a.force)
        except Exception as exc:  # noqa: BLE001
            print(f"transfers failed {addr[:10]} {d}: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
            return pd.DataFrame()
    with ThreadPoolExecutor(max_workers=min(a.workers, 4)) as ex:
        frames = list(ex.map(tr, jobs))
    t = pd.concat([f for f in frames if not f.empty and "address" in f.columns], ignore_index=True)
    # owners' histories hold every ERC-20 (spam airdrops of fake "USDC" included) and POL: keep real collateral only
    before = len(t)
    t = t[(t["category"] == "erc20") & t["contract"].isin(coll)].reset_index(drop=True)
    print(f"kept {len(t):,} collateral transfers of {before:,} (dropped other tokens, spam airdrops and POL)", flush=True)
    t["cp"] = np.where(t["direction"] == "in", t["from"], t["to"])
    trunc = t.groupby(["address", "direction"])["truncated"].any()
    print(f"{len(t):,} transfers; truncated address/direction: {int(trunc.sum())}", flush=True)

    # 3. counterparties
    def kind(cp: str, me: str) -> str:
        if cp == ZERO:
            return "zero"
        if cp in infra:
            return "infra:" + infra[cp]
        if cp in known:
            return "sample:" + known[cp]
        if cp in owner_of:
            return "owner:" + owner_of[cp]
        return "other"
    g = (t.groupby(["address", "cp", "direction"])
         .agg(n=("value", "size"), usd=("value", "sum"), first=("ts", "min"), last=("ts", "max"))
         .reset_index())
    assets = t.drop_duplicates(["address", "cp", "direction", "asset"]).groupby(["address", "cp", "direction"])["asset"]
    g = g.merge(assets.agg(lambda s: ",".join(sorted(map(str, s)))).rename("assets").reset_index(),
                on=["address", "cp", "direction"], how="left")
    g["is_sample_wallet"] = g["address"].isin(names)
    g["holder"] = [names.get(x) or ("owner of " + owner_of[x] if x in owner_of else x) for x in g["address"]]
    g["kind"] = [kind(c, x) for c, x in zip(g["cp"], g["address"])]
    deg = g[g["is_sample_wallet"]].groupby("cp")["address"].nunique()
    g["degree"] = g["cp"].map(deg).fillna(0).astype(int)
    big_cp = (g["kind"] == "other") & ((g["usd"] >= a.min_pair_usd) | ((g["degree"] >= 2) & (g["usd"] >= a.min_shared_usd)))
    others = sorted(set(g.loc[big_cp, "cp"]))          # code kind only where it can matter (see --min-pair-usd)
    kc = out / "cp_code.csv"
    kinds = dict(pd.read_csv(kc).values) if kc.exists() else {}
    todo = [c for c in others if c not in kinds]
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        kinds.update(dict(zip(todo, ex.map(cr.code_kind, todo))))
    pd.DataFrame(sorted(kinds.items()), columns=["cp", "code"]).to_csv(kc, index=False)
    g["cp_code"] = g["cp"].map(kinds).fillna("")

    # 4. receipts: largest txs of each (sample wallet, other cp) pair, and the largest mints/burns per wallet
    pick = []
    sw = t[t["address"].isin(names)]
    big = g[(g["kind"] == "other") & ((g["usd"] >= a.min_pair_usd) | ((g["degree"] >= 2) & (g["usd"] >= a.min_shared_usd)))]
    small = int(((g["kind"] == "other") & g["is_sample_wallet"]).sum()) - int(big["is_sample_wallet"].sum())
    print(f"'other' counterparty pairs: {len(big):,} classified from receipts, {small:,} below "
          f"${a.min_pair_usd:,.0f} and seen by one wallet only (left unclassified)", flush=True)
    oth = sw.merge(big[["address", "cp", "direction"]], on=["address", "cp", "direction"])
    for _, x in oth.sort_values("value", ascending=False).groupby(["address", "cp", "direction"]):
        pick += list(x["tx_hash"].head(a.receipts_per_pair))
    pusd = str(cs["pusd"]["address"]).lower() if "pusd" in cs else ZERO
    zero = sw[sw["cp"].isin([ZERO, pusd])].sort_values("value", ascending=False)
    for _, x in zero.groupby(["address", "direction"]):
        pick += list(x["tx_hash"].head(a.mint_receipts))
    # every transfer between two sample wallets or with an owner (decisive, and few): trade or plain transfer?
    pair_sample = t[t["cp"].isin(known) | t["cp"].isin(owner_of)].sort_values("value", ascending=False)
    for _, x in pair_sample.groupby(["address", "cp", "direction"]):
        pick += list(x["tx_hash"].head(a.direct_receipts))
    ot = t[t["address"].isin(owner_of) & ~t["cp"].isin(infra) & (t["cp"] != ZERO)]
    og = ot.groupby(["address", "cp", "direction"])["value"].sum()
    for (ad, cp, di), _v in og[og >= a.min_link_usd].items():
        x = ot[(ot["address"] == ad) & (ot["cp"] == cp) & (ot["direction"] == di)].sort_values("value", ascending=False)
        pick += list(x["tx_hash"].head(a.receipts_per_pair))
    pick = sorted(set(pick))
    print(f"classifying {len(pick):,} transactions from receipts", flush=True)
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        txc = pd.DataFrame(list(ex.map(lambda h: classify_tx(cr, h, set(coll), ramps), pick)))
    txc_p = out / "tx_class.csv"                 # merge: wallet_chain_settlement.py also appends classes here
    prev = pd.read_csv(txc_p) if txc_p.exists() else pd.DataFrame(columns=txc.columns)
    pd.concat([prev, txc], ignore_index=True).drop_duplicates("tx_hash", keep="last").to_csv(txc_p, index=False)
    tt = oth.merge(txc, on="tx_hash", how="left")
    pair_cls = (tt.groupby(["address", "cp", "direction"])["tx_class"]
                .agg(lambda s: ",".join(sorted(set(s.dropna())))).rename("tx_classes").reset_index())
    g = g.merge(pair_cls, on=["address", "cp", "direction"], how="left")
    g.to_csv(out / "counterparties.csv", index=False)

    # mint sources / burn destinations (economic counterparty behind pUSD)
    zz = sw[sw["cp"].isin([ZERO, pusd])].drop_duplicates(["address", "tx_hash"]).merge(txc, on="tx_hash", how="inner")
    ramp_rows = []
    for _, r in zz.iterrows():
        for leg in str(r.get("ramp_legs") or "").split(";"):
            if not leg:
                continue
            path, amt = leg.rsplit(":", 1)
            src, dst = path.split(">")
            econ = src if dst in ramps else dst            # wrap: who paid USDC in; unwrap: who got USDC out
            if econ in ramps or econ == r["address"] or econ in infra or econ == ZERO:
                continue
            ramp_rows.append({"address": r["address"], "direction": r["direction"], "tx_hash": r["tx_hash"],
                              "econ_cp": econ, "usd": float(amt), "tx_from": r.get("tx_from")})
    ramp = pd.DataFrame(ramp_rows)
    ramp.to_csv(out / "ramp_legs.csv", index=False)

    # 5. links between sample wallets. Entity = a sample wallet together with its owner addresses. A transfer counts
    # as funding only when its receipt holds no OrderFilled (V2 settles complementary fills peer to peer, so trade
    # counterparties also show up as transfer counterparties).
    ent = {**{o: w for o, w in owner_of.items()}, **known}
    cls = dict(zip(txc["tx_hash"], txc["tx_class"])) if not txc.empty else {}
    tt2 = t.assign(entity=t["address"].map(ent), cp_entity=t["cp"].map(ent),
                   tx_class=t["tx_hash"].map(cls).fillna("unclassified"))
    tt2 = tt2[tt2["entity"].notna()]
    pv = (tt2.pivot_table(index=["entity", "address", "cp", "direction"], columns="tx_class", values="value",
                          aggfunc="sum", fill_value=0.0).reset_index())
    for c in ("transfer", "trade", "unclassified", "missing", "error"):
        if c not in pv.columns:
            pv[c] = 0.0
    nn = (tt2.groupby(["entity", "address", "cp", "direction"])
          .agg(n=("value", "size"), first=("ts", "min"), last=("ts", "max")).reset_index())
    pv = pv.merge(nn, on=["entity", "address", "cp", "direction"], how="left")
    pv["cp_entity"] = pv["cp"].map(ent)
    pv["cp_kind"] = ["zero" if c == ZERO else ("infra:" + infra[c] if c in infra else
                     ("entity" if c in ent else "other")) for c in pv["cp"]]
    edeg = pv[pv["cp_kind"] == "other"].groupby("cp")["entity"].nunique()
    pv["degree"] = pv["cp"].map(edeg).fillna(0).astype(int)
    pv["cp_code"] = pv["cp"].map(kinds).fillna("")
    pv["via_owner"] = pv["address"].isin(owner_of) | pv["cp"].isin(owner_of)
    pv.to_csv(out / "pair_classes.csv", index=False)
    links = []
    fetched = set(t["address"])                                  # addresses whose own transfers were read
    d = pv[(pv["cp_kind"] == "entity") & (pv["entity"] != pv["cp_entity"])
           & ((pv["direction"] == "out") | ((pv["direction"] == "in") & ~pv["cp"].isin(fetched)))]
    for _, r in d.iterrows():          # each transfer once: the sender's 'out' row, or the receiver's 'in' row when
        out_row = r["direction"] == "out"          # the sender's own history was not read (e.g. tier B wallets)
        src, dst = (r["address"], r["cp"]) if out_row else (r["cp"], r["address"])
        a_, b_ = (r["entity"], r["cp_entity"]) if out_row else (r["cp_entity"], r["entity"])
        how = "direct transfer" if r["transfer"] >= a.min_link_usd else (
              "traded directly (P2P settlement)" if r["trade"] > 0 else "direct transfer (small)")
        if r["via_owner"]:
            how += " via owner"
        links.append({"a": a_, "b": b_, "how": how, "via": f"{src}>{dst}", "n": int(r["n"]),
                      "usd": float(r["transfer"]), "trade_usd": float(r["trade"]),
                      "unclassified_usd": float(r["unclassified"]), "first": r.get("first"), "last": r.get("last")})
    for o, grp in owners.assign(o=owners["owners"].str.split(",")).explode("o").groupby("o"):
        if o and len(grp) > 1:
            for x, y in itertools.combinations(grp["name"], 2):
                links.append({"a": x, "b": y, "how": "same owner", "via": o, "n": 0, "usd": 0.0})
    cand = pv[(pv["cp_kind"] == "other") & (pv["transfer"] >= a.min_link_usd)]
    multi = cand.groupby("cp")["entity"].nunique()
    if not ramp.empty:
        rm = ramp.groupby("econ_cp")["address"].apply(lambda x: x.map(ent).nunique())
        multi = pd.concat([multi, rm]).groupby(level=0).max()
    check = sorted(multi[multi >= 2].index)
    pf = out / "cp_profiles.csv"
    prof = pd.read_csv(pf) if pf.exists() else pd.DataFrame(columns=["cp"])
    todo = [c for c in check if c not in set(prof["cp"])]
    print(f"profiling {len(todo)} shared counterparties ({len(check)} in all)", flush=True)
    with ThreadPoolExecutor(max_workers=min(a.workers, 4)) as ex:
        new_rows = list(ex.map(lambda c: cp_profile(cr, c, infra, coll, a.profile_pages), todo))
    prof = pd.concat([prof, pd.DataFrame(new_rows)], ignore_index=True) if new_rows else prof
    prof.to_csv(pf, index=False)
    public = set(prof.loc[(prof["distinct_cps"] > a.private_max) | (prof["max_recipients_per_tx"] >= a.fanout_min), "cp"])
    fund = cand[~cand["cp"].isin(public)]
    by_cp = defaultdict(list)
    for _, r in fund.iterrows():
        by_cp[r["cp"]].append((r["entity"], r["direction"] + (" (owner)" if r["address"] in owner_of else ""),
                               float(r["transfer"]), int(r["n"])))
    if not ramp.empty:
        rr = ramp.groupby(["econ_cp", "address", "direction"])["usd"].sum().reset_index()
        rr["entity"] = rr["address"].map(ent)
        econ = sorted(set(rr.loc[rr["usd"] >= a.min_link_usd, "econ_cp"]))
        todo_k = [c for c in econ if c not in kinds]
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            kinds.update(dict(zip(todo_k, ex.map(cr.code_kind, todo_k))))
        pd.DataFrame(sorted(kinds.items()), columns=["cp", "code"]).to_csv(kc, index=False)
        person = {c for c in econ if str(kinds.get(c, "")).startswith("eoa")}   # shared routers are contracts
        for _, r in rr[rr["usd"] >= a.min_link_usd].iterrows():
            if r["econ_cp"] not in public and r["econ_cp"] not in ent and r["econ_cp"] in person:
                by_cp[r["econ_cp"]].append((r["entity"], "mint" if r["direction"] == "in" else "burn",
                                            float(r["usd"]), 1))
    for cp, lst in by_cp.items():
        ws = sorted({x[0] for x in lst})
        for x, y in itertools.combinations(ws, 2):
            ux = sum(v[2] for v in lst if v[0] == x)
            uy = sum(v[2] for v in lst if v[0] == y)
            dirs = ",".join(sorted({v[1] for v in lst}))
            links.append({"a": x, "b": y, "how": f"shared counterparty ({dirs})", "via": cp, "n": len(lst),
                          "usd": min(ux, uy)})
    lk = pd.DataFrame(links)
    lk.to_csv(out / "links.csv", index=False)

    # group report
    md = ["# Funding links between sample wallets (generated by scripts/wallet_chain_funding.py)", ""]
    md += [f"A link needs plain transfers (receipt without OrderFilled) of at least ${a.min_link_usd:,.0f}. A shared "
           f"counterparty counts only if it is private: at most {a.private_max} distinct non-Polymarket counterparties "
           f"in its own first {a.profile_pages} pages of collateral transfers each way, and no payout to "
           f"{a.fanout_min}+ addresses in one transaction.", ""]
    for gname, members in GROUPS.items():
        mem = [names.get(m.lower(), m) for m in members]
        ev = lk[lk["how"].str.match(r"^(direct transfer($| via owner$)|same owner|shared counterparty)")] if not lk.empty else lk
        sub = ev[ev["a"].isin(mem) & ev["b"].isin(mem)] if not ev.empty else ev
        ext = ev[(ev["a"].isin(mem) ^ ev["b"].isin(mem))] if not ev.empty else ev
        md += [f"## {gname}", "", f"members: {', '.join(mem)}", "",
               f"funding links inside the group: {len(sub)}; to wallets outside it: {len(ext)} (trade-only "
               f"and small transfers not counted)", ""]
        if len(sub):
            md += [_md(sub), ""]
        own_sub = owners[owners["name"].isin(mem)][["name", "kind", "owners"]]
        md += [_md(own_sub), ""]
    (out / "groups.md").write_text("\n".join(md), encoding="utf-8")
    print(f"written {out}/owners.csv, counterparties.csv, tx_class.csv, ramp_legs.csv, links.csv, groups.md "
          f"({len(lk)} links)", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
