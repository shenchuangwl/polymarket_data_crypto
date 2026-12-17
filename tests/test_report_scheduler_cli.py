# SYNTHETIC TEST FIXTURE — not real Polymarket data
from __future__ import annotations

import json
from datetime import datetime, timezone

import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

from fixtures.synthetic import T0, T0_UNIX, W1, W2, activity, pair_books, tokens_for, trade, updown_market
from pmresearch.cli import main
from pmresearch.report import read_provenance_csv, write_table
from pmresearch.scheduler import Scheduler, due_jobs


def test_write_table_carries_provenance(tmp_path):
    prov = {"sources": ["data:/v2/trades"], "fetch_first": "2026-01-01 00:00:00Z (UTC+7 2026-01-01 07:00)"}
    paths = write_table(pd.DataFrame({"a": [1, 2]}), tmp_path, "t", prov)
    meta = read_provenance_csv(paths[0])
    assert meta["sources"] == ["data:/v2/trades"] and meta["rows"] == 2
    assert pd.read_csv(paths[0], comment="#")["a"].tolist() == [1, 2]
    md = json.loads(pq.read_schema(paths[1]).metadata[b"pmresearch_provenance"])
    assert md["table"] == "t" and "UTC+7" in md["fetch_first"]


def test_scheduler_due_logic(cfg):
    jobs = [{"name": "daily", "args": ["dq"], "at_utc": "02:00"}, {"name": "hourly", "args": ["dq"], "every_minutes": 60}]
    now = datetime(2026, 3, 2, 2, 30, tzinfo=timezone.utc)
    assert {j["name"] for j in due_jobs(jobs, {}, now)} == {"daily", "hourly"}
    state = {"daily": "2026-03-02T02:05:00+00:00", "hourly": "2026-03-02T02:10:00+00:00"}
    assert due_jobs(jobs, state, now) == []
    assert {j["name"] for j in due_jobs(jobs, state, datetime(2026, 3, 2, 3, 1, tzinfo=timezone.utc))} == {"hourly"}
    calls = []
    s = Scheduler(cfg.with_overrides({"jobs": jobs}), runner=lambda a: calls.append(a) or 0)
    assert len(s.run_due(now)) == 2 and s.run_due(now) == [] and calls == [["dq"], ["dq"]]


def _offline_config(cfg, tmp_path):
    d = json.loads(json.dumps(cfg.data, default=str))
    for v in d["apis"].values():
        for k in list(v):
            if k.endswith("base_url"):
                v[k] = "http://127.0.0.1:9"          # closed local port: no external host is ever contacted
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(d), encoding="utf-8")
    return p


def test_cli_help_and_status_fails_gracefully(cfg, tmp_path, capsys):
    with pytest.raises(SystemExit) as ei:
        main(["--help"])
    assert ei.value.code == 0
    p = _offline_config(cfg.with_overrides({"http.status_timeout_seconds": 1}), tmp_path)
    assert main(["--config", str(p), "status"]) == 3
    out = capsys.readouterr().out
    assert "not reachable" in out
    assert main(["--config", str(p), "markets", "--max-pages", "1"]) == 3      # network error -> exit 3, no traceback


