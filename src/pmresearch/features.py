"""Strategy features and rule-based strategy labels (16 types).

The 16 label ids follow the user's own list of strategy types (docs/user_spec_20261216.md, section 5):
 1 跨平台价格套利            2 Polymarket 内部市场套利      3 YES/NO 互补合约定价偏差套利
 4 相关市场统计套利          5 现货价格与预测市场价格偏差    6 短周期加密涨跌预测
 7 高频及订单簿微观结构      8 自动化做市及价差捕获          9 流动性激励及奖励驱动
10 趋势跟踪及动量           11 均值回归                     12 临近结算时点的概率定价
13 新闻/事件/信息驱动       14 聪明钱跟踪及跟单             15 多策略组合及动态仓位管理
16 其他新模式（未分类：盈利强、但 1–15 都解释不了）

Every label is an INFERENCE or a HYPOTHESIS — never a fact. A label is a hypothesis when the data that would
support it is missing (e.g. no Binance reference for #5, no leader trades for #14, no price history for #10/#11,
no quotes from other venues for #1) or when the behaviour cannot be observed on Polymarket at all
(#1 the other venue's leg, #13 the news/information trigger, #16 a pattern nobody has explained yet).

confidence = (sum of weights of satisfied rules) / (sum of all rule weights); missing features count as not
satisfied and are listed in evidence_ref["missing_features"]. Labels #15 and #16 also have GATES (preconditions):
if a gate is not met the confidence is 0. #15 needs >= 2 strong data-supported labels among #1–#14; #16 needs
positive PnL and no data-supported label among #1–#15 reaching EXPLAINED_CONF.
"""

from __future__ import annotations

import json
import operator

import numpy as np
import pandas as pd

from pmresearch.config import Config

OPS = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt}

# The user's 16 strategy types (docs/user_spec_20261216.md §5), keyed by label_id.
USER_STRATEGY_TYPES_ZH: dict[int, str] = {
    1: "跨平台价格套利", 2: "Polymarket 内部市场套利", 3: "YES/NO 互补合约定价偏差套利", 4: "相关市场之间的统计套利",
    5: "加密货币现货价格与预测市场价格之间的偏差交易", 6: "短周期加密货币涨跌预测策略", 7: "高频交易及订单簿微观结构策略",
    8: "自动化做市及买卖价差捕获策略", 9: "流动性激励及奖励驱动策略", 10: "趋势跟踪及动量策略", 11: "均值回归策略",
    12: "临近结算时点的概率定价策略", 13: "新闻、事件及信息驱动策略", 14: "聪明钱跟踪及跟单策略",
    15: "多策略组合及动态仓位管理策略", 16: "其他由实际数据发现的新型盈利模式",
}

