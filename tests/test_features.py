# SYNTHETIC TEST FIXTURE — not real Polymarket data
from __future__ import annotations

import json

import pandas as pd

from fixtures.synthetic import T0, T0_UNIX, W1, W2, tokens_for, trade, updown_market
from pmresearch.features import LABEL_RULES, LEGACY_LABEL_MAP, USER_STRATEGY_TYPES_ZH, label_all, label_strategies
from pmresearch.metrics import compute_metrics
from pmresearch.pnl import build_events, maps_from_markets, run_ledger


def _pair_arb_world():
    mks, trs = [], []
    for i in range(12):
        start = T0 + pd.Timedelta(minutes=15 * i)
        cid = f"c{i}"
        mks.append(updown_market(cid, start, winner=i % 2))
        ts = int(start.timestamp()) + 30
        trs += [trade(W1, cid, f"{cid}-up", 0, "BUY", 50, 0.47, ts, role="maker"),
                trade(W1, cid, f"{cid}-down", 1, "BUY", 50, 0.49, ts + 5, role="maker")]
        # W2: one-sided late favourite buyer
        trs.append(trade(W2, cid, f"{cid}-up" if i % 2 == 0 else f"{cid}-down", i % 2, "BUY", 20, 0.95,
                         int((start + pd.Timedelta(minutes=14)).timestamp()), role="taker"))
    return pd.DataFrame(mks), pd.DataFrame(trs)


def test_labels_are_never_facts_and_pair_arb_is_detected(cfg):
    mk, tr = _pair_arb_world()
    ct, win = maps_from_markets(mk, tokens_for(mk))
    led = run_ledger(build_events(None, tr), ct, win, {})
    m = compute_metrics(tr, led, mk, cfg, as_of=T0 + pd.Timedelta(days=1), windows=["all"])
    feats, labels = label_all(tr, m, cfg, mk)
    assert len(LABEL_RULES) == 16
    assert set(labels["claim_type"]) <= {"inference", "hypothesis"}
    w1 = labels[labels["wallet"] == W1].sort_values("confidence", ascending=False)
    assert w1.iloc[0]["label"] == "complement_yes_no_pair_cost_arbitrage" and w1.iloc[0]["label_id"] == 3
    assert w1.iloc[0]["claim_type"] == "inference" and w1.iloc[0]["confidence"] >= 0.8
    ev = json.loads(w1.iloc[0]["evidence_ref"])
    assert {r["feature"] for r in ev["rules"]} >= {"bilateral_ratio", "pair_cost_below1_share"}
    # without Binance klines the latency label can only be a hypothesis
    lat = labels[(labels["wallet"] == W1) & (labels["label_id"] == 5)].iloc[0]
    assert lat["claim_type"] == "hypothesis" and "external_prices" in json.loads(lat["evidence_ref"])["missing_data"]
    w2 = labels[labels["wallet"] == W2].sort_values("confidence", ascending=False)
    assert w2.iloc[0]["label"] == "near_resolution_probability_pricing" and w2.iloc[0]["label_id"] == 12
    f1 = feats.set_index("wallet").loc[W1]
    assert abs(f1["pair_cost_mean"] - 0.96) < 1e-9 and f1["pair_cost_below1_share"] == 1.0


def test_unobservable_labels_stay_hypotheses(cfg):
    mk, tr = _pair_arb_world()
    ct, win = maps_from_markets(mk, tokens_for(mk))
    led = run_ledger(build_events(None, tr), ct, win, {})
    m = compute_metrics(tr, led, mk, cfg, as_of=T0 + pd.Timedelta(days=1), windows=["all"])
    _, labels = label_all(tr, m, cfg, mk)
    for lid in (1, 13, 16):  # cross-venue (other leg off-platform), news/information trigger, novel pattern
        assert set(labels.loc[labels["label_id"] == lid, "claim_type"]) == {"hypothesis"}


def test_label_ids_follow_user_strategy_list():
    assert sorted(LABEL_RULES) == list(range(1, 17)) == sorted(USER_STRATEGY_TYPES_ZH)
    assert USER_STRATEGY_TYPES_ZH[3] == "YES/NO 互补合约定价偏差套利" and USER_STRATEGY_TYPES_ZH[16].startswith("其他")
    assert len({v[0] for v in LABEL_RULES.values()}) == 16
    assert set(LEGACY_LABEL_MAP.values()) <= set(LABEL_RULES)


def _feats(**kw):
    base = {"_available": {"roles": True, "activity": True, "external_prices": True, "price_history": True,
                           "leader_trades": True, "market_meta": True, "market_times": True}}
    base.update(kw)
    return base


def test_multi_strategy_gate_needs_two_strong_signatures():
    pair = dict(bilateral_ratio=0.9, pair_cost_below1_share=0.9, pair_cost_mean=0.97, sell_ratio=0.0,
                hold_to_resolution_ratio=0.9)
    late = dict(late_extreme_share=0.6, late_ratio=0.5)
    sizing = dict(size_cv=1.5, markets_traded=40, active_days=30)
    one = {x["label_id"]: x for x in label_strategies(_feats(**pair, **sizing))}
    assert one[3]["confidence"] >= 0.6 and one[15]["confidence"] == 0.0
    assert json.loads(one[15]["evidence_ref"])["gates"][0]["satisfied"] is False
    two = {x["label_id"]: x for x in label_strategies(_feats(**pair, **late, **sizing))}
    assert two[12]["confidence"] >= 0.6 and two[15]["confidence"] == 1.0 and two[15]["claim_type"] == "inference"


def test_novel_pattern_needs_unexplained_profit():
    profit = dict(total_pnl=5000.0, profit_factor=2.0, consistency_weekly=0.8, sharpe_daily=2.5, trade_count=400,
                  dominance=0.1)
    lab = {x["label_id"]: x for x in label_strategies(_feats(**profit))}
    assert lab[16]["confidence"] == 1.0 and lab[16]["claim_type"] == "hypothesis"
    # the same profit explained by a data-supported pair-cost signature is not "novel"
    pair = dict(bilateral_ratio=0.9, pair_cost_below1_share=0.9, pair_cost_mean=0.97, sell_ratio=0.0,
                hold_to_resolution_ratio=0.9)
    lab2 = {x["label_id"]: x for x in label_strategies(_feats(**profit, **pair))}
    assert lab2[3]["claim_type"] == "inference" and lab2[16]["confidence"] == 0.0
    # a losing wallet is never flagged as a novel profitable pattern
    lab3 = {x["label_id"]: x for x in label_strategies(_feats(**{**profit, "total_pnl": -10.0}))}
    assert lab3[16]["confidence"] == 0.0
