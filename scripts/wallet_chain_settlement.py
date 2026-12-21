"""Wallet research, on-chain check 4: splits, merges, redemptions and conversions, and a cash-flow PnL (read-only).

W2's merge ratios and split figures, and W1's reconciliation gaps, rest on the Data API's SPLIT / MERGE / REDEEM /
CONVERSION rows. This script checks those rows against the chain.

  1. Settlement flows on-chain: every collateral transfer (USDC.e, pUSD, USDC) between the wallet and a settlement
     contract S = CTF, NegRiskAdapter and its wrapped collateral, the V2 collateral adapters, the V3 position manager
     and modules, the auto-redeem operator, the pUSD contract and the zero address (pUSD mints and burns). Read from
     the funding cache (transfers/<address>_<in|out>.parquet); for wallets without a cache, either every transfer
     (--full, for small histories) or targeted queries wallet <-> each member of S (--targeted).
  2. Data API rows of the four types, all pages.
  3. Match by transaction. A transaction with a settlement flow and no API row is read from its receipt and classed by
     what the wallet's own tokens and collateral did (classify_settlement): split (collateral out, outcome tokens in),
     merge (collateral in, two or more outcome tokens out in equal amounts), redeem (collateral in or nothing, tokens
     out), convert (tokens out and in, the neg-risk conversion), wrap (collateral only: deposits, pUSD wraps), trade
     (an OrderFilled of the wallet). API rows with no settlement flow are read too, and a random sample of matched
     transactions is re-classed to check the API's type.
  4. --pnl: cash-flow PnL from the full collateral history = balance now + value of positions still held (Data API
     positions OPEN / REDEEMABLE / MERGEABLE, one value per token: the OPEN query repeats the other two) +
     withdrawals - deposits. Deposits and withdrawals are plain transfers with non-Polymarket addresses (receipt
     without OrderFilled). Income: transfers in transactions that carry a Data API REWARD / REBATE / YIELD /
     REFERRAL row of the wallet, payments from the Polymarket payout senders in config chain.ops_payers_observed, and
     other payout distributors (one transaction to 10+ addresses). Payments through the Disperse batch-transfer
     contract are attributed to the transaction sender; from anyone but a payout sender they are deposits.
     USDC.e minted to the wallet by the zero address (a Polygon PoS bridge deposit) is a deposit.
     Counterparty transfers left unclassified are reported as a bound. Compared with the official economic_pnl
     (/v2/user-stats, whose wallet_income counts only the labelled income: cash_pnl_official_basis drops the rest)
     and W1's local ledger. --refresh brings the cached transfers up to date first, so the transfers, the held
     positions and the official numbers are read minutes apart.

Writes --out/settlement_summary.csv, settlement_txs.parquet, settlement_unmatched.csv and, with --pnl, cash_pnl.csv.

    POLYGON_RPC_URL=... .venv/bin/python scripts/wallet_chain_settlement.py --wallets ... [--targeted ...] [--pnl ...]
"""
from __future__ import annotations

import argparse
import random
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from pmresearch.chain_receipts import collateral_addresses, infra_addresses
from wallet_chain_common import DATA, OUT, data_rows, load_wallets, reader
from wallet_chain_funding import ZERO, cp_profile, fetch_transfers, refresh_transfers

SETTLE_KEYS = ("ctf", "negrisk_adapter", "negrisk_wrapped_collateral", "auto_redeem_operator", "batch_redeemer_observed",
               "collateral_adapter",
               "negrisk_collateral_adapter", "collateral_adapter_sdk", "negrisk_collateral_adapter_sdk",
               "binary_module", "neg_risk_module", "combinatorial_module", "position_manager", "protocol_v2_router",
               "pusd")
TYPES = ("SPLIT", "MERGE", "REDEEM", "CONVERSION")
TOKEN_EVENTS = ("transfer_single", "transfer_batch")