# label_id: (name, rules[(feature, op, threshold, weight)], required_data, always_hypothesis)
# Thresholds are tunable assumptions, not calibrated values.
LABEL_RULES: dict[int, tuple] = {
    1: ("cross_venue_price_arbitrage",          # other leg (Kalshi, Polymarket US, CEX options/perps) is off-platform
        [("venue_divergence_alignment", ">=", 0.6, 3), ("hold_to_resolution_ratio", ">=", 0.6, 1),
         ("bilateral_ratio", "<=", 0.3, 1), ("dominance", "<=", 0.2, 1)], ["external_venue_prices"], True),
    2: ("intra_polymarket_market_arbitrage",     # neg-risk sum / convert, same-platform inconsistencies
        [("negrisk_share", ">=", 0.5, 2), ("multi_outcome_event_share", ">=", 0.5, 2),
         ("split_merge_convert_share", ">=", 0.1, 1), ("hold_to_resolution_ratio", ">=", 0.5, 1)], ["market_meta"], False),
    3: ("complement_yes_no_pair_cost_arbitrage",
        [("bilateral_ratio", ">=", 0.6, 2), ("pair_cost_below1_share", ">=", 0.6, 2), ("pair_cost_mean", "<=", 0.99, 1),
         ("sell_ratio", "<=", 0.2, 1), ("hold_to_resolution_ratio", ">=", 0.5, 1)], [], False),
    4: ("correlated_markets_statistical_arbitrage",
        [("cross_cadence_overlap", ">=", 0.3, 2), ("bilateral_ratio", ">=", 0.3, 1), ("crypto_updown_share", ">=", 0.5, 1)],
        ["market_meta"], False),
    5: ("spot_vs_prediction_price_deviation",    # Binance/CEX lead vs Polymarket price (latency / oracle lag / fair value)
        [("ext_lag_alignment", ">=", 0.65, 3), ("crypto_updown_share", ">=", 0.5, 1), ("late_ratio", ">=", 0.2, 1),
         ("median_intertrade_s", "<=", 60, 1)], ["external_prices"], False),
    6: ("short_term_crypto_updown_directional",
        [("crypto_updown_share", ">=", 0.6, 2), ("short_cadence_share", ">=", 0.5, 1), ("bilateral_ratio", "<=", 0.3, 2),
         ("hold_to_resolution_ratio", ">=", 0.5, 1), ("late_snipe_share", "<=", 0.4, 1)], [], False),
    7: ("high_frequency_orderbook_microstructure",
        [("median_intertrade_s", "<=", 10, 2), ("hold_hours_median", "<=", 0.1, 2), ("roundtrip_market_share", ">=", 0.5, 1),
         ("sell_ratio", ">=", 0.3, 1)], [], False),
    8: ("automated_market_making_spread_capture",
        [("maker_ratio", ">=", 0.6, 2), ("sell_ratio", ">=", 0.3, 1), ("roundtrip_market_share", ">=", 0.3, 1),
         ("trades_per_active_day", ">=", 50, 1), ("dominance", "<=", 0.3, 1)], ["roles"], False),
    9: ("liquidity_incentive_reward_farming",
        [("rebate_income_share", ">=", 0.2, 2), ("maker_ratio", ">=", 0.6, 1), ("trades_per_active_day", ">=", 50, 1)],
        ["activity", "roles"], False),
    10: ("momentum_trend_following",
         [("momentum_share", ">=", 0.6, 3), ("sell_ratio", ">=", 0.2, 1)], ["price_history"], False),
    11: ("mean_reversion",
         [("meanrev_share", ">=", 0.6, 3), ("sell_ratio", ">=", 0.2, 1)], ["price_history"], False),
    12: ("near_resolution_probability_pricing",  # late buys at >=0.9 (favourite) or <=0.1 (tail), held to resolution
         [("late_extreme_share", ">=", 0.4, 3), ("late_ratio", ">=", 0.3, 1), ("hold_to_resolution_ratio", ">=", 0.7, 1)],
         ["market_times"], False),
    13: ("news_event_information_driven",       # the information trigger itself is not on-chain
         [("price_target_share", ">=", 0.5, 1), ("burstiness", ">=", 0.3, 2), ("hold_hours_median", ">=", 24, 1)],
         [], True),
    14: ("smart_money_copy_trading",
         [("copy_follow_share", ">=", 0.3, 3)], ["leader_trades"], False),
    15: ("multi_strategy_dynamic_sizing",        # gate: >= 2 strong data-supported labels among 1–14
         [("n_strong_labels", ">=", 2, 2), ("size_cv", ">=", 1.0, 1), ("markets_traded", ">=", 20, 1),
          ("active_days", ">=", 14, 1)], [], False),
    16: ("unclassified_novel_pattern",           # gate: profitable and not explained by any data-supported label 1–15
         [("profit_factor", ">=", 1.5, 1), ("consistency_weekly", ">=", 0.6, 1), ("sharpe_daily", ">=", 1.0, 1),
          ("trade_count", ">=", 50, 1), ("dominance", "<=", 0.5, 1)], [], True),
}

STRONG_LABEL_CONF = 0.6   # a data-supported (inference) label at or above this counts as a "strong" signature (#15)
EXPLAINED_CONF = 0.5      # a data-supported label at or above this "explains" the wallet (#16 gate)
# Gates: every gate must hold, otherwise confidence = 0 (the label is reported but not evaluated).
LABEL_GATES: dict[int, list[tuple]] = {
    15: [("n_strong_labels", ">=", 2)],
    16: [("total_pnl", ">", 0), ("max_other_conf", "<", EXPLAINED_CONF)],
}
META_FEATURES = ("n_strong_labels", "max_other_conf")

