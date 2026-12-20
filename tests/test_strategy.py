"""Strategy package: book proxies, fill model, rules R1/R2, risk R3-R5, settlement, replay, summaries."""

import numpy as np
import pandas as pd
import pytest

from pmresearch.strategy.core import Book, MarketMeta, SimBroker
from pmresearch.strategy.engine import StrategyEngine
from pmresearch.strategy.params import load_params
from pmresearch.strategy.replay import run_replay
from pmresearch.strategy.report import frames, pair_breakdown, summarize

T0 = 1_797_000_000.0          # a round end (unix seconds)


def meta(cid="m", cadence="5m", end=T0, asset="BTC"):
    secs = {"5m": 300, "15m": 900, "1h": 3600}[cadence]
    return MarketMeta(cid, ["t0", "t1"], end_ts=end, start_ts=end - secs, cadence=cadence, asset=asset,
                      family=f"crypto_updown_{asset.lower()}_{cadence}")


def params(**sections):
    off = {"pair": {"enabled": False}, "favorite": {"enabled": False}, "mid": {"enabled": False}}
    for k, v in sections.items():
        off.setdefault(k, {}).update(v)
    return load_params(None, off)


class Fee:
    def fee(self, shares, price, maker=False, ts_ms=None, family=None):
        return 0.0 if maker else shares * 0.07 * price * (1 - price)


def test_book_mirrors_both_outcomes():
    b = Book()
    b.on_print(0, "BUY", 0.62, 10)
    assert b.ask[0] == 0.62 and b.bid[1] == pytest.approx(0.38)
    b.on_print(1, "BUY", 0.40, 11)        # someone buys Down at 0.40 -> Up bid 0.60
    assert b.bid[0] == pytest.approx(0.60) and b.ask[1] == 0.40
    assert b.leader() == 0 and b.price(0) == pytest.approx(0.61) and b.age(15) == 4


def test_maker_fill_through_at_price_and_mirror():
    m = meta()
    br = SimBroker(queue_share=0.3, latency_ms=0)
    o = br.place(m, 0, 0.88, 10, "maker", "R2", "favorite", now=100)
    br.on_print(m, 0, "SELL", 0.88, 5, ts=100)              # same second as placement: ignored
    assert o.filled == 0
    br.on_print(m, 0, "SELL", 0.88, 5, ts=101)              # at our price: 30% of the print
    assert o.filled == pytest.approx(1.5)
    br.on_print(m, 0, "BUY", 0.87, 50, ts=102)              # a buyer of our outcome does not fill a bid
    assert o.filled == pytest.approx(1.5)
    br.on_print(m, 1, "BUY", 0.15, 4, ts=103)               # mirror: Down bought at 0.15 = Up sold at 0.85 < 0.88
    assert o.filled == pytest.approx(5.5) and o.cost == pytest.approx(5.5 * 0.88)
    br.on_print(m, 0, "SELL", 0.80, 100, ts=104)
    assert o.status == "filled" and o.filled == 10 and br.pos[("m", 0, "R2")]["qty"] == 10


def test_taker_fill_latency_fee_and_expiry():
    m = meta()

    class Delay:
        def delay_ms(self, ts_ms, family):
            return 2000
    br = SimBroker(fee_model=Fee(), delay_model=Delay(), latency_ms=1000, taker_ttl_s=5)
    o = br.place(m, 0, 0.95, 10, "taker", "R2", "favorite", now=100)
    assert o.active_ts == 103
    br.on_print(m, 0, "BUY", 0.90, 4, ts=102)               # before latency + delay
    assert o.filled == 0
    br.on_print(m, 1, "SELL", 0.08, 4, ts=103)              # mirror: Up ask = 0.92
    assert o.filled == 4 and o.cost == pytest.approx(4 * 0.92) and o.fees == pytest.approx(4 * 0.07 * 0.92 * 0.08)
    br.on_print(m, 0, "BUY", 0.97, 4, ts=104)               # above the limit
    assert o.filled == 4
    assert br.expire(109) and o.status == "expired"