def classify_settlement(logs: list[dict], wallet: str, collateral: set[str], token_contracts: set[str],
                        wrapset: set[str] | None = None, pusd: str | None = None) -> dict:
    """Class one transaction by what the wallet's own outcome tokens and collateral did in it (see module doc).
    For a pUSD mint to the wallet with no token movement, mint_funded_ext is the USDC.e that someone other than the
    wallet paid into the pUSD contract / ramps / reserve (a deposit); burn_paid_ext is the USDC.e paid out to someone
    other than the wallet when the wallet unwrapped pUSD (a withdrawal)."""
    w = wallet.lower()
    wrapset = wrapset or set()
    minted = burned = paid_in_by_others = paid_out_to_others = 0.0
    payers: dict[str, float] = defaultdict(float)
    coll_in = coll_out = 0.0
    tok_in: dict[str, float] = defaultdict(float)
    tok_out: dict[str, float] = defaultdict(float)
    trade = False
    events = set()
    for d in logs:
        n = d.get("event_name")
        if n in ("order_filled_v1", "order_filled_v2") and d.get("maker") == w:
            trade = True
        if d.get("address") in collateral and n in ("erc20_transfer", "pusd_transfer"):
            v = d.get("value") or 0.0
            if d.get("to") == w and d.get("from_") != w:
                coll_in += v
                payers[d.get("from_")] += v
            if d.get("from_") == w and d.get("to") != w:
                coll_out += v
            if d.get("address") == pusd:
                if d.get("from_") == ZERO and d.get("to") == w:
                    minted += v
                if d.get("from_") == w and d.get("to") in wrapset | {ZERO}:
                    burned += v
            else:
                if d.get("to") in wrapset and d.get("from_") not in (w, ZERO) and d.get("from_") not in wrapset:
                    paid_in_by_others += v
                if d.get("from_") in wrapset and d.get("to") not in (w, ZERO) and d.get("to") not in wrapset:
                    paid_out_to_others += v
        if d.get("address") in token_contracts and n in TOKEN_EVENTS:
            ids = [d["token_id"]] if n == "transfer_single" else d.get("token_ids") or []
            vals = [d["value"]] if n == "transfer_single" else d.get("values") or []
            for t, v in zip(ids, vals):
                if d.get("to") == w and d.get("from_") != w:
                    tok_in[t] += v
                if d.get("from_") == w and d.get("to") != w:
                    tok_out[t] += v
        if n in ("position_split", "positions_merge", "payout_redemption", "negrisk_position_split",
                 "negrisk_positions_merge", "negrisk_positions_converted", "negrisk_payout_redemption"):
            who = d.get("stakeholder") or d.get("redeemer")
            events.add(n + ("" if who == w else "@other"))
    net = coll_in - coll_out
    # 1. the settlement contracts' own events naming the wallet (CTF called directly, or the NegRiskAdapter)
    mine = {e for e in events if not e.endswith("@other")}
    by_event = set()
    for e in mine:
        if e in ("positions_merge", "negrisk_positions_merge"):
            by_event.add("merge")
        elif e in ("payout_redemption", "negrisk_payout_redemption"):
            by_event.add("redeem")
        elif e in ("position_split", "negrisk_position_split"):
            by_event.add("split")
        elif e == "negrisk_positions_converted":
            by_event.add("convert")
    # 2. otherwise (adapters or V3 modules act for the wallet) the wallet's own token and collateral flows
    if trade:
        kind = "trade"
    elif by_event:
        kind = "+".join(sorted(by_event))
    elif tok_in and tok_out:
        kind = "convert"
    elif tok_in and coll_out > 0:
        kind = "split"
    elif tok_out:
        # a merge gives back complete sets: every amount that leaves appears for at least two outcome tokens
        cnt: dict[float, int] = defaultdict(int)
        for v in tok_out.values():
            cnt[round(v, 6)] += 1
        paired = all(c >= 2 for c in cnt.values())
        kind = "merge" if (paired and coll_in > 0) else "redeem"
    elif coll_in or coll_out:
        kind = "wrap_or_transfer"
    else:
        kind = "none"
    no_tokens = not tok_in and not tok_out and not trade
    return {"kind": kind, "net_collateral": net, "coll_in": coll_in, "coll_out": coll_out,
            "mint_funded_ext": min(minted, paid_in_by_others) if no_tokens else 0.0,
            "burn_paid_ext": min(burned, paid_out_to_others) if no_tokens else 0.0,
            "top_payer": max(payers, key=payers.get) if payers else "",
            "token_ids_out": len(tok_out), "token_ids_in": len(tok_in), "shares_out": sum(tok_out.values()),
            "shares_in": sum(tok_in.values()), "events": ",".join(sorted(events))}


def api_rows(client, wallet: str, max_pages: int) -> pd.DataFrame:
    rows = []
    for typ in TYPES:
        got, trunc = data_rows(client, "/v2/activity", {"user": wallet, "type": typ, "sort_direction": "DESC"},
                               max_pages, "data_activity")
        for r in got:
            if str(r.get("type", "")).upper() != typ:
                continue
            rows.append({"type": typ, "tx_hash": str(r.get("transaction_hash") or "").lower(),
                         "usdc": float(r.get("usdc_size") or 0), "size": float(r.get("size") or 0),
                         "ts": int(r.get("timestamp") or 0), "condition_id": r.get("condition_id"),
                         "truncated": trunc})
    return pd.DataFrame(rows, columns=["type", "tx_hash", "usdc", "size", "ts", "condition_id", "truncated"])


