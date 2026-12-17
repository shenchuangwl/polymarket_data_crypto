"""Per-wallet, per-window performance and behaviour metrics.

All formulas are documented here and (in Chinese) in docs/metrics.md. Notation: window W = [as_of - len, as_of];
"market" = condition_id; PnL figures use the ledger method selected in config (pnl.method, fifo by default).
"""

from __future__ import annotations

import json
from datetime import datetime

import numpy as np
import pandas as pd

from pmresearch.config import Config
from pmresearch.pnl import LedgerResult
from pmresearch.progress import PROGRESS
from pmresearch.timeutil import window_start

EPS = 1e-9
PF_CAP = 99.0  # profit factor when there are no losing markets


# ----------------------------------------------------------------------------- pure helpers
def _naive(ts) -> pd.Timestamp:
    """Any timestamp-like -> naive UTC pandas Timestamp."""
    t = pd.Timestamp(ts)
    return t.tz_convert("UTC").tz_localize(None) if t.tzinfo is not None else t


def max_drawdown(cum_pnl: pd.Series | np.ndarray) -> float:
    """Max drawdown of a cumulative PnL curve, in USDC: max_t (max_{s<=t} C_s - C_t), with C_{-1}=0."""
    c = np.asarray(cum_pnl, dtype=float)
    if c.size == 0:
        return 0.0
    peak = np.maximum.accumulate(np.concatenate([[0.0], c]))[1:]
    return float(np.max(peak - c))


def dominance_hhi(market_pnl: pd.Series | np.ndarray) -> tuple[float, float]:
    """dominance = max_m |pnl_m| / sum_m |pnl_m|;  HHI = sum_m (|pnl_m| / sum |pnl|)^2. NaN if no PnL."""
    a = np.abs(np.asarray(market_pnl, dtype=float))
    tot = a.sum()
    if tot <= EPS:
        return float("nan"), float("nan")
    s = a / tot
    return float(s.max()), float((s ** 2).sum())


def bilateral_ratio(trades: pd.DataFrame) -> float:
    """Share of markets (condition_id) with BUYs in which the wallet bought >= 2 distinct outcomes."""
    b = trades[trades["side"] == "BUY"]
    if b.empty:
        return float("nan")
    key = "outcome_index" if b["outcome_index"].notna().all() else "token_id"
    n_out = b.groupby("condition_id")[key].nunique()
    return float((n_out >= 2).mean())


def sharpe_sortino(daily: pd.Series, ann_days: int = 365, min_days: int = 5) -> tuple[float, float]:
    """Sharpe = mean(d)/std(d) * sqrt(ann); Sortino = mean(d)/sqrt(mean(min(d,0)^2)) * sqrt(ann).
    Daily PnL in USDC (not returns) — a scale-free ratio of the PnL stream. NaN with < min_days."""
    d = pd.Series(daily, dtype=float)
    if len(d) < min_days:
        return float("nan"), float("nan")
    mu, sd = d.mean(), d.std(ddof=1)
    downside = np.sqrt(np.mean(np.minimum(d.values, 0.0) ** 2))
    sharpe = mu / sd * np.sqrt(ann_days) if sd > EPS else float("nan")
    sortino = mu / downside * np.sqrt(ann_days) if downside > EPS else float("nan")
    return float(sharpe), float(sortino)


def capital_deployed(cash_flows: pd.Series) -> float:
    """Peak cumulative net outlay: max_t ( - sum_{s<=t} cashflow_s ), floored at 0.
    cash_flows are trading+settlement flows (buys/splits negative, sells/merges/redeems positive)."""
    if cash_flows.empty:
        return 0.0
    outlay = -np.cumsum(cash_flows.values.astype(float))
    return float(max(0.0, outlay.max()))


def capital_at_risk(open_cost_ts: np.ndarray, open_cost: np.ndarray, start_unix: int, end_unix: int) -> float:
    """Peak cost basis of open positions during [start, end], counting positions carried into the window.

    open_cost is the running cost basis of everything held (from the start of the history), one value per ledger
    row: each trading/settlement row changes it by -cash_flow + realized (a buy adds its cost, a sell / merge /
    redeem removes the cost of what left). Measuring capital as the net cash outlay since the window start (the
    former definition) gave almost nothing for a wallet whose carried-in positions paid out inside the window:
    2,609 of capital against 5.8M of volume and a drawdown/capital of 276 for one wallet (2026-12-17)."""
    if len(open_cost) == 0:
        return 0.0
    before = open_cost_ts < start_unix
    carried = float(open_cost[before][-1]) if before.any() else 0.0
    inside = open_cost[(open_cost_ts >= start_unix) & (open_cost_ts <= end_unix)]
    return float(max(0.0, carried, float(inside.max()) if len(inside) else 0.0))