def test_settlement_pnl_and_daily_realized():
    m = meta()
    br = SimBroker(latency_ms=0)
    o = br.place(m, 0, 0.90, 10, "maker", "R2", "favorite", now=100)
    br.on_print(m, 0, "SELL", 0.85, 10, ts=101)
    rows = br.settle(m, winner=1, ts=T0 + 60)
    assert rows[0]["pnl"] == pytest.approx(-9.0) and br.realized_today(T0 + 60) == pytest.approx(-9.0)
    assert br.settle(m, winner=1, ts=T0 + 61) == [] and o.status == "filled"


def _feed(eng, cid, prints):
    for ts, o, side, px, sz in prints:
        eng.on_print(cid, o, side, px, sz, ts)


def test_r2_maker_window_band_once_and_cancel_near_end():
    eng = StrategyEngine(params(favorite={"enabled": True}))
    m = meta()
    eng.add_market(m)
    _feed(eng, "m", [(T0 - 400, 0, "SELL", 0.90, 5)])       # outside the last 300 s
    assert not eng.broker.orders
    _feed(eng, "m", [(T0 - 200, 0, "SELL", 0.80, 5)])       # leader bid below the band
    assert not eng.broker.orders
    _feed(eng, "m", [(T0 - 150, 0, "SELL", 0.88, 5), (T0 - 140, 0, "BUY", 0.90, 5)])
    (o,) = eng.broker.orders.values()
    assert o.outcome == 0 and o.price == 0.88 and o.order_type == "maker"
    _feed(eng, "m", [(T0 - 100, 0, "SELL", 0.89, 5)])       # no second order in the same market
    assert len(eng.broker.orders) == 1
    eng.on_tick(T0 - 5)
    assert o.status == "cancelled"
    assert any(j["action"] == "cancel" and j["reason"].startswith("R5") for j in eng.journal)


def test_r2_skips_other_cadences_and_never_crosses():
    eng = StrategyEngine(params(favorite={"enabled": True, "improve_ticks": 5}))
    eng.add_market(meta("a", cadence="15m"))
    eng.add_market(meta("b"))
    _feed(eng, "a", [(T0 - 100, 0, "SELL", 0.90, 5)])
    _feed(eng, "b", [(T0 - 101, 0, "BUY", 0.90, 1), (T0 - 100, 0, "SELL", 0.88, 5)])
    (o,) = eng.broker.orders.values()
    assert o.cid == "b" and o.price == pytest.approx(0.89)   # 0.88 + 5 ticks, capped one tick under the 0.90 ask


def test_r1_pair_legs_timeout_and_breakdown():
    p = params(pair={"enabled": True, "cadences": ["5m"], "leg_timeout_s_5m": 30})
    eng = StrategyEngine(p)
    m = meta()
    eng.add_market(m)
    start = m.start_ts
    _feed(eng, "m", [(start + 20, 1, "SELL", 0.30, 5)])     # Down bid 0.30 (cheap leg), 20 s after the start
    (o1,) = eng.broker.orders.values()
    assert o1.outcome == 1 and o1.price == 0.30 and o1.tag == "pair_leg1"
    _feed(eng, "m", [(start + 25, 1, "SELL", 0.29, 4)])     # first leg fills 4 (through)
    o2 = [o for o in eng.broker.orders.values() if o.tag == "pair_leg2"][0]
    assert o1.status == "cancelled" and o2.outcome == 0 and o2.price == pytest.approx(0.65) and o2.size == 4
    _feed(eng, "m", [(start + 30, 0, "SELL", 0.64, 1)])     # second leg fills 1
    eng.on_tick(start + 60)                                  # 35 s after the first fill > 30 s timeout
    assert o2.status == "cancelled"
    eng.settle("m", 1, T0 + 60)                              # Down won: unhedged Down legs pay
    fr = frames(eng)
    pb = pair_breakdown(fr).iloc[0]
    assert pb["rounds_first_leg_filled"] == 1 and pb["rounds_completed"] == 0 and pb["unhedged_shares"] == 3
    assert pb["pnl_total"] == pytest.approx(4 * 1 - 4 * 0.30 - 1 * 0.65)
    assert pb["pnl_completed_sets"] == pytest.approx(1 * (1 - 0.30 - 0.65))


