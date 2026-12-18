"""Stage D: strategy profiles of wallets, from their full stored history.

For each wallet, every market it traded is summarised from its fills (/v2/activity TRADE rows), its splits/merges/
redeems and the PnL ledger (the same ledger the reconciliation checks against the API), and put in one strategy
bucket. Wallet profiles then say which buckets carry the volume and which carry the PnL.

What is measured and what is inferred:
- measured: fills, prices, sizes, times, market metadata, per-market PnL as the ledger counts it (realized FIFO minus
  fees, plus value - cost of what is still held: 1/0 for resolved markets, the last positions mark otherwise), so the
  per-market PnL of a wallet adds up to its reconciled ledger total less income; `pnl_cash` is the plain cash flow
  (it differs where the feed does not list how shares were acquired, e.g. maker bots minting complete sets);
- inferred, and labelled so: maker/taker (a fill that is also in the taker-only /v2/trades feed is a taker fill, the
  rest are taken as maker fills: /v2/trades returns taker fills unless asked otherwise), and the bucket of a market
  (rules below). Orders that were placed and cancelled are not visible in public data at all.

Buckets (per wallet and market, first match wins):
  split_sell   complete sets came in by SPLIT (listed or inferred) and shares were sold: market making from inventory
  pair         both outcomes bought and the smaller side is >= `pair_min_share` of the larger: a pair position whose
               cost per set is avg price A + avg price B (< 1 locks a profit at resolution, before fees)
  late_fav     one side, buy VWAP >= `fav_price`, bought in the last `late_share` of the market's window
  favorite     one side, buy VWAP >= `fav_price`, earlier
  longshot     one side, buy VWAP <= `longshot_price`
  directional  one side, otherwise
  sell_only    no buys (shares came from elsewhere: splits not listed and not inferable, transfers)

Also measured per market: which outcome was bought first, its VWAP before the other outcome's first buy and the gap
to it (leg sequencing of pairs), seconds from the window start to the first buy (up/down rounds: end - cadence; other
markets: Gamma start date), share of acquired shares sold before resolution, and whether the side bought won.
`calibration` pools BUY fills of one-sided markets: price paid against how often that outcome won, by price band and
time to the end (edge per share, before and after the implied fee).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

BUCKETS = ["split_sell", "pair", "late_fav", "favorite", "longshot", "directional", "sell_only"]
DEFAULTS = {"pair_min_share": 0.5, "fav_price": 0.80, "longshot_price": 0.20, "late_share": 0.25,
            "late_secs_unknown": 600}
PRICE_BANDS = [0.0, 0.10, 0.30, 0.70, 0.90, 1.0001]
PRICE_LABELS = ["<0.10", "0.10-0.30", "0.30-0.70", "0.70-0.90", ">=0.90"]
CAL_PRICE_BANDS = [0.0, 0.05, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.85, 0.90, 0.95, 0.97, 0.99, 1.0001]
CAL_SECS_BANDS = [-np.inf, 60, 300, 900, 3600, 6 * 3600, 24 * 3600, np.inf]
CAL_SECS_LABELS = ["<=1m", "1-5m", "5-15m", "15-60m", "1-6h", "6-24h", ">24h"]
ONE_SIDED = ["late_fav", "favorite", "longshot", "directional"]


def _flag(v) -> bool | None:
    return None if v is None or (not isinstance(v, (bool, np.bool_)) and pd.isna(v)) else bool(v)


def market_type(row) -> str:
    crypto = _flag(row.get("is_crypto"))
    if crypto is None:
        return "unknown"
    if not crypto:
        return "non_crypto"
    if _flag(row.get("is_updown")):
        return f"updown_{row.get('cadence') or '?'}"
    return "crypto_other"           # price targets ("above / dip to / reach"), weekly, monthly ...


def per_market(fills: pd.DataFrame, ledger: pd.DataFrame, open_pos: pd.DataFrame, markets: pd.DataFrame,
               params: dict | None = None) -> pd.DataFrame:
    """One row per market the wallet traded: fills, pair cost, timing, exits, PnL and the strategy bucket.

    fills: activity TRADE rows of one wallet (side, size, price, usdc_size, ts_unix, condition_id, outcome_index,
           taker: bool|None); ledger / open_pos: LedgerResult.ledger / .open_positions of the same wallet;
    markets: condition_id, is_crypto, is_updown, cadence, cadence_minutes, end_date / start_date (naive UTC),
             question, crypto_asset, fee_rate, winning_outcome_index (missing columns are treated as unknown)."""
    p = {**DEFAULTS, **(params or {})}
    if fills is None or fills.empty:
        return pd.DataFrame()
    f = fills.copy()
    f["side"] = f["side"].astype(str).str.upper()
    f["oi"] = pd.to_numeric(f["outcome_index"], errors="coerce")
    mk = markets.drop_duplicates("condition_id").set_index("condition_id") if markets is not None else pd.DataFrame()
    rows = []
    led = ledger if ledger is not None else pd.DataFrame()
    lg = {c: g for c, g in led.groupby("condition_id")} if not led.empty else {}
    op = open_pos if open_pos is not None else pd.DataFrame()
    if not op.empty:
        known = op["value"].notna()
        adj = (op["value"].where(known, 0.0) - op.get("fifo_cost", 0.0) * known).groupby(op["condition_id"]).sum()
        held = op.groupby("condition_id")["value"].apply(lambda v: float(np.nansum(v)))
    else:
        adj = held = pd.Series(dtype=float)
    for cid, g in f.groupby("condition_id", sort=False):
        m = mk.loc[cid] if cid in mk.index else pd.Series(dtype=object)
        b, s = g[g["side"] == "BUY"], g[g["side"] == "SELL"]
        q = {o: float(b.loc[b["oi"] == o, "size"].sum()) for o in (0, 1)}
        c = {o: float((b.loc[b["oi"] == o, "size"] * b.loc[b["oi"] == o, "price"]).sum()) for o in (0, 1)}
        big, small = max(q.values()), min(q.values())
        vwap = {o: (c[o] / q[o] if q[o] > 0 else np.nan) for o in (0, 1)}
        lm = lg.get(cid, pd.DataFrame())
        kinds = lm["kind"] if not lm.empty else pd.Series(dtype=str)
        split_qty = float(lm.loc[kinds == "SPLIT", "qty_delta"].sum()) if not lm.empty else 0.0
        merge_qty = float(-lm.loc[kinds == "MERGE", "qty_delta"].sum()) if not lm.empty else 0.0
        inferred = bool(not lm.empty and lm.loc[kinds == "SPLIT", "ref_uid"].astype(str).str.startswith("inferred").any())
        cash = (float(lm.loc[lm["category"].isin(["trading", "settlement", "fee"]), "cash_flow_usdc"].sum())
                if not lm.empty else 0.0)
        # PnL as the ledger counts it (what the reconciliation checks): realized FIFO on sells / merges / redeems,
        # minus fees, plus value - cost of what is still held. Proceeds of shares whose acquisition the feed does not
        # list are left out of it (the ledger sets them aside); pnl_cash counts them, as pure cash flow.
        if not lm.empty:
            rz = lm.loc[lm["category"].isin(["trading", "settlement"]), "realized_fifo"].sum() if "realized_fifo" in lm else 0.0
            pnl = float(rz) + float(lm.loc[lm["category"] == "fee", "cash_flow_usdc"].sum()) + float(adj.get(cid, 0.0))
        else:
            pnl = float(adj.get(cid, 0.0))
        pnl_cash = cash + float(held.get(cid, 0.0))
        end = pd.Timestamp(m.get("end_date")) if pd.notna(m.get("end_date")) else None
        end_unix = int(end.timestamp()) if end is not None else None
        win_s = float(m.get("cadence_minutes")) * 60 if pd.notna(m.get("cadence_minutes")) else None
        secs = (end_unix - b["ts_unix"]) if (end_unix is not None and not b.empty) else pd.Series(dtype=float)
        sec_med = float(secs.median()) if len(secs) else np.nan
        late_cut = p["late_share"] * win_s if win_s else p["late_secs_unknown"]
        late_share_vol = (float((b.loc[secs <= late_cut, "size"] * b.loc[secs <= late_cut, "price"]).sum()
                                / max(c[0] + c[1], 1e-12)) if len(secs) else np.nan)
        one_side = big > 0 and small < p["pair_min_share"] * big
        main = 0 if q[0] >= q[1] else 1
        if split_qty > 0 and not s.empty:
            bucket = "split_sell"
        elif big > 0 and not one_side:
            bucket = "pair"
        elif big <= 0:
            bucket = "sell_only"
        elif vwap[main] >= p["fav_price"]:
            bucket = "late_fav" if (len(secs) and late_share_vol >= 0.5) else "favorite"
        elif vwap[main] <= p["longshot_price"]:
            bucket = "longshot"
        else:
            bucket = "directional"
        taker = g["taker"].dropna() if "taker" in g else pd.Series(dtype=bool)
        # leg sequencing: the outcome bought first, its VWAP until the other outcome's first buy, and the gap
        bt = b.sort_values("ts_unix", kind="stable")
        first_oi = int(bt["oi"].iloc[0]) if not bt.empty and bt["oi"].iloc[0] in (0, 1) else None
        leg_gap, first_vwap, second_vwap = np.nan, np.nan, np.nan
        if first_oi is not None:
            other = bt[bt["oi"] == 1 - first_oi]
            t2 = int(other["ts_unix"].iloc[0]) if not other.empty else None
            lead = bt[(bt["oi"] == first_oi) & ((bt["ts_unix"] < t2) if t2 is not None else True)]
            if lead.empty:                 # both legs in the same second: the first leg is its whole side
                lead = bt[bt["oi"] == first_oi]
            first_vwap = float((lead["size"] * lead["price"]).sum() / max(float(lead["size"].sum()), 1e-12))
            if t2 is not None:
                leg_gap = float(t2 - int(bt["ts_unix"].iloc[0]))
                second_vwap = vwap[1 - first_oi]
        start = (end_unix - win_s) if (end_unix is not None and win_s and _flag(m.get("is_updown"))) else (
            int(pd.Timestamp(m.get("start_date")).timestamp()) if pd.notna(m.get("start_date")) else None)
        entry = float(int(bt["ts_unix"].iloc[0]) - start) if (start is not None and not bt.empty) else np.nan
        won = m.get("winning_outcome_index")
        won = int(won) if won is not None and pd.notna(won) else None
        sold_qty = float(s["size"].sum())
        rows.append({
            "condition_id": cid, "question": m.get("question"), "market_type": market_type(m),
            "cadence": m.get("cadence"), "end_unix": end_unix, "first_fill": int(g["ts_unix"].min()),
            "n_fills": len(g), "n_buys": len(b), "n_sells": len(s),
            "buy_usdc": c[0] + c[1], "sell_usdc": float((s["size"] * s["price"]).sum()),
            "buy_qty_0": q[0], "buy_qty_1": q[1], "vwap_0": vwap[0], "vwap_1": vwap[1],
            "pair_qty": small if not one_side else 0.0,
            "pair_cost": (vwap[0] + vwap[1]) if not one_side and big > 0 else np.nan,
            "main_vwap": vwap[main] if big > 0 else np.nan,
            "split_qty": split_qty, "split_inferred": inferred, "merge_qty": merge_qty,
            "buy_secs_to_end_median": sec_med, "late_buy_share": late_share_vol,
            "taker_share": float(taker.mean()) if len(taker) else np.nan,
            "first_leg_oi": first_oi, "first_leg_vwap": first_vwap, "second_leg_vwap": second_vwap,
            "leg_gap_secs": leg_gap, "entry_secs_from_start": entry,
            "sold_share": sold_qty / max(big + small + split_qty, 1e-12) if (big + small + split_qty) > 0 else np.nan,
            "asset": m.get("crypto_asset"), "fee_rate": m.get("fee_rate"), "winning_oi": won,
            "main_won": (main == won) if (won is not None and big > 0 and one_side) else None,
            "pnl": pnl, "pnl_cash": pnl_cash, "bucket": bucket,
        })
    return pd.DataFrame(rows)


def calibration(fills: pd.DataFrame, pm: pd.DataFrame, buckets: list[str] | None = None) -> pd.DataFrame:
    """Price paid against how often the outcome bought won, for BUY fills in resolved markets of `buckets`
    (default: the one-sided buckets, where a buy is a bet on that outcome). Share weighted, by price band and time
    to the market end. edge = win_rate - avg_price (per share, before fees); fee_per_share is the implied fee
    (usdc_size - size * price) / size; edge_after_fee subtracts it."""
    if fills is None or fills.empty or pm is None or pm.empty:
        return pd.DataFrame()
    keep = pm[pm["bucket"].isin(buckets or ONE_SIDED) & pm["winning_oi"].notna()]
    f = fills[(fills["side"].astype(str).str.upper() == "BUY") & fills["condition_id"].isin(set(keep["condition_id"]))]
    if f.empty:
        return pd.DataFrame()
    k = keep.set_index("condition_id")
    oi = pd.to_numeric(f["outcome_index"], errors="coerce")
    win = f["condition_id"].map(k["winning_oi"])
    end = f["condition_id"].map(k["end_unix"])
    size, price = f["size"].astype(float), f["price"].astype(float)
    fee = ((f["usdc_size"].astype(float) - size * price).clip(lower=0) if "usdc_size" in f
           else pd.Series(0.0, index=f.index))
    d = pd.DataFrame({"qty": size, "cost": size * price, "fee": fee, "won_qty": size * (oi == win).astype(float),
                      "price_band": pd.cut(price, CAL_PRICE_BANDS, right=False),
                      "to_end": pd.cut((end - f["ts_unix"]).astype(float), CAL_SECS_BANDS, labels=CAL_SECS_LABELS)})
    d["to_end"] = d["to_end"].cat.add_categories("unknown").fillna("unknown")
    g = d.groupby(["price_band", "to_end"], observed=True)
    out = pd.DataFrame({"fills": g.size(), "qty": g["qty"].sum(), "usdc": g["cost"].sum(), "fee": g["fee"].sum(),
                        "won_qty": g["won_qty"].sum()}).reset_index()
    out = out[out["qty"] > 0]
    out["avg_price"] = out["usdc"] / out["qty"]
    out["win_rate"] = out["won_qty"] / out["qty"]
    out["edge"] = out["win_rate"] - out["avg_price"]
    out["fee_per_share"] = out["fee"] / out["qty"]
    out["edge_after_fee"] = out["edge"] - out["fee_per_share"]
    out["price_band"] = out["price_band"].astype(str)
    out["to_end"] = out["to_end"].astype(str)
    return out.drop(columns="won_qty")


def _split_stats(x: pd.DataFrame) -> dict:
    bu = float(x["buy_usdc"].sum())
    return {"markets": len(x), "buy_usdc": round(bu, 2), "pnl": round(float(x["pnl"].sum()), 2),
            "pnl_per_usdc": round(float(x["pnl"].sum()) / bu, 4) if bu > 0 else None}


def wallet_profile(wallet: str, pm: pd.DataFrame, fills: pd.DataFrame, summary: dict | None = None) -> dict:
    """Wallet-level profile from per_market rows and its fills."""
    if pm is None or pm.empty:
        return {"wallet": wallet, "markets": 0}
    b = fills[fills["side"].astype(str).str.upper() == "BUY"]
    bv = b["size"] * b["price"]
    days = pd.to_datetime(fills["ts_unix"], unit="s").dt.floor("D")
    out = {"wallet": wallet, "markets": len(pm), "fills": int(pm["n_fills"].sum()),
           "active_days": int(days.nunique()), "first_day": str(days.min().date()), "last_day": str(days.max().date()),
           "buy_usdc": float(pm["buy_usdc"].sum()), "sell_usdc": float(pm["sell_usdc"].sum()),
           "pnl_markets": float(pm["pnl"].sum()),
           "pnl_cash_markets": float(pm["pnl_cash"].sum()) if "pnl_cash" in pm else None}
    if summary:
        out.update({k: summary.get(k) for k in ("total_pnl_fifo", "income", "fees", "inferred_split_markets")})
    tk = fills["taker"].dropna() if "taker" in fills else pd.Series(dtype=bool)
    out["taker_share_fills"] = float(tk.mean()) if len(tk) else np.nan          # inference, see module doc
    vol = pm.groupby("market_type")["buy_usdc"].sum()
    tot = float(vol.sum()) or 1.0
    out["mix"] = {k: round(float(v) / tot, 3) for k, v in vol.sort_values(ascending=False).items()}
    bands = pd.cut(b["price"], PRICE_BANDS, right=False, labels=PRICE_LABELS)
    bv_tot = float(bv.sum()) or 1.0
    out["buy_price_bands"] = {str(k): round(float(v) / bv_tot, 3) for k, v in bv.groupby(bands, observed=False).sum().items()}
    grp = pm.groupby("bucket")
    bk = pd.DataFrame({"markets": grp.size(), "buy_usdc": grp["buy_usdc"].sum(), "pnl": grp["pnl"].sum(),
                       "win_rate": grp["pnl"].apply(lambda x: float((x > 0).mean()))})
    bk["pnl_per_usdc"] = bk["pnl"] / bk["buy_usdc"].where(bk["buy_usdc"] > 0)
    out["buckets"] = bk.reindex([x for x in BUCKETS if x in bk.index]).round(4).to_dict("index")
    out["main_bucket_by_volume"] = str(bk["buy_usdc"].idxmax()) if len(bk) else None
    out["main_bucket_by_pnl"] = str(bk["pnl"].idxmax()) if len(bk) else None
    pr = pm[pm["bucket"] == "pair"]
    if len(pr):
        w = pr["pair_qty"]
        out["pair"] = {"markets": len(pr),
                       "pair_cost_vwap": round(float((pr["pair_cost"] * w).sum() / w.sum()), 4) if w.sum() > 0 else None,
                       "pair_cost_median": round(float(pr["pair_cost"].median()), 4),
                       "share_below_1": round(float((pr["pair_cost"] < 1).mean()), 3),
                       "merged_share": round(float(pr["merge_qty"].sum() / max(w.sum(), 1e-12)), 3)}
    ud = pm[pm["market_type"].str.startswith("updown")]
    if len(ud):
        out["updown_buy_secs_to_end_median"] = float(ud["buy_secs_to_end_median"].median())
    daily = pm.assign(day=pd.to_datetime(pm["first_fill"], unit="s").dt.floor("D")).groupby("day")["pnl"].sum()
    out["positive_days_share"] = round(float((daily > 0).mean()), 3) if len(daily) else np.nan
    _extend(out, pm, fills, b, bv)
    return out


def _extend(out: dict, pm: pd.DataFrame, fills: pd.DataFrame, b: pd.DataFrame, bv: pd.Series) -> None:
    """Sizing, timing, hold, maker/taker split, behaviour after losses, hours, calibration, months."""
    q = lambda v, x: round(float(v.quantile(x)), 2) if len(v.dropna()) else None      # noqa: E731
    out["asset_mix"] = {str(k): round(float(v) / (float(pm["buy_usdc"].sum()) or 1.0), 3) for k, v in
                        pm.groupby(pm["asset"].fillna("none"))["buy_usdc"].sum().sort_values(ascending=False).items()}
    out["sizing"] = {bk: {"median_usdc": q(x["buy_usdc"], 0.5), "p90_usdc": q(x["buy_usdc"], 0.9),
                          "max_usdc": round(float(x["buy_usdc"].max()), 2)}
                     for bk, x in pm[pm["buy_usdc"] > 0].groupby("bucket")}
    # side won vs price paid, per one-sided bucket (resolved markets only)
    for bk, x in pm[pm["bucket"].isin(ONE_SIDED)].groupby("bucket"):
        r = x[x["main_won"].notna()]
        if len(r) and bk in out["buckets"]:
            w = r["buy_usdc"].where(r["buy_usdc"] > 0, 0)
            out["buckets"][bk]["main_win_rate"] = round(float(r["main_won"].astype(bool).mean()), 4)
            out["buckets"][bk]["avg_main_vwap"] = round(float((r["main_vwap"] * w).sum() / w.sum()), 4) if w.sum() else None
            out["buckets"][bk]["resolved_markets"] = len(r)
    one = pm[pm["bucket"].isin(ONE_SIDED)]
    if len(one):
        qty = one["buy_qty_0"] + one["buy_qty_1"]
        out["hold_to_resolution_share"] = round(1 - float((one["sold_share"] * qty).sum() / max(float(qty.sum()), 1e-12)), 3)
    ud = pm[pm["market_type"].str.startswith("updown") & (pm["buy_usdc"] > 0)]
    if len(ud):
        out["updown_entry"] = {"entry_secs_from_start_median": q(ud["entry_secs_from_start"], 0.5),
                               "entry_secs_from_start_p25": q(ud["entry_secs_from_start"], 0.25),
                               "entry_secs_from_start_p75": q(ud["entry_secs_from_start"], 0.75),
                               "by_cadence": {str(c): {"markets": len(x), "entry_median": q(x["entry_secs_from_start"], 0.5),
                                                       "to_end_median": q(x["buy_secs_to_end_median"], 0.5)}
                                              for c, x in ud.groupby(ud["cadence"].fillna("?"))}}
    pr = pm[pm["bucket"] == "pair"]
    if len(pr) and "pair" in out:
        lg = pr[pr["leg_gap_secs"].notna()]
        out["pair"].update({
            "leg_gap_secs_median": q(lg["leg_gap_secs"], 0.5), "leg_gap_secs_p75": q(lg["leg_gap_secs"], 0.75),
            "same_second_share": round(float((lg["leg_gap_secs"] == 0).mean()), 3) if len(lg) else None,
            "first_leg_vwap_median": q(pr["first_leg_vwap"], 0.5),
            "second_leg_vwap_median": q(pr["second_leg_vwap"], 0.5),
            "first_leg_cheaper_share": round(float((pr["first_leg_vwap"] < pr["second_leg_vwap"]).mean()), 3),
            "first_leg_below_0_35_share": round(float((pr["first_leg_vwap"] <= 0.35).mean()), 3),
            "pnl_per_usdc": round(float(pr["pnl"].sum() / pr["buy_usdc"].sum()), 4) if pr["buy_usdc"].sum() > 0 else None,
            "pnl_cost_below_1": _split_stats(pr[pr["pair_cost"] < 1]),
            "pnl_cost_at_or_above_1": _split_stats(pr[pr["pair_cost"] >= 1])})
    ts = pm["taker_share"]
    out["maker_vs_taker"] = {"mostly_maker": _split_stats(pm[ts < 0.5]), "mostly_taker": _split_stats(pm[ts >= 0.5])}
    # sizing after a loss: the market entered right after the last market that ended before it lost / won
    done = pm[pm["end_unix"].notna()].sort_values("end_unix")
    if len(done) > 10:
        ends = done["end_unix"].to_numpy(dtype=float)
        idx = np.searchsorted(ends, pm["first_fill"].to_numpy(dtype=float), side="left") - 1
        prev = np.where(idx >= 0, done["pnl"].to_numpy()[np.clip(idx, 0, None)], np.nan)
        after_loss, after_win = pm.loc[prev < 0, "buy_usdc"], pm.loc[prev > 0, "buy_usdc"]
        if len(after_loss) >= 5 and len(after_win) >= 5 and after_win.median() > 0:
            out["after_loss"] = {"median_usdc_after_loss": q(after_loss, 0.5), "median_usdc_after_win": q(after_win, 0.5),
                                 "ratio": round(float(after_loss.median() / after_win.median()), 3),
                                 "markets_after_loss": int(len(after_loss)), "markets_after_win": int(len(after_win))}
    hrs = bv.groupby(pd.to_datetime(b["ts_unix"], unit="s").dt.hour).sum().sort_values(ascending=False)
    if len(hrs) and hrs.sum() > 0:
        out["hours_utc_top3"] = {int(h): round(float(v / hrs.sum()), 3) for h, v in hrs.head(3).items()}
        out["hours_utc_top6_share"] = round(float(hrs.head(6).sum() / hrs.sum()), 3)
    month = pd.to_datetime(pm["first_fill"], unit="s").dt.strftime("%Y-%m")
    out["pnl_by_month"] = {k: round(float(v), 2) for k, v in pm.groupby(month)["pnl"].sum().items()}
    out["bucket_positive_months"] = {bk: round(float((x.groupby(month.loc[x.index])["pnl"].sum() > 0).mean()), 3)
                                     for bk, x in pm.groupby("bucket")}
    cal = calibration(fills, pm)
    out["calibration"] = cal.round(4).to_dict("records") if len(cal) else []


def pooled_calibration(profiles: list[dict]) -> pd.DataFrame:
    """Calibration rows of several wallets summed (share weighted), by price band and time to the end."""
    rows = [dict(r, wallet=p["wallet"]) for p in profiles for r in p.get("calibration") or []]
    if not rows:
        return pd.DataFrame()
    d = pd.DataFrame(rows)
    d["won_qty"] = d["win_rate"] * d["qty"]
    g = d.groupby(["price_band", "to_end"])
    out = pd.DataFrame({"wallets": g["wallet"].nunique(), "fills": g["fills"].sum(), "qty": g["qty"].sum(),
                        "usdc": g["usdc"].sum(), "fee": g["fee"].sum(), "won_qty": g["won_qty"].sum()}).reset_index()
    out["avg_price"] = out["usdc"] / out["qty"]
    out["win_rate"] = out["won_qty"] / out["qty"]
    out["edge"] = out["win_rate"] - out["avg_price"]
    out["edge_after_fee"] = out["edge"] - out["fee"] / out["qty"]
    return out.drop(columns="won_qty")


def _md(df: pd.DataFrame, floatfmt: str = ",.4g") -> str:
    if df is None or df.empty:
        return "(none)\n"
    cols = list(df.columns)
    fmt = lambda v: (format(v, floatfmt) if isinstance(v, (float, np.floating)) and pd.notna(v)  # noqa: E731
                     else ("" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)))
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    lines += ["| " + " | ".join(fmt(v) for v in r) + " |" for r in df.itertuples(index=False)]
    return "\n".join(lines) + "\n"


def render_markdown(profiles: list[dict]) -> str:
    """Evidence tables of `profiles` (all numbers computed from stored data; see the module doc for what is inferred)."""
    ps = [p for p in profiles if p.get("markets")]
    w = lambda p: p["wallet"][:8]                                                       # noqa: E731
    out = ["# Stage D evidence tables", "",
           "Generated by `pmresearch profile`. Every number below is computed from the stored activity, ledger and "
           "markets tables. Maker/taker is inferred (a fill also in the taker-only /v2/trades feed is a taker fill). "
           "Buckets follow the rules in `pmresearch/profile.py`. PnL per market = the ledger's realized FIFO PnL minus "
           "fees plus value - cost of what is still held, so it adds up to the reconciled ledger total less income "
           "(rewards, rebates, referrals); pnl_cash_markets counts sale proceeds of shares whose acquisition the feed "
           "does not list as profit, and is shown only to flag where that matters.", ""]
    ov = pd.DataFrame([{
        "wallet": w(p), "markets": p["markets"], "days": p.get("active_days"), "first": p.get("first_day"),
        "last": p.get("last_day"), "buy_usdc": p.get("buy_usdc"), "pnl_markets": p.get("pnl_markets"),
        "pnl_cash_markets": p.get("pnl_cash_markets"), "ledger_total": p.get("total_pnl_fifo"),
        "income": p.get("income"), "taker_share": p.get("taker_share_fills"),
        "main_by_volume": p.get("main_bucket_by_volume"), "main_by_pnl": p.get("main_bucket_by_pnl"),
        "top_type": next(iter(p.get("mix") or {}), None), "hold_to_res": p.get("hold_to_resolution_share"),
        "pos_days": p.get("positive_days_share")} for p in ps])
    out += ["## 1. Wallets", "", _md(ov)]
    bk = pd.DataFrame([{"wallet": w(p), "bucket": b, **{k: v.get(k) for k in (
        "markets", "buy_usdc", "pnl", "pnl_per_usdc", "win_rate", "avg_main_vwap", "main_win_rate")},
        "pos_months": (p.get("bucket_positive_months") or {}).get(b)}
        for p in ps for b, v in (p.get("buckets") or {}).items()])
    out += ["## 2. Buckets per wallet", "",
            "win_rate = share of markets with PnL > 0; main_win_rate = share of resolved one-sided markets where the "
            "side bought won, against avg_main_vwap, the price paid for it; pos_months = share of months with "
            "positive PnL in that bucket.", "", _md(bk)]
    if len(bk):
        tot = bk.groupby("bucket").agg(wallets=("wallet", "nunique"), markets=("markets", "sum"),
                                       buy_usdc=("buy_usdc", "sum"), pnl=("pnl", "sum"))
        tot["pnl_per_usdc"] = tot["pnl"] / tot["buy_usdc"].where(tot["buy_usdc"] > 0)
        tot["wallets_positive"] = bk[bk["pnl"] > 0].groupby("bucket")["wallet"].nunique()
        out += ["### All wallets together", "", _md(tot.reindex([b for b in BUCKETS if b in tot.index]).reset_index())]
    pr = pd.DataFrame([{"wallet": w(p), **{k: v for k, v in p["pair"].items() if not isinstance(v, dict)},
                        "pnl_cost_below_1": (p["pair"].get("pnl_cost_below_1") or {}).get("pnl"),
                        "pnl_cost_at_or_above_1": (p["pair"].get("pnl_cost_at_or_above_1") or {}).get("pnl")}
                       for p in ps if p.get("pair")])
    out += ["## 3. Pair positions (both outcomes bought)", "",
            "pair_cost = VWAP of outcome A + VWAP of outcome B per market (fees not included); merged_share = sets "
            "merged / sets held; leg_gap = seconds from the first buy of one outcome to the first buy of the other.",
            "", _md(pr)]
    ud = pd.DataFrame([{"wallet": w(p), "cadence": c, **v} for p in ps
                       for c, v in ((p.get("updown_entry") or {}).get("by_cadence") or {}).items()])
    out += ["## 4. Up/down rounds: when the wallet buys", "",
            "entry_median = seconds from the round start (end - cadence) to the first buy; to_end_median = median "
            "seconds from a buy to the round end.", "", _md(ud)]
    mt = pd.DataFrame([{"wallet": w(p), "group": g, **v} for p in ps for g, v in (p.get("maker_vs_taker") or {}).items()])
    out += ["## 5. Mostly maker vs mostly taker markets (inferred roles)", "", _md(mt)]
    al = pd.DataFrame([{"wallet": w(p), **p["after_loss"]} for p in ps if p.get("after_loss")])
    sz = pd.DataFrame([{"wallet": w(p), "bucket": b, **v} for p in ps for b, v in (p.get("sizing") or {}).items()])
    out += ["## 6. Risk: position size per market and size after a loss", "",
            "after a loss = the market entered right after the most recent market that had ended lost money.", "",
            _md(al), "", _md(sz)]
    cal = pooled_calibration(ps)
    out += ["## 7. Price paid vs outcome, one-sided buys of all wallets (calibration)", "",
            "edge = win_rate - avg_price per share; edge_after_fee also subtracts the implied fee. A band with few "
            "wallets or few fills is weak evidence.", "",
            _md(cal[cal["qty"] > 0].sort_values(["price_band", "to_end"]) if len(cal) else cal)]
    mo = pd.DataFrame([{"wallet": w(p), **p.get("pnl_by_month", {})} for p in ps]).set_index("wallet")
    out += ["## 8. PnL by month (markets first traded that month)", "",
            _md(mo.reindex(sorted(mo.columns), axis=1).reset_index())]
    return "\n".join(out)
