"""Wallet research, on-chain check 3: how the orders were placed, and who was on the other side (read-only).

W2 described several strategies from fills alone ("both sides quoted in the first seconds of a round", "a bid at
~0.98 after the close", "directional maker orders inside a round") and could not see who sold to 0x75973c on
2026-07-17. For a few markets per wallet this script reads every fill of the wallet (/v2/activity, condition filter),
the transaction receipts of those fills and the market's timing (Gamma eventStartTime / endDate), and rebuilds the
wallet's orders from the OrderFilled events (pmresearch/chain_receipts.py):

  order      = one order hash of the wallet: side, outcome, role (maker = it rested on the book; taker = it crossed),
               limit price (a maker order fills at its own price), fills, shares, fee, first and last fill time,
               seconds from the round start and to the round end.
  per market = for each outcome: first fill time, share of shares bought as maker, pair cost when both sides bought.
  counterparties = for maker fills, the taker order's maker; for taker fills, the makers it filled.

Markets: --markets-per-wallet random markets from the wallet's sampled fills in roles_fills.parquet (written by
wallet_chain_roles.py), up/down rounds first for the codes P3/L1/L2/D1; --all-markets-day DAY takes every market the
wallet traded on that UTC day (used for 0x75973c on 2026-07-17).

Writes --out/orders.parquet, fills.parquet, markets.csv, counterparties.csv and summary.csv.

    POLYGON_RPC_URL=... .venv/bin/python scripts/wallet_chain_orders.py --wallets 0x8dxd BoneReader ...
"""
from __future__ import annotations

import argparse
import json
import random
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from wallet_chain_common import OUT, data_rows, load_wallets, reader

UPDOWN_CODES = {"P3", "L1", "L2", "D1"}
GAMMA = "https://gamma-api.polymarket.com/markets"


def iso_unix(s) -> float:
    if not s:
        return np.nan
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


def gamma_market(client, cid: str) -> dict:
    for closed in ("true", "false"):
        res = client.request("GET", GAMMA, params={"condition_ids": cid, "closed": closed}, rate_group="gamma",
                             source="gamma", endpoint="/markets")
        items = res.payload if isinstance(res.payload, list) else []
        if items:
            m = items[0]
            toks = json.loads(m.get("clobTokenIds") or "[]")
            prices = json.loads(m.get("outcomePrices") or "[]")
            win = None
            if prices and max(map(float, prices)) == 1.0:
                win = toks[[float(p) for p in prices].index(1.0)]
            return {"condition_id": cid, "question": m.get("question"), "slug": m.get("slug"),
                    "start": iso_unix(m.get("eventStartTime")), "end": iso_unix(m.get("endDate")),
                    "tokens": toks, "outcomes": json.loads(m.get("outcomes") or "[]"), "winner_token": win,
                    "neg_risk": bool(m.get("negRisk"))}
    return {"condition_id": cid}