def test_risk_r3_r4_r5():
    p = params(mid={"enabled": True, "min_price": 0.2, "max_price": 0.4, "cadences": ["5m"]},
               risk={"max_usdc_per_market": 3.0, "stale_price_s": 30})
    eng = StrategyEngine(p)
    eng.add_market(meta())
    _feed(eng, "m", [(T0 - 100, 1, "SELL", 0.25, 5)])        # Down bid 0.25, Up leads at 0.75 -> band misses
    assert not eng.broker.orders
    # a leader below 0.30 is impossible, so test R3 directly through the risk manager
    from pmresearch.strategy.rules import Ctx, Intent
    ctx = Ctx(T0 - 100, eng.markets["m"], eng.books["m"], eng.broker, p)
    ok, why = eng.risk.approve(Intent("place", "R6", "x", "m", outcome=1, price=0.25, size=10), ctx)
    assert not ok and why.startswith("R3")
    ok, why = eng.risk.approve(Intent("place", "R6", "x", "m", outcome=0, price=0.75, size=10), ctx)
    assert not ok and "market exposure" in why                 # 7.5 > 3 USDC
    ok, why = eng.risk.approve(Intent("place", "R6", "x", "m", outcome=0, price=0.75, size=20), ctx)
    assert not ok and "fixed size" in why
    late = Ctx(T0 - 5, eng.markets["m"], eng.books["m"], eng.broker, p)
    assert eng.risk.approve(Intent("place", "R6", "x", "m", outcome=0, price=0.75, size=1), late)[1].startswith("R5")
    stale = Ctx(T0 - 60, eng.markets["m"], eng.books["m"], eng.broker, p)          # prices 40 s old
    assert "old" in eng.risk.approve(Intent("place", "R6", "x", "m", outcome=0, price=0.75, size=1), stale)[1]


def test_daily_loss_stop_cancels_and_blocks():
    p = params(favorite={"enabled": True}, risk={"daily_loss_stop_usdc": 5.0})
    eng = StrategyEngine(p)
    a, b = meta("a", end=T0), meta("b", end=T0 + 300)
    eng.add_market(a)
    eng.add_market(b)
    _feed(eng, "a", [(T0 - 100, 0, "SELL", 0.90, 5), (T0 - 90, 0, "SELL", 0.80, 20)])
    eng.settle("a", 1, T0 + 1)                               # lost 10 * 0.90 = -9 <= -5
    _feed(eng, "b", [(T0 + 100, 0, "SELL", 0.90, 5)])
    assert not [o for o in eng.broker.orders.values() if o.cid == "b"]
    assert any(j["action"] == "reject" and "daily loss stop" in j["reason"] for j in eng.journal)


def test_replay_end_to_end_and_summary():
    ends = [T0, T0 + 300, T0 + 600]
    mk = pd.DataFrame([{"condition_id": f"c{i}", "end_date": pd.Timestamp(e, unit="s"), "start_date": None,
                        "is_crypto": True, "is_updown": True, "cadence": "5m", "crypto_asset": "BTC",
                        "token_ids": '["a", "b"]', "outcomes": '["Up", "Down"]', "winning_outcome_index": w,
                        "question": "q"} for i, (e, w) in enumerate(zip(ends, [0, 0, 1]))])
    tr = []
    for i, e in enumerate(ends):
        tr += [{"trade_uid": f"{i}a", "condition_id": f"c{i}", "side": "SELL", "outcome_index": 0, "price": 0.90,
                "size": 5, "ts_unix": int(e - 120)},
               {"trade_uid": f"{i}b", "condition_id": f"c{i}", "side": "SELL", "outcome_index": 0, "price": 0.85,
                "size": 20, "ts_unix": int(e - 60)}]
    eng = run_replay(params(favorite={"enabled": True}), mk, pd.DataFrame(tr))
    fr = frames(eng)
    sm = summarize(fr, split_ts=T0 + 300, label="t").set_index("period")
    assert sm.loc["all", "rounds_filled"] == 3 and sm.loc["all", "fill_rate"] == 1.0
    assert sm.loc["all", "pnl"] == pytest.approx(2 * 10 * 0.10 - 10 * 0.90)
    assert sm.loc["all", "cents_per_share"] == pytest.approx(100 * (2 - 9) / 30)
    assert sm.loc["out_of_sample", "rounds_filled"] == 1 and sm.loc["in_sample", "rounds_filled"] == 2
    assert np.isfinite(sm.loc["all", "per_round_se"])


