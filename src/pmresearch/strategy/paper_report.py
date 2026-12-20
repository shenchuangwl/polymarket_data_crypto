"""Combine paper-trading runs (chunks) into one result per variant.

A long paper run is a series of chunks (`scripts/paper_loop.sh`): each chunk is one `pmresearch paper` process that
writes its own directory, so a crash or a restart loses at most the last few minutes of one chunk. A chunk that was
cut off can leave filled positions without a settlement; `settle_leftovers` asks Gamma (public, read-only) how those
markets resolved and settles them the same way the engine does (1 per winning share, cost and fees deducted).

Layout read: <root>/<variant>/<chunk stamp>/{orders,settlements,markets}.parquet (+ params.json); a directory directly
under <root> with params.json is read as a one-chunk variant named after the directory.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from pmresearch.strategy.report import summarize


def find_runs(root: str | Path, variants: list[str] | None = None) -> list[tuple[str, Path]]:
    root = Path(root)
    runs = []
    for d in sorted(p for p in root.iterdir() if p.is_dir()) if root.exists() else []:
        if (d / "params.json").exists():
            runs.append((d.name, d))
            continue
        for c in sorted(p for p in d.iterdir() if p.is_dir() and (p / "params.json").exists()):
            runs.append((d.name, c))
    return [r for r in runs if not variants or r[0] in variants]


EXPORT = ("orders", "settlements", "markets")


def _read(d: Path, name: str) -> pd.DataFrame:
    """Parquet as written by `pmresearch paper`, or the gzip CSV copy written by `export` (kept in git)."""
    f = d / f"{name}.parquet"
    if f.exists():
        return pd.read_parquet(f)
    c = d / f"{name}.csv.gz"
    return pd.read_csv(c) if c.exists() else pd.DataFrame()


def export(runs: list[tuple[str, Path]], dest: str | Path) -> int:
    """Copy each chunk's orders / settlements / markets (gzip CSV) and stats / params (JSON) to dest/<variant>/<chunk>/,
    small enough to commit, so results survive the machine that ran them. Rewrites chunks that are still running."""
    import shutil
    n = 0
    for variant, d in runs:
        out = Path(dest) / variant / d.name
        out.mkdir(parents=True, exist_ok=True)
        for name in EXPORT:
            df = _read(d, name)
            if not df.empty:
                df.to_csv(out / f"{name}.csv.gz", index=False,  # mtime 0: same data, same bytes
                          compression={"method": "gzip", "mtime": 0})
        for name in ("stats.json", "params.json"):
            if (d / name).exists():
                shutil.copyfile(d / name, out / name)
        n += 1
    return n


def combine(runs: list[tuple[str, Path]]) -> dict[str, dict[str, pd.DataFrame]]:
    """variant -> {orders, settlements, markets}, each tagged with the chunk (run) it came from."""
    out: dict[str, dict[str, list]] = {}
    for variant, d in runs:
        acc = out.setdefault(variant, {"orders": [], "settlements": [], "markets": []})
        for k in acc:
            df = _read(d, k)
            if not df.empty:
                acc[k].append(df.assign(run=d.name))
    return {v: {k: (pd.concat(x, ignore_index=True) if x else pd.DataFrame()) for k, x in acc.items()}
            for v, acc in out.items()}


def leftovers(fr: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Filled positions (run, cid, outcome, rule) that have no settlement row."""
    o = fr["orders"]
    if o.empty:
        return pd.DataFrame()
    pos = (o[o["filled"] > 0].groupby(["run", "cid", "outcome", "rule"])
           .agg(qty=("filled", "sum"), cost=("cost", "sum"), fees=("fees", "sum")).reset_index())
    st = fr["settlements"]
    if not st.empty:
        done = set(zip(st["run"], st["cid"]))
        pos = pos[[(r, c) not in done for r, c in zip(pos["run"], pos["cid"])]]
    return pos


def settle_leftovers(fr: dict[str, pd.DataFrame], winners: dict) -> dict[str, pd.DataFrame]:
    """Add settlement rows for leftover positions whose market has resolved (winners: cid -> outcome index)."""
    lo = leftovers(fr)
    if lo.empty:
        return fr
    mk = fr["markets"].drop_duplicates("cid").set_index("cid") if not fr["markets"].empty else pd.DataFrame()
    rows = []
    for r in lo.itertuples(index=False):
        w = winners.get(r.cid)
        if w is None or pd.isna(w):
            continue
        won = int(r.outcome) == int(w)
        payout = r.qty if won else 0.0
        end = float(mk.loc[r.cid, "end_ts"]) if r.cid in mk.index else float("nan")
        rows.append({"ts": end + 60, "day": pd.Timestamp(end + 60, unit="s").strftime("%Y-%m-%d"), "cid": r.cid,
                     "rule": r.rule, "outcome": int(r.outcome), "won": won, "qty": r.qty, "cost": r.cost,
                     "fees": r.fees, "payout": payout, "pnl": payout - r.cost - r.fees, "end_ts": end,
                     "cadence": mk.loc[r.cid, "cadence"] if r.cid in mk.index else None,
                     "asset": mk.loc[r.cid, "asset"] if r.cid in mk.index else None, "run": r.run,
                     "settled_by": "paper-report"})
    if not rows:
        return fr
    st = pd.concat([fr["settlements"], pd.DataFrame(rows)], ignore_index=True)
    mkt = fr["markets"].copy()
    mkt.loc[mkt["cid"].isin({r["cid"] for r in rows}), "settled"] = True
    return {**fr, "settlements": st, "markets": mkt}


def summarize_variant(fr: dict[str, pd.DataFrame], label: str) -> pd.DataFrame:
    """All chunks together, plus one row per UTC day (by settlement)."""
    m = fr["markets"]
    if m.empty or fr["orders"].empty:
        return pd.DataFrame()
    m = m.sort_values("settled").drop_duplicates("cid", keep="last")        # settled in any chunk counts
    base = {"orders": fr["orders"], "settlements": fr["settlements"], "markets": m}
    out = [summarize(base, None, label).assign(day="all")]
    st = fr["settlements"]
    if not st.empty:
        days = pd.to_datetime(m["end_ts"], unit="s").dt.strftime("%Y-%m-%d")
        for day in sorted(days.unique()):
            cids = set(m.loc[days == day, "cid"])
            sub = {"orders": fr["orders"][fr["orders"]["cid"].isin(cids)],
                   "settlements": st[st["cid"].isin(cids)], "markets": m[m["cid"].isin(cids)]}
            s = summarize(sub, None, label)
            if len(s):
                out.append(s.assign(day=day))
    return pd.concat(out, ignore_index=True)