def test_cli_offline_pipeline(cfg, tmp_path, capsys):
    from pmresearch.storage import Storage
    p = _offline_config(cfg, tmp_path)
    st = Storage(cfg)
    mks, trs, acts = [], [], []
    for i in range(30):
        start = T0 + pd.Timedelta(hours=6 * i)
        cid = f"c{i}"
        mks.append(updown_market(cid, start, winner=i % 2))
        ts = int(start.timestamp()) + 30
        for w, (pu, pd_) in ((W1, (0.47, 0.49)), (W2, (0.60, 0.45))):
            for tok, oi, px in ((f"{cid}-up", 0, pu), (f"{cid}-down", 1, pd_)):
                trs.append(trade(w, cid, tok, oi, "BUY", 40, px, ts + oi))
                acts.append(activity(w, "TRADE", ts + oi, cid, tok, "BUY", size=40, usdc=40 * px, price=px, oi=oi))
    mk = pd.DataFrame(mks)
    st.insert("markets", mk)
    st.insert("tokens", tokens_for(mk))
    st.insert("trades", pd.DataFrame(trs))
    st.insert("activity", pd.DataFrame(acts + [activity(W1, "DEPOSIT", T0_UNIX - 10, usdc=5000)]))
    st.insert("orderbook_snapshots", pd.DataFrame(pair_books("c29", T0 + pd.Timedelta(hours=6 * 29), 600)))
    st.close()
    base = ["--config", str(p), "--log-level", "WARNING"]
    for cmd in (["pnl"], ["metrics", "--as-of", str(T0 + pd.Timedelta(days=8))], ["score"], ["features"],
                ["backtest", "--strategy", "pair_cost", "--scenarios", "base,fees_x2", "--splits", "none"],
                ["dq"], ["report"]):
        assert main(base + cmd) == 0, cmd
    out = capsys.readouterr().out
    assert "SIMULATION ONLY" in out and "report written" in out
    st = Storage(cfg)
    assert st.count("pnl_ledger") > 0 and st.count("wallet_metrics") > 0 and st.count("wallet_scores") > 0
    assert st.count("strategy_labels") > 0 and st.count("backtest_runs") == 2
    s = st.df("SELECT * FROM pnl_reconciliation")
    assert s.empty                                     # no API figures stored offline -> nothing to reconcile
    ledger = st.df("SELECT wallet, SUM(cash_flow_usdc) c FROM pnl_ledger WHERE category='external' GROUP BY 1")
    assert ledger.set_index("wallet").loc[W1, "c"] == 5000
    from pmresearch.dq import run_dq
    dq = run_dq(st, cfg).set_index(["check", "scope"])
    assert dq.loc[("timestamp_consistency", "trades"), "status"] == "pass"     # DuckDB round trip keeps time units
    assert dq.loc[("duplicate_ids", "trades"), "status"] == "pass"
    st.close()


def test_source_contains_no_trading_or_signing_code():
    import re
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "src"
    bad = re.compile(r"def\s+\w*(place|post|create|cancel)_?order|sign_?(order|typed|message|transaction)|"
                     r"eth_send(Raw)?Transaction|private_?key\s*=|from_mnemonic", re.I)
    hits = [f"{p.name}:{i}" for p in src.rglob("*.py") for i, line in enumerate(p.read_text().splitlines(), 1)
            if bad.search(line)]
    assert hits == []


def test_backtest_reads_crypto_markets_only(cfg):
    """markets --from-wallets stores the non-Crypto markets wallets traded; the backtest universe stays Crypto."""
    from types import SimpleNamespace
    from pmresearch.cli import _backtest_data
    from pmresearch.storage import Storage
    st = Storage(cfg)
    mk = pd.DataFrame([updown_market("c1", T0, winner=0), {**updown_market("x1", T0, winner=1), "is_crypto": False,
                                                           "crypto_asset": None, "question": "Will X win?"}])
    st.insert("markets", mk)
    st.insert("tokens", tokens_for(mk))
    st.insert("orderbook_snapshots", pd.DataFrame(pair_books("c1", T0, 300)))
    args = dict(start=None, end=None, asset=None, source="auto", with_tape=False)
    ctx = SimpleNamespace(cfg=cfg, storage=st, args=SimpleNamespace(**args, any_market=False))
    assert set(_backtest_data(ctx).markets) == {"c1"}
    ctx.args = SimpleNamespace(**args, any_market=True)
    assert set(_backtest_data(ctx).markets) == {"c1", "x1"}
    st.close()


def test_metrics_share_one_as_of_across_wallets_processed_one_by_one(cfg, tmp_path):
    """pnl / metrics run wallet by wallet (bounded memory); every wallet's metrics must carry the same as_of, since
    the latest metrics are selected by MAX(as_of_utc)."""
    from pmresearch.storage import Storage
    p = _offline_config(cfg, tmp_path)
    st = Storage(cfg)
    mk = pd.DataFrame([updown_market(f"c{i}", T0 + pd.Timedelta(hours=i), winner=0) for i in range(3)])
    st.insert("markets", mk)
    st.insert("tokens", tokens_for(mk))
    acts = [activity(w, "TRADE", T0_UNIX + 60 * i + k, f"c{i}", f"c{i}-up", "BUY", size=10, usdc=5, price=0.5, oi=0)
            for i in range(3) for k, w in enumerate((W1, W2))]
    st.insert("activity", pd.DataFrame(acts))
    st.close()
    base = ["--config", str(p), "--log-level", "WARNING"]
    assert main(base + ["pnl"]) == 0 and main(base + ["metrics"]) == 0
    st = Storage(cfg)
    m = st.df("SELECT wallet, as_of_utc FROM wallet_metrics")
    assert m["wallet"].nunique() == 2 and m["as_of_utc"].nunique() == 1
    assert st.df("SELECT COUNT(DISTINCT wallet) n FROM pnl_ledger").iloc[0, 0] == 2
    st.close()