def test_fill_rate_counts_unfilled_rounds():
    eng = StrategyEngine(params(favorite={"enabled": True}))
    for c, e in (("a", T0), ("b", T0 + 300)):
        eng.add_market(meta(c, end=e))
    _feed(eng, "a", [(T0 - 100, 0, "SELL", 0.90, 5), (T0 - 90, 0, "SELL", 0.85, 20)])
    _feed(eng, "b", [(T0 + 200, 0, "SELL", 0.90, 5), (T0 + 210, 0, "BUY", 0.95, 20)])   # never sold into
    eng.settle("a", 0, T0 + 60)
    eng.settle("b", 0, T0 + 360)
    sm = summarize(frames(eng)).iloc[0]
    assert sm["rounds_ordered"] == 2 and sm["rounds_filled"] == 1 and sm["fill_rate"] == 0.5


def test_params_unknown_key_and_config():
    class Cfg:
        def __init__(self, d):
            self.d = d

        def get(self, key, default=None):
            cur = self.d
            for part in key.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return default
                cur = cur[part]
            return cur
    p = load_params(Cfg({"strategy": {"favorite": {"shares": 5}}, "backtest": {"latency_ms": 400}}))
    assert p.favorite.shares == 5.0 and p.execution.latency_ms == 400
    with pytest.raises(KeyError):
        load_params(None, {"favorite": {"nope": 1}})
    from pmresearch.strategy.variants import overrides_for
    with pytest.raises(KeyError):
        overrides_for("nope")


def test_paper_rows_settlement_and_heartbeat(tmp_path):
    import time as _time
    from pmresearch.strategy.paper import PaperTrader, eligible_rows

    now = _time.time()
    end = pd.Timestamp(now + 200, unit="s").tz_localize(None)
    mdf = pd.DataFrame([
        {"condition_id": "c1", "end_date": end, "is_updown": True, "cadence": "5m", "crypto_asset": "BTC",
         "token_ids": '["tu", "td"]', "outcomes": '["Up", "Down"]', "question": "q", "closed": False},
        {"condition_id": "c2", "end_date": end, "is_updown": True, "cadence": "1h", "crypto_asset": "BTC",
         "token_ids": '["x", "y"]', "outcomes": '["Up", "Down"]', "question": "q", "closed": False},
        {"condition_id": "c3", "end_date": end, "is_updown": True, "cadence": "5m", "crypto_asset": "DOGE",
         "token_ids": '["p", "q"]', "outcomes": '["Up", "Down"]', "question": "q", "closed": False}])

    class Gamma:
        def collect_by_conditions(self, ids, force=False):
            return pd.DataFrame([{"condition_id": "c1", "winning_outcome_index": 0}]), pd.DataFrame()

    class Cfg:
        def get(self, key, default=None):
            return {"url": "wss://example.invalid"} if key == "apis.clob.ws_market" else default

    p = params(favorite={"enabled": True, "order_type": "taker"})
    pt = PaperTrader(Cfg(), p, tmp_path, gamma=Gamma())
    rows = eligible_rows(mdf, p)
    assert [r["condition_id"] for r in rows] == ["c1"]
    assert pt.add_rows(rows) == 1 and pt.token_map["td"] == ("c1", 1)
    t = now + 10
    pt.handle_rows([{"event_type": "book", "asset_id": "tu", "best_bid": 0.88, "best_ask": 0.90}], t)
    (o,) = pt.engine.broker.orders.values()                 # taker: leader ask 0.90 in band
    assert o.order_type == "taker" and o.outcome == 0
    pt.handle_rows([{"event_type": "price_change", "asset_id": "tu", "best_bid": 0.89, "best_ask": 0.91}], t + 1)
    assert o.filled == 10 and o.cost == pytest.approx(9.1)  # live book: filled at the best ask
    pt.handle_rows([{"event_type": "last_trade_price", "asset_id": "nope", "side": "BUY", "price": 0.5,
                     "size": 1}], t + 2)                    # unknown token: ignored
    pt.heartbeat(t + 100)
    assert pt.engine.books["c1"].age(t + 100) == 0
    assert pt.settle_due(now + 300, wait_s=30) == 1
    st = pt.flush()
    assert st["settled"] == 1 and (tmp_path / "settlements.parquet").exists()
    assert pt.engine.broker.settlements[0]["pnl"] == pytest.approx(10 - 9.1 - o.fees)


