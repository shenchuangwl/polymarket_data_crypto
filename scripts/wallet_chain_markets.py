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

Writes --out/<wallet>_conditions.csv and --out/summary.csv; caches activity and positions under --out/cache/.

    .venv/bin/python scripts/wallet_chain_markets.py --wallets elPolloLoco x6916Cc00AA1c3e75ECf4081DF7c ...
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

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


def classify_conditions(m: pd.DataFrame, act: pd.DataFrame, pos: pd.DataFrame) -> pd.Series:
    """Why a condition's ledger and official figures part.
    missing_in_official: the wallet traded it (activity rows) but no position row has any bought shares (not in an
    event with conversions, where tokens can arrive without being bought);
    share_mismatch: a market without splits or merges, in an event without conversions, where some token's official
    total_size differs
    from the shares the activity rows bought (by more than 1 share and 0.5%);
    other: the rest (including conversions moving PnL between the markets of one event)."""
    p = pos.copy()
    p["_open"] = p["q_status"].ne("CLOSED")
    p = p.sort_values("_open", ascending=False).drop_duplicates("token_id", keep="first")
    p["total_size"] = pd.to_numeric(p["total_size"], errors="coerce").fillna(0.0)
    bought_off = p.groupby("condition_id")["total_size"].sum()
    types = act.groupby("condition_id")["type"].agg(lambda x: set(x))
    # a conversion is recorded on one market but moves tokens of the other markets of its event: exclude the event
    ev = pd.concat([p.set_index("condition_id")["event_slug"],
                    act.dropna(subset=["condition_id"]).set_index("condition_id")["event_slug"]]).dropna()
    ev = ev[~ev.index.duplicated()]
    conv_events = set(ev.reindex(act.loc[act["type"] == "CONVERSION", "condition_id"].dropna().unique()).dropna())
    clean = {c for c, ts in types.items() if not ({"SPLIT", "MERGE", "CONVERSION"} & ts)
             and ev.get(c) not in conv_events}
    buys = act[(act["type"] == "TRADE") & (act["side"] == "BUY")].groupby(["condition_id", "outcome"])["size"].sum()
    p["act_buy"] = [float(buys.get((c, o), 0.0)) for c, o in zip(p["condition_id"], p["outcome"])]
    gap = (p["total_size"] - p["act_buy"]).abs()
    bad = set(p.loc[p["condition_id"].isin(clean) & (gap > 1) & (gap > 0.005 * p["act_buy"].clip(lower=1)),
                    "condition_id"])
    traded = m["in_activity"] & (m["rows"] > 0)
    in_conv_event = m["condition_id"].map(lambda c: ev.get(c) in conv_events)   # tokens may come from a conversion
    missing = traded & ~in_conv_event & (m["condition_id"].map(bought_off).fillna(0.0) <= 0)
    return pd.Series(np.where(missing, "missing_in_official",
                              np.where(m["condition_id"].isin(bad), "share_mismatch", "other")), index=m.index)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallets", nargs="+", required=True)
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--cash", default=str(OUT / "settlement" / "cash_pnl.csv"))
    ap.add_argument("--out", default=str(OUT / "markets"))
    ap.add_argument("--activity-pages", type=int, default=700)
    a = ap.parse_args()
    _ctx, client, _cr = reader(4.0)
    out = Path(a.out)
    (out / "cache").mkdir(parents=True, exist_ok=True)
    allw = load_wallets(a.wallets_csv)
    by_name = {w["name"]: w["wallet"].lower() for w in allw if w["name"]}
    names = {w["wallet"].lower(): (w["name"] or w["wallet"][:10]) for w in allw}
    cash = pd.read_csv(a.cash).set_index("wallet") if Path(a.cash).exists() else pd.DataFrame()
    summ = []
    for w in [by_name.get(x, x).lower() for x in a.wallets]:
        ap_ = out / "cache" / f"{w}_activity.parquet"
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
        pp = out / "cache" / f"{w}_positions.parquet"
        if pp.exists():
            pos = pd.read_parquet(pp)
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
                               source="data", endpoint="/v2/user-stats").payload
        atp = ((stats or {}).get("data") or {}).get("all_time_pnl") or {}
        led = ledger_by_condition(act)
        off = positions_by_condition(pos)
        m = led.join(off, how="outer")
        for c in ("ledger_cf", "rows", "conversions", "buy_usdc", "off_realized", "off_unrealized", "held"):
            m[c] = m[c].fillna(0.0)
        m["ledger"] = m["ledger_cf"] + m["held"]
        m["official"] = m["off_realized"] + m["off_unrealized"]
        m["diff"] = m["ledger"] - m["official"]
        m["in_activity"] = m["rows"] > 0
        m["in_positions"] = m.index.isin(off.index)
        m = m.reset_index().rename(columns={"index": "condition_id"}).sort_values("diff")
        m["cause"] = classify_conditions(m, act, pos)
        m.to_csv(out / f"{w}_conditions.csv", index=False)
        inc = float(act.loc[act["type"].isin(INCOME), "usdc_size"].sum())
        row = {"wallet": w, "name": names.get(w, w[:10]), "activity_rows": len(act), "activity_truncated": act_trunc,
               "conditions": len(m), "only_in_activity": int((~m["in_positions"]).sum()),
               "only_in_positions": int((~m["in_activity"]).sum()),
               "ledger": float(m["ledger"].sum()), "activity_income": inc,
               "ledger_plus_income": float(m["ledger"].sum()) + inc,
               "positions_official": float(m["official"].sum()),
               "user_stats_position_pnl": atp.get("position_pnl"), "user_stats_economic_pnl": atp.get("economic_pnl"),
               "user_stats_wallet_income": atp.get("wallet_income"),
               "diff_sum": float(m["diff"].sum()), "diff_abs_sum": float(m["diff"].abs().sum()),
               "diff_conversion_conditions": float(m.loc[m["conversions"] > 0, "diff"].sum()),
               "diff_only_in_activity": float(m.loc[~m["in_positions"], "diff"].sum()),
               "diff_only_in_positions": float(m.loc[~m["in_activity"], "diff"].sum()),
               "diff_top10_abs": float(m.reindex(m["diff"].abs().sort_values(ascending=False).index)["diff"].head(10).sum()),
               "positions_minus_user_stats": float(m["official"].sum()) - float(atp.get("position_pnl") or 0)}
        for k in ("missing_in_official", "share_mismatch", "other"):
            row[f"diff_{k}"] = float(m.loc[m["cause"] == k, "diff"].sum())
            row[f"conditions_{k}"] = int((m["cause"] == k).sum())
        if w in cash.index:
            row["chain_cash_official_basis"] = float(cash.loc[w].get("cash_pnl_official_basis", cash.loc[w]["cash_pnl"]))
            row["chain_minus_ledger"] = row["chain_cash_official_basis"] - row["ledger_plus_income"]
        summ.append(row)
        print({k: (round(v) if isinstance(v, float) else v) for k, v in row.items()}, flush=True)
    s = pd.DataFrame(summ)
    prev = out / "summary.csv"
    if prev.exists():
        old = pd.read_csv(prev)
        s = pd.concat([old[~old["wallet"].isin(s["wallet"])], s], ignore_index=True)
    s.to_csv(prev, index=False)
    print(f"written {out}/summary.csv and <wallet>_conditions.csv", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