def load_transfers(cr, wallet: str, fund: Path, coll: list[str], settle: dict[str, str], mode: str,
                   max_pages: int, refresh: bool = False) -> pd.DataFrame:
    """Collateral transfers of the wallet: the funding cache (brought up to date with refresh), a full fetch, or
    targeted wallet <-> S queries."""
    frames = []
    for d in ("in", "out"):
        p = fund / "transfers" / f"{wallet}_{d}.parquet"
        if p.exists():
            frames.append(refresh_transfers(cr, wallet, d, fund, coll, ("erc20",), max_pages) if refresh and
                          mode != "targeted" else pd.read_parquet(p))
    if frames and mode != "targeted":
        t = pd.concat(frames, ignore_index=True)
    elif mode == "full":
        t = pd.concat([fetch_transfers(cr, wallet, d, fund, coll, ("erc20",), max_pages, False)
                       for d in ("in", "out")], ignore_index=True)
    else:
        rows = []
        tdir = fund / "transfers_targeted"
        tdir.mkdir(parents=True, exist_ok=True)
        p = tdir / f"{wallet}.parquet"
        if p.exists():
            return pd.read_parquet(p)
        for s in sorted(set(settle) | {ZERO}):
            for d, kw in (("in", {"from_address": s, "to_address": wallet}),
                          ("out", {"from_address": wallet, "to_address": s})):
                if s == ZERO and d == "out":
                    continue
                for x in cr.asset_transfers(contracts=coll, max_pages=max_pages, **kw):
                    if x.get("_truncated"):
                        rows.append({"address": wallet, "direction": d, "cp_q": s, "truncated": True})
                        break
                    rows.append({"address": wallet, "direction": d, "tx_hash": x["hash"].lower(),
                                 "ts": (x.get("metadata") or {}).get("blockTimestamp"),
                                 "from": (x.get("from") or "").lower(), "to": (x.get("to") or "").lower(),
                                 "asset": x.get("asset"), "category": "erc20",
                                 "contract": ((x.get("rawContract") or {}).get("address") or "").lower(),
                                 "value": float(x.get("value") or 0), "truncated": False})
        t = pd.DataFrame(rows)
        t.to_parquet(p, index=False)
    return t


def token_transfers(cr, wallet: str, infra: dict, max_pages: int, receipts_per_pair: int, workers: int,
                    top_pairs: int = 30) -> pd.DataFrame:
    """Outcome-token (ERC-1155) transfers between the wallet and non-Polymarket addresses, one row per counterparty
    and direction, with the largest transactions read from receipts (trade: an OrderFilled, i.e. a V2/V3 fill that
    moved tokens peer to peer; transfer: a plain transfer of positions)."""
    rows = []
    for d, key in (("in", "toAddress"), ("out", "fromAddress")):
        params = {"fromBlock": "0x0", "toBlock": "latest", "category": ["erc1155"], "withMetadata": True,
                  "excludeZeroValue": True, "maxCount": hex(1000), "order": "asc", key: wallet}
        pages = 0
        while True:
            res = cr.rpc_patient("alchemy_getAssetTransfers", [params]) or {}
            for x in res.get("transfers") or []:
                cp = ((x.get("from") if d == "in" else x.get("to")) or "").lower()
                if cp in infra or cp == ZERO:
                    continue
                for mm in x.get("erc1155Metadata") or []:
                    rows.append({"direction": d, "cp": cp, "token_id": mm.get("tokenId"),
                                 "shares": int(mm.get("value") or "0x0", 16) / 1e6, "tx_hash": x["hash"].lower(),
                                 "ts": (x.get("metadata") or {}).get("blockTimestamp")})
            pages += 1
            if not res.get("pageKey") or pages >= max_pages:
                break
            params = {**params, "pageKey": res["pageKey"]}
    t = pd.DataFrame(rows, columns=["direction", "cp", "token_id", "shares", "tx_hash", "ts"])
    if t.empty:
        return pd.DataFrame()
    g = (t.groupby(["direction", "cp"]).agg(legs=("shares", "size"), shares=("shares", "sum"), first=("ts", "min"),
                                            last=("ts", "max")).reset_index())
    pick = []
    top = set(g.sort_values("shares", ascending=False).groupby("direction").head(top_pairs)[["direction", "cp"]]
              .itertuples(index=False, name=None))          # receipts only for the largest counterparties
    for (d, cp), x in t.groupby(["direction", "cp"]):
        if (d, cp) in top:
            pick += list(x.groupby("tx_hash")["shares"].sum().sort_values(ascending=False).index[:receipts_per_pair])

    def one(h):
        r = cr.receipt(h)
        logs = cr.decoded_logs(r) if r else []
        return h, ("trade" if any(e.get("event_name") in ("order_filled_v1", "order_filled_v2") for e in logs)
                   else "transfer")
    with ThreadPoolExecutor(max_workers=workers) as ex:
        cls = dict(ex.map(one, sorted(set(pick))))
    t["cls"] = t["tx_hash"].map(cls)
    read = t[t["cls"].notna()].groupby(["direction", "cp", "cls"])["shares"].sum().unstack(fill_value=0.0)
    g = g.merge(read.reset_index(), on=["direction", "cp"], how="left").fillna({"trade": 0.0, "transfer": 0.0})
    g["wallet"] = wallet
    return g.rename(columns={"trade": "shares_in_trade_receipts", "transfer": "shares_in_transfer_receipts"})