def test_rejection_reasons_group_without_numbers():
    from pmresearch.strategy.engine import reason_kind
    from pmresearch.strategy.report import rejections
    assert reason_kind("R5: prices are 141s old (> 120s)") == "R5: prices are Ns old (> Ns)"
    j = pd.DataFrame([{"action": "reject", "rule": "R2", "cid": c, "reason": f"R5: prices are {a}s old (> 120s)"}
                      for c, a in (("a", 130), ("b", 200), ("b", 300))])
    r = rejections({"journal": j}).iloc[0]
    assert r["count"] == 3 and r["markets"] == 2


def test_paper_report_combines_chunks_and_settles_leftovers(tmp_path):
    import json
    from pmresearch.strategy.paper_report import combine, find_runs, leftovers, settle_leftovers, summarize_variant

    def chunk(name, orders, settlements, markets):
        d = tmp_path / "r2_taker_5m" / name
        d.mkdir(parents=True)
        (d / "params.json").write_text(json.dumps({}))
        pd.DataFrame(orders).to_parquet(d / "orders.parquet")
        if settlements:
            pd.DataFrame(settlements).to_parquet(d / "settlements.parquet")
        pd.DataFrame(markets).to_parquet(d / "markets.parquet")
    o = {"oid": "o1", "outcome": 0, "price": 0.9, "size": 10, "order_type": "taker", "rule": "R2", "tag": "favorite",
         "placed_ts": T0 - 100, "filled": 10.0, "cost": 9.0, "fees": 0.1, "status": "filled", "first_fill_ts": T0 - 99}
    chunk("c1", [{**o, "cid": "a"}],
          [{"ts": T0 + 60, "day": "x", "cid": "a", "rule": "R2", "outcome": 0, "won": True, "qty": 10.0, "cost": 9.0,
            "fees": 0.1, "payout": 10.0, "pnl": 0.9, "end_ts": T0, "cadence": "5m", "asset": "BTC"}],
          [{"cid": "a", "end_ts": T0, "cadence": "5m", "asset": "BTC", "settled": True}])
    chunk("c2", [{**o, "cid": "b"}], [],                       # cut off before "b" resolved
          [{"cid": "b", "end_ts": T0 + 300, "cadence": "5m", "asset": "BTC", "settled": False}])
    runs = find_runs(tmp_path)
    assert [v for v, _ in runs] == ["r2_taker_5m", "r2_taker_5m"]
    fr = combine(runs)["r2_taker_5m"]
    assert len(leftovers(fr)) == 1
    fr = settle_leftovers(fr, {"b": 1})                        # outcome 1 won: our outcome-0 shares lost
    assert leftovers(fr).empty
    sm = summarize_variant(fr, "r2_taker_5m").set_index("day")
    assert sm.loc["all", "rounds_filled"] == 2 and sm.loc["all", "pnl"] == pytest.approx(0.9 - 9.1)