# Label names used before 2026-12-16 -> current label_id (for reading older strategy_labels rows).
LEGACY_LABEL_MAP: dict[str, int] = {
    "short_term_crypto_updown_directional": 6, "pair_cost_arbitrage_both_sides": 3,
    "market_making_liquidity_provision": 8, "maker_rebate_and_rewards_farming": 9,
    "latency_oracle_lag_vs_external_spot": 5, "late_window_near_certain_sniping": 12,
    "cheap_tail_lottery_buying": 12,            # late part -> #12; whole-window tail buying stays a feature (tail_buy_share)
    "momentum_trend_following": 10, "mean_reversion": 11, "cross_market_correlated_arbitrage": 4,
    "negrisk_multi_outcome_sum_arbitrage": 2, "event_news_driven": 13, "copy_trading_whale_following": 14,
    "hedging_with_external_perps_options": 1, "high_frequency_scalping": 7,
    "long_horizon_conviction_price_target": 13,
}


def _isnan(v) -> bool:
    return v is None or (isinstance(v, float) and np.isnan(v))


# ----------------------------------------------------------------------------- feature computation
def pair_cost_stats(trades: pd.DataFrame) -> tuple[float, float]:
    """For markets where the wallet bought >=2 outcomes: pair_cost = sum over outcomes of buy VWAP
    (binary markets: VWAP_yes + VWAP_no). Returns (mean pair cost, share of such markets with pair cost < 1)."""
    b = trades[trades["side"] == "BUY"]
    if b.empty:
        return float("nan"), float("nan")
    key = "outcome_index" if b["outcome_index"].notna().all() else "token_id"
    vw = b.assign(n=b["size"] * b["price"]).groupby(["condition_id", key]).agg(n=("n", "sum"), q=("size", "sum"))
    vw["vwap"] = vw["n"] / vw["q"]
    per = vw.groupby(level=0).agg(k=("vwap", "size"), pc=("vwap", "sum"))
    per = per[per["k"] >= 2]
    if per.empty:
        return float("nan"), float("nan")
    return float(per["pc"].mean()), float((per["pc"] < 1.0).mean())


def _price_change_shares(buys: pd.DataFrame, ph: pd.DataFrame | None, lookback_s: int = 300,
                         thr: float = 0.02) -> tuple[float, float]:
    """momentum_share: share of buys preceded by a price RISE > thr over lookback; meanrev_share: after a FALL.
    Uses only price_history points at or before each buy (no look-ahead)."""
    if ph is None or ph.empty or buys.empty:
        return float("nan"), float("nan")
    up = down = n = 0
    for tok, grp in buys.groupby("token_id"):
        p = ph[ph["token_id"].astype(str) == str(tok)].sort_values("ts_unix")
        if len(p) < 2:
            continue
        ts, px = p["ts_unix"].values, p["price"].values
        for t in grp["ts_unix"].values:
            i_now = np.searchsorted(ts, t, side="right") - 1
            i_then = np.searchsorted(ts, t - lookback_s, side="right") - 1
            if i_now < 0 or i_then < 0 or i_now == i_then:
                continue
            d = px[i_now] - px[i_then]
            n += 1
            up += d > thr
            down += d < -thr
    return (float(up / n), float(down / n)) if n else (float("nan"), float("nan"))


def _ext_lag_alignment(buys: pd.DataFrame, markets: pd.DataFrame, klines: pd.DataFrame | None,
                       lookback_s: int = 120, min_move_bps: float = 5.0) -> float:
    """Share of up/down buys whose direction matches the underlying's Binance move over the prior lookback
    (Up bought after a rise, Down after a fall). Only klines closed at or before the buy are used."""
    if klines is None or klines.empty or buys.empty or markets is None or markets.empty:
        return float("nan")
    m = markets[["condition_id", "crypto_asset", "is_updown"]].drop_duplicates("condition_id")
    j = buys.merge(m, on="condition_id", how="left")
    j = j[(j["is_updown"] == True) & j["crypto_asset"].notna() & j["outcome"].notna()]  # noqa: E712
    hits = n = 0
    for asset, grp in j.groupby("crypto_asset"):
        k = klines[klines["symbol"].str.startswith(str(asset))].sort_values("close_time_ms")
        if len(k) < 2:
            continue
        ct, close = k["close_time_ms"].values // 1000, k["close"].values
        for t, outcome in zip(grp["ts_unix"].values, grp["outcome"].str.lower().values):
            i_now = np.searchsorted(ct, t, side="right") - 1
            i_then = np.searchsorted(ct, t - lookback_s, side="right") - 1
            if i_now < 0 or i_then < 0 or i_now == i_then:
                continue
            ret_bps = (close[i_now] / close[i_then] - 1) * 1e4
            if abs(ret_bps) < min_move_bps or outcome not in ("up", "down"):
                continue
            n += 1
            hits += (ret_bps > 0 and outcome == "up") or (ret_bps < 0 and outcome == "down")
    return float(hits / n) if n else float("nan")