def merge_out(path: Path, df: pd.DataFrame, done: list[str] | None = None) -> None:
    """Write df, keeping the rows of wallets that are not in this run (wallets in `done`, or in df, are replaced)."""
    redo = set(done or []) | set(df["wallet"] if "wallet" in df else [])
    if path.exists():
        old = pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)
        if "wallet" in old:
            df = pd.concat([old[~old["wallet"].isin(redo)], df], ignore_index=True)
    if path.suffix == ".parquet":
        df.to_parquet(path, index=False)
    else:
        df.to_csv(path, index=False)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallets", nargs="*", default=None, help="addresses or names from the wallets CSV (cached)")
    ap.add_argument("--targeted", nargs="*", default=[], help="wallets without a cache: query wallet <-> S only")
    ap.add_argument("--full", nargs="*", default=[], help="extra addresses (not in the CSV): fetch every transfer")
    ap.add_argument("--pnl", nargs="*", default=[], help="addresses or names: also compute the cash-flow PnL")
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--funding", default=str(OUT / "funding"))
    ap.add_argument("--out", default=str(OUT / "settlement"))
    ap.add_argument("--api-pages", type=int, default=300)
    ap.add_argument("--max-pages", type=int, default=1500)
    ap.add_argument("--pnl-deep", nargs="*", default=[], help="--pnl wallets whose receipts are all read (>= $50, no cap)")
    ap.add_argument("--refresh", action="store_true", help="bring cached transfer histories up to date first")
    ap.add_argument("--unmatched-receipts", type=int, default=1500, help="receipts per wallet for unmatched txs")
    ap.add_argument("--check-matched", type=int, default=40, help="matched txs per wallet re-classed from receipts")
    ap.add_argument("--pnl-receipts", type=int, default=3000)
    ap.add_argument("--pnl-min-usd", type=float, default=50.0, help="classify counterparty txs at least this large")
    ap.add_argument("--tokens", nargs="*", default=[], help="addresses or names: list outcome-token transfers with "
                    "non-Polymarket addresses (token_transfers.csv) and stop")
    ap.add_argument("--rpc-rate", type=float, default=8.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=3)
    a = ap.parse_args()
    ctx, client, cr = reader(a.rpc_rate)
    cfg = ctx.cfg
    out, fund = Path(a.out), Path(a.funding)
    out.mkdir(parents=True, exist_ok=True)
    infra = infra_addresses(cfg)
    coll = [c.lower() for c in collateral_addresses(cfg)]
    cs = cfg.get("chain.contracts") or {}
    settle = {str(cs[k]["address"]).lower(): k for k in SETTLE_KEYS if k in cs}
    tokens = {str(cs[k]["address"]).lower() for k in ("ctf", "position_manager") if k in cs}
    pusd_addr = str(cs["pusd"]["address"]).lower()
    disperse = str(((cfg.get("chain.third_party") or {}).get("disperse") or {}).get("address", "")).lower()
    ops = {str(v["address"]).lower() for v in (cfg.get("chain.ops_payers_observed") or {}).values()}
    wrapset = {str(cs[k]["address"]).lower() for k in ("pusd", "collateral_onramp", "collateral_offramp",
                                                      "permissioned_ramp", "pusd_reserve_observed") if k in cs}
    allw = load_wallets(a.wallets_csv)
    by_name = {w["name"]: w["wallet"].lower() for w in allw if w["name"]}
    names = {w["wallet"].lower(): (w["name"] or w["wallet"][:10]) for w in allw}
    resolve = lambda xs: [by_name.get(x, x).lower() for x in xs]  # noqa: E731
    if a.tokens:
        frames = [token_transfers(cr, w, infra, a.max_pages, 5, a.workers) for w in resolve(a.tokens)]
        tt = pd.concat([f for f in frames if len(f)], ignore_index=True)
        tt["name"] = tt["wallet"].map(lambda x: names.get(x, x[:10]))
        tt["cp_name"] = tt["cp"].map(lambda x: names.get(x, ""))
        tt.to_csv(out / "token_transfers.csv", index=False)
        print(f"written {out}/token_transfers.csv ({len(tt)} counterparty rows)", flush=True)
        return 0
    jobs = [(w, "cache") for w in resolve(a.wallets or [])] + [(w, "targeted") for w in resolve(a.targeted)] + \
           [(w, "full") for w in resolve(a.full)]
    pnl_set = set(resolve(a.pnl))
    a.pnl_deep_set = set(resolve(a.pnl_deep))
    summ, tx_rows, unmatched_rows, pnl_rows = [], [], [], []
    for wallet, mode in jobs:
        label = names.get(wallet, wallet[:10])
        t = load_transfers(cr, wallet, fund, coll, settle, mode, a.max_pages, a.refresh)
        t = t[t.get("tx_hash", pd.Series(dtype=str)).notna()] if len(t) else t
        if len(t) and "category" in t:
            t = t[(t["category"] == "erc20") & t["contract"].isin(coll)]
        t = t.assign(cp=np.where(t["direction"] == "in", t["from"], t["to"])) if len(t) else t
        st = t[t["cp"].isin(set(settle) | {ZERO})] if len(t) else t
        chain = (st.assign(signed=np.where(st["direction"] == "in", st["value"], -st["value"]))
                 .groupby("tx_hash").agg(net=("signed", "sum"), ts=("ts", "min"),
                                         cps=("cp", lambda x: ",".join(sorted({settle.get(c, "zero") for c in x}))))
                 .reset_index()) if len(st) else pd.DataFrame(columns=["tx_hash", "net", "ts", "cps"])
        api = api_rows(client, wallet, a.api_pages)
        api_tx = api.groupby("tx_hash").agg(api_types=("type", lambda x: ",".join(sorted(set(x)))),
                                            api_usdc=("usdc", "sum")).reset_index() if len(api) else \
            pd.DataFrame(columns=["tx_hash", "api_types", "api_usdc"])
        m = chain.merge(api_tx, on="tx_hash", how="outer", indicator=True)
        m["wallet"], m["name"] = wallet, label
        un_chain = m[m["_merge"] == "left_only"]["tx_hash"].tolist()
        un_api = m[(m["_merge"] == "right_only") & (m["api_usdc"] > 0.01)]["tx_hash"].tolist()   # paid redemptions
        un_api_zero = int(((m["_merge"] == "right_only") & (m["api_usdc"] <= 0.01)).sum())          # worthless ones
        both = m[m["_merge"] == "both"]["tx_hash"].tolist()
        rng = random.Random(f"{a.seed}:{wallet}")
        check = rng.sample(both, min(a.check_matched, len(both)))
        todo = sorted(set(un_chain[: a.unmatched_receipts]) | set(un_api[: a.unmatched_receipts]) | set(check))

        def one(h):
            try:
                r = cr.receipt(h)
            except Exception as exc:  # noqa: BLE001
                return h, {"kind": "error", "events": str(exc)[:80]}
            if r is None:
                return h, {"kind": "missing"}
            return h, classify_settlement(cr.decoded_logs(r), wallet, set(coll), tokens, wrapset, pusd_addr)
        with ThreadPoolExecutor(max_workers=a.workers) as ex:
            cls = dict(ex.map(one, todo))
        m["receipt_kind"] = m["tx_hash"].map(lambda h: (cls.get(h) or {}).get("kind"))
        m["receipt_net"] = m["tx_hash"].map(lambda h: (cls.get(h) or {}).get("net_collateral"))
        m["receipt_events"] = m["tx_hash"].map(lambda h: (cls.get(h) or {}).get("events"))
        m["mint_funded_ext"] = m["tx_hash"].map(lambda h: (cls.get(h) or {}).get("mint_funded_ext"))
        m["top_payer"] = m["tx_hash"].map(lambda h: (cls.get(h) or {}).get("top_payer"))
        m["burn_paid_ext"] = m["tx_hash"].map(lambda h: (cls.get(h) or {}).get("burn_paid_ext"))
        tx_rows.append(m.drop(columns=["_merge"]).assign(match=m["_merge"].astype(str)))
        # API type check on the matched sample
        chk = m[m["tx_hash"].isin(check)]
        type_ok = 0
        for _, r in chk.iterrows():
            k = r["receipt_kind"]
            types = set(str(r["api_types"]).split(","))
            ks = set(str(k).split("+"))
            type_ok += int(all({"SPLIT": "split", "MERGE": "merge", "REDEEM": "redeem", "CONVERSION": "convert"}
                               .get(t_) in ks for t_ in types))
        unm = m[m["_merge"] == "left_only"]
        unm_cls = unm.groupby("receipt_kind", dropna=False)["receipt_net"].agg(["size", "sum"]).reset_index()
        for _, r in unm_cls.iterrows():
            unmatched_rows.append({"wallet": wallet, "name": label, "side": "on-chain only", "kind": r["receipt_kind"],
                                   "txs": int(r["size"]), "net_usd": float(r["sum"] or 0)})
        una = m[(m["_merge"] == "right_only") & (m["api_usdc"] > 0.01)]
        for (k,), g in una.groupby(["receipt_kind"], dropna=False):
            unmatched_rows.append({"wallet": wallet, "name": label, "side": "API only", "kind": k, "txs": len(g),
                                   "net_usd": float(g["api_usdc"].sum())})
        matched = m[m["_merge"] == "both"]
        row = {"wallet": wallet, "name": label, "mode": mode, "transfers": len(t),
               "transfers_truncated": bool(t["truncated"].any()) if "truncated" in t and len(t) else False,
               "api_rows": len(api), "api_truncated": bool(api["truncated"].any()) if len(api) else False,
               "settlement_txs_chain": len(chain), "matched_txs": len(both), "chain_only_txs": len(un_chain),
               "api_only_txs": len(un_api), "api_only_zero_txs": un_api_zero, "type_check": f"{type_ok}/{len(chk)}",
               "matched_amount_diff_usd": float((matched["net"].abs() - matched["api_usdc"]).abs().sum())}
        for typ in TYPES:
            row[f"api_{typ.lower()}_usd"] = float(api.loc[api["type"] == typ, "usdc"].sum())
        for k in ("split", "merge", "redeem", "convert"):
            mask = unm["receipt_kind"].fillna("").map(lambda z, k=k: k in str(z).split("+")).astype(bool)
            x = unm[mask.values] if len(unm) else unm
            row[f"chain_only_{k}_usd"] = float(x["receipt_net"].abs().sum())
        row["chain_only_receipts_read"] = int(unm["receipt_kind"].notna().sum())
        summ.append(row)
        print(f"{label:<28} transfers={len(t):,} chain_settle_txs={len(chain):,} api_rows={len(api):,} "
              f"matched={len(both):,} chain_only={len(un_chain):,} api_only={len(un_api):,} type_check={type_ok}/{len(chk)}",
              flush=True)

        if wallet in pnl_set:
            pnl_rows.append(cash_pnl(cr, client, wallet, label, t, infra, coll, fund, a, m, ops, disperse, cs))
            print("   cash PnL:", {k: round(v) if isinstance(v, float) else v for k, v in pnl_rows[-1].items()
                                   if k not in ("wallet", "name")}, flush=True)

    # each output keeps the rows of wallets not in this run (a partial rerun replaces only its own wallets)
    merge_out(out / "settlement_summary.csv", pd.DataFrame(summ))
    if tx_rows:
        merge_out(out / "settlement_txs.parquet", pd.concat(tx_rows, ignore_index=True), done=[w for w, _ in jobs])
    merge_out(out / "settlement_unmatched.csv", pd.DataFrame(unmatched_rows),
              done=[w for w, _ in jobs])
    if pnl_rows:
        merge_out(out / "cash_pnl.csv", pd.DataFrame(pnl_rows))
    print(f"written {out}/settlement_summary.csv, settlement_txs.parquet, settlement_unmatched.csv"
          + (", cash_pnl.csv" if pnl_rows else ""), flush=True)
    return 0


