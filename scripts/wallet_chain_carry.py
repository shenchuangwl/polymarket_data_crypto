"""Wallet research, on-chain check 6: outcome tokens moved between wallets by plain transfer (read-only).

The official PnL (/v2/user-stats, /v2/positions) follows the tokens, while a cash-flow PnL follows only the
collateral. Measured on the wallets of W2_chain.md section 11.6:

  - transfer before the market's Gamma closedTime: the cost moves with the tokens. The receiver's position row takes
    the sender's avg_price (its total_size stays 0) and later sales or redemptions realise proceeds minus that cost;
    the sender realises nothing on the transfer.
  - transfer after closedTime: the holder at close keeps the position and is settled at the payout; the receiver gets
    no position row and its redemption is not in the official numbers.

So for one wallet, cash - official = carry_in_pre - carry_out_pre + payout_in_post - payout_out_post, where carry =
shares x the sender's avg_price and payout = shares x the token's payout. This script measures those terms for given
sender -> receiver pairs and compares them with cash_pnl.csv (scripts/wallet_chain_settlement.py --pnl), whose
official numbers were read in the same run.

  1. ERC-1155 transfers of each pair (alchemy_getAssetTransfers with from and to set).
  2. Each transaction's receipt: plain when it has no OrderFilled and no split / merge / redeem / convert event.
  3. Gamma per token: condition, outcome, closedTime, payout. Sender's avg_price from its /v2/positions rows (all
     statuses); --avg-override token=price where the sender has no row (the value used is listed in legs.csv).
  4. Per wallet and per --group: the four terms, the prediction and the residual against cash_pnl.csv.

Writes --out/legs.csv and --out/wallets.csv.

--scan W ... (instead of --pairs) finds the pairs itself: every ERC-1155 transfer of the Polymarket token contracts
(CTF, V3 position manager) to or from W, cached under --out/scan/, without Polymarket contracts and the zero address;
transactions that carry a Data API activity row of W (trades, splits, merges, redemptions, conversions, rewards)
are trades or settlements and are dropped, the rest are read from their receipts as in step 2. The sender's avg_price
then comes from /v2/positions?user=<sender>&condition=<condition> (OPEN and CLOSED).

    POLYGON_RPC_URL=... .venv/bin/python scripts/wallet_chain_carry.py --pairs <sender>:<receiver> ... \
        [--group name=addr1,addr2] [--cash settlement/cash_pnl.csv settlement_groups/cash_pnl.csv]
    POLYGON_RPC_URL=... .venv/bin/python scripts/wallet_chain_carry.py --scan <wallet> ... --out .../carry_scan
"""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from pmresearch.chain_receipts import infra_addresses
from wallet_chain_common import OUT, data_rows, load_wallets, reader

GAMMA = "https://gamma-api.polymarket.com"
SETTLE_EVENTS = {"position_split", "positions_merge", "payout_redemption", "negrisk_position_split",
                 "negrisk_positions_merge", "negrisk_positions_converted", "negrisk_payout_redemption"}
FILLS = {"order_filled_v1", "order_filled_v2"}


def parse_ts(x) -> float | None:
    """Gamma closedTime ('2025-07-26 19:16:32+00') or an ISO timestamp -> unix seconds."""
    if x is None or (isinstance(x, float) and pd.isna(x)) or x == "":
        return None
    s = str(x).replace("Z", "+00:00").replace(" ", "T")
    if len(s) >= 3 and s[-3] in "+-" and s[-2:].isdigit():          # '+00' -> '+00:00'
        s += ":00"
    return datetime.fromisoformat(s).astimezone(UTC).timestamp()


def carry_terms(legs: pd.DataFrame) -> pd.DataFrame:
    """Per wallet: carry_in_pre, carry_out_pre, payout_in_post, payout_out_post and the predicted cash - official.
    legs: sender, receiver, plain, phase (pre / post / unknown), carry_value, payout_value. Unknown phase (no Gamma
    closedTime) is treated as pre."""
    x = legs[legs["plain"]].copy()
    pre = x["phase"] != "post"
    terms = []
    for col, mask, who, val in (("carry_in_pre", pre, "receiver", "carry_value"),
                                ("carry_out_pre", pre, "sender", "carry_value"),
                                ("payout_in_post", ~pre, "receiver", "payout_value"),
                                ("payout_out_post", ~pre, "sender", "payout_value")):
        terms.append(x[mask].groupby(who)[val].sum().rename(col))
    out = pd.concat(terms, axis=1).fillna(0.0)
    out.index.name = "wallet"
    out["predicted_cash_minus_official"] = (out["carry_in_pre"] - out["carry_out_pre"] + out["payout_in_post"]
                                            - out["payout_out_post"])
    return out.reset_index()