def _copy_follow_share(buys: pd.DataFrame, leaders: pd.DataFrame | None, max_lag_s: int = 120) -> float:
    if leaders is None or leaders.empty or buys.empty:
        return float("nan")
    lb = leaders[(leaders["side"] == "BUY") & (~leaders["wallet"].isin(buys["wallet"].unique()))]
    hits = 0
    for tok, grp in buys.groupby("token_id"):
        lt = np.sort(lb.loc[lb["token_id"] == tok, "ts_unix"].values)
        for t in grp["ts_unix"].values:
            i = np.searchsorted(lt, t, side="left") - 1
            hits += i >= 0 and 0 < t - lt[i] <= max_lag_s
    return float(hits / len(buys))


def compute_features(trades: pd.DataFrame, metrics_row: dict, markets: pd.DataFrame | None = None,
                     activity: pd.DataFrame | None = None, price_history: pd.DataFrame | None = None,
                     klines: pd.DataFrame | None = None, leader_trades: pd.DataFrame | None = None,
                     cfg: Config | None = None) -> dict:
    """Features for one wallet & window. `trades` must already be restricted to that wallet/window."""
    f = {k: metrics_row.get(k) for k in ("crypto_updown_share", "bilateral_ratio", "hold_to_resolution_ratio",
                                         "maker_ratio", "dominance", "late_ratio", "median_intertrade_s",
                                         "avg_entry_price", "win_rate_market", "volume_usdc", "sharpe_daily",
                                         "hold_hours_median", "total_pnl", "active_days", "trade_count",
                                         "profit_factor", "consistency_weekly", "markets_traded", "roi")}
    avail = {"roles": not _isnan(f.get("maker_ratio")), "activity": activity is not None and not activity.empty,
             "external_prices": klines is not None and not klines.empty,
             "price_history": price_history is not None and not price_history.empty,
             "leader_trades": leader_trades is not None and not leader_trades.empty,
             "external_venue_prices": False,   # no collector for other venues' quotes yet (#1)
             "market_meta": markets is not None and not markets.empty,
             "market_times": markets is not None and not markets.empty and markets["end_date"].notna().any()}
    t = trades
    n = len(t)
    buys = t[t["side"] == "BUY"]
    vol = t["size"] * t["price"]
    bvol = buys["size"] * buys["price"]
    f["sell_ratio"] = float((t["side"] == "SELL").mean()) if n else float("nan")
    f["trades_per_active_day"] = n / f["active_days"] if f.get("active_days") else float("nan")
    f["trades_per_market"] = n / t["condition_id"].nunique() if n else float("nan")
    both = t.groupby("token_id")["side"].nunique()
    f["roundtrip_market_share"] = float((both >= 2).mean()) if len(both) else float("nan")
    f["pair_cost_mean"], f["pair_cost_below1_share"] = pair_cost_stats(t) if n else (float("nan"),) * 2
    f["tail_buy_share"] = float(bvol[buys["price"] <= 0.10].sum() / bvol.sum()) if bvol.sum() > 0 else float("nan")
    # dispersion of trade size (USDC): high values suggest dynamic position sizing (#15)
    f["size_cv"] = float(vol.std(ddof=1) / vol.mean()) if n >= 2 and vol.mean() > 0 else float("nan")
    # quotes from other venues (Kalshi, Polymarket US, CEX options) are not collected yet -> #1 stays a hypothesis
    f["venue_divergence_alignment"] = float("nan")
    mk = markets if avail["market_meta"] else None
    if mk is not None:
        mm = mk.drop_duplicates("condition_id").set_index("condition_id")
        cad = t["condition_id"].map(mm["cadence_minutes"]) if "cadence_minutes" in mm else pd.Series(np.nan, index=t.index)
        f["short_cadence_share"] = float(vol[cad <= 60].sum() / vol.sum()) if vol.sum() > 0 else float("nan")
        crypto = t["condition_id"].map(mm["is_crypto"]).fillna(False).astype(bool)
        updown = t["condition_id"].map(mm["is_updown"]).fillna(False).astype(bool)
        f["price_target_share"] = float(vol[crypto & ~updown].sum() / vol.sum()) if vol.sum() > 0 else float("nan")
        neg = t["condition_id"].map(mm["neg_risk"]).fillna(False).astype(bool)
        f["negrisk_share"] = float(vol[neg].sum() / vol.sum()) if vol.sum() > 0 else float("nan")
        bn = buys[buys["condition_id"].map(mm["neg_risk"]).fillna(False).astype(bool)]
        if not bn.empty and "event_slug" in bn:
            per_ev = bn.groupby("event_slug")["condition_id"].nunique()
            f["multi_outcome_event_share"] = float((per_ev >= 3).mean())
        else:
            f["multi_outcome_event_share"] = float("nan")
        end = pd.to_datetime(buys["condition_id"].map(mm["end_date"]))
        secs_left = (end - pd.to_datetime(buys["ts_unix"], unit="s")).dt.total_seconds()
        late_min = float((cfg.get("metrics.late_window_minutes", 2) if cfg else 2))
        in_late = secs_left.between(0, late_min * 60)
        snipe = (buys["price"] >= 0.9) & in_late
        tail_late = (buys["price"] <= 0.1) & in_late
        known_end = bvol.sum() > 0 and secs_left.notna().any()
        f["late_snipe_share"] = float(bvol[snipe].sum() / bvol.sum()) if known_end else float("nan")
        f["late_tail_share"] = float(bvol[tail_late].sum() / bvol.sum()) if known_end else float("nan")
        f["late_extreme_share"] = (f["late_snipe_share"] + f["late_tail_share"]) if known_end else float("nan")
        asset = t["condition_id"].map(mm["crypto_asset"])
        hour = pd.to_datetime(t["ts_unix"], unit="s").dt.floor("h")
        g = pd.DataFrame({"asset": asset, "hour": hour, "cad": cad}).dropna()
        if not g.empty:
            multi = g.groupby(["asset", "hour"])["cad"].nunique()
            f["cross_cadence_overlap"] = float((multi >= 2).mean())
        else:
            f["cross_cadence_overlap"] = float("nan")
    else:
        for k in ("short_cadence_share", "price_target_share", "negrisk_share", "multi_outcome_event_share",
                  "late_snipe_share", "late_tail_share", "late_extreme_share", "cross_cadence_overlap"):
            f[k] = float("nan")
    if n:
        ts = np.sort(t["ts_unix"].values)
        j = np.searchsorted(ts, ts + 600, side="right")
        f["burstiness"] = float((j - np.arange(len(ts))).max() / n)
    else:
        f["burstiness"] = float("nan")
    if avail["activity"]:
        inc = activity[activity["type"].isin(["MAKER_REBATE", "REWARD", "TAKER_REBATE"])]["usdc_size"].sum()
        tp = abs(f.get("total_pnl") or 0.0)
        f["rebate_income_share"] = float(inc / tp) if tp > 0 else float("nan")
        typ = activity["type"].astype(str).str.upper()
        smc = typ.isin(["SPLIT", "MERGE", "CONVERSION"]).sum()
        denom = smc + (typ == "TRADE").sum()
        f["split_merge_convert_share"] = float(smc / denom) if denom else float("nan")
    else:
        f["rebate_income_share"] = float("nan")
        f["split_merge_convert_share"] = float("nan")
    f["momentum_share"], f["meanrev_share"] = _price_change_shares(buys, price_history)
    f["ext_lag_alignment"] = _ext_lag_alignment(buys, mk, klines)
    f["copy_follow_share"] = _copy_follow_share(buys, leader_trades)
    f["_available"] = avail
    return f