def held_value(rows: list[dict]) -> float:
    """Value of the positions still held. The status queries overlap (an OPEN query also returns the rows that are
    REDEEMABLE or MERGEABLE), so rows are keyed by token id before summing."""
    by_tok: dict[str, float] = {}
    for r in rows:
        key = str(r.get("token_id") or r.get("asset") or r.get("condition_id", "")) + ":" + str(r.get("outcome_index", ""))
        by_tok[key] = float(r.get("current_value") or 0)
    return float(sum(by_tok.values()))


def income_roles(ext: pd.DataFrame, labelled: set[str], ops: set[str], payers: set[str], disperse: str) -> pd.Series:
    """Role of each counterparty transfer of the wallet. ext needs direction, cp, payer (cp, or the transaction sender
    for legs paid out by the Disperse batch-transfer contract), tx_hash and cls (trade / transfer / unclassified).
    income_labelled: the transaction carries a Data API REWARD / REBATE / YIELD / REFERRAL row of the wallet (what the
    official wallet_income counts); income_ops: paid by a Polymarket payout sender but without such a row;
    income_other: another payout distributor (one transaction to 10+ addresses); a Disperse payment from anyone else
    is funding (a deposit), like any plain transfer; one whose sender is unknown (receipt not read) is unclassified."""
    inbound = ext["direction"] == "in"
    via_disperse = ext["cp"] == disperse
    sender_known = ext["payer"] != disperse          # a Disperse leg whose receipt was not read stays unclassified
    return pd.Series(np.select(
        [inbound & ext["tx_hash"].isin(labelled), inbound & ext["payer"].isin(ops), ext["cls"] == "trade",
         inbound & via_disperse & sender_known, inbound & ext["payer"].isin(payers) & ~via_disperse,
         (ext["cls"] == "transfer") & ~(via_disperse & ~sender_known)],
        ["income_labelled", "income_ops", "trade", "funding", "income_other", "funding"], "unclassified"),
        index=ext.index)


