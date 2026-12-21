"""Wallet research, on-chain check 7: where a wallet's cash-flow PnL and the official PnL part, market by market
(read-only; public Data API only).

For each wallet:
  - ledger per condition = signed USDC of its Data API activity rows (TRADE buy -, sell +; SPLIT -; MERGE +;
    REDEEM +; CONVERSION +) + the current value of what it still holds (/v2/positions OPEN / REDEEMABLE /
    MERGEABLE, one row per token);
  - official per condition = realized_pnl + unrealized_pnl of its /v2/positions rows (every status, one row per
    token, an open row preferred over a closed one);
  - diff = ledger - official, summed per condition and per event.
Totals are compared with /v2/user-stats (position_pnl, economic_pnl) and with cash_pnl.csv, so it is visible
whether a gap is in the activity ledger itself (ledger vs chain cash) or in how the official numbers value markets
(ledger vs positions), and whether the positions add up to user-stats.

The activity rows themselves are checked against the chain transaction by transaction (funding/transfers cache,
brought up to date by wallet_chain_settlement.py --refresh): a transaction with collateral flows between the wallet
and an exchange (or a P2P fill) but no activity row is read from its receipt, and when it holds an OrderFilled of the
wallet it is an activity gap (missing_trades); for transactions in both, chain net minus activity net is the amount
difference (e.g. fees not deducted in the activity amount). Both are added to the ledger of the market they belong
to before the ledger is compared with the official numbers, so the per-market difference is chain-based.

Writes --out/<wallet>_conditions.csv, --out/<wallet>_activity_gaps.csv and --out/summary.csv; caches activity,
positions and user-stats (read together) under --out/cache/ (--fresh rereads them).

    .venv/bin/python scripts/wallet_chain_markets.py --wallets elPolloLoco x6916Cc00AA1c3e75ECf4081DF7c ...
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from pmresearch.chain_receipts import collateral_addresses, infra_addresses
from wallet_chain_common import DATA, OUT, data_rows, load_wallets, reader

FLOW = ("TRADE", "SPLIT", "MERGE", "REDEEM", "CONVERSION")
INCOME = ("REWARD", "MAKER_REBATE", "TAKER_REBATE", "YIELD", "REFERRAL_REWARD")


def ledger_by_condition(act: pd.DataFrame) -> pd.DataFrame:
    """Signed USDC per condition from activity rows (columns type, side, usdc_size, condition_id)."""
    x = act[act["type"].isin(FLOW)].copy()
    sign = {"SPLIT": -1.0, "MERGE": 1.0, "REDEEM": 1.0, "CONVERSION": 1.0}
    x["cf"] = np.where(x["type"] == "TRADE", np.where(x["side"] == "BUY", -x["usdc_size"], x["usdc_size"]),
                       x["type"].map(sign).fillna(0.0) * x["usdc_size"])
    g = x.groupby("condition_id").agg(ledger_cf=("cf", "sum"), rows=("cf", "size"),
                                      conversions=("type", lambda s: int((s == "CONVERSION").sum())),
                                      buy_usdc=("cf", lambda s: float(-s[s < 0].sum())))
    return g


def positions_by_condition(pos: pd.DataFrame) -> pd.DataFrame:
    """Official realized + unrealized and held value per condition; one row per token (open rows first)."""
    p = pos.copy()
    p["_open"] = p["q_status"].ne("CLOSED")
    p = p.sort_values("_open", ascending=False).drop_duplicates("token_id", keep="first")
    for c in ("realized_pnl", "unrealized_pnl", "current_value"):
        p[c] = pd.to_numeric(p[c], errors="coerce").fillna(0.0)
    p["held"] = np.where(p["_open"], p["current_value"], 0.0)
    p["unreal_open"] = np.where(p["_open"], p["unrealized_pnl"], 0.0)
    return p.groupby("condition_id").agg(off_realized=("realized_pnl", "sum"), off_unrealized=("unreal_open", "sum"),
                                         held=("held", "sum"), negrisk=("negative_risk", "max"),
                                         title=("title", "first"), event_slug=("event_slug", "first"),
                                         end_date=("end_date", "first"))


def classify_conditions(m: pd.DataFrame, act: pd.DataFrame, pos: pd.DataFrame, min_diff: float = 50.0) -> pd.Series:
    """Why a condition's ledger and official figures part (m needs condition_id, rows, in_activity, in_positions,
    diff). Markets in an event with a conversion are always 'other': a conversion is recorded on one market but moves
    tokens of the other markets of its event, and tokens can arrive there without being bought.
    no_official_rows: traded (activity rows), no /v2/positions row at all;
    official_zero_shares: traded, position rows exist but none has bought shares (total_size 0), e.g. tokens that
    only arrived by plain transfer;
    share_mismatch: no split, merge or conversion, some token's official total_size differs from the shares bought in
    the activity rows (by more than 1 share and 0.5%) and the market's |diff| is at least min_diff;
    other: the rest."""
    p = pos.copy()
    p["_open"] = p["q_status"].ne("CLOSED")
    p = p.sort_values("_open", ascending=False).drop_duplicates("token_id", keep="first")
    p["total_size"] = pd.to_numeric(p["total_size"], errors="coerce").fillna(0.0)
    bought_off = p.groupby("condition_id")["total_size"].sum()
    types = act.groupby("condition_id")["type"].agg(lambda x: set(x))
    ev = pd.concat([p.set_index("condition_id")["event_slug"],
                    act.dropna(subset=["condition_id"]).set_index("condition_id")["event_slug"]]).dropna()
    ev = ev[~ev.index.duplicated()]
    conv_events = set(ev.reindex(act.loc[act["type"] == "CONVERSION", "condition_id"].dropna().unique()).dropna())
    clean = {c for c, ts in types.items() if not ({"SPLIT", "MERGE", "CONVERSION"} & ts)
             and ev.get(c) not in conv_events}
    buys = act[(act["type"] == "TRADE") & (act["side"] == "BUY")].groupby(["condition_id", "outcome"])["size"].sum()
    p["act_buy"] = [float(buys.get((c, o), 0.0)) for c, o in zip(p["condition_id"], p["outcome"])]
    gap = (p["total_size"] - p["act_buy"]).abs()
    size_off = set(p.loc[p["condition_id"].isin(clean) & (gap > 1) & (gap > 0.005 * p["act_buy"].clip(lower=1)),
                         "condition_id"])
    traded = m["in_activity"] & (m["rows"] > 0)
    in_conv_event = m["condition_id"].map(lambda c: ev.get(c) in conv_events).astype(bool)
    no_rows = traded & ~in_conv_event & ~m["in_positions"]
    zero = traded & ~in_conv_event & m["in_positions"] & (m["condition_id"].map(bought_off).fillna(0.0) <= 0)
    mism = m["condition_id"].isin(size_off) & (m["diff"].abs() >= min_diff)
    return pd.Series(np.select([no_rows, zero, mism], ["no_official_rows", "official_zero_shares", "share_mismatch"],
                               "other"), index=m.index)


def activity_vs_chain(cr, wallet: str, t: pd.DataFrame, act: pd.DataFrame, trade_cps: set[str],
                      known_class: dict[str, str], token_cond: dict[str, str]) -> pd.DataFrame:
    """Per transaction: chain net collateral of the wallet vs the signed USDC of its activity rows.
    Returns rows for (a) transactions in both where the two differ (kind 'amount') and (b) transactions with flows to
    an exchange or a P2P fill but no activity row whose receipt holds an OrderFilled of the wallet (kind
    'missing_trade'), with the condition they belong to."""
    sign = {"SPLIT": -1.0, "MERGE": 1.0, "REDEEM": 1.0, "CONVERSION": 1.0}
    a = act.copy()
    a["signed"] = np.where(a["type"] == "TRADE", np.where(a["side"] == "BUY", -a["usdc_size"], a["usdc_size"]),
                           a["type"].map(sign).fillna(1.0) * a["usdc_size"])     # income rows count as inflows
    a["tx"] = a["transaction_hash"].astype(str).str.lower()
    at = a.groupby("tx").agg(act_net=("signed", "sum"), condition_id=("condition_id", "first"),
                             conds=("condition_id", "nunique"))
    tt = t.assign(signed=np.where(t["direction"] == "in", t["value"], -t["value"]))
    ct = tt.groupby("tx_hash").agg(chain_net=("signed", "sum"), cps=("cp", lambda x: set(x)))
    both = ct.join(at, how="inner")
    rows = []
    d = both[(both["chain_net"] - both["act_net"]).abs() > 0.005]
    for h, r in d.iterrows():
        rows.append({"tx_hash": h, "kind": "amount", "usd": float(r["chain_net"] - r["act_net"]),
                     "condition_id": r["condition_id"] if r["conds"] == 1 else None})
    only = ct[~ct.index.isin(at.index)]
    cand = [h for h, r in only.iterrows() if (r["cps"] & trade_cps) or known_class.get(h) == "trade"]
    for h in cand:
        fills = cr.wallet_fills(h, wallet)
        if not fills:
            continue
        conds = {token_cond.get(str(f.get("token_id"))) for f in fills}
        rows.append({"tx_hash": h, "kind": "missing_trade", "usd": float(only.loc[h, "chain_net"]),
                     "condition_id": next(iter(conds)) if len(conds) == 1 else None})
    return pd.DataFrame(rows, columns=["tx_hash", "kind", "usd", "condition_id"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallets", nargs="+", required=True)
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--cash", default=str(OUT / "settlement" / "cash_pnl.csv"))
    ap.add_argument("--out", default=str(OUT / "markets"))
    ap.add_argument("--activity-pages", type=int, default=700)
    ap.add_argument("--funding", default=str(OUT / "funding"))
    ap.add_argument("--fresh", action="store_true", help="reread activity, positions and user-stats")
    ap.add_argument("--min-diff", type=float, default=50.0)
    a = ap.parse_args()
    ctx, client, cr = reader(6.0)
    cfg = ctx.cfg
    infra = infra_addresses(cfg)
    coll = [c.lower() for c in collateral_addresses(cfg)]
    trade_cps = {ad for ad, k in infra.items() if "exchange" in k or "fee_module" in k}
    fund = Path(a.funding)
    txc_p = fund / "tx_class.csv"
    known_class = dict(pd.read_csv(txc_p)[["tx_hash", "tx_class"]].values) if txc_p.exists() else {}
    out = Path(a.out)
    (out / "cache").mkdir(parents=True, exist_ok=True)
    allw = load_wallets(a.wallets_csv)
    by_name = {w["name"]: w["wallet"].lower() for w in allw if w["name"]}
    names = {w["wallet"].lower(): (w["name"] or w["wallet"][:10]) for w in allw}
    cash = pd.read_csv(a.cash).set_index("wallet") if Path(a.cash).exists() else pd.DataFrame()
    summ = []
    for w in [by_name.get(x, x).lower() for x in a.wallets]:
        ap_ = out / "cache" / f"{w}_activity.parquet"
        pp = out / "cache" / f"{w}_positions.parquet"
        sp = out / "cache" / f"{w}_user_stats.json"
        if a.fresh:
            for f in (ap_, pp, sp):
                f.unlink(missing_ok=True)
        if ap_.exists():
            act = pd.read_parquet(ap_)
            act_trunc = False
        else:
            rows, act_trunc = data_rows(client, "/v2/activity", {"user": w, "sort_direction": "DESC"},
                                        a.activity_pages, "data_activity")
            act = pd.DataFrame(rows)
            keep = [c for c in ("type", "side", "usdc_size", "size", "price", "condition_id", "token_id", "outcome_index", "timestamp",
                                "transaction_hash", "outcome", "title", "event_slug") if c in act]
            act = act[keep].copy()
            for c in ("usdc_size", "size", "price"):
                if c in act:
                    act[c] = pd.to_numeric(act[c], errors="coerce").fillna(0.0)
            act.to_parquet(ap_, index=False)
        if pp.exists() and sp.exists():
            pos = pd.read_parquet(pp)
            atp = json.loads(sp.read_text())
        else:
            prs = []
            for st in ("OPEN", "REDEEMABLE", "MERGEABLE", "CLOSED"):
                got, _ = data_rows(client, "/v2/positions", {"user": w, "status": st}, 400, "data_positions")
                prs += [dict({k: v for k, v in r.items() if k != "metadata"}, q_status=st) for r in got]
            pos = pd.DataFrame(prs)
            for c in ("negative_risk", "redeemable", "mergeable", "archived"):
                if c in pos:
                    pos[c] = pos[c].astype(bool)
            pos.to_parquet(pp, index=False)
            stats = client.request("GET", DATA + "/v2/user-stats", params={"user": w}, rate_group="data_general",
                                   source="data", endpoint="/v2/user-stats").payload      # read with the positions
            atp = ((stats or {}).get("data") or {}).get("all_time_pnl") or {}
            sp.write_text(json.dumps(atp))
        # activity vs chain, transaction by transaction
        tf = [pd.read_parquet(fund / "transfers" / f"{w}_{d}.parquet") for d in ("in", "out")
              if (fund / "transfers" / f"{w}_{d}.parquet").exists()]
        gaps = pd.DataFrame(columns=["tx_hash", "kind", "usd", "condition_id"])
        if tf:
            t = pd.concat(tf, ignore_index=True)
            t = t[(t["category"] == "erc20") & t["contract"].isin(coll)]
            t = t.assign(cp=np.where(t["direction"] == "in", t["from"], t["to"]))
            token_cond = dict(zip(pos["token_id"].astype(str), pos["condition_id"])) if len(pos) else {}
            gaps = activity_vs_chain(cr, w, t, act, trade_cps, known_class, token_cond)
        gaps.to_csv(out / f"{w}_activity_gaps.csv", index=False)
        led = ledger_by_condition(act)
        off = positions_by_condition(pos)
        m = led.join(off, how="outer")
        for c in ("ledger_cf", "rows", "conversions", "buy_usdc", "off_realized", "off_unrealized", "held"):
            m[c] = m[c].fillna(0.0)
        adj = gaps.dropna(subset=["condition_id"]).groupby("condition_id")["usd"].sum()
        m["activity_gap"] = m.index.map(adj).fillna(0.0)
        m["ledger_activity"] = m["ledger_cf"] + m["held"]
        m["ledger"] = m["ledger_activity"] + m["activity_gap"]          # chain-based ledger of the market
        m["official"] = m["off_realized"] + m["off_unrealized"]
        m["diff"] = m["ledger"] - m["official"]
        m["in_activity"] = m["rows"] > 0
        m["in_positions"] = m.index.isin(off.index)
        m = m.reset_index().rename(columns={"index": "condition_id"}).sort_values("diff")
        tmap = act.dropna(subset=["condition_id"]).drop_duplicates("condition_id").set_index("condition_id")["title"]
        m["title"] = m["title"].fillna(m["condition_id"].map(tmap)) if "title" in m else m["condition_id"].map(tmap)
        m["cause"] = classify_conditions(m, act, pos, a.min_diff)
        m.to_csv(out / f"{w}_conditions.csv", index=False)
        inc = float(act.loc[act["type"].isin(INCOME), "usdc_size"].sum())
        row = {"wallet": w, "name": names.get(w, w[:10]), "activity_rows": len(act), "activity_truncated": act_trunc,
               "conditions": len(m), "only_in_activity": int((~m["in_positions"]).sum()),
               "only_in_positions": int((~m["in_activity"]).sum()),
               "ledger": float(m["ledger"].sum()), "activity_income": inc,
               "ledger_plus_income": float(m["ledger"].sum()) + inc,
               "activity_missing_trades": int((gaps["kind"] == "missing_trade").sum()),
               "activity_missing_trades_usd": float(gaps.loc[gaps["kind"] == "missing_trade", "usd"].sum()),
               "activity_amount_diff_usd": float(gaps.loc[gaps["kind"] == "amount", "usd"].sum()),
               "activity_gap_unassigned_usd": float(gaps.loc[gaps["condition_id"].isna(), "usd"].sum()),
               "user_stats_source_block": atp.get("source_block"),
               "positions_official": float(m["official"].sum()),
               "user_stats_position_pnl": atp.get("position_pnl"), "user_stats_economic_pnl": atp.get("economic_pnl"),
               "user_stats_wallet_income": atp.get("wallet_income"),
               "diff_sum": float(m["diff"].sum()), "diff_abs_sum": float(m["diff"].abs().sum()),
               "diff_conversion_conditions": float(m.loc[m["conversions"] > 0, "diff"].sum()),
               "diff_only_in_activity": float(m.loc[~m["in_positions"], "diff"].sum()),
               "diff_only_in_positions": float(m.loc[~m["in_activity"], "diff"].sum()),
               "diff_top10_abs": float(m.reindex(m["diff"].abs().sort_values(ascending=False).index)["diff"].head(10).sum()),
               "positions_minus_user_stats": float(m["official"].sum()) - float(atp.get("position_pnl") or 0)}
        for k in ("no_official_rows", "official_zero_shares", "share_mismatch", "other"):
            row[f"diff_{k}"] = float(m.loc[m["cause"] == k, "diff"].sum())
            row[f"conditions_{k}"] = int((m["cause"] == k).sum())
        if w in cash.index:
            row["chain_cash_official_basis"] = float(cash.loc[w].get("cash_pnl_official_basis", cash.loc[w]["cash_pnl"]))
            row["chain_minus_ledger"] = row["chain_cash_official_basis"] - row["ledger_plus_income"]
            row["chain_cash_official_economic_pnl"] = float(cash.loc[w].get("official_economic_pnl"))
            row["chain_transfers_last_block"] = cash.loc[w].get("transfers_last_block")
        summ.append(row)
        print({k: (round(v) if isinstance(v, float) else v) for k, v in row.items()}, flush=True)
    s = pd.DataFrame(summ)
    prev = out / "summary.csv"
    if prev.exists():
        old = pd.read_csv(prev).reindex(columns=s.columns)      # drop columns of older versions of this script
        s = pd.concat([old[~old["wallet"].isin(s["wallet"])], s], ignore_index=True)
    s.to_csv(prev, index=False)
    print(f"written {out}/summary.csv and <wallet>_conditions.csv", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