def pick_markets(w: dict, roles: pd.DataFrame, k: int, seed: int) -> list[str]:
    g = roles[roles["wallet"] == w["wallet"]]
    if g.empty:
        return []
    rng = random.Random(f"{seed}:{w['wallet']}")
    cids = list(dict.fromkeys(g["condition_id"].dropna()))
    if w["code"] in UPDOWN_CODES:
        ud = [c for c in cids if "up or down" in str(g.loc[g["condition_id"] == c, "title"].iloc[0]).lower()]
        cids = ud or cids
    rng.shuffle(cids)
    return cids[:k]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallets", nargs="+", required=True)
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--roles", default=str(OUT / "roles_fills.parquet"))
    ap.add_argument("--markets-per-wallet", type=int, default=5)
    ap.add_argument("--all-markets-day", default=None, help="UTC day: take every market traded that day instead")
    ap.add_argument("--max-pages", type=int, default=10, help="activity pages (1000) per wallet and market")
    ap.add_argument("--seed", type=int, default=5)
    ap.add_argument("--rpc-rate", type=float, default=12.0)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--out", default=str(OUT / "orders"))
    a = ap.parse_args()
    wallets = load_wallets(a.wallets_csv, a.wallets)
    ctx, client, cr = reader(a.rpc_rate)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    roles = pd.read_parquet(a.roles) if Path(a.roles).exists() else pd.DataFrame(columns=["wallet"])
    fills_all, orders_all, markets_all = [], [], []
    for w in wallets:
        wal = w["wallet"].lower()
        if a.all_markets_day:
            s = int(datetime.fromisoformat(a.all_markets_day).replace(tzinfo=timezone.utc).timestamp())
            act, trunc = data_rows(client, "/v2/activity", {"user": wal, "type": "TRADE", "start": s,
                                                             "end": s + 86400, "sort_direction": "DESC"},
                                   a.max_pages, "data_activity")
            cids = list(dict.fromkeys(r["condition_id"] for r in act))
        else:
            cids = pick_markets(w, roles, a.markets_per_wallet, a.seed)
        for cid in cids:
            m = gamma_market(client, cid)
            act, trunc = data_rows(client, "/v2/activity", {"user": wal, "type": "TRADE", "condition": cid,
                                                             "sort_direction": "DESC"}, a.max_pages, "data_activity")
            act = [r for r in act if str(r.get("type", "TRADE")).upper() == "TRADE"]
            ts_of = {}
            for r in act:
                ts_of.setdefault(str(r["transaction_hash"]).lower(), int(r["timestamp"]))
            txs = sorted(ts_of)
            def one(h):
                try:
                    return cr.wallet_fills(h, wal)
                except Exception as exc:  # noqa: BLE001 - one receipt must not stop the run
                    print(f"  receipt failed {h[:12]}: {type(exc).__name__}: {str(exc)[:100]}", flush=True)
                    return []
            with ThreadPoolExecutor(max_workers=a.workers) as ex:
                per_tx = list(ex.map(one, txs))
            toks = set(m.get("tokens") or [])
            rows = []
            for h, fl in zip(txs, per_tx):
                for f in fl:
                    if toks and f["token_id"] not in toks:
                        continue
                    f = dict(f)
                    f["counterparties"] = ",".join(f["counterparties"])
                    f["cp_amounts_json"] = json.dumps(f.pop("counterparty_amounts"))
                    rows.append({**f, "wallet": wal, "name": w["name"], "code": w["code"], "condition_id": cid,
                                 "ts": ts_of[h]})
            fd = pd.DataFrame(rows)
            mk = {"wallet": wal, "name": w["name"], "code": w["code"], "condition_id": cid,
                  "question": m.get("question"), "start": m.get("start"), "end": m.get("end"),
                  "api_fills": len(act), "api_truncated": trunc, "chain_fills": len(fd)}
            if not fd.empty:
                fd["outcome"] = [(m.get("outcomes") or ["?", "?"])[(m.get("tokens") or []).index(t)]
                                 if t in (m.get("tokens") or []) else "?" for t in fd["token_id"]]
                fd["won"] = fd["token_id"] == m.get("winner_token")
                fd["secs_from_start"] = fd["ts"] - m.get("start", np.nan)
                fd["secs_to_end"] = m.get("end", np.nan) - fd["ts"]
                fills_all.append(fd)
                buys = fd[fd["side"] == "BUY"]
                for o, x in buys.groupby("outcome"):
                    mk[f"first_buy_secs_from_start_{o}"] = float(x["secs_from_start"].min())
                    mk[f"maker_share_buy_{o}"] = float(x.loc[x["role"] == "maker", "shares"].sum() / x["shares"].sum())
                    mk[f"avg_buy_{o}"] = float(x["usdc"].sum() / x["shares"].sum())
                outs = sorted(buys["outcome"].unique())
                if len(outs) == 2:
                    mk["pair_cost"] = mk[f"avg_buy_{outs[0]}"] + mk[f"avg_buy_{outs[1]}"]
                od = (fd.groupby("order_hash")
                      .agg(side=("side", "first"), outcome=("outcome", "first"), role=("role", "first"),
                           roles=("role", lambda s: ",".join(sorted(set(s)))), fills=("shares", "size"),
                           shares=("shares", "sum"), usdc=("usdc", "sum"), fee_usdc=("fee_usdc", "sum"),
                           first_ts=("ts", "min"), last_ts=("ts", "max"), won=("won", "first"),
                           counterparties=("counterparties", lambda s: len(set(",".join(s).split(","))))))
                od["price"] = od["usdc"] / od["shares"]
                od["life_secs"] = od["last_ts"] - od["first_ts"]
                od["first_secs_from_start"] = od["first_ts"] - m.get("start", np.nan)
                od["first_secs_to_end"] = m.get("end", np.nan) - od["first_ts"]
                od = od.reset_index().assign(wallet=wal, name=w["name"], code=w["code"], condition_id=cid)
                orders_all.append(od)
            markets_all.append(mk)
            print(f"{w['name'] or wal[:10]:<16} {str(m.get('question'))[:58]:<58} api={len(act)} chain={len(fd)}"
                  f"{' TRUNCATED' if trunc else ''}", flush=True)
    fills = pd.concat(fills_all, ignore_index=True) if fills_all else pd.DataFrame()
    orders = pd.concat(orders_all, ignore_index=True) if orders_all else pd.DataFrame()
    markets = pd.DataFrame(markets_all)
    fills.to_parquet(out / "fills.parquet", index=False)
    orders.to_parquet(out / "orders.parquet", index=False)
    markets.to_csv(out / "markets.csv", index=False)

    # counterparties of each wallet: a maker fill has one (the taker order's maker, the fill's own amounts); a taker
    # fill is split over the maker orders it filled, each in that maker order's own amounts
    rows_cp = []
    for r in fills.itertuples():
        for x in json.loads(r.cp_amounts_json):
            rows_cp.append({"wallet": r.wallet, "name": r.name, "role": r.role, "cp": x["cp"],
                            "shares": x["shares"] or 0.0, "usdc": x["usdc"] or 0.0})
    cpd = pd.DataFrame(rows_cp)
    cps = (cpd.groupby(["wallet", "name", "role", "cp"], dropna=False)
           .agg(fills=("shares", "size"), shares=("shares", "sum"), usdc=("usdc", "sum"))
           .reset_index().sort_values(["wallet", "usdc"], ascending=[True, False]))
    cps.to_csv(out / "counterparties.csv", index=False)

    # per-wallet summary
    rows = []
    for (wal, name, code), f in fills.groupby(["wallet", "name", "code"]):
        o = orders[orders["wallet"] == wal]
        b = f[(f["side"] == "BUY") & f["secs_from_start"].notna() & f["secs_to_end"].notna()]   # rounds with both
        bands = {"before_start": b["secs_from_start"] < 0, "first_10s": b["secs_from_start"].between(0, 10),
                 "10s_to_end-60s": (b["secs_from_start"] > 10) & (b["secs_to_end"] > 60),
                 "last_60s": b["secs_to_end"].between(0, 60, inclusive="right"), "after_end": b["secs_to_end"] <= 0}
        r = {"wallet": wal, "name": name, "code": code, "markets": f["condition_id"].nunique(), "fills": len(f),
             "orders": len(o), "maker_share_shares": float(f.loc[f["role"] == "maker", "shares"].sum() / f["shares"].sum()),
             "maker_orders": int((o["role"] == "maker").sum()), "taker_orders": int((o["role"] == "taker").sum()),
             "median_fills_per_maker_order": float(o.loc[o["role"] == "maker", "fills"].median()),
             "median_life_secs_maker_order": float(o.loc[o["role"] == "maker", "life_secs"].median()),
             "share_maker_prices_on_cent": float(np.isclose((o.loc[o["role"] == "maker", "price"] * 100) % 1, 0,
                                                            atol=1e-6).mean()) if (o["role"] == "maker").any() else np.nan,
             "fee_usdc": float(f["fee_usdc"].fillna(0).sum()), "usdc": float(f["usdc"].sum()),
             "fee_net_usd": float(f["fee_net_usd"].fillna(0).sum()) if "fee_net_usd" in f else np.nan,
             "timed_markets": int(f.loc[f["secs_from_start"].notna() & f["secs_to_end"].notna(), "condition_id"].nunique()),
             "buy_usdc_timed": float(b["usdc"].sum())}
        for k, m_ in bands.items():
            x = b[m_.fillna(False)]
            r[f"buy_usdc_{k}"] = float(x["usdc"].sum())
            r[f"buy_maker_share_{k}"] = float(x.loc[x["role"] == "maker", "shares"].sum() / x["shares"].sum()) \
                if len(x) else np.nan
        top = cps[(cps["wallet"] == wal)].groupby("cp")["usdc"].sum().sort_values(ascending=False)
        r["top_counterparty"] = top.index[0] if len(top) else None
        r["top_counterparty_usdc_share"] = float(top.iloc[0] / top.sum()) if len(top) else np.nan
        r["counterparties"] = int(len(top))
        rows.append(r)
    pd.DataFrame(rows).to_csv(out / "summary.csv", index=False)
    print(f"written {out}/fills.parquet ({len(fills):,}), orders.parquet ({len(orders):,}), markets.csv, "
          f"counterparties.csv, summary.csv", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