def _eval_label(lid: int, features: dict, avail: dict) -> dict:
    """Evaluate one label's gates and weighted rules against a feature dict."""
    name, rules, required, always_hyp = LABEL_RULES[lid]
    gate_ev, gate_ok = [], True
    for feat, op, thr in LABEL_GATES.get(lid, []):
        v = features.get(feat)
        ok = (not _isnan(v)) and bool(OPS[op](float(v), thr))
        gate_ok = gate_ok and ok
        gate_ev.append({"feature": feat, "value": None if _isnan(v) else round(float(v), 6), "rule": f"{op} {thr}",
                        "satisfied": ok})
    tot = sum(r[3] for r in rules)
    got, evidence, missing = 0.0, [], []
    for feat, op, thr, wgt in rules:
        v = features.get(feat)
        if _isnan(v):
            missing.append(feat)
            evidence.append({"feature": feat, "value": None, "rule": f"{op} {thr}", "satisfied": False})
            continue
        ok = bool(OPS[op](float(v), thr))
        got += wgt if ok else 0.0
        evidence.append({"feature": feat, "value": round(float(v), 6), "rule": f"{op} {thr}", "satisfied": ok})
    conf = (got / tot if tot else 0.0) if gate_ok else 0.0
    missing_data = [r for r in required if not avail.get(r, False)]
    hyp = always_hyp or bool(missing_data) or (len(missing) * 2 > len(rules))
    claim = "hypothesis" if hyp else "inference"
    assert claim != "fact"
    note = []
    if always_hyp:
        note.append("key evidence not observable on Polymarket")
    if gate_ev and not gate_ok:
        note.append("gate not met -> confidence 0")
    return {"label_id": lid, "label": name, "user_type_zh": USER_STRATEGY_TYPES_ZH[lid],
            "confidence": round(conf, 4), "claim_type": claim,
            "evidence_ref": json.dumps({"user_type": USER_STRATEGY_TYPES_ZH[lid], "gates": gate_ev, "rules": evidence,
                                        "missing_features": missing, "missing_data": missing_data,
                                        "note": "; ".join(note)}, ensure_ascii=False)}