def test_paper_export_roundtrip_csv(tmp_path):
    import json
    from pmresearch.strategy.paper_report import combine, export, find_runs
    d = tmp_path / "local" / "r2_maker_5m" / "c1"
    d.mkdir(parents=True)
    (d / "params.json").write_text(json.dumps({"x": 1}))
    (d / "stats.json").write_text(json.dumps({"fills": 1}))
    pd.DataFrame([{"oid": "o1", "cid": "a", "outcome": 1, "rule": "R2", "filled": 5.0, "cost": 4.5, "fees": 0.0}]
                 ).to_parquet(d / "orders.parquet")
    pd.DataFrame([{"cid": "a", "end_ts": T0, "cadence": "5m", "asset": "BTC", "settled": False}]
                 ).to_parquet(d / "markets.parquet")
    assert export(find_runs(tmp_path / "local"), tmp_path / "git") == 1
    out = tmp_path / "git" / "r2_maker_5m" / "c1"
    assert (out / "orders.csv.gz").exists() and (out / "stats.json").exists() and not (out / "settlements.csv.gz").exists()
    fr = combine(find_runs(tmp_path / "git"))["r2_maker_5m"]
    assert fr["orders"].loc[0, "filled"] == 5.0 and not bool(fr["markets"].loc[0, "settled"])


def test_paper_carries_day_pnl_from_earlier_chunks(tmp_path):
    from pmresearch.strategy.paper import PaperTrader

    class Cfg:
        def get(self, key, default=None):
            return {"url": "wss://example.invalid"} if key == "apis.clob.ws_market" else default

    root = tmp_path / "r2_taker_5m"
    for name, rows in (("c1", [("2026-12-19", -30.0), ("2026-12-19", -15.0), ("2026-12-18", 5.0)]),
                       ("c2", [("2026-12-19", -10.0)])):
        (root / name).mkdir(parents=True)
        pd.DataFrame([{"day": d, "pnl": v} for d, v in rows]).to_parquet(root / name / "settlements.parquet")
    (root / "c3").mkdir()
    pd.DataFrame([{"day": "2026-12-19", "pnl": -99.0}]).to_parquet(root / "c3" / "settlements.parquet")  # own dir
    pt = PaperTrader(Cfg(), params(favorite={"enabled": True}), root / "c3")
    days = pt.carry_day_pnl(root)
    assert days == {"2026-12-18": 5.0, "2026-12-19": -55.0}
    ts = pd.Timestamp("2026-12-19 12:00", tz="UTC").timestamp()
    assert pt.engine.broker.realized_today(ts) == pytest.approx(-55.0)


def test_paper_skips_markets_held_by_earlier_chunks(tmp_path):
    import time as _time
    from pmresearch.strategy.paper import PaperTrader, eligible_rows

    class Cfg:
        def get(self, key, default=None):
            return {"url": "wss://example.invalid"} if key == "apis.clob.ws_market" else default

    root = tmp_path / "r2_taker_5m"
    (root / "old").mkdir(parents=True)
    pd.DataFrame([{"oid": "o1", "cid": "c1", "filled": 10.0}, {"oid": "o2", "cid": "c9", "filled": 0.0}]
                 ).to_parquet(root / "old" / "orders.parquet")
    p = params(favorite={"enabled": True, "order_type": "taker"})
    pt = PaperTrader(Cfg(), p, root / "new")
    assert pt.skip_held_markets(root) == 1                   # only markets with a fill count
    end = pd.Timestamp(_time.time() + 200, unit="s").tz_localize(None)
    mdf = pd.DataFrame([{"condition_id": c, "end_date": end, "is_updown": True, "cadence": "5m", "crypto_asset": "BTC",
                         "token_ids": f'["{c}u", "{c}d"]', "outcomes": '["Up", "Down"]', "question": "q",
                         "closed": False} for c in ("c1", "c2")])
    pt.add_rows(eligible_rows(mdf, p))
    t = _time.time() + 10
    for c in ("c1", "c2"):
        pt.handle_rows([{"event_type": "book", "asset_id": f"{c}u", "best_bid": 0.88, "best_ask": 0.90}], t)
    assert [o.cid for o in pt.engine.broker.orders.values()] == ["c2"]   # c1 is held by the earlier chunk