def ledger_fills(activity: pd.DataFrame | None, trades: pd.DataFrame | None) -> pd.DataFrame:
    """Every fill of each wallet, shaped like the trades table, for trade counts, volume and behaviour metrics.

    Fills come from the TRADE rows of /v2/activity (the ledger's source). /v2/trades returns taker fills only by
    default (1,669 of 20,506 fills for one sampled wallet), so maker-heavy wallets looked inactive; its rows are
    used only for wallets without activity, and to carry maker/taker roles inferred on them (--roles)."""
    if activity is None or activity.empty or "type" not in activity:
        return trades if trades is not None else pd.DataFrame()
    a = activity[activity["type"].astype(str).str.upper() == "TRADE"]

    def col(name, default=None):
        return a[name] if name in a else pd.Series(default, index=a.index)

    size, price = pd.to_numeric(col("size"), errors="coerce"), pd.to_numeric(col("price"), errors="coerce")
    fills = pd.DataFrame({
        "trade_uid": col("activity_uid"), "wallet": col("wallet").astype(str).str.lower(),
        "side": col("side").astype(str).str.upper(), "token_id": col("token_id"), "condition_id": col("condition_id"),
        "outcome": col("outcome"), "outcome_index": col("outcome_index"), "size": size, "price": price,
        "usdc_value": size * price, "fee_usdc": col("fee_usdc"), "role": "unknown", "ts": col("ts"),
        "ts_unix": col("ts_unix"), "tx_hash": col("tx_hash"), "title": col("title"), "slug": col("slug"),
        "event_slug": col("event_slug"), "source": col("source")})
    if trades is not None and not trades.empty:
        if "role" in trades:
            keys = ["tx_hash", "token_id", "side", "size", "price"]
            known = trades[trades["role"].isin(["maker", "taker"])]
            if not known.empty and all(k in known for k in keys):
                roles = known.drop_duplicates(keys).set_index(keys)["role"]
                idx = pd.MultiIndex.from_frame(fills[keys])
                fills["role"] = pd.Series(roles.reindex(idx).values, index=fills.index).fillna("unknown")
        rest = trades[~trades["wallet"].astype(str).str.lower().isin(set(fills["wallet"]))]
        if not rest.empty:
            fills = pd.concat([fills, rest], ignore_index=True)
    return fills.reset_index(drop=True)


def timing_ratios(buys: pd.DataFrame, markets: pd.DataFrame | None, front_min: float, late_min: float) -> tuple[float, float]:
    """timing_ratio = share of BUY fills within the first `front_min` minutes after market start;
    late_ratio = share of BUY fills within the last `late_min` minutes before market end.
    Denominator: buys whose market has known start (resp. end) time."""
    if buys.empty or markets is None or markets.empty:
        return float("nan"), float("nan")
    m = markets[["condition_id", "start_date", "end_date"]].drop_duplicates("condition_id")
    j = buys.merge(m, on="condition_id", how="left")
    ts = pd.to_datetime(j["ts_unix"], unit="s")
    st, en = pd.to_datetime(j["start_date"]), pd.to_datetime(j["end_date"])
    has_st, has_en = st.notna(), en.notna()
    front = ((ts - st).dt.total_seconds().between(0, front_min * 60)) & has_st
    late = ((en - ts).dt.total_seconds().between(0, late_min * 60)) & has_en
    t = float(front.sum() / has_st.sum()) if has_st.sum() else float("nan")
    l = float(late.sum() / has_en.sum()) if has_en.sum() else float("nan")
    return t, l


def price_band_shares(buys: pd.DataFrame, bands: list[float]) -> dict:
    if buys.empty:
        return {}
    v = buys["size"] * buys["price"]
    cats = pd.cut(buys["price"], bins=bands, right=False)
    s = v.groupby(cats, observed=False).sum()
    tot = s.sum()
    return {str(k): float(x / tot) if tot > EPS else 0.0 for k, x in s.items()}