def _evaluate(features: dict) -> tuple[list[dict], dict]:
    """All 16 labels (unfiltered) plus the meta features used by the gates of #15 and #16.
    Labels 1–14 are evaluated first; #15 uses n_strong_labels (data-supported labels 1–14 with
    confidence >= STRONG_LABEL_CONF); #16 uses max_other_conf (highest data-supported confidence among 1–15).
    Hypothesis labels never count as an explanation, because their key evidence is missing or unobservable."""
    avail = features.get("_available", {})
    f = dict(features)
    out = [_eval_label(lid, f, avail) for lid in sorted(LABEL_RULES) if lid < 15]
    f["n_strong_labels"] = float(sum(1 for x in out if x["claim_type"] == "inference"
                                     and x["confidence"] >= STRONG_LABEL_CONF))
    out.append(_eval_label(15, f, avail))
    f["max_other_conf"] = float(max([x["confidence"] for x in out if x["claim_type"] == "inference"], default=0.0))
    out.append(_eval_label(16, f, avail))
    return out, {k: f[k] for k in META_FEATURES}


def label_strategies(features: dict, min_confidence: float = 0.0) -> list[dict]:
    """Apply LABEL_RULES (with gates). Returns label dicts with confidence, claim_type and evidence."""
    out, _ = _evaluate(features)
    return sorted([x for x in out if x["confidence"] >= min_confidence], key=lambda x: -x["confidence"])


def label_all(trades: pd.DataFrame, metrics: pd.DataFrame, cfg: Config, markets: pd.DataFrame | None = None,
              activity: pd.DataFrame | None = None, price_history: pd.DataFrame | None = None,
              klines: pd.DataFrame | None = None, leader_trades: pd.DataFrame | None = None,
              min_confidence: float = 0.0) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Features + labels for every metrics row (wallet x window). Returns (features_df, labels_df)."""
    feats, labels = [], []
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    for r in metrics.to_dict("records"):
        w = r["wallet"]
        st = r.get("window_start_utc")
        st_unix = int(pd.Timestamp(st).timestamp()) if st is not None and not pd.isna(st) else -10**12
        end_unix = int(pd.Timestamp(r["as_of_utc"]).timestamp())
        tw = trades[(trades["wallet"] == w) & trades["ts_unix"].between(st_unix, end_unix)]
        aw = None
        if activity is not None and not activity.empty:
            aw = activity[(activity["wallet"] == w) & activity["ts_unix"].between(st_unix, end_unix)]
        f = compute_features(tw, r, markets, aw, price_history, klines, leader_trades, cfg)
        all_labels, meta = _evaluate(f)
        feats.append({"wallet": w, "window_name": r["window_name"],
                      **{k: v for k, v in f.items() if not k.startswith("_")}, **meta})
        for lab in sorted(all_labels, key=lambda x: -x["confidence"]):
            if lab["confidence"] >= min_confidence:
                labels.append({"wallet": w, "window_name": r["window_name"], **lab, "computed_at_utc": now})
    return pd.DataFrame(feats), pd.DataFrame(labels)