def scan_wallet(cr, wallet: str, token_contracts: set[str], skip: set[str], cache: Path,
                max_pages: int) -> tuple[pd.DataFrame, dict]:
    """Every ERC-1155 leg of the given token contracts to or from `wallet` whose counterparty is not in `skip`
    (Polymarket contracts, the zero address). Cached per wallet; returns (legs, stats)."""
    p = cache / f"{wallet}.parquet"
    sp = cache / f"{wallet}.json"
    if p.exists() and sp.exists():
        return pd.read_parquet(p), json.loads(sp.read_text())
    rows, stats = [], {"wallet": wallet}
    for d, key in (("in", "to_address"), ("out", "from_address")):
        n_all, trunc = 0, False
        for x in cr.asset_transfers(category=("erc1155",), max_pages=max_pages, **{key: wallet}):
            if x.get("_truncated"):
                trunc = True
                break
            contract = ((x.get("rawContract") or {}).get("address") or "").lower()
            if contract not in token_contracts:
                continue
            cp = ((x.get("from") if d == "in" else x.get("to")) or "").lower()
            for mm in x.get("erc1155Metadata") or []:
                n_all += 1
                if cp in skip:
                    continue
                rows.append({"sender": cp if d == "in" else wallet, "receiver": wallet if d == "in" else cp,
                             "tx_hash": x["hash"].lower(), "block": int(x["blockNum"], 16),
                             "ts": (x.get("metadata") or {}).get("blockTimestamp"), "token_contract": contract,
                             "token_id": str(int(mm["tokenId"], 16)), "shares": int(mm["value"], 16) / 1e6})
        stats[f"legs_{d}"], stats[f"truncated_{d}"] = n_all, trunc
    legs = pd.DataFrame(rows, columns=["sender", "receiver", "tx_hash", "block", "ts", "token_contract", "token_id",
                                       "shares"])
    stats["legs_with_counterparties"] = len(legs)
    cache.mkdir(parents=True, exist_ok=True)
    legs.to_parquet(p, index=False)
    sp.write_text(json.dumps(stats))
    return legs, stats