# ----------------------------------------------------------------------------- main
def crypto_share(ledger_rows: pd.DataFrame, known: set, crypto: set) -> tuple[float, float]:
    """(Crypto share, classified share) of a wallet's traded volume, from its ledger trades (all fills: the ledger is
    built from /v2/activity; /v2/trades returns taker fills only by default). Crypto share = Crypto-market volume /
    volume in markets whose classification is stored; classified share = that volume / all traded volume (markets
    not stored yet are unknown, not non-Crypto: `markets --from-wallets` fetches them). NaN without trades."""
    if ledger_rows is None or ledger_rows.empty or "kind" not in ledger_rows:
        return float("nan"), float("nan")
    t = ledger_rows[ledger_rows["kind"].isin(["TRADE_BUY", "TRADE_SELL"])]
    v = t["cash_flow_usdc"].abs()
    total = float(v.sum())
    if total <= EPS:
        return float("nan"), float("nan")
    in_known = t["condition_id"].isin(known)
    known_v = float(v[in_known].sum())
    share = float(v[in_known & t["condition_id"].isin(crypto)].sum() / known_v) if known_v > EPS else float("nan")
    return share, known_v / total


def compute_metrics(trades: pd.DataFrame, ledger: LedgerResult, markets: pd.DataFrame | None, cfg: Config,
                    as_of: datetime | None = None, windows: list[str] | None = None,
                    closed_positions: pd.DataFrame | None = None) -> pd.DataFrame:
    mc = cfg.get("metrics", {}) or {}
    method = cfg.get("pnl.method", "fifo")
    windows = windows or cfg.get("windows", ["all"])
    as_of = _naive(as_of if as_of is not None else pd.Timestamp.now(tz="UTC"))
    as_of_unix = int(as_of.timestamp())
    bands = mc.get("price_bands", [0, 0.1, 0.3, 0.7, 0.9, 1.0001])
    led = ledger.ledger if ledger.ledger is not None else pd.DataFrame()
    lots = ledger.closed_lots if ledger.closed_lots is not None else pd.DataFrame()
    summ = ledger.summary.set_index("wallet") if not ledger.summary.empty else pd.DataFrame()
    openp = ledger.open_positions if ledger.open_positions is not None else pd.DataFrame()
    mk = markets if markets is not None else pd.DataFrame()
    updown = set(mk.loc[(mk.get("is_updown") == True) & (mk.get("is_crypto") == True), "condition_id"]) if not mk.empty else set()  # noqa: E712
    known_markets = set(mk["condition_id"]) if not mk.empty else set()
    crypto_markets = set(mk.loc[mk.get("is_crypto") == True, "condition_id"]) if not mk.empty else set()  # noqa: E712
    rows = []
    wallets = sorted(set(trades["wallet"]) | (set(led["wallet"]) if not led.empty else set()))
    for w in PROGRESS.iterate(wallets, "metrics wallets", detail=lambda x: x[:10]):
        tw_all = trades[trades["wallet"] == w]
        lw_all = led[led["wallet"] == w] if not led.empty else led
        first_ts = tw_all["ts_unix"].min() if not tw_all.empty else np.nan
        if not lw_all.empty:
            tr = lw_all[lw_all["category"].isin(["trading", "settlement"])]
            oc_ts = tr["ts_unix"].to_numpy(dtype=float)
            oc = (-tr["cash_flow_usdc"].astype(float) + tr[f"realized_{method}"].astype(float)).cumsum().to_numpy()
        else:
            oc_ts, oc = np.array([]), np.array([])
        # whether the wallet is a Crypto trader is judged once, on its whole fetched history, for every window
        share_all = crypto_share(lw_all, known_markets, crypto_markets)
        for win in windows:
            st = window_start(win, as_of)
            st = _naive(st) if st is not None else None
            st_unix = int(st.timestamp()) if st is not None else -10**12
            tw = tw_all[(tw_all["ts_unix"] >= st_unix) & (tw_all["ts_unix"] <= as_of_unix)]
            lw = lw_all[(lw_all["ts_unix"] >= st_unix) & (lw_all["ts_unix"] <= as_of_unix)] if not lw_all.empty else lw_all
            buys, sells = tw[tw["side"] == "BUY"], tw[tw["side"] == "SELL"]
            r: dict = {"wallet": w, "window_name": win, "window_start_utc": st,
                       "as_of_utc": as_of, "trade_count": len(tw), "buy_count": len(buys), "sell_count": len(sells),
                       "volume_usdc": float((tw["size"] * tw["price"]).sum())}
            col = f"realized_{method}"
            def cat_sum(cat: str, c: str = col) -> float:
                return float(lw.loc[lw["category"] == cat, c].sum()) if not lw.empty else 0.0
            r["realized_pnl"] = cat_sum("trading")
            settle = cat_sum("settlement")
            unred: dict = {}
            # resolved-but-unredeemed holdings: attributed to the window containing the market end time
            if not openp.empty:
                op = openp[(openp["wallet"] == w) & (openp["status"] == "resolved_unredeemed")]
                if not op.empty:
                    endmap = dict(zip(mk["condition_id"], pd.to_datetime(mk["end_date"]))) if not mk.empty else {}
                    for o in op.to_dict("records"):
                        e = endmap.get(o["condition_id"])
                        e_unix = int(pd.Timestamp(e).timestamp()) if e is not None and not pd.isna(e) else None
                        if win == "all" or (e_unix is not None and st_unix <= e_unix <= as_of_unix):
                            v = o["value"] - o["fifo_cost" if method == "fifo" else "avg_cost"]
                            settle += v
                            unred[o["condition_id"]] = unred.get(o["condition_id"], 0.0) + v
            r["settlement_pnl"] = settle
            r["income_usdc"] = float(lw.loc[lw["category"] == "income", "cash_flow_usdc"].sum()) if not lw.empty else 0.0
            r["fees_usdc"] = -float(lw.loc[lw["category"] == "fee", "cash_flow_usdc"].sum()) if not lw.empty else 0.0
            r["unrealized_pnl"] = float(summ.loc[w, f"unrealized_{method}"]) if w in summ.index else 0.0
            inc = r["income_usdc"] if cfg.get("pnl.include_income_in_total", True) else 0.0
            r["total_pnl"] = r["realized_pnl"] + settle + r["unrealized_pnl"] + inc - r["fees_usdc"]
            cap = capital_at_risk(oc_ts, oc, st_unix, as_of_unix)
            r["capital_deployed"] = cap
            r["roi"] = r["total_pnl"] / cap if cap > EPS else float("nan")
            # market-level pnl
            if not lw.empty:
                mp = lw[lw["category"].isin(["trading", "settlement"])].groupby("condition_id")[col].sum()
                mp = mp[mp.abs() > EPS]
            else:
                mp = pd.Series(dtype=float)
            if unred:
                mp = mp.add(pd.Series(unred, dtype=float), fill_value=0.0)
                mp = mp[mp.abs() > EPS]
            wins, losses = mp[mp > 0], mp[mp < 0]
            r["win_rate_market"] = float(len(wins) / len(mp)) if len(mp) else float("nan")
            r["profit_factor"] = (float(wins.sum() / -losses.sum()) if len(losses) else (PF_CAP if len(wins) else float("nan")))
            r["avg_win"] = float(wins.mean()) if len(wins) else float("nan")
            r["avg_loss"] = float(losses.mean()) if len(losses) else float("nan")
            r["dominance"], r["hhi"] = dominance_hhi(mp.values)
            # positions win rate
            if closed_positions is not None and not closed_positions.empty and "realized_pnl" in closed_positions:
                cp = closed_positions[closed_positions["wallet"] == w]
                r["win_rate_position"] = float((cp["realized_pnl"] > 0).mean()) if len(cp) else float("nan")
            elif not lots.empty:
                lt = lots[(lots["wallet"] == w) & (lots["close_ts"] >= st_unix) & (lots["close_ts"] <= as_of_unix)]
                if len(lt):
                    pp = (lt["qty"] * (lt["unit_proceeds"] - lt["unit_cost"])).groupby(lt["token_id"]).sum()
                    r["win_rate_position"] = float((pp > 0).mean())
                else:
                    r["win_rate_position"] = float("nan")
            else:
                r["win_rate_position"] = float("nan")
            # daily series
            if not lw.empty:
                pnl_rows = lw[lw["category"].isin(["trading", "settlement", "income", "fee"])].copy()
                pnl_rows["v"] = np.where(pnl_rows["category"].isin(["income", "fee"]), pnl_rows["cash_flow_usdc"], pnl_rows[col])
                day = pd.to_datetime(pnl_rows["ts_unix"], unit="s").dt.floor("D")
                daily = pnl_rows.groupby(day)["v"].sum()
                if len(daily):
                    lo = max(st.floor("D"), daily.index.min()) if st is not None else daily.index.min()
                    idx = pd.date_range(lo, as_of.floor("D"), freq="D")
                    daily = daily.reindex(idx, fill_value=0.0)
            else:
                daily = pd.Series(dtype=float)
            ann = int(mc.get("annualization_days", 365))
            r["sharpe_daily"], r["sortino_daily"] = sharpe_sortino(daily, ann)
            cum = daily.cumsum()
            r["max_drawdown"] = max_drawdown(cum.values)
            r["max_drawdown_frac"] = r["max_drawdown"] / cap if cap > EPS else float("nan")
            weekly = daily.resample("W").sum() if len(daily) else pd.Series(dtype=float)
            nz = weekly[weekly.abs() > EPS]
            r["consistency_weekly"] = float((nz > 0).mean()) if len(nz) else float("nan")
            # behaviour
            days = pd.to_datetime(tw["ts_unix"], unit="s").dt.floor("D")
            r["active_days"] = int(days.nunique())
            r["history_days"] = float((as_of_unix - first_ts) / 86400) if not np.isnan(first_ts) else float("nan")
            if not lots.empty:
                lt = lots[(lots["wallet"] == w) & (lots["close_ts"] >= st_unix) & (lots["close_ts"] <= as_of_unix)]
                hh = (lt["close_ts"] - lt["open_ts"]) / 3600.0
                r["hold_hours_p25"], r["hold_hours_median"], r["hold_hours_p75"] = (
                    (float(hh.quantile(0.25)), float(hh.median()), float(hh.quantile(0.75))) if len(hh) else (np.nan,) * 3)
                held = lt.loc[lt["close_kind"] == "REDEEM", "qty"].sum()
                tot_closed = lt["qty"].sum()
            else:
                r["hold_hours_p25"] = r["hold_hours_median"] = r["hold_hours_p75"] = float("nan")
                held = tot_closed = 0.0
            if not openp.empty:
                ru = openp[(openp["wallet"] == w) & (openp["status"] == "resolved_unredeemed")]["qty"].sum()
                held, tot_closed = held + ru, tot_closed + ru
            r["hold_to_resolution_ratio"] = float(held / tot_closed) if tot_closed > EPS else float("nan")
            known = tw[tw["role"].isin(["maker", "taker"])] if "role" in tw else tw.iloc[0:0]
            r["maker_ratio"] = float((known["role"] == "maker").mean()) if len(known) else float("nan")
            vol = tw["size"] * tw["price"]
            r["crypto_updown_share"] = float(vol[tw["condition_id"].isin(updown)].sum() / vol.sum()) if vol.sum() > EPS else float("nan")
            r["crypto_share"], r["crypto_share_known"] = share_all
            r["bilateral_ratio"] = bilateral_ratio(tw) if len(tw) else float("nan")
            r["timing_ratio"], r["late_ratio"] = timing_ratios(buys, mk if not mk.empty else None,
                                                               float(mc.get("timing_window_minutes", 4)),
                                                               float(mc.get("late_window_minutes", 2)))
            r["price_band_shares"] = json.dumps(price_band_shares(buys, bands))
            r["avg_entry_price"] = float((buys["size"] * buys["price"]).sum() / buys["size"].sum()) if buys["size"].sum() > EPS else float("nan")
            ts_sorted = np.sort(tw["ts_unix"].values)
            r["median_intertrade_s"] = float(np.median(np.diff(ts_sorted))) if len(ts_sorted) > 1 else float("nan")
            r["markets_traded"] = int(tw["condition_id"].nunique())
            r["computed_at_utc"] = pd.Timestamp.now(tz="UTC").tz_localize(None)
            rows.append(r)
    return pd.DataFrame(rows)
