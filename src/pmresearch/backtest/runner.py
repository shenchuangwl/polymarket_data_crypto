"""Scenario / split orchestration: base run, stress scenarios, IS/OOS split, walk-forward."""

from __future__ import annotations

import itertools

import pandas as pd

from pmresearch.backtest.data import BacktestData
from pmresearch.backtest.engine import BacktestResult, Engine
from pmresearch.backtest.models import FeeModel, FillModel, SlippageModel, TakerDelayModel
from pmresearch.backtest.strategies import make_strategy
from pmresearch.config import Config

DAY_MS = 86_400_000


def scenario_settings(cfg: Config, scenario: str) -> dict:
    """Map a scenario name to model overrides. 'base' = config as is."""
    if scenario == "base":
        return {}
    st = (cfg.get("backtest.stress", {}) or {}).get(scenario)
    if st is None:
        raise KeyError(f"unknown stress scenario {scenario!r}")
    return dict(st)


def run_one(cfg: Config, data: BacktestData, strategy: str, params: dict | None = None, scenario: str = "base",
            split: str = "full") -> BacktestResult:
    bt = cfg.get("backtest", {}) or {}
    s = scenario_settings(cfg, scenario)
    base_params = dict((bt.get("strategies", {}) or {}).get(strategy, {}) or {})
    base_params.update(params or {})
    fee = FeeModel.from_config(cfg, multiplier=float(s.get("fee_multiplier", 1.0)))
    slip = SlippageModel(float(bt.get("slippage_bps_no_depth", 20)), spread_add=float(s.get("spread_add", 0.0)))
    fill = FillModel(float(bt.get("maker_fill_base_prob", 0.5)), multiplier=float(s.get("fill_prob_multiplier", 1.0)),
                     seed=int(bt.get("seed", 7)))
    lat = int(float(bt.get("latency_ms", 250)) + float(s.get("latency_add_ms", 0)))   # network/our latency
    delay = TakerDelayModel.from_config(cfg, multiplier=float(s.get("taker_delay_multiplier", 1.0)))  # platform
    eng = Engine(cfg, data, make_strategy(strategy, base_params), fee, slip, fill, lat, scenario, split, delay)
    return eng.run()


def run_scenarios(cfg: Config, data: BacktestData, strategy: str, params: dict | None = None,
                  scenarios: list[str] | None = None, split: str = "full") -> dict[str, BacktestResult]:
    names = scenarios or ["base", *sorted((cfg.get("backtest.stress", {}) or {}).keys())]
    return {n: run_one(cfg, data, strategy, params, n, split) for n in names}


def is_oos_bounds(data: BacktestData, oos_fraction: float) -> tuple[tuple[int, int], tuple[int, int]]:
    s, e = data.span_ms()
    if s is None:
        raise ValueError("no events to split")
    cut = int(s + (e - s) * (1 - oos_fraction))
    return (s, cut), (cut + 1, e)


def walk_forward_bounds(start_ms: int, end_ms: int, train_days: float, test_days: float,
                        step_days: float) -> list[tuple[int, int, int, int]]:
    out, t0 = [], start_ms
    while True:
        tr_end = t0 + int(train_days * DAY_MS)
        te_end = tr_end + int(test_days * DAY_MS)
        if te_end > end_ms:
            break
        out.append((t0, tr_end, tr_end + 1, te_end))
        t0 += int(step_days * DAY_MS)
    return out


def _grid(cfg: Config, strategy: str) -> list[dict]:
    g = (cfg.get("backtest.param_grid", {}) or {}).get(strategy) or {}
    if not g:
        return [{}]
    keys = sorted(g)
    return [dict(zip(keys, vals)) for vals in itertools.product(*(g[k] for k in keys))]


def run_splits(cfg: Config, data: BacktestData, strategy: str, mode: str = "is_oos") -> pd.DataFrame:
    """mode 'is_oos': pick params on the in-sample part, report both parts.
    mode 'walk_forward': rolling train/test windows. Parameters are chosen ONLY from the train window."""
    bt = cfg.get("backtest", {}) or {}
    grid = _grid(cfg, strategy)
    rows = []
    if mode == "is_oos":
        (a, b), (c, d) = is_oos_bounds(data, float(bt.get("oos_fraction", 0.3)))
        windows = [(a, b, c, d)]
    else:
        wf = bt.get("walk_forward", {}) or {}
        s, e = data.span_ms()
        windows = walk_forward_bounds(s, e, wf.get("train_days", 14), wf.get("test_days", 7), wf.get("step_days", 7))
    for i, (a, b, c, d) in enumerate(windows):
        train, test = data.window(a, b), data.window(c, d)
        scored = [(run_one(cfg, train, strategy, p, split=f"{mode}_{i}_train").metrics["total_pnl"], p) for p in grid]
        best_pnl, best = max(scored, key=lambda x: x[0])
        oos = run_one(cfg, test, strategy, best, split=f"{mode}_{i}_test")
        rows.append({"split": i, "mode": mode, "train_start": pd.to_datetime(a, unit="ms"),
                     "train_end": pd.to_datetime(b, unit="ms"), "test_start": pd.to_datetime(c, unit="ms"),
                     "test_end": pd.to_datetime(d, unit="ms"), "chosen_params": best, "train_pnl": best_pnl,
                     "test_pnl": oos.metrics["total_pnl"], "test_fills": oos.metrics["n_fills"],
                     "test_unresolved_marked": oos.metrics["unresolved_positions_marked"]})
    return pd.DataFrame(rows)


__all__ = ["run_one", "run_scenarios", "run_splits", "is_oos_bounds", "walk_forward_bounds", "scenario_settings"]