def activity_hashes(client, wallet: str, max_pages: int) -> tuple[set[str], bool]:
    """Transaction hashes of every Data API activity row of the wallet (all types; data_rows adds start=1)."""
    rows, trunc = data_rows(client, "/v2/activity", {"user": wallet, "sort_direction": "DESC"}, max_pages,
                            "data_activity")
    return {str(r.get("transaction_hash") or "").lower() for r in rows}, trunc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs", nargs="*", default=[], help="sender:receiver (addresses or names)")
    ap.add_argument("--scan", nargs="*", default=[], help="wallets whose plain token transfers are found by a scan")
    ap.add_argument("--scan-pages", type=int, default=3000, help="ERC-1155 pages (1000 legs) per wallet and side")
    ap.add_argument("--rescan", action="store_true", help="ignore the cached scans under --out/scan/")
    ap.add_argument("--activity-pages", type=int, default=600)
    ap.add_argument("--activity-from", default=str(OUT / "markets" / "cache"),
                    help="reuse <wallet>_activity.parquet from wallet_chain_markets.py when present")
    ap.add_argument("--group", nargs="*", default=[], help="name=addr1,addr2,... summed in wallets.csv")
    ap.add_argument("--cash", nargs="*", default=[str(OUT / "settlement" / "cash_pnl.csv"),
                                                    str(OUT / "settlement_groups" / "cash_pnl.csv")])
    ap.add_argument("--avg-override", nargs="*", default=[],
                    help="[sender:]token_id=price (a number or a ratio) for senders without a position row")
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--out", default=str(OUT / "carry"))
    ap.add_argument("--rpc-rate", type=float, default=6.0)
    ap.add_argument("--workers", type=int, default=6)
    a = ap.parse_args()
    _ctx, client, cr = reader(a.rpc_rate)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    allw = load_wallets(a.wallets_csv)
    by_name = {w["name"]: w["wallet"].lower() for w in allw if w["name"]}
    names = {w["wallet"].lower(): (w["name"] or w["wallet"][:10]) for w in allw}
    res = lambda x: by_name.get(x, x).lower()  # noqa: E731
    pairs = [tuple(res(y) for y in p.split(":")) for p in a.pairs]
    if bool(pairs) == bool(a.scan):
        raise SystemExit("give either --pairs or --scan")

    rows = []
    scan_stats = []
    if a.scan:
        cfg = _ctx.cfg
        cs = cfg.get("chain.contracts") or {}
        token_contracts = {str(cs[k]["address"]).lower() for k in ("ctf", "position_manager") if k in cs}
        skip = set(infra_addresses(cfg)) | {"0x" + "00" * 20}
        frames = []
        for wlt in [res(x) for x in a.scan]:
            if a.rescan:
                for f in (out / "scan" / f"{wlt}.parquet", out / "scan" / f"{wlt}.json"):
                    f.unlink(missing_ok=True)
            legs_w, st = scan_wallet(cr, wlt, token_contracts, skip, out / "scan", a.scan_pages)
            cached = Path(a.activity_from) / f"{wlt}_activity.parquet"
            if cached.exists():
                act = set(pd.read_parquet(cached, columns=["transaction_hash"])["transaction_hash"].astype(str).str.lower())
                act_trunc = False
            else:
                act, act_trunc = activity_hashes(client, wlt, a.activity_pages)
            keep = legs_w[~legs_w["tx_hash"].isin(act)].copy()
            keep["scanned"] = wlt
            st.update({"activity_hashes": len(act), "activity_truncated": act_trunc,
                       "legs_without_activity_row": len(keep), "txs_without_activity_row": int(keep["tx_hash"].nunique()),
                       "counterparties_without_activity_row": len((set(keep["sender"]) | set(keep["receiver"])) - {wlt})})
            scan_stats.append(st)
            print(f"{names.get(wlt, wlt[:10])}: {st}", flush=True)
            frames.append(keep)
        pd.DataFrame(scan_stats).to_csv(out / "scan_stats.csv", index=False)
        legs = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
        if len(legs):      # a transfer between two scanned wallets is found twice: keep it once
            legs = legs.drop_duplicates(["tx_hash", "token_id", "sender", "receiver", "shares"], keep="first")
        if legs.empty:
            print("no token transfers outside trades and settlements", flush=True)
            legs.to_csv(out / "legs.csv", index=False)
            return 0
    for s, r in pairs:
        n = 0
        for x in cr.asset_transfers(from_address=s, to_address=r, category=("erc1155",), max_pages=50):
            if x.get("_truncated"):
                raise SystemExit(f"pair {s} -> {r} truncated at 50 pages")
            for mm in x.get("erc1155Metadata") or []:
                rows.append({"sender": s, "receiver": r, "tx_hash": x["hash"].lower(), "block": int(x["blockNum"], 16),
                             "ts": (x.get("metadata") or {}).get("blockTimestamp"),
                             "token_contract": ((x.get("rawContract") or {}).get("address") or "").lower(),
                             "token_id": str(int(mm["tokenId"], 16)), "shares": int(mm["value"], 16) / 1e6})
                n += 1
        print(f"{names.get(s, s[:10])} -> {names.get(r, r[:10])}: {n} legs", flush=True)
    if pairs:
        legs = pd.DataFrame(rows)
        if legs.empty:
            raise SystemExit("no transfers")

    def one(h):
        rc = cr.receipt(h)
        if not rc:                                 # unreadable receipt: not counted as a plain transfer
            return h, (False, "", "receipt_missing")
        ev = {d.get("event_name") for d in cr.decoded_logs(rc)}
        return h, (not (ev & FILLS) and not (ev & SETTLE_EVENTS), (rc.get("from") or "").lower(),
                   ",".join(sorted(e for e in ev if e)))
    with ThreadPoolExecutor(max_workers=a.workers) as ex:
        rec = dict(ex.map(one, sorted(legs["tx_hash"].unique())))
    legs["plain"] = legs["tx_hash"].map(lambda h: rec[h][0])
    legs["tx_from"] = legs["tx_hash"].map(lambda h: rec[h][1])
    legs["events"] = legs["tx_hash"].map(lambda h: rec[h][2])

    # Gamma: token -> market (closed markets first, then any)
    meta: dict[str, dict] = {}
    toks = sorted(legs["token_id"].unique())
    for closed in ("true", None):
        todo = [t for t in toks if t not in meta]
        for i in range(0, len(todo), 20):
            chunk = todo[i:i + 20]
            params = {"clob_token_ids": chunk, "limit": 100}
            if closed:
                params["closed"] = closed
            got = client.request("GET", GAMMA + "/markets", params=params, rate_group="gamma", source="gamma",
                                 endpoint="/markets").payload or []
            for mk in got:
                ids = json.loads(mk.get("clobTokenIds") or "[]")
                prices = json.loads(mk.get("outcomePrices") or "[]")
                outs = json.loads(mk.get("outcomes") or "[]")
                for k, tid in enumerate(ids):
                    if tid in chunk:
                        meta[tid] = {"condition_id": mk.get("conditionId"), "question": mk.get("question"),
                                     "outcome": outs[k] if k < len(outs) else None,
                                     "closed_time": mk.get("closedTime"),
                                     "payout": float(prices[k]) if k < len(prices) and mk.get("closed") else None}
    for c in ("condition_id", "question", "outcome", "closed_time", "payout"):
        legs[c] = legs["token_id"].map(lambda t, c=c: (meta.get(t) or {}).get(c))
    legs["transfer_unix"] = legs["ts"].map(parse_ts)
    legs["closed_unix"] = legs["closed_time"].map(parse_ts)
    legs["phase"] = [("unknown" if c is None or pd.isna(c) else ("post" if t >= c else "pre"))
                     for t, c in zip(legs["transfer_unix"], legs["closed_unix"])]

    # sender avg_price from its own position rows: all rows of each sender (--pairs), or one query per sender and
    # condition for the plain legs before close (--scan: the counterparties can be many and large)
    avg: dict[tuple[str, str], float] = {}
    if pairs:
        for s in sorted(legs["sender"].unique()):
            for st in ("OPEN", "REDEEMABLE", "MERGEABLE", "CLOSED"):
                got, trunc = data_rows(client, "/v2/positions", {"user": s, "status": st}, 400, "data_positions")
                if trunc:
                    print(f"warning: positions of {s} ({st}) truncated", flush=True)
                for p in got:
                    avg[(s, str(p.get("token_id")))] = float(p.get("avg_price") or 0)
    else:
        need = legs[legs["plain"] & (legs["phase"] != "post") & legs["condition_id"].notna()]
        for s, cid in sorted(set(zip(need["sender"], need["condition_id"]))):
            for st in ("OPEN", "CLOSED"):
                got, _ = data_rows(client, "/v2/positions", {"user": s, "condition": cid, "status": st}, 5,
                                   "data_positions")
                for p in got:
                    avg[(s, str(p.get("token_id")))] = float(p.get("avg_price") or 0)
    over: dict[str, float] = {}                 # "token=price" or "sender:token=price" (sender address or name)
    for o in a.avg_override:
        k, v = o.split("=")
        k = ":".join([res(k.split(":")[0]), k.split(":")[1]]) if ":" in k else k
        over[k] = float(eval(v, {"__builtins__": {}}))           # allows a ratio such as 88.88/403.99
    pick = lambda s, t: over.get(f"{s}:{t}", over.get(t))  # noqa: E731
    found = [avg.get((s, t)) for s, t in zip(legs["sender"], legs["token_id"])]      # plain list: None stays None
    legs["avg_source"] = ["positions" if v is not None else ("override" if pick(s, t) is not None else
                          ("not_needed" if ph == "post" else "missing"))
                          for v, s, t, ph in zip(found, legs["sender"], legs["token_id"], legs["phase"])]
    unk = legs[legs["plain"] & (legs["phase"] == "unknown") & (legs["avg_source"] == "missing")]
    if len(unk):
        print(f"warning: {len(unk)} plain legs whose market has no Gamma close time and no sender cost "
              f"({unk['shares'].sum():,.0f} shares): carried at 0; pass --avg-override", flush=True)
    legs["sender_avg"] = [v if v is not None else pick(s, t) for v, s, t in zip(found, legs["sender"], legs["token_id"])]
    legs["carry_value"] = legs["shares"] * legs["sender_avg"].astype(float).fillna(0.0)
    legs["payout_value"] = legs["shares"] * legs["payout"].astype(float).fillna(0.0)
    legs["sender_name"] = legs["sender"].map(lambda x: names.get(x, x[:10]))
    legs["receiver_name"] = legs["receiver"].map(lambda x: names.get(x, x[:10]))
    legs.to_csv(out / "legs.csv", index=False)

    w = carry_terms(legs)
    cash = pd.concat([pd.read_csv(p) for p in a.cash if Path(p).exists()], ignore_index=True)
    cash = cash.drop_duplicates("wallet", keep="last").set_index("wallet")
    for col in ("cash_pnl", "cash_pnl_official_basis", "official_economic_pnl", "official_source_block",
                "transfers_last_block"):
        w[col] = w["wallet"].map(cash[col]) if col in cash else None
    basis = w["cash_pnl_official_basis"].fillna(w["cash_pnl"])
    w["cash_minus_official"] = basis - w["official_economic_pnl"]
    w["residual"] = w["cash_minus_official"] - w["predicted_cash_minus_official"]
    w["name"] = w["wallet"].map(lambda x: names.get(x, x[:10]))
    groups = []
    for g in a.group:
        gname, members = g.split("=", 1)
        mem = [res(x) for x in members.split(",")]
        sub = w[w["wallet"].isin(mem)]
        have = [m for m in mem if m in cash.index]
        row = {"wallet": "group", "name": gname, "members": len(mem), "members_with_cash": len(have)}
        for col in ("carry_in_pre", "carry_out_pre", "payout_in_post", "payout_out_post",
                    "predicted_cash_minus_official"):
            row[col] = float(sub[col].sum())
        if len(have) == len(mem):                  # cash and official over the whole member list
            cb = cash.loc[mem, "cash_pnl_official_basis"].fillna(cash.loc[mem, "cash_pnl"]) \
                if "cash_pnl_official_basis" in cash else cash.loc[mem, "cash_pnl"]
            row["cash_pnl"] = float(cash.loc[mem, "cash_pnl"].sum())
            row["cash_pnl_official_basis"] = float(cb.sum())
            row["official_economic_pnl"] = float(cash.loc[mem, "official_economic_pnl"].sum())
            row["cash_minus_official"] = row["cash_pnl_official_basis"] - row["official_economic_pnl"]
            row["residual"] = row["cash_minus_official"] - row["predicted_cash_minus_official"]
        groups.append(row)
    w = pd.concat([w, pd.DataFrame(groups)], ignore_index=True)
    w.to_csv(out / "wallets.csv", index=False)
    miss = legs[legs["plain"] & (legs["avg_source"] == "missing") & (legs["phase"] != "post")]
    nmiss = int((legs["events"] == "receipt_missing").sum())
    if nmiss:
        print(f"warning: {nmiss} legs without a readable receipt are left out", flush=True)
    print(f"plain legs {int(legs['plain'].sum())} of {len(legs)}; pre {int((legs['plain'] & (legs['phase'] == 'pre')).sum())}, "
          f"post {int((legs['plain'] & (legs['phase'] == 'post')).sum())}, unknown {int((legs['plain'] & (legs['phase'] == 'unknown')).sum())}; "
          f"pre-close legs without a sender avg_price: {len(miss)} ({miss['shares'].sum():,.0f} shares, tokens "
          f"{sorted(miss['token_id'].unique())[:5]})", flush=True)
    pd.set_option("display.width", 220)
    print(w[["name", "carry_in_pre", "carry_out_pre", "payout_in_post", "payout_out_post",
             "predicted_cash_minus_official", "cash_minus_official", "residual"]].round(0).to_string(index=False))
    print(f"written {out}/legs.csv, wallets.csv", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