def test_skip60_variant_enters_only_in_the_last_240s(tmp_path):
    import time as _time
    from pmresearch.strategy.paper import PaperTrader, eligible_rows
    from pmresearch.strategy.variants import STANDARD, overrides_for

    class Cfg:
        def get(self, key, default=None):
            return {"url": "wss://example.invalid"} if key == "apis.clob.ws_market" else default

    assert "r2_taker_5m_skip60" not in STANDARD               # not part of the standard backtest set
    p = load_params(None, overrides_for("r2_taker_5m_skip60"))
    assert p.favorite.window_s == 240.0 and p.favorite.order_type == "taker" and not p.pair.enabled
    pt = PaperTrader(Cfg(), p, tmp_path / "out")
    now = _time.time()
    mdf = pd.DataFrame([{"condition_id": c, "end_date": pd.Timestamp(now + secs, unit="s").tz_localize(None),
                         "is_updown": True, "cadence": "5m", "crypto_asset": "BTC", "token_ids": f'["{c}u", "{c}d"]',
                         "outcomes": '["Up", "Down"]', "question": "q", "closed": False}
                        for c, secs in (("open", 290), ("late", 200))])
    pt.add_rows(eligible_rows(mdf, p))
    t = now + 10                                             # 280 s left in "open", 190 s left in "late"
    for c in ("open", "late"):
        pt.handle_rows([{"event_type": "book", "asset_id": f"{c}u", "best_bid": 0.88, "best_ask": 0.90}], t)
    assert [o.cid for o in pt.engine.broker.orders.values()] == ["late"]


def test_paper_carry_settles_positions_left_open_by_interrupted_chunks(tmp_path):
    import time as _time
    from pmresearch.strategy.paper import PaperTrader

    class Cfg:
        def get(self, key, default=None):
            return {"url": "wss://example.invalid"} if key == "apis.clob.ws_market" else default

    class Gamma:
        def __init__(self, fail=False):
            self.fail, self.asked = fail, []

        def collect_by_conditions(self, cids, force=False):
            self.asked.append(list(cids))
            if self.fail:
                raise RuntimeError("offline")
            return pd.DataFrame([{"condition_id": c, "winning_outcome_index": 0} for c in cids]), pd.DataFrame()

    now = _time.time()
    root = tmp_path / "r2_taker_5m"
    (root / "old").mkdir(parents=True)                        # interrupted: three filled positions, one settled
    pd.DataFrame([{"oid": f"o{i}", "cid": c, "outcome": o, "rule": "R2", "filled": 10.0, "cost": 9.0, "fees": 0.0}
                  for i, (c, o) in enumerate((("won", 0), ("lost", 1), ("done", 0), ("stale", 0)))]
                 ).to_parquet(root / "old" / "orders.parquet")
    end = now - 600
    pd.DataFrame([{"cid": c, "end_ts": (now - 5 * 86400 if c == "stale" else end), "cadence": "5m", "asset": "BTC",
                   "settled": c == "done"} for c in ("won", "lost", "done", "stale")]).to_parquet(root / "old" / "markets.parquet")
    day = pd.Timestamp(end + 60, unit="s").strftime("%Y-%m-%d")
    pd.DataFrame([{"day": day, "cid": "done", "pnl": 1.0}]).to_parquet(root / "old" / "settlements.parquet")
    g = Gamma()
    pt = PaperTrader(Cfg(), params(favorite={"enabled": True}), root / "new", gamma=g)
    days = pt.carry_day_pnl(root)
    assert g.asked == [["lost", "won"]]                       # the settled one and the old one are not asked for
    assert days[day] == pytest.approx(1.0 + 1.0 - 9.0)        # done +1, won +1, lost -9
    assert pt.stats["carried_open_positions"] == 2
    pt2 = PaperTrader(Cfg(), params(favorite={"enabled": True}), root / "new2", gamma=Gamma(fail=True))
    assert pt2.carry_day_pnl(root) == {day: 1.0}             # Gamma down: only settled rows, the chunk still starts
    assert "offline" in pt2.stats["carried_open_error"]