INCOME_TYPES = ("REWARD", "MAKER_REBATE", "TAKER_REBATE", "YIELD", "REFERRAL_REWARD")


def cash_pnl(cr, client, wallet: str, label: str, t: pd.DataFrame, infra: dict, coll: list[str], fund: Path, a,
             m: pd.DataFrame, ops: set[str], disperse: str, ctx_contracts: dict | None = None) -> dict:
    """Balance now + held positions + withdrawals - deposits, from the full collateral history (module doc).
    Deposits and withdrawals: plain transfers with non-Polymarket addresses, plus pUSD mints paid for by someone
    else (V2-era deposits) and unwraps paid out to someone else (classify_settlement)."""
    signed = np.where(t["direction"] == "in", t["value"], -t["value"])
    balance = float(signed.sum())
    ext = t[~t["cp"].isin(infra) & (t["cp"] != ZERO)].copy()
    txc_p = fund / "tx_class.csv"
    txc = pd.read_csv(txc_p) if txc_p.exists() else pd.DataFrame(columns=["tx_hash", "tx_class", "tx_from", "tx_to"])
    known = dict(txc[["tx_hash", "tx_class"]].values)
    sender = dict(txc[["tx_hash", "tx_from"]].dropna().values)
    deep = wallet in a.pnl_deep_set
    min_usd = 50.0 if deep else a.pnl_min_usd
    need = ext[(ext["value"] >= min_usd) & ~ext["tx_hash"].isin(known)]
    need = need.sort_values("value", ascending=False)["tx_hash"].drop_duplicates()
    need = need.tolist() if deep else need.head(a.pnl_receipts).tolist()
    # Disperse legs: the payer is the transaction sender, so read every such receipt whatever its size
    need += [h for h in ext.loc[(ext["cp"] == disperse), "tx_hash"].unique() if h not in sender and h not in need]

    def one(h):
        try:
            r = cr.receipt(h)
        except Exception:  # noqa: BLE001
            return h, ("error", None, None)
        if r is None:
            return h, ("missing", None, None)
        logs = cr.decoded_logs(r)
        k = "trade" if any(d.get("event_name") in ("order_filled_v1", "order_filled_v2") for d in logs) else "transfer"
        return h, (k, (r.get("from") or "").lower(), (r.get("to") or "").lower())
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        got = dict(ex.map(one, need))
    fresh = {h: v for h, v in got.items() if v[0] in ("trade", "transfer")}
    known.update({h: v[0] for h, v in got.items()})
    sender.update({h: v[1] for h, v in fresh.items()})
    if fresh:                                  # keep the classes for later runs (append; read-only elsewhere)
        add = pd.DataFrame([{"tx_hash": h, "tx_class": v[0], "tx_from": v[1], "tx_to": v[2]} for h, v in fresh.items()])
        pd.concat([txc, add], ignore_index=True).drop_duplicates("tx_hash", keep="last").to_csv(txc_p, index=False)
    ext["cls"] = ext["tx_hash"].map(known).fillna("unclassified")
    ext["payer"] = np.where(ext["cp"] == disperse, ext["tx_hash"].map(sender).fillna(disperse), ext["cp"])
    # payout distributors (rewards, rebates): one transaction to 10+ addresses
    prof_p = fund / "cp_profiles.csv"
    prof = pd.read_csv(prof_p) if prof_p.exists() else pd.DataFrame(columns=["cp", "max_recipients_per_tx"])
    inb = ext[(ext["direction"] == "in") & (ext["cp"] != disperse) & ~ext["cp"].isin(ops)]
    cand = inb.groupby("cp")["value"].agg(["size", "sum"])
    cand = cand[cand["size"] >= 3].sort_values("sum", ascending=False)
    cand = [c for c in cand.index if c not in set(prof["cp"])][:40]
    if cand:
        with ThreadPoolExecutor(max_workers=4) as ex:
            new = list(ex.map(lambda c: cp_profile(cr, c, infra, coll, 1), cand))
        prof = pd.concat([prof, pd.DataFrame(new)], ignore_index=True)
        prof.to_csv(prof_p, index=False)
    payers = set(prof.loc[prof["max_recipients_per_tx"] >= 10, "cp"]) - {disperse}
    lab_rows = []
    for typ in INCOME_TYPES:
        got_rows, _ = data_rows(client, "/v2/activity", {"user": wallet, "type": typ, "sort_direction": "DESC"},
                                a.api_pages, "data_activity")
        lab_rows += [r for r in got_rows if str(r.get("type", "")).upper() == typ]
    labelled = {str(r.get("transaction_hash") or "").lower() for r in lab_rows}
    ext["role"] = income_roles(ext, labelled, ops, payers, disperse)
    f = ext[ext["role"] == "funding"]
    deposits = float(f.loc[f["direction"] == "in", "value"].sum())
    withdrawals = float(f.loc[f["direction"] == "out", "value"].sum())
    un = ext[ext["role"] == "unclassified"]
    un_in, un_out = float(un.loc[un["direction"] == "in", "value"].sum()), float(un.loc[un["direction"] == "out", "value"].sum())
    pos_rows = []
    for status in ("OPEN", "REDEEMABLE", "MERGEABLE"):
        rows, _ = data_rows(client, "/v2/positions", {"user": wallet, "status": status}, 50, "data_positions")
        pos_rows += rows
    held = held_value(pos_rows)
    held_naive = float(sum(float(r.get("current_value") or 0) for r in pos_rows))
    stats = client.request("GET", DATA + "/v2/user-stats", params={"user": wallet}, rate_group="data_general",
                           source="data", endpoint="/v2/user-stats").payload
    atp = ((stats or {}).get("data") or {}).get("all_time_pnl") or {}
    co = m[m["_merge"] == "left_only"]                                  # settlement-contract txs not in the API
    mint_dep = float(co["mint_funded_ext"].fillna(0).sum())
    burn_wd = float(co["burn_paid_ext"].fillna(0).sum())
    unread = co[co["receipt_kind"].isna()]
    # USDC.e minted to the wallet by the zero address: a Polygon PoS bridge deposit (USDC.e is only minted that way)
    usdce = str(((ctx_contracts or {}).get("usdc_e") or {}).get("address", "")).lower()
    bridge_dep = float(t.loc[(t["direction"] == "in") & (t["cp"] == ZERO) & (t["contract"] == usdce), "value"].sum()) \
        if usdce and "contract" in t else 0.0
    deposits += mint_dep + bridge_dep
    withdrawals += burn_wd
    pnl = balance + held + withdrawals - deposits
    inc = lambda r: float(ext.loc[ext["role"] == r, "value"].sum())  # noqa: E731
    ops_unl, other = inc("income_ops"), inc("income_other")
    disp_dep = float(ext.loc[(ext["role"] == "funding") & (ext["cp"] == disperse) & (ext["direction"] == "in"),
                             "value"].sum())
    return {"wallet": wallet, "name": label, "transfers": len(t),
            "transfers_last_block": int(t["block"].max()) if "block" in t and len(t) else None,
            "balance_now": balance, "held_positions": held, "held_positions_undeduplicated": held_naive,
            "deposits": deposits, "withdrawals": withdrawals,
            "income_from_payers": inc("income_labelled") + ops_unl + other,
            "income_labelled": inc("income_labelled"), "income_ops_unlabelled": ops_unl, "income_other_payers": other,
            "deposits_via_disperse": disp_dep,
            "api_income_rows_usd": float(sum(float(r.get("usdc_size") or 0) for r in lab_rows)),
            "deposits_via_pusd_mint": mint_dep, "deposits_via_bridge": bridge_dep, "withdrawals_via_unwrap": burn_wd,
            "unread_settlement_txs": len(unread), "unread_settlement_net": float(unread["net"].fillna(0).sum()),
            "unclassified_in": un_in, "unclassified_out": un_out, "receipt_min_usd": min_usd, "cash_pnl": pnl,
            # if every unclassified flow were funding instead of trading:
            "cash_pnl_if_unclassified_funding": pnl + un_out - un_in,
            # on the official basis: income without a Data API income row left out
            "cash_pnl_official_basis": pnl - ops_unl - other,
            "official_economic_pnl": atp.get("economic_pnl"), "official_wallet_income": atp.get("wallet_income"),
            "official_fees_refunded": atp.get("fees_refunded"), "official_source_block": atp.get("source_block"),
            "official_timestamp": atp.get("timestamp")}

if __name__ == "__main__":
    raise SystemExit(main())
