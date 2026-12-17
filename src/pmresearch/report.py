"""Reports: Markdown summary + CSV/Parquet tables, each carrying a provenance header.

Provenance = data sources, fetch time range (UTC and UTC+7), analysis windows, row counts, completeness %.
CSV files carry it as leading '# key: value' comment lines (read back with pandas.read_csv(comment='#'));
Parquet files carry it as schema metadata key 'pmresearch_provenance' (JSON).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from pmresearch import __version__
from pmresearch.config import Config
from pmresearch.timeutil import fmt_dual

TABLES = ["markets", "tokens", "trades", "activity", "positions", "closed_positions", "price_history",
          "orderbook_snapshots", "wallets", "wallet_metrics", "wallet_scores", "strategy_labels", "pnl_ledger",
          "pnl_reconciliation", "binance_klines", "chain_logs", "backtest_runs", "fetch_log"]

DISCLAIMER = ("只读研究输出。不构成投资建议；不含下单、签名或钱包连接。策略标签全部是推断 (inference) 或假设 "
              "(hypothesis)，不是事实。")


def _ts(v) -> datetime | None:
    if v is None or (isinstance(v, float) and pd.isna(v)) or pd.isna(v):
        return None
    t = pd.Timestamp(v)
    return (t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")).to_pydatetime()


def provenance(storage, cfg: Config, extra: dict | None = None) -> dict:
    off = int(cfg.get("project.local_tz_offset_hours", 7))
    counts = {}
    for t in TABLES:
        try:
            counts[t] = storage.count(t)
        except Exception:  # noqa: BLE001 - table may not exist in an older DB
            counts[t] = None
    fl = storage.table("fetch_log")
    if fl.empty:
        sources, first, last, completeness = [], None, None, None
    else:
        sources = sorted(f"{s}:{e}" for s, e in fl[["source", "endpoint"]].drop_duplicates().itertuples(index=False))
        first, last = _ts(fl["fetched_at_utc"].min()), _ts(fl["fetched_at_utc"].max())
        lastrow = fl.sort_values(["fetched_at_utc", "page"]).groupby(["source", "endpoint", "params_hash"]).tail(1)
        completeness = round(100.0 * float((lastrow["status"] == "complete").mean()), 2)
    now = datetime.now(timezone.utc)
    p = {"generated_by": f"pmresearch {__version__}",
         "generated_at": fmt_dual(now, off),
         "sources": sources,
         "fetch_first": fmt_dual(first, off) if first else None,
         "fetch_last": fmt_dual(last, off) if last else None,
         "windows": cfg.get("windows", []),
         "row_counts": counts,
         "fetch_completeness_pct": completeness,
         "data_api_version": cfg.data_api_version(),
         "note": "read-only research output; endpoints marked verified:false in config must be checked first"}
    if extra:
        p.update(extra)
    return p


def write_table(df: pd.DataFrame, out_dir: str | Path, name: str, prov: dict, formats: list[str] | None = None) -> list[Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    formats = formats or ["csv", "parquet"]
    paths = []
    meta = dict(prov, table=name, rows=int(len(df)))
    if "csv" in formats:
        p = out_dir / f"{name}.csv"
        with p.open("w", encoding="utf-8", newline="") as fh:
            for k, v in meta.items():
                fh.write(f"# {k}: {json.dumps(v, default=str, ensure_ascii=False)}\n")
            df.to_csv(fh, index=False)
        paths.append(p)
    if "parquet" in formats:
        p = out_dir / f"{name}.parquet"
        tbl = pa.Table.from_pandas(df, preserve_index=False)
        md = dict(tbl.schema.metadata or {})
        md[b"pmresearch_provenance"] = json.dumps(meta, default=str, ensure_ascii=False).encode()
        pq.write_table(tbl.replace_schema_metadata(md), p)
        paths.append(p)
    return paths


def read_provenance_csv(path: str | Path) -> dict:
    out = {}
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            if not line.startswith("# "):
                break
            k, _, v = line[2:].partition(": ")
            out[k] = json.loads(v)
    return out


def _md_table(df: pd.DataFrame, cols: list[str], n: int = 25, floatfmt: str = "{:.4g}") -> str:
    if df is None or df.empty:
        return "_（无数据）_\n"
    d = df[[c for c in cols if c in df.columns]].head(n)
    head = "| " + " | ".join(d.columns) + " |\n|" + "---|" * len(d.columns) + "\n"
    body = ""
    for r in d.itertuples(index=False):
        cells = []
        for v in r:
            if isinstance(v, float):
                cells.append("" if pd.isna(v) else floatfmt.format(v))
            else:
                cells.append(str(v).replace("|", "/")[:80])
        body += "| " + " | ".join(cells) + " |\n"
    return head + body


def _prov_md(p: dict) -> str:
    lines = ["## 数据来源与完整性 (provenance)", ""]
    lines.append(f"- 生成: {p['generated_at']}（{p['generated_by']}）")
    if p.get("fetch_first"):
        lines.append(f"- 抓取时间范围: {p.get('fetch_first')} → {p.get('fetch_last')}")
        lines.append(f"- 抓取完整率（fetch_log 中以 complete 结束的请求占比）: {p.get('fetch_completeness_pct')}%")
    else:
        lines.append("- 抓取时间范围: 无抓取记录（fetch_log 为空；数据来自本地导入或测试）")
    lines.append(f"- 分析窗口: {', '.join(map(str, p.get('windows', [])))}")
    lines.append(f"- Data API 版本: {p.get('data_api_version')}")
    rc = {k: v for k, v in (p.get("row_counts") or {}).items() if v}
    lines.append("- 行数: " + ", ".join(f"{k}={v}" for k, v in rc.items()))
    src = p.get("sources") or []
    lines.append(f"- 数据源端点（{len(src)}）: " + ", ".join(src[:30]) + (" …" if len(src) > 30 else ""))
    return "\n".join(lines) + "\n"


def build_report(storage, cfg: Config, out_dir: str | Path | None = None, dq_table: pd.DataFrame | None = None,
                 window: str | None = None) -> Path:
    out_dir = Path(out_dir) if out_dir else cfg.path_of("storage.reports_dir")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ")
    run_dir = out_dir / stamp
    run_dir.mkdir(parents=True, exist_ok=True)
    rc = cfg.get("report", {}) or {}
    n, fmts = int(rc.get("top_n", 25)), rc.get("formats", ["csv", "parquet"])
    prov = provenance(storage, cfg)
    scores = storage.df("SELECT * FROM wallet_scores WHERE computed_at_utc = (SELECT MAX(computed_at_utc) FROM wallet_scores)")
    metrics = storage.df("SELECT * FROM wallet_metrics WHERE as_of_utc = (SELECT MAX(as_of_utc) FROM wallet_metrics)")
    labels = storage.df("SELECT * FROM strategy_labels WHERE computed_at_utc = (SELECT MAX(computed_at_utc) FROM strategy_labels)")
    recon = storage.table("pnl_reconciliation")
    bt = storage.table("backtest_runs")
    win = window or "30d"
    for name, df in (("wallet_scores", scores), ("wallet_metrics", metrics), ("strategy_labels", labels),
                     ("pnl_reconciliation", recon), ("backtest_runs", bt)):
        write_table(df, run_dir, name, prov, fmts)
    if dq_table is not None:
        write_table(dq_table, run_dir, "dq_checks", prov, fmts)
    md = [f"# Polymarket Crypto 钱包研究报告 {stamp}", "", f"> {DISCLAIMER}", "", _prov_md(prov)]
    md += ["## 评分排名（通过硬过滤）", ""]
    if not scores.empty:
        s = scores[(scores["window_name"] == win) & (scores["passed_filters"])].sort_values("score", ascending=False)
        md.append(f"窗口 `{win}`，预设 `{scores['preset'].iloc[0]}`。分数是配置中的加权规则结果（计算值），不是业绩承诺。\n")
        md.append(_md_table(s, ["wallet", "score", "preset", "bonus_points"], n))
        f = scores[(scores["window_name"] == win) & (~scores["passed_filters"])]
        md += ["", f"未通过硬过滤: {len(f)} 个钱包（原因见 wallet_scores.csv 的 filter_reasons）。", ""]
    else:
        md.append("_尚无评分（运行 `python -m pmresearch score`）_\n")
    md += ["## 关键指标", ""]
    md.append(_md_table(metrics[metrics["window_name"] == win] if not metrics.empty else metrics,
                        ["wallet", "trade_count", "volume_usdc", "total_pnl", "roi", "sharpe_daily", "max_drawdown",
                         "dominance", "bilateral_ratio", "maker_ratio", "crypto_share", "crypto_updown_share"], n))
    md += ["", "## 策略标签（推断/假设，非事实）", ""]
    if not labels.empty:
        top = labels[labels["window_name"] == win].sort_values("confidence", ascending=False).groupby("wallet").head(2)
        md.append(_md_table(top, ["wallet", "label", "confidence", "claim_type"], n * 2))
    else:
        md.append("_尚无标签（运行 `python -m pmresearch features`）_\n")
    md += ["", "## PnL 对账（本地账本 vs API 报告值）", ""]
    if not recon.empty:
        comp = (recon["comparable"].fillna(True).astype(bool) if "comparable" in recon
                else pd.Series(True, index=recon.index))
        rc, rn = recon[comp], recon[~comp]
        cols = ["wallet", "computed_field", "computed_value", "api_field", "api_value", "diff", "within_tolerance"]
        md.append(f"可比项在容差内: {int(rc['within_tolerance'].sum())}/{len(rc)}；不可比（只列出，不计入）: {len(rn)}\n")
        md.append("API 的 user-stats 是全部历史。只有抓取未被截断、且已覆盖到钱包加入日期的钱包才可比；"
                  "positions 接口只含当前持仓，不与全部历史比较。\n")
        if not rc.empty:
            md.append(_md_table(rc.sort_values("diff", key=lambda x: x.abs(), ascending=False), cols, n))
        if not rn.empty:
            md += ["", "### 不可比（原因见 scope_note）", ""]
            md.append(_md_table(rn.sort_values(["wallet", "computed_field"]), cols + ["scope_note"], n))
    else:
        md.append("_尚无对账结果_\n")
    md += ["", "## 回测（模拟，非真实成交）", ""]
    if not bt.empty:
        rows = []
        for r in bt.to_dict("records"):
            m = json.loads(r["metrics_json"])
            rows.append({"strategy": r["strategy"], "scenario": r["scenario"], "split": r["split"],
                         "total_pnl": m.get("total_pnl"), "n_fills": m.get("n_fills"), "fees_usdc": m.get("fees_usdc"),
                         "max_drawdown": m.get("max_drawdown"),
                         "unresolved_marked": m.get("unresolved_positions_marked"), "data_source": m.get("data_source")})
        md.append(_md_table(pd.DataFrame(rows), list(rows[0].keys()), n * 2))
    else:
        md.append("_尚无回测_\n")
    if dq_table is not None and not dq_table.empty:
        md += ["", "## 数据质量", ""]
        md.append(_md_table(dq_table[dq_table["scope"].str.contains(r"\|", regex=True) == False], ["check", "scope", "value", "threshold", "status"], 60))  # noqa: E712
        md.append(f"\n覆盖率逐钱包/窗口明细见 dq_checks.csv。fail={int((dq_table['status'] == 'fail').sum())}, "
                  f"warn={int((dq_table['status'] == 'warn').sum())}, pass={int((dq_table['status'] == 'pass').sum())}\n")
    path = run_dir / "report.md"
    path.write_text("\n".join(md), encoding="utf-8")
    return path
