"""Command line interface: python -m pmresearch <command> [options]

Read-only research toolkit. No command places orders, signs anything or connects a wallet.
Every network command logs to logs/pmresearch.jsonl and is resumable. Fetch modes (see incremental.py):
  (default) resume   continue unfinished fetches from fetch_log; finished windows/snapshots are skipped
  --refresh          snapshot-type data (markets listing, leaderboard, biggest winners, positions, holders,
                     user-pnl) is re-fetched once per UTC day into a dated snapshot; append-type data (trades,
                     activity, chain logs, klines, price history, transfers) continues from the newest stored point
                     minus an overlap window and is de-duplicated by table keys
  --force            refetch everything in the window
`record-books` writes Parquet files only (no DuckDB lock); `merge-books` loads them into DuckDB briefly.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from pmresearch import __version__
from pmresearch.config import ENV_KEYS, Config, load_config
from pmresearch.log import get_logger, log_event, redact, setup_logging
from pmresearch.progress import PROGRESS
from pmresearch.timeutil import fmt_dual

log = get_logger("cli")
EXIT_OK, EXIT_ERR, EXIT_USAGE, EXIT_UNREACHABLE = 0, 1, 2, 3


# ----------------------------------------------------------------------------- plumbing
class Ctx:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.cfg: Config = load_config(args.config)
        setup_logging(self.cfg.path_of("storage.logs_dir"), args.log_level)
        self._storage = None
        self._client = None

    @property
    def storage(self):
        if self._storage is None:
            from pmresearch.storage import Storage
            self._storage = Storage(self.cfg)
        return self._storage

    @property
    def client(self):
        if self._client is None:
            from pmresearch.http import ApiClient, RawArchive
            from pmresearch.storage import DuckFetchLog
            arch = RawArchive(self.cfg.path_of("storage.raw_dir")) if self.cfg.get("http.archive_raw", True) else None
            self._client = ApiClient(self.cfg, archive=arch,
                                     fetch_log=DuckFetchLog(self.storage))
        return self._client

    def light_client(self):
        """ApiClient whose fetch log stays in memory: used by long-running commands that must not open DuckDB."""
        from pmresearch.http import ApiClient, MemoryFetchLog, RawArchive
        arch = RawArchive(self.cfg.path_of("storage.raw_dir")) if self.cfg.get("http.archive_raw", True) else None
        self._client = ApiClient(self.cfg, archive=arch, fetch_log=MemoryFetchLog())
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
        if self._storage is not None:
            self._storage.close()


def _print_df(df: pd.DataFrame, n: int = 30) -> None:
    if df is None or df.empty:
        print("(no rows)")
        return
    with pd.option_context("display.max_columns", 30, "display.width", 200, "display.max_colwidth", 60):
        print(df.head(n).to_string(index=False))


def _mode(a: argparse.Namespace) -> str:
    if getattr(a, "force", False):
        return "force"
    return "refresh" if getattr(a, "refresh", False) else "resume"


def _wallet_args(ctx: Ctx, default_sample: int | None = None) -> list[str]:
    a = ctx.args
    ws = [w.lower() for w in (getattr(a, "wallet", None) or [])]
    if ws:
        return ws
    n = getattr(a, "sample", None) or default_sample
    return _sample_wallets(ctx, int(n)) if n else []


def _sample_wallets(ctx: Ctx, n: int) -> list[str]:
    w = ctx.storage.df("SELECT wallet FROM wallets WHERE NOT COALESCE(excluded, FALSE) "
                       "ORDER BY leaderboard_rank NULLS LAST, leaderboard_pnl DESC NULLS LAST LIMIT ?", [n])
    return list(w["wallet"])


# ----------------------------------------------------------------------------- commands
def cmd_status(ctx: Ctx) -> int:
    cfg, a = ctx.cfg, ctx.args
    print(f"pmresearch {__version__}  config={cfg.path}  data_api_version={cfg.data_api_version()}")
    print("env: " + ", ".join(f"{k}={'set' if cfg.env(k) else 'unset'}" for k in ENV_KEYS))
    db = cfg.path_of("storage.duckdb_path")
    if db.exists():
        try:
            import duckdb
            con = duckdb.connect(str(db), read_only=True)
            tabs = [r[0] for r in con.execute("SELECT table_name FROM information_schema.tables WHERE table_schema='main' "
                                              "AND table_type='BASE TABLE' ORDER BY 1").fetchall()]
            counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tabs}
            con.close()
            print("local db: " + ", ".join(f"{k}={v}" for k, v in counts.items() if v))
        except Exception as exc:  # noqa: BLE001
            print(f"local db: unreadable ({type(exc).__name__}: {exc})")
    else:
        print(f"local db: not created yet ({db})")
    from pmresearch.http import ApiClient
    client = ApiClient(cfg)
    timeout = float(a.timeout or cfg.get("http.status_timeout_seconds", 6))
    rows, core_ok = [], True
    for api in ("gamma", "data", "clob", "binance", "blockscout"):
        probe = cfg.get(f"apis.{api}.status_probe")
        if not probe:
            continue
        ep = cfg.endpoint(api, probe["endpoint"])
        ok, code, err = client.probe(ep.url(), probe.get("params") or None, timeout=timeout)
        rows.append({"api": api, "url": ep.url(), "verified": ep.verified, "reachable": ok, "http": code, "error": err[:90]})
        if api in ("gamma", "data", "clob") and not ok:
            core_ok = False
    rpc = cfg.env(cfg.get("chain.rpc_url_env", "POLYGON_RPC_URL"))
    if rpc:
        try:
            r = client.client.post(rpc, json={"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []},
                                   timeout=timeout)
            res = r.json().get("result")
            rows.append({"api": "rpc", "url": "(POLYGON_RPC_URL)", "verified": True, "reachable": res == "0x89",
                         "http": r.status_code, "error": "" if res == "0x89" else f"chainId={res}"})
        except Exception as exc:  # noqa: BLE001
            rows.append({"api": "rpc", "url": "(POLYGON_RPC_URL)", "verified": True, "reachable": False, "http": None,
                         "error": f"{type(exc).__name__}"})
    client.close()
    _print_df(pd.DataFrame(rows))
    log_event(log, "status", reachable={r["api"]: r["reachable"] for r in rows})
    if not core_ok:
        print("\nPolymarket APIs are not reachable from this machine. Nothing was fetched. Check network / proxy "
              "(HTTP_PROXY / HTTPS_PROXY) and run `status` again. Offline commands (pnl, metrics, score, features, "
              "backtest, report, dq) still work on data already stored.")
        return EXIT_UNREACHABLE
    return EXIT_OK


def cmd_markets(ctx: Ctx) -> int:
    from pmresearch.collectors.gamma import GammaCollector, parse_bound
    a = ctx.args
    states = {"both": (False, True), "open": (False,), "closed": (True,)}[a.closed]
    try:
        lo, hi = parse_bound(a.end_date_min), parse_bound(a.end_date_max)
    except ValueError as exc:
        print(f"bad --end-date-min/--end-date-max: {exc}")
        return EXIT_USAGE
    if lo and hi and hi <= lo:
        print("--end-date-max must be later than --end-date-min")
        return EXIT_USAGE
    g = GammaCollector(ctx.cfg, ctx.client, ctx.storage)
    if a.from_wallets is not None:
        return _markets_from_wallets(ctx, g, [w.lower() for w in a.from_wallets])
    mdf, tdf = g.collect_crypto_markets(states, max_pages=a.max_pages, via=a.via, mode=_mode(a),
                                        end_date_min=lo, end_date_max=hi, slice_hours=a.slice_hours,
                                        unbounded=a.unbounded)
    print(f"crypto markets: {len(mdf)}  tokens: {len(tdf)}  (stored total: {ctx.storage.count('markets')})")
    if not mdf.empty:
        _print_df(mdf[[c for c in ("condition_id", "question", "crypto_asset", "cadence", "end_date", "closed") if c in mdf]], 15)
    return EXIT_OK


def _markets_from_wallets(ctx: Ctx, g, wallets: list[str]) -> int:
    """Markets that the given wallets (all wallets with stored activity/trades when none is given) traded but that
    are not stored yet, any category: the ledger needs their outcomes to tell realized from open positions."""
    where = ("WHERE wallet IN (" + ",".join("?" * len(wallets)) + ")") if wallets else ""
    q = (f"SELECT DISTINCT condition_id FROM (SELECT wallet, condition_id FROM activity UNION ALL "
         f"SELECT wallet, condition_id FROM trades) {where}")
    traded = [r[0] for r in ctx.storage.con.execute(q, wallets).fetchall() if r[0]]
    known = set() if _mode(ctx.args) == "force" else set(ctx.storage.table("markets")["condition_id"])
    todo = [c for c in traded if c not in known]
    print(f"conditions traded: {len(traded)}; not stored yet: {len(todo)}")
    mdf, tdf = g.collect_by_conditions(todo, force=_mode(ctx.args) == "force")
    crypto = int(mdf["is_crypto"].fillna(False).sum()) if not mdf.empty else 0
    print(f"markets fetched: {len(mdf)} (crypto: {crypto}, other: {len(mdf) - crypto}); tokens: {len(tdf)}; "
          f"still missing: {len(set(todo) - set(mdf.get('condition_id', pd.Series(dtype=str))))}")
    return EXIT_OK


def cmd_leaderboard(ctx: Ctx) -> int:
    from pmresearch.collectors.data_api import DataApiCollector
    a = ctx.args
    d = DataApiCollector(ctx.cfg, ctx.client, ctx.storage)
    cat = None if a.category in ("", "none") else (a.category or ctx.cfg.get("apis.data.leaderboard.category_crypto"))
    df = d.leaderboard(a.window, cat, a.sort_by, max_pages=a.max_pages, force=_mode(a) == "force")
    if df.empty:
        print("leaderboard returned no rows: today's snapshot is already complete (--force to refetch), or the "
              "category value is wrong ('crypto' is unverified: try --category none)")
        return EXIT_OK
    w = pd.DataFrame({"wallet": df["wallet"], "discovered_via": f"leaderboard:{a.window}:{cat}",
                      "discovered_at_utc": pd.Timestamp.now(tz="UTC").tz_localize(None), "name": df["name"],
                      "leaderboard_pnl": df["pnl"], "leaderboard_volume": df["volume"], "leaderboard_window": a.window,
                      "leaderboard_rank": df["rank"], "excluded": False, "excluded_reason": None})
    w = w[w["wallet"].str.startswith("0x")].drop_duplicates("wallet")
    from pmresearch.clean import excluded_addresses
    excl = {x.lower() for x in excluded_addresses(ctx.cfg)}
    w.loc[w["wallet"].isin(excl), ["excluded", "excluded_reason"]] = [True, "protocol_contract"]
    n = ctx.storage.insert("wallets", w, mode="replace")
    print(f"leaderboard rows: {len(df)} (snapshot {df['snapshot_date'].iloc[0]} in leaderboard_snapshots); "
          f"wallets stored/updated: {n}")
    _print_df(df[["rank", "wallet", "pnl", "volume", "name"]], 20)
    return EXIT_OK


def cmd_wallets(ctx: Ctx) -> int:
    a = ctx.args
    if a.add:
        rows = pd.DataFrame({"wallet": [x.lower() for x in a.add], "discovered_via": "manual",
                             "discovered_at_utc": pd.Timestamp.now(tz="UTC").tz_localize(None), "excluded": False})
        ctx.storage.insert("wallets", rows, mode="ignore")
    if a.exclude:
        for x in a.exclude:
            ctx.storage.con.execute("UPDATE wallets SET excluded=TRUE, excluded_reason=? WHERE wallet=?",
                                    [a.reason or "manual", x.lower()])
    _print_df(ctx.storage.df("SELECT * FROM wallets ORDER BY leaderboard_rank NULLS LAST LIMIT ?", [a.limit]), a.limit)
    return EXIT_OK


def cmd_progress(ctx: Ctx) -> int:
    """Progress of a pmresearch command running in this data directory, e.g. from another terminal."""
    from pmresearch.progress import pid_alive, read_state
    path = ctx.cfg.path_of("storage.logs_dir") / "progress.json"
    a = ctx.args
    while True:
        st = read_state(path)
        if st is None:
            print(f"no progress recorded yet ({path})")
            return EXIT_OK
        alive = st.get("running") and pid_alive(st.get("pid"))
        age = time.time() - float(st.get("updated_at_unix", 0))
        started = datetime.fromtimestamp(float(st.get("started_at_unix", 0)), timezone.utc)
        if alive:
            msg = f"RUNNING  pid {st['pid']}  `pmresearch {st.get('command', '')}`  since {fmt_dual(started)}\n  {st.get('line', '')}"
            if age > 60:
                msg += f"\n  (no update for {age:.0f}s: a long request or a slow step)"
        elif st.get("running"):
            msg = f"STOPPED  `pmresearch {st.get('command', '')}` (pid {st['pid']} gone; last: {st.get('line', '')})"
        elif st.get("exit_code"):
            msg = (f"FAILED (exit {st['exit_code']})  `pmresearch {st.get('command', '')}` after "
                   f"{st.get('elapsed_seconds', 0):.0f}s; see logs/pmresearch.jsonl")
        else:
            msg = f"FINISHED  `pmresearch {st.get('command', '')}` after {st.get('elapsed_seconds', 0):.0f}s"
        if a.watch and alive:
            print("\033[2J\033[H" + msg if sys.stdout.isatty() else msg, flush=True)
            time.sleep(max(0.5, a.interval))
            continue
        print(msg)
        return EXIT_OK


def cmd_fetch_wallet(ctx: Ctx) -> int:
    from pmresearch.collectors.data_api import DataApiCollector
    a = ctx.args
    wallets = [w.lower() for w in (a.wallet or [])] or _sample_wallets(ctx, a.sample or ctx.cfg.get("phases.sample_wallets", 5))
    if not wallets:
        print("no wallets given and none stored; run `leaderboard` or pass addresses")
        return EXIT_USAGE
    d = DataApiCollector(ctx.cfg, ctx.client, ctx.storage)
    since = None if a.since in (None, "", "all") else a.since   # the spec is anchored in fetch_log on first run
    import httpx

    from pmresearch.http import HttpError, PaginationError
    stats_rows, failed = [], []
    lvl = PROGRESS.current()
    lvl.total = len(wallets)
    for i, w in enumerate(wallets, 1):
        PROGRESS.step(lvl, i - 1, f"wallet {w[:10]}")
        try:
            out = d.fetch_wallet(w, since=since, max_pages=a.max_pages or ctx.cfg.get("phases.wallet_fetch_max_pages"),
                                 derive_roles=a.roles, mode=_mode(a), with_user_pnl=a.user_pnl)
        except (httpx.HTTPError, HttpError, PaginationError, OSError) as exc:
            # one wallet's failure (e.g. HTTP 503 deep in a huge history) must not stop the batch; its progress is
            # checkpointed, so re-running the same command continues it
            msg = f"{type(exc).__name__}: {redact(str(exc))[:160]}"
            failed.append((w, msg))
            log_event(log, "wallet fetch failed", wallet=w, err=msg)
            print(f"[{i}/{len(wallets)}] {w}: FAILED ({msg}); re-run the same command to continue it")
            PROGRESS.step(lvl, i)
            continue
        if out.get("user_stats"):
            stats_rows.append({"wallet": w, "stats_json": json.dumps(out["user_stats"], default=str),
                               "fetched_at_utc": pd.Timestamp.now(tz="UTC").tz_localize(None)})
        trunc = [k for k in ("trades_window", "activity_window")
                 if out.get(k) is not None and getattr(out[k], "truncated", False)]
        print(f"[{i}/{len(wallets)}] {w}: trades={len(out['trades'])} activity={len(out['activity'])} "
              f"positions={len(out['positions'])} closed={len(out['closed_positions'])}"
              + (f"  TRUNCATED by page cap: {', '.join(t.split('_')[0] for t in trunc)} (oldest part missing; "
                 "re-run to continue)" if trunc else "  (0 rows = already complete; --refresh for new data)"))
        PROGRESS.step(lvl, i)
    if stats_rows:
        ctx.storage.write_parquet("user_stats", pd.DataFrame(stats_rows), "data")
    if failed:
        print(f"{len(failed)} of {len(wallets)} wallets failed (re-run to continue them): "
              + ", ".join(w for w, _ in failed))
        if len(failed) == len(wallets):
            return EXIT_UNREACHABLE
    return EXIT_OK


def _load_user_stats(ctx: Ctx, near: dict | None = None) -> dict:
    """Per wallet, the stored user-stats snapshot computed closest to near[wallet] (e.g. the positions snapshot that
    marks its open holdings), else the latest one (pnl.nearest_user_stats)."""
    from pmresearch.pnl import nearest_user_stats
    views = ctx.storage.refresh_views()
    if "v_user_stats" not in views:
        return {}
    df = ctx.storage.df("SELECT wallet, stats_json, fetched_at_utc FROM v_user_stats")
    out = {}
    for w, g in df.groupby("wallet"):
        cands = [(r["fetched_at_utc"], json.loads(r["stats_json"])) for r in g.to_dict("records")]
        out[w] = nearest_user_stats(cands, (near or {}).get(w))
    return out


def _wallet_filter(ctx: Ctx) -> tuple[str, list]:
    ws = [w.lower() for w in (getattr(ctx.args, "wallet", None) or [])]
    if not ws:
        return "", []
    return "wallet IN (" + ",".join("?" * len(ws)) + ")", ws


def _clean_trades(ctx: Ctx, where: str | None = None, params: list | None = None) -> pd.DataFrame:
    from pmresearch.clean import clean_trades
    if where is None:
        where, params = _wallet_filter(ctx)
    trades = ctx.storage.table("trades", where, params)
    clean, clog = clean_trades(trades, ctx.cfg)
    if clog is not None and not clog.empty:
        ctx.storage.insert("cleaning_log", clog, mode="append")
    return clean if clean is not None else trades


def _chain_fees(ctx: Ctx, act: pd.DataFrame, trades: pd.DataFrame) -> pd.DataFrame:
    """OrderFilled fees from chain_logs for the wallets being analysed (empty when no chain data)."""
    from pmresearch.pnl import chain_fee_rows
    wallets = set()
    for f in (act, trades):
        if f is not None and not f.empty:
            wallets |= set(f["wallet"].astype(str).str.lower())
    if not wallets:
        return pd.DataFrame()
    logs = ctx.storage.table("chain_logs", "event_name IN ('order_filled_v2', 'order_filled_v1')")
    fees = chain_fee_rows(logs, trades, act)
    return fees[fees["wallet"].isin(wallets)] if not fees.empty else fees


def _wallets_to_analyse(ctx: Ctx) -> list[str]:
    """--wallet if given, else every wallet with stored activity or trades."""
    _, params = _wallet_filter(ctx)
    if params:
        return list(params)
    rows = ctx.storage.con.execute("SELECT DISTINCT lower(wallet) FROM activity UNION "
                                   "SELECT DISTINCT lower(wallet) FROM trades").fetchall()
    return sorted(r[0] for r in rows if r[0])


def _market_maps(ctx: Ctx):
    """(markets, condition -> tokens, token -> winner), loaded once per command."""
    if getattr(ctx, "_maps", None) is None:
        from pmresearch.pnl import maps_from_markets
        markets, tokens = ctx.storage.table("markets"), ctx.storage.table("tokens")
        ctx._maps = (markets, *maps_from_markets(markets, tokens))
        nr = markets["neg_risk"].fillna(False).astype(bool) if "neg_risk" in markets else pd.Series(False, index=markets.index)
        ctx._neg_risk = set(markets.loc[nr, "condition_id"])
    return ctx._maps


def _ledger(ctx: Ctx, wallets: list[str] | None = None):
    """Ledger for `wallets` (default: --wallet, else all). Commands call it one wallet at a time: the whole sample at
    once (5M activity rows for 30 wallets on 2026-12-17) ran out of memory."""
    from pmresearch.pnl import build_events, run_ledger
    if wallets is None:
        where, params = _wallet_filter(ctx)
    else:
        where, params = "wallet IN (" + ",".join("?" * len(wallets)) + ")", list(wallets)
    act = ctx.storage.table("activity", where, params)
    trades = _clean_trades(ctx, where, params)
    markets, cond_tokens, winners = _market_maps(ctx)
    pos = ctx.storage.table("positions", where, params)
    marks = {}
    if not pos.empty:
        p = pos.sort_values("snapshot_at_utc").groupby("token_id").tail(1)
        marks = {str(t): float(x) for t, x in zip(p["token_id"], p["current_price"]) if pd.notna(x)}
    events = build_events(act, trades, chain_fees=_chain_fees(ctx, act, trades))
    ctx._activity = act                       # reused by metrics for the wallets' fills
    res = run_ledger(events, cond_tokens, winners, marks, bool(ctx.cfg.get("pnl.include_income_in_total", True)),
                     bool(ctx.cfg.get("pnl.infer_unlisted_splits", True)), getattr(ctx, "_neg_risk", None))
    return res, trades, markets, pos


def cmd_pnl(ctx: Ctx) -> int:
    from pmresearch.dq import fetched_history
    from pmresearch.pnl import reconcile
    wallets = _wallets_to_analyse(ctx)
    pcfg = ctx.cfg.get("pnl", {}) or {}
    # API figures as close as possible to the moment of the positions snapshot whose prices mark open holdings
    near = dict(ctx.storage.con.execute("SELECT lower(wallet), MAX(snapshot_at_utc) FROM positions GROUP BY 1").fetchall())
    stats = _load_user_stats(ctx, near)
    history = fetched_history(ctx.storage.table("fetch_log"))
    summaries, recs = [], []
    for w in PROGRESS.iterate(wallets, "pnl wallets", detail=lambda x: x[:10]):
        res, _, _, pos = _ledger(ctx, [w])                 # one wallet at a time: bounded memory
        if res.summary.empty:
            continue
        if not res.ledger.empty:
            ctx.storage.replace_where("pnl_ledger", res.ledger, "wallet = ?", [w])
        r = reconcile(res.summary, pos, stats, pcfg.get("method", "fifo"),
                      float(pcfg.get("reconciliation_tolerance_usd", 5.0)),
                      float(pcfg.get("reconciliation_tolerance_pct", 0.02)), history=history)
        if not r.empty:
            ctx.storage.replace_where("pnl_reconciliation", r, "wallet = ?", [w])
            recs.append(r)
        summaries.append(res.summary)
    if not summaries:
        print("no events to process (fetch wallets first)")
        return EXIT_OK
    summary = pd.concat(summaries, ignore_index=True)
    rec = pd.concat(recs, ignore_index=True) if recs else pd.DataFrame()
    m = pcfg.get("method", "fifo")
    cols = ["wallet", f"total_pnl_{m}", f"total_pnl_gross_{m}", f"realized_{m}", f"unrealized_{m}", "income",
            "fees", "fees_chain", "fees_api", "fee_basis", "fee_coverage", "net_external", "anomalies",
            "unmarked_positions", "unmodeled_count"]
    _print_df(summary[[c for c in cols if c in summary]])
    if not rec.empty:
        c = rec[rec["comparable"]]
        print(f"\nreconciliation within tolerance: {int(c['within_tolerance'].sum())}/{len(c)} comparable rows "
              f"({len(rec) - len(c)} not comparable: history fetched does not reach the wallet's join date, a capped "
              f"fetch, or current-positions-only API values; see scope_note)")
    return EXIT_OK


def cmd_metrics(ctx: Ctx) -> int:
    from pmresearch.clean import clean_trades
    from pmresearch.metrics import compute_metrics, ledger_fills
    # one as-of for every wallet: the latest metrics are selected by MAX(as_of_utc)
    as_of = pd.Timestamp(ctx.args.as_of) if ctx.args.as_of else pd.Timestamp.now(tz="UTC").tz_localize(None)
    parts = []
    for w in PROGRESS.iterate(_wallets_to_analyse(ctx), "metrics wallets", detail=lambda x: x[:10]):
        res, trades, markets, _ = _ledger(ctx, [w])        # one wallet at a time: bounded memory
        fills, _clog = clean_trades(ledger_fills(getattr(ctx, "_activity", None), trades), ctx.cfg)
        if fills is None or fills.empty:
            continue
        closed = ctx.storage.table("closed_positions", "wallet = ?", [w])
        parts.append(compute_metrics(fills, res, markets, ctx.cfg, as_of=as_of, closed_positions=closed))
    if not parts:
        print("no trades stored")
        return EXIT_OK
    m = pd.concat(parts, ignore_index=True)
    m["computed_at_utc"] = pd.Timestamp.now(tz="UTC").tz_localize(None)
    ctx.storage.insert("wallet_metrics", m, mode="replace")
    _print_df(m[["wallet", "window_name", "trade_count", "total_pnl", "roi", "max_drawdown", "dominance",
                 "bilateral_ratio"]], 40)
    return EXIT_OK


def cmd_profile(ctx: Ctx) -> int:
    """Stage D: strategy profile of each wallet from its full stored history (pmresearch.profile)."""
    from pmresearch.profile import per_market, render_markdown, wallet_profile
    from pmresearch.report import provenance, write_table
    from pmresearch.scoring import verification_status
    a = ctx.args
    if a.wallet:
        wallets = [w.lower() for w in a.wallet]
    else:
        scr = ctx.cfg.get("screening", {}) or {}
        ver = verification_status(ctx.storage.table("pnl_reconciliation"), scr.get("max_pnl_gap_pct"),
                                  float(scr.get("max_pnl_gap_usd", 0) or 0))
        share = dict(ctx.storage.con.execute(
            "SELECT wallet, crypto_share FROM wallet_metrics WHERE window_name = 'all' AND as_of_utc = "
            "(SELECT MAX(as_of_utc) FROM wallet_metrics)").fetchall())
        wallets = sorted(w for w, (ok, _) in ver.items()
                         if ok and (share.get(w) or 0) >= float(scr.get("min_crypto_share", 0.5) or 0))
    if not wallets:
        print("no wallets to profile (none verified with a Crypto share above the minimum; or pass --wallet)")
        return EXIT_OK
    markets = _market_maps(ctx)[0]
    mcols = ["condition_id", "question", "is_crypto", "is_updown", "cadence", "cadence_minutes", "end_date", "neg_risk",
             "start_date", "crypto_asset", "fee_rate", "winning_outcome_index"]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ")
    out_dir = Path(a.out) if a.out else ctx.cfg.path_of("storage.reports_dir") / "profiles" / stamp
    prov = provenance(ctx.storage, ctx.cfg)
    profiles = []
    for w in PROGRESS.iterate(wallets, "profile wallets", detail=lambda x: x[:10]):
        res, _, _, _ = _ledger(ctx, [w])
        act = getattr(ctx, "_activity", pd.DataFrame())
        fills = act[act["type"].astype(str).str.upper() == "TRADE"].copy() if not act.empty else act
        if fills.empty:
            continue
        # taker = the fill is in the taker-only /v2/trades feed of a completed fetch (inference, see profile.py)
        tk = ctx.storage.df("SELECT DISTINCT tx_hash, token_id, upper(side) AS side FROM trades WHERE wallet = ?", [w])
        keys = set(zip(tk["tx_hash"], tk["token_id"].astype(str), tk["side"]))
        fills["taker"] = [(t, str(k), str(sd).upper()) in keys
                          for t, k, sd in zip(fills["tx_hash"], fills["token_id"], fills["side"])]
        mk = markets[markets["condition_id"].isin(set(fills["condition_id"]))][[c for c in mcols if c in markets]]
        pm = per_market(fills, res.ledger, res.open_positions, mk)
        summ = res.summary.iloc[0].to_dict() if not res.summary.empty else {}
        prof = wallet_profile(w, pm, fills, summ)
        profiles.append(prof)
        write_table(pm.assign(wallet=w), out_dir, f"markets_{w[:10]}", prov, ["parquet"])
        print(f"{w}: {prof['markets']} markets, main by volume {prof.get('main_bucket_by_volume')}, "
              f"main by PnL {prof.get('main_bucket_by_pnl')}, PnL over markets {prof.get('pnl_markets', 0):,.0f}")
    (out_dir / "profiles.json").write_text(json.dumps(profiles, indent=2, default=str), encoding="utf-8")
    (out_dir / "profiles.md").write_text(render_markdown(profiles), encoding="utf-8")
    print(f"profiles written: {out_dir}")
    return EXIT_OK


def cmd_market_calibration(ctx: Ctx) -> int:
    """Stage E check: edge of buying at price p, t seconds before the end, on every taker trade of a sample of
    resolved Crypto up/down markets (pmresearch.market_calibration). Trades are cached as Parquet in --trades-dir;
    the DuckDB file is only read at the start (markets), then closed, so other commands can run meanwhile."""
    from pmresearch.backtest.models import FeeModel
    from pmresearch.collectors.data_api import DataApiCollector
    from pmresearch.market_calibration import calibration_tables, enrich, select_markets
    a = ctx.args
    cols = ["condition_id", "end_date", "is_updown", "cadence", "crypto_asset", "winning_outcome_index", "question"]
    markets = ctx.storage.df(f"SELECT {', '.join(cols)} FROM markets WHERE is_updown AND is_crypto")
    ctx.storage.close()
    ctx._storage = None
    sel = select_markets(markets, a.start, a.end, a.cadence, [x.upper() for x in a.asset], a.per_group)
    if sel.empty:
        print("no resolved up/down markets match")
        return EXIT_OK
    tdir = Path(a.trades_dir) if a.trades_dir else ctx.cfg.path_of("storage.root") / "market_trades"
    tdir.mkdir(parents=True, exist_ok=True)
    have = set()
    for f in tdir.glob("*.parquet"):
        have |= set(pd.read_parquet(f, columns=["condition_id"])["condition_id"])
    todo = [c for c in sel["condition_id"] if c not in have]
    print(f"{len(sel)} markets selected, {len(sel) - len(todo)} already cached, {len(todo)} to fetch")
    col = DataApiCollector(ctx.cfg, ctx.light_client(), storage=None)
    batch, failed, stamp = [], 0, datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")

    def flush(n: int) -> None:
        if batch:
            pd.concat(batch, ignore_index=True).to_parquet(tdir / f"trades_{stamp}_{n:05d}.parquet", index=False)
            batch.clear()

    ends = dict(zip(sel["condition_id"], pd.to_datetime(sel["end_date"])))
    for i, cid in enumerate(PROGRESS.iterate(todo, "market trades", detail=lambda c: c[:10])):
        since = int((ends[cid] - pd.Timedelta(days=a.lookback_days) - pd.Timestamp("1970-01-01")).total_seconds())
        try:
            df = col.trades(condition_id=cid, since=since, taker_only=True, mode="force",
                            now=int((ends[cid] + pd.Timedelta(days=1) - pd.Timestamp("1970-01-01")).total_seconds()))
        except Exception as exc:  # noqa: BLE001  one market failing must not stop the sample
            failed += 1
            log_event(log, "market trades failed", condition_id=cid, error=f"{type(exc).__name__}: {exc}")
            continue
        batch.append(df.assign(condition_id=cid) if df.empty else df)
        if len(batch) >= 50:
            flush(i)
    flush(len(todo))
    trades = pd.concat([pd.read_parquet(f) for f in tdir.glob("*.parquet")], ignore_index=True)
    trades = trades[trades["condition_id"].isin(set(sel["condition_id"]))].drop_duplicates("trade_uid")
    fills = enrich(trades, sel, FeeModel.from_config(ctx.cfg), a.split)
    out_dir = Path(a.out) if a.out else ctx.cfg.path_of("storage.reports_dir") / "market_calibration" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    fills.to_parquet(out_dir / "fills.parquet", index=False)
    tables = calibration_tables(fills, _calibration_rules(a))
    md = [f"# Market-wide calibration ({len(sel)} markets, {len(fills):,} fills, {failed} markets failed)", "",
          f"Markets: resolved Crypto up/down {', '.join(a.cadence)} of {', '.join(a.asset)} ending {a.start} to {a.end}, "
          f"{'all' if not a.per_group else str(a.per_group) + ' per asset, cadence and day'}; period split at "
          f"{a.split or '-'}. Method and caveats: `pmresearch/market_calibration.py`.", ""]
    from pmresearch.profile import _md
    for name, t in tables.items():
        t.to_parquet(out_dir / f"{name}.parquet", index=False)
        md += [f"## {name}", "", _md(t.round(4) if len(t) else t), ""]
    (out_dir / "calibration.md").write_text("\n".join(md), encoding="utf-8")
    print(f"{len(fills):,} fills from {fills['condition_id'].nunique() if len(fills) else 0} markets; written: {out_dir}")
    return EXIT_OK


def _calibration_rules(a) -> list[tuple[float, float, float]] | None:
    """--rule lo:hi:secs entries (default: market_calibration.DEFAULT_RULES, the late-favorite bands seen in the
    Stage D wallets)."""
    return [tuple(float(x) for x in r.split(":")) for r in a.rule] if a.rule else None


def cmd_strategy_backtest(ctx: Ctx) -> int:
    """Replay the stage D/E rules over cached market-wide trades (pmresearch.strategy). Simulation only."""
    from pmresearch.backtest.models import FeeModel, TakerDelayModel
    from pmresearch.profile import _md
    from pmresearch.strategy.params import load_params
    from pmresearch.strategy.replay import load_markets_parquet, load_trades, run_replay, select
    from pmresearch.strategy.report import frames, pair_breakdown, rejections, summarize
    from pmresearch.strategy.variants import STANDARD, overrides_for
    a = ctx.args
    names = STANDARD if (a.variants or ["standard"]) == ["standard"] else list(a.variants)
    params = {n: load_params(ctx.cfg, overrides_for(n), a.set) for n in names}
    cads = set().union(*(p.cadences() for p in params.values()))
    if not cads:
        print("no rule is enabled in the chosen variants")
        return EXIT_OK
    tdir = Path(a.trades_dir) if a.trades_dir else ctx.cfg.path_of("storage.root") / "market_trades"
    markets = load_markets_parquet(ctx.cfg.path_of("storage.parquet_dir"))
    trades = load_trades(tdir)
    assets = sorted(set().union(*(set(p.assets) for p in params.values())))
    sel = select(markets, trades, a.start, a.end, cads, assets)
    trades = trades[trades["condition_id"].isin(set(sel["condition_id"]))]
    split_ts = pd.Timestamp(a.split).timestamp() if a.split else None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ")
    out_dir = Path(a.out) if a.out else ctx.cfg.path_of("storage.reports_dir") / "strategy_backtest" / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"{len(sel)} resolved markets with trades ({', '.join(sorted(cads))}), {len(trades):,} prints; "
          f"variants: {', '.join(names)}")
    summaries, pairs, rejects = [], [], []
    for name in PROGRESS.iterate(names, "variants", detail=lambda x: x):
        p = params[name]
        m = sel[sel["cadence"].isin(p.cadences())]
        t = trades[trades["condition_id"].isin(set(m["condition_id"]))]
        prog = PROGRESS.current()
        eng = run_replay(p, m, t, FeeModel.from_config(ctx.cfg), TakerDelayModel.from_config(ctx.cfg),
                         progress=lambda i, n: PROGRESS.step(prog, detail=f"{name} {i:,}/{n:,} events"))
        fr = frames(eng)
        vdir = out_dir / name
        vdir.mkdir(exist_ok=True)
        for k, df in fr.items():
            if not df.empty:
                df.to_parquet(vdir / f"{k}.parquet", index=False)
        (vdir / "params.json").write_text(json.dumps(p.to_dict(), indent=2), encoding="utf-8")
        sm = summarize(fr, split_ts, name)
        summaries.append(sm)
        pb = pair_breakdown(fr, split_ts)
        if len(pb):
            pairs.append(pb.assign(variant=name))
        rj = rejections(fr)
        if len(rj):
            rejects.append(rj.assign(variant=name))
        days = sorted(eng.risk.stopped_days)
        line = sm[sm["period"] == "all"].round(4).to_dict("records") if len(sm) else []
        print(f"{name}: {line}{'; daily stop on ' + ', '.join(days) if days else ''}")
    summary = pd.concat(summaries, ignore_index=True) if summaries else pd.DataFrame()
    summary.to_parquet(out_dir / "summary.parquet", index=False)
    md = [f"# Strategy backtest ({len(sel)} markets, {a.start} to {a.end}, split {a.split or '-'})", "",
          "Simulation over cached market-wide taker prints; method, fill model and definitions: "
          "`pmresearch/strategy/replay.py`, `core.py`, `report.py`. Overrides: " + (", ".join(a.set or []) or "none"), "",
          "## Summary", "", _md(summary.round(4)), ""]
    if pairs:
        pt = pd.concat(pairs, ignore_index=True)
        pt.to_parquet(out_dir / "pair_breakdown.parquet", index=False)
        md += ["## R1: completed sets vs unhedged first legs", "", _md(pt.round(4)), ""]
    if rejects:
        rt = pd.concat(rejects, ignore_index=True)
        md += ["## Rejected orders (risk manager)", "", _md(rt), ""]
    (out_dir / "report.md").write_text("\n".join(md), encoding="utf-8")
    print(f"written: {out_dir}")
    return EXIT_OK


def cmd_paper(ctx: Ctx) -> int:
    """Paper trading on live public data (pmresearch.strategy.paper): a simulated ledger, no orders, no keys."""
    from pmresearch.backtest.models import FeeModel, TakerDelayModel
    from pmresearch.collectors.gamma import GammaCollector
    from pmresearch.profile import _md
    from pmresearch.strategy.paper import PaperTrader
    from pmresearch.strategy.params import load_params
    from pmresearch.strategy.variants import overrides_for
    a = ctx.args
    params = load_params(ctx.cfg, overrides_for(a.variant), a.set)
    if not params.cadences():
        print("no rule is enabled (strategy.*.enabled in config, --variant or --set)")
        return EXIT_USAGE
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ")
    out_dir = Path(a.out) if a.out else ctx.cfg.path_of("storage.reports_dir") / "paper" / stamp
    client = ctx.light_client()
    pt = PaperTrader(ctx.cfg, params, out_dir, GammaCollector(ctx.cfg, client, storage=None),
                     FeeModel.from_config(ctx.cfg), TakerDelayModel.from_config(ctx.cfg), horizon_min=a.horizon_min)
    if a.carry_from:                                     # earlier chunks of a long run: whole-day loss stop, and
        carried = pt.carry_day_pnl(a.carry_from)         # no second entry in a round an earlier chunk holds
        held = pt.skip_held_markets(a.carry_from)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        print(f"daily loss stop: carried realized pnl {carried.get(today, 0.0):+.2f} USDC for {today} from earlier "
              f"chunks ({pt.stats.get('carried_open_positions', 0)} positions they left open settled from Gamma); "
              f"{held} markets already held by earlier chunks are skipped")
    enabled = [r for r, on in (("R1", params.pair.enabled), ("R2", params.favorite.enabled), ("R6", params.mid.enabled)) if on]
    print(f"paper trading {', '.join(enabled)} on {', '.join(sorted(params.cadences()))} rounds of "
          f"{', '.join(params.assets)} for {a.minutes:g} min (simulation: no orders are sent) -> {out_dir}")
    st = asyncio.run(pt.run(a.minutes, a.settle_wait_min))
    sm = pd.read_parquet(out_dir / "summary.parquet") if (out_dir / "summary.parquet").exists() else pd.DataFrame()
    md = [f"# Paper trading {stamp}", "", f"Rules: {', '.join(enabled)}; overrides: {', '.join(a.set or []) or 'none'}; "
          f"{a.minutes:g} min. Simulation only.", "", "```", json.dumps(st, indent=2), "```", "", _md(sm.round(4))]
    (out_dir / "report.md").write_text("\n".join(md), encoding="utf-8")
    print(json.dumps(st))
    if len(sm):
        _print_df(sm[["rule", "rounds_ordered", "rounds_filled", "shares", "usdc", "pnl", "cents_per_share"]], 10)
    return EXIT_OK


def cmd_paper_report(ctx: Ctx) -> int:
    """Combine paper-trading chunks per variant (pmresearch.strategy.paper_report); --settle asks Gamma (public,
    read-only) how markets left open by an interrupted chunk resolved."""
    from pmresearch.profile import _md
    from pmresearch.strategy.paper_report import combine, find_runs, leftovers, settle_leftovers, summarize_variant
    a = ctx.args
    if a.root and not Path(a.root).exists():
        print(f"no paper runs under {a.root}")
        return EXIT_OK
    root = Path(a.root) if a.root else ctx.cfg.path_of("storage.reports_dir") / "paper"
    runs = find_runs(root, a.variants)
    if not runs:
        print(f"no paper runs under {root}")
        return EXIT_OK
    if a.export:
        from pmresearch.strategy.paper_report import export
        print(f"exported {export(runs, a.export)} chunks -> {a.export}")
    data = combine(runs)
    if a.settle:
        from pmresearch.collectors.gamma import GammaCollector
        cids = sorted({c for fr in data.values() for c in leftovers(fr).get("cid", pd.Series(dtype=str))})
        winners = {}
        if cids:
            mdf, _ = GammaCollector(ctx.cfg, ctx.light_client(), storage=None).collect_by_conditions(cids, force=True)
            if not mdf.empty:
                winners = dict(zip(mdf["condition_id"], mdf["winning_outcome_index"]))
        data = {v: settle_leftovers(fr, winners) for v, fr in data.items()}
    parts, lines = [], []
    for v, fr in data.items():
        sm = summarize_variant(fr, v)
        if len(sm):
            parts.append(sm)
        lo = leftovers(fr)
        chunks = sorted({r for r in fr["orders"].get("run", pd.Series(dtype=str))})
        lines.append(f"- {v}: {len(chunks)} chunks, {len(lo)} filled positions not settled yet")
    summary = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    out_dir = Path(a.out) if a.out else root
    out_dir.mkdir(parents=True, exist_ok=True)
    summary.to_parquet(out_dir / "paper_summary.parquet", index=False)
    cols = ["variant", "day", "rounds_ordered", "rounds_filled", "fill_rate", "shares", "usdc", "fees", "pnl",
            "cents_per_share", "pnl_per_usdc", "per_round_mean", "per_round_se", "t", "round_win_rate", "max_drawdown"]
    md = ["# Paper trading, all chunks", "", "Simulation only. Definitions: `pmresearch/strategy/report.py`.", "",
          *lines, "", _md(summary[[c for c in cols if c in summary]].round(4) if len(summary) else summary)]
    (out_dir / "paper_summary.md").write_text("\n".join(md), encoding="utf-8")
    print("\n".join(lines))
    if len(summary):
        _print_df(summary[summary["day"] == "all"][[c for c in cols if c in summary]], 20)
    print(f"written: {out_dir / 'paper_summary.md'}")
    return EXIT_OK


def _latest_metrics(ctx: Ctx) -> pd.DataFrame:
    return ctx.storage.df("SELECT * FROM wallet_metrics WHERE as_of_utc = (SELECT MAX(as_of_utc) FROM wallet_metrics)")


def cmd_score(ctx: Ctx) -> int:
    from pmresearch.scoring import score_wallets, verification_status
    m = _latest_metrics(ctx)
    if m.empty:
        print("no wallet_metrics; run `metrics` first")
        return EXIT_OK
    scr = ctx.cfg.get("screening", {}) or {}
    ver = verification_status(ctx.storage.table("pnl_reconciliation"), scr.get("max_pnl_gap_pct"),
                              float(scr.get("max_pnl_gap_usd", 0) or 0))
    scores, comps = score_wallets(m, ctx.cfg, ctx.args.preset, ver)
    ctx.storage.insert("wallet_scores", scores, mode="replace")
    ctx.storage.insert("wallet_score_components", comps, mode="append")
    s = scores[scores["window_name"] == ctx.args.window] if ctx.args.window else scores
    _print_df(s.sort_values("score", ascending=False)[["wallet", "window_name", "score", "passed_filters", "filter_reasons"]], 40)
    return EXIT_OK


def cmd_features(ctx: Ctx) -> int:
    from pmresearch.features import label_all
    m = _latest_metrics(ctx)
    if m.empty:
        print("no wallet_metrics; run `metrics` first")
        return EXIT_OK
    from pmresearch.clean import clean_trades
    from pmresearch.metrics import ledger_fills
    markets = _market_maps(ctx)[0]
    ph = ctx.storage.table("price_history")
    kl = ctx.storage.table("binance_klines")
    fparts, lparts = [], []
    for w in PROGRESS.iterate(sorted(set(m["wallet"])), "feature wallets", detail=lambda x: x[:10]):
        act = ctx.storage.table("activity", "wallet = ?", [w])          # one wallet at a time: bounded memory
        trades, _clog = clean_trades(ledger_fills(act, _clean_trades(ctx, "wallet = ?", [w])), ctx.cfg)
        f, lab = label_all(trades, m[m["wallet"] == w], ctx.cfg, markets, act, ph if not ph.empty else None,
                           kl if not kl.empty else None, None, ctx.args.min_confidence)
        fparts.append(f)
        lparts.append(lab)
    feats = pd.concat(fparts, ignore_index=True) if fparts else pd.DataFrame()
    labels = pd.concat(lparts, ignore_index=True) if lparts else pd.DataFrame()
    if not labels.empty:
        ctx.storage.insert("strategy_labels", labels, mode="append")
    ctx.storage.write_parquet("wallet_features", feats, "derived")
    top = labels.sort_values("confidence", ascending=False).groupby(["wallet", "window_name"]).head(1) if not labels.empty else labels
    _print_df(top[["wallet", "window_name", "label", "confidence", "claim_type"]] if not top.empty else top, 40)
    return EXIT_OK


def _open_crypto_tokens(ctx: Ctx, n: int) -> list[str]:
    """Token ids of the n soonest-ending open crypto markets, read from the markets Parquet files through an
    in-memory DuckDB connection (the main database file is never opened, so no lock is taken)."""
    import duckdb
    d = ctx.cfg.path_of("storage.parquet_dir") / "markets"
    if not d.exists() or not any(d.rglob("*.parquet")):
        return []
    glob = str(d / "**" / "*.parquet").replace("'", "''")
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    con = duckdb.connect(":memory:")
    try:
        rows = con.execute(
            f"SELECT token_ids FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY condition_id ORDER BY fetched_at_utc "
            f"DESC NULLS LAST) AS rn FROM read_parquet('{glob}', hive_partitioning=1, union_by_name=1)) "
            "WHERE rn = 1 AND COALESCE(closed, FALSE) = FALSE AND COALESCE(is_crypto, FALSE) AND end_date > ? "
            "ORDER BY end_date LIMIT ?", [now_utc, n]).fetchall()
    finally:
        con.close()
    out: list[str] = []
    for (t,) in rows:
        out += json.loads(t) if t else []
    return out


def cmd_record_books(ctx: Ctx) -> int:
    """Writes Parquet files into storage.book_staging_dir only; DuckDB is not opened (run `merge-books` later)."""
    from pmresearch.books import stage_dir, write_stage
    a = ctx.args
    tokens = list(a.tokens or []) or _open_crypto_tokens(ctx, a.from_markets)
    if not tokens:
        print("no tokens: pass --tokens or run `markets` first")
        return EXIT_USAGE
    out_dir = stage_dir(ctx.cfg)
    if a.rest:
        from pmresearch.collectors.clob import ClobCollector
        c = ClobCollector(ctx.cfg, ctx.light_client(), storage=None)
        end, n = time.monotonic() + a.duration, 0
        while True:
            df = c.book_snapshot_rows(tokens)
            write_stage(df, out_dir, "rest")
            n += len(df)
            if time.monotonic() + a.interval > end:
                break
            time.sleep(a.interval)
        print(f"REST book snapshots staged: {n} -> {out_dir}  (run `merge-books` to load them into DuckDB)")
        return EXIT_OK
    from pmresearch.collectors.ws_recorder import WsRecorder
    rec = WsRecorder(ctx.cfg, storage=None, out_dir=out_dir)
    n = asyncio.run(rec.run(tokens, a.duration))
    print(f"WS rows staged: {n} for {len(tokens)} tokens -> {out_dir}  (run `merge-books` to load them)")
    return EXIT_OK


def cmd_merge_books(ctx: Ctx) -> int:
    from pmresearch.books import merge_books, stage_dir
    res = merge_books(ctx.storage, stage_dir(ctx.cfg), keep_files=not ctx.args.delete_staged, limit=ctx.args.limit)
    print(f"merged files: {res['files_merged']} ({res['rows']} rows); already merged: {res['files_already_merged']}; "
          f"staging dir: {res['staging_dir']}")
    return EXIT_OK


# ----------------------------------------------------------------------------- extra collectors
def cmd_chain(ctx: Ctx) -> int:
    from pmresearch.collectors.chain import ChainCollector
    cfg, a = ctx.cfg, ctx.args
    env = cfg.get("chain.rpc_url_env", "POLYGON_RPC_URL")
    if not cfg.env(env):
        print(f"{env} is not set: chain logs need your own Polygon JSON-RPC endpoint (see .env.example). "
              "Nothing was fetched.")
        return EXIT_OK if a.skip_if_unconfigured else EXIT_USAGE
    events = list(a.event or cfg.get("chain.default_events") or (cfg.get("chain.events") or {}).keys())
    unknown = [e for e in events if e not in (cfg.get("chain.events") or {})]
    if unknown:
        print(f"unknown event(s) {unknown}; configured: {sorted(cfg.get('chain.events') or {})}")
        return EXIT_USAGE
    wallets = _wallet_args(ctx)
    if not wallets and not a.unfiltered:
        print("pass --wallet ADDR / --sample N (logs that involve those wallets), or --unfiltered to collect every "
              "log of the configured contracts (very large)")
        return EXIT_USAGE
    c = ChainCollector(cfg, ctx.client, ctx.storage)
    head = a.to_block if a.to_block is not None else c.block_number() - int(cfg.get("chain.confirmations", 5))
    rows = []
    for w in (wallets or [None]):
        for ev in events:
            r = c.collect_window(ev, since=a.since, to_block=head, wallet=w, mode=_mode(a), max_chunks=a.max_chunks,
                                 with_timestamps=a.timestamps)
            rows.append({"event": ev, "wallet": w or "(all)", "rows": r.get("rows", 0), "runs": len(r.get("runs", [])),
                         "note": r.get("skipped") or ""})
    _print_df(pd.DataFrame(rows), 500)
    print(f"head block used: {head}.  Events without an indexed wallet slot (FeeCharged: receiver, not payer) are "
          "skipped under a wallet filter; fees per order come from OrderFilled.")
    return EXIT_OK


def cmd_klines(ctx: Ctx) -> int:
    from pmresearch.collectors.binance import BinanceCollector
    a = ctx.args
    symbols = a.symbol or list(ctx.cfg.get("apis.binance.symbols") or [])
    b = BinanceCollector(ctx.cfg, ctx.client, ctx.storage)
    rows = []
    for sym in symbols:
        df = b.klines_incremental(sym, a.interval, a.market, since=a.since, mode=_mode(a),
                                  max_requests=a.max_requests)
        rows.append({"symbol": sym, "market": a.market, "interval": a.interval, "rows": len(df),
                     "last_open_utc": (pd.to_datetime(df["open_time_ms"].max(), unit="ms") if not df.empty else None)})
    _print_df(pd.DataFrame(rows))
    return EXIT_OK


def _recent_window(ctx: Ctx) -> dict:
    return {"lookback_hours": float(ctx.cfg.get("markets.recent_lookback_hours", 48)),
            "horizon_hours": float(ctx.cfg.get("markets.recent_horizon_hours", 48))}


def cmd_price_history(ctx: Ctx) -> int:
    from pmresearch.collectors.price_history import fetch_price_history, recent_market_tokens
    a = ctx.args
    tokens = list(a.token or []) or (recent_market_tokens(ctx.storage, a.from_markets, updown_only=not a.any_market,
                                                         **_recent_window(ctx)) if a.from_markets else [])
    if not tokens:
        print("no tokens: pass --token or --from-markets N (after `markets`)")
        return EXIT_USAGE
    rows = [fetch_price_history(ctx.cfg, ctx.client, ctx.storage, t, a.source, a.since, _mode(a),
                                fidelity=a.fidelity) for t in tokens]
    _print_df(pd.DataFrame(rows), 100)
    return EXIT_OK


def cmd_transfers(ctx: Ctx) -> int:
    from pmresearch.collectors.blockscout import BlockscoutCollector
    a = ctx.args
    wallets = _wallet_args(ctx)
    if not wallets:
        print("no wallets: pass addresses or --sample N")
        return EXIT_USAGE
    b = BlockscoutCollector(ctx.cfg, ctx.client, ctx.storage)
    rows = []
    for w in wallets:
        for tt in (a.token_type or [None]):
            df = b.token_transfers(w, tt, max_pages=a.max_pages, mode=_mode(a))
            rows.append({"wallet": w, "token_type": tt or "(all)", "rows": len(df)})
    _print_df(pd.DataFrame(rows), 100)
    return EXIT_OK


def cmd_holders(ctx: Ctx) -> int:
    from pmresearch.collectors.data_api import DataApiCollector
    a = ctx.args
    conds = list(a.condition or [])
    if not conds and a.from_markets:
        from pmresearch.collectors.price_history import recent_crypto_markets
        conds = list(recent_crypto_markets(ctx.storage, a.from_markets, updown_only=not a.any_market,
                                           **_recent_window(ctx))["condition_id"])
    if not conds:
        print("no conditions: pass --condition or --from-markets N (after `markets`)")
        return EXIT_USAGE
    d = DataApiCollector(ctx.cfg, ctx.client, ctx.storage)
    df = d.holders(conds, include_pnl=True if a.include_pnl else None, max_pages=a.max_pages, force=a.force,
                   min_balance=a.min_balance)
    print(f"holder rows: {len(df)} for {len(conds)} condition(s) (holders_snapshots, dated)")
    if not df.empty:
        _print_df(df[["condition_id", "token_id", "wallet", "amount", "total_pnl"]], 20)
    return EXIT_OK


def cmd_user_pnl(ctx: Ctx) -> int:
    from pmresearch.collectors.data_api import DataApiCollector
    a = ctx.args
    wallets = _wallet_args(ctx)
    if not wallets:
        print("no wallets: pass addresses or --sample N")
        return EXIT_USAGE
    d = DataApiCollector(ctx.cfg, ctx.client, ctx.storage)
    rows = []
    for w in wallets:
        df = d.user_pnl(w, a.interval, a.fidelity, force=a.force)
        last = df.sort_values("ts_unix").iloc[-1] if not df.empty else {}
        rows.append({"wallet": w, "points": len(df), "economic_pnl": last.get("economic_pnl") if len(df) else None,
                     "fees_paid": last.get("fees_paid") if len(df) else None,
                     "note": "" if len(df) else "already taken today (--force) or no data"})
    _print_df(pd.DataFrame(rows), 100)
    return EXIT_OK


def cmd_biggest_winners(ctx: Ctx) -> int:
    from pmresearch.collectors.data_api import DataApiCollector
    a = ctx.args
    cat = None if a.category in (None, "", "none") else a.category
    df = DataApiCollector(ctx.cfg, ctx.client, ctx.storage).biggest_winners(a.window, cat, a.max_pages, a.force)
    print(f"biggest-winners rows: {len(df)} (biggest_winners, dated snapshot; 0 = taken today, --force to refetch)")
    if not df.empty:
        _print_df(df[["wallet", "pnl", "condition_id", "event_slug", "resolved_at"]], 20)
    return EXIT_OK


def _backtest_data(ctx: Ctx):
    from pmresearch.backtest import build_data
    a, bt = ctx.args, ctx.cfg.get("backtest", {}) or {}
    st = pd.Timestamp(a.start) if a.start else None
    en = pd.Timestamp(a.end) if a.end else None
    q, params = "SELECT * FROM markets WHERE 1=1", []
    if st is not None:
        q += " AND (end_date IS NULL OR end_date >= ?)"
        params.append(st.to_pydatetime())
    if en is not None:
        q += " AND (start_date IS NULL OR start_date <= ?)"
        params.append(en.to_pydatetime())
    if a.asset:
        q += " AND crypto_asset = ?"
        params.append(a.asset.upper())
    if not getattr(a, "any_market", False):
        # markets --from-wallets also stores the non-Crypto markets wallets traded; they are not this study's universe
        q += " AND COALESCE(is_crypto, FALSE)"
    markets = ctx.storage.df(q, params)  # survivorship guard: no filter on resolution / outcome
    tokens = ctx.storage.table("tokens")
    snap = ctx.storage.table("orderbook_snapshots") if a.source in ("auto", "books") else None
    ph = ctx.storage.table("price_history") if a.source in ("auto", "history") else None
    tape = ctx.storage.table("trades") if a.with_tape else None
    data = build_data(markets, tokens, snap, ph, tape, float(bt.get("synthetic_half_spread", 0.005)),
                      bt.get("allowed_event_types"))
    s_ms = int(st.value // 1_000_000) if st is not None else None
    e_ms = int(en.value // 1_000_000) if en is not None else None
    return data.window(s_ms, e_ms) if (s_ms or e_ms) else data


def cmd_backtest(ctx: Ctx) -> int:
    from pmresearch.backtest import result_to_row, run_one, run_splits
    from pmresearch.report import provenance, write_table
    a = ctx.args
    data = _backtest_data(ctx)
    if not data.events:
        print("no replay data: record books (`record-books`) or store price history first")
        return EXIT_OK
    scen = (["base", *sorted((ctx.cfg.get("backtest.stress", {}) or {}).keys())] if a.scenarios == "all"
            else [s.strip() for s in a.scenarios.split(",")])
    out_root = Path(a.out) if a.out else ctx.cfg.path_of("storage.reports_dir") / "backtests"
    prov = provenance(ctx.storage, ctx.cfg, {"backtest_data_source": data.source, "markets": len(data.markets),
                                             "events": len(data.events)})
    rows = []
    for strat in a.strategy:
        for sc in scen:
            res = run_one(ctx.cfg, data, strat, scenario=sc)
            row = result_to_row(res, strat)
            ctx.storage.insert("backtest_runs", pd.DataFrame([row]), mode="ignore")
            d = out_root / f"{strat}_{sc}_{row['run_id']}"
            write_table(res.equity, d, "equity_curve", prov)
            write_table(res.fills, d, "trades", prov)
            write_table(res.rejections, d, "rejections", prov)
            (d / "metrics.json").write_text(json.dumps(res.metrics, indent=2, default=str), encoding="utf-8")
            rows.append({"strategy": strat, "scenario": sc, **{k: res.metrics.get(k) for k in
                         ("total_pnl", "n_fills", "fees_usdc", "slippage_usdc", "max_drawdown", "rejections",
                          "unresolved_positions_marked", "resolved_in_window", "unresolved_in_window")}})
        if a.splits != "none":
            sp = run_splits(ctx.cfg, data, strat, a.splits)
            write_table(sp, out_root, f"{strat}_{a.splits}_splits_{uuid.uuid4().hex[:8]}", prov)
            print(f"\n{strat} {a.splits}:")
            _print_df(sp)
    print("SIMULATION ONLY — no orders were sent anywhere.")
    _print_df(pd.DataFrame(rows))
    return EXIT_OK


def cmd_dq(ctx: Ctx) -> int:
    from pmresearch.dq import run_dq
    from pmresearch.report import provenance, write_table
    t = run_dq(ctx.storage, ctx.cfg)
    out = ctx.cfg.path_of("storage.reports_dir") / "dq"
    write_table(t, out, f"dq_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%MZ')}", provenance(ctx.storage, ctx.cfg))
    _print_df(t[~t["scope"].astype(str).str.contains("|", regex=False)], 60)
    counts = t["status"].value_counts().to_dict()
    print(f"\nDQ: {counts}  (per-wallet coverage rows written to {out})")
    return EXIT_ERR if (ctx.args.strict and counts.get("fail", 0)) else EXIT_OK


def cmd_report(ctx: Ctx) -> int:
    from pmresearch.dq import run_dq
    from pmresearch.report import build_report
    p = build_report(ctx.storage, ctx.cfg, ctx.args.out, run_dq(ctx.storage, ctx.cfg), ctx.args.window)
    print(f"report written: {p}")
    return EXIT_OK


PHASES = {
    1: ("status + crypto market catalogue", [["status"], ["markets"]]),
    2: ("leaderboard -> candidate wallets", [["leaderboard"], ["wallets"]]),
    3: ("fetch trades/activity/positions for the wallet sample, then the markets they traded",
        [["fetch-wallet"], ["markets", "--from-wallets"]]),
    4: ("clean + PnL ledger + metrics + data quality", [["pnl"], ["metrics"], ["dq"]]),
    5: ("score + strategy features/labels", [["score"], ["features"]]),
    6: ("baseline backtests + report", [["backtest"], ["report"]]),
}


def cmd_run_phase(ctx: Ctx) -> int:
    n = int(ctx.args.phase)
    if n not in PHASES:
        print(f"phase must be one of {sorted(PHASES)}")
        return EXIT_USAGE
    desc, steps = PHASES[n]
    lvl = PROGRESS.current()
    lvl.label, lvl.total = f"phase {n}", len(steps)
    log_event(log, "phase start", phase=n, desc=desc)
    print(f"== phase {n}: {desc}")
    extra = {"leaderboard": ["--max-pages", str(ctx.cfg.get("phases.leaderboard_max_pages", 2))],
             "markets": ([] if ctx.cfg.get("phases.markets_max_pages") is None
                         else ["--max-pages", str(ctx.cfg.get("phases.markets_max_pages"))]),
             "fetch-wallet": ["--sample", str(ctx.args.sample or ctx.cfg.get("phases.sample_wallets", 5)),
                              "--since", str(ctx.cfg.get("phases.wallet_since", "180d"))]}
    mode_flag = ["--force"] if ctx.args.force else (["--refresh"] if ctx.args.refresh else [])
    for k in ("leaderboard", "markets", "fetch-wallet"):
        extra[k] += mode_flag
    for k, step in enumerate(steps):
        PROGRESS.step(lvl, k, " ".join(step))
        argv = ["--config", str(ctx.cfg.path), "--log-level", ctx.args.log_level, *step, *extra.get(step[0], [])]
        print(f"-- {' '.join(step)}")
        rc = main(argv, _ctx_storage=ctx)
        if rc not in (EXIT_OK,):
            log_event(log, "phase stopped", phase=n, step=step[0], rc=rc)
            print(f"phase {n} stopped at `{step[0]}` (exit {rc}); fix and re-run — finished steps are not repeated")
            return rc
    log_event(log, "phase done", phase=n)
    return EXIT_OK


# ----------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pmresearch", description=(
        "Read-only Polymarket Crypto research toolkit (no orders, no signing, no wallets). "
        "Run `status` first; endpoints marked verified:false in config.yaml must be checked against "
        "docs.polymarket.com before use."))
    p.add_argument("--config", default=None, help="config.yaml path (default: config/config.yaml or $PMRESEARCH_CONFIG)")
    p.add_argument("--log-level", default="INFO")
    p.add_argument("--no-progress", action="store_true",
                   help="no progress line on stderr and no logs/progress.json (also: PMRESEARCH_NO_PROGRESS=1)")
    p.add_argument("--version", action="version", version=f"pmresearch {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="<command>")

    s = sub.add_parser("status", help="probe APIs (never raises), show env/DB state; exit 3 if unreachable")
    s.add_argument("--timeout", type=float, default=None)
    s.set_defaults(func=cmd_status, network=False)

    s = sub.add_parser("markets", help="collect crypto markets/tokens from Gamma, windowed by end date")
    s.add_argument("--via", choices=["events", "markets"], default="events")
    s.add_argument("--closed", choices=["both", "open", "closed"], default="both")
    s.add_argument("--max-pages", type=int, default=None, help="page cap per end-date slice")
    s.add_argument("--end-date-min", default=None, help="UTC date/time, 'now', or offset like now-7d / now-12h "
                   "(default: closed -> markets.closed_backfill_days ago, or the stored watermark with --refresh; "
                   "open -> now - markets.open_lookback_hours)")
    s.add_argument("--end-date-max", default=None, help="UTC date/time, 'now', or offset like now+48h "
                   "(default: closed -> now; open -> now + markets.open_horizon_hours)")
    s.add_argument("--slice-hours", type=float, default=None, help="hours per listing slice (default "
                   "markets.slice_hours = 24, one UTC day)")
    s.add_argument("--unbounded", action="store_true", help="list without an end-date window (ascending id "
                   "order: oldest events first)")
    s.add_argument("--from-wallets", nargs="*", default=None, metavar="WALLET",
                   help="instead of the Crypto listing: fetch the markets these wallets traded (all stored wallets "
                        "when none is given) that are not stored yet, any category, so PnL knows their outcomes")
    _add_mode(s)
    s.set_defaults(func=cmd_markets, network=True)

    s = sub.add_parser("leaderboard", help="leaderboard -> wallets table")
    s.add_argument("--window", default="30d", choices=["24h", "7d", "30d", "all"])
    s.add_argument("--category", default=None, help="default from config (crypto, UNVERIFIED value); 'none' = no filter")
    s.add_argument("--sort-by", default=None)
    s.add_argument("--max-pages", type=int, default=2)
    _add_mode(s)
    s.set_defaults(func=cmd_leaderboard, network=True)

    s = sub.add_parser("wallets", help="list / add / exclude candidate wallets")
    s.add_argument("--add", nargs="*")
    s.add_argument("--exclude", nargs="*")
    s.add_argument("--reason", default=None)
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_wallets, network=False)

    s = sub.add_parser("fetch-wallet", help="trades, activity, positions, closed positions, user stats")
    s.add_argument("wallet", nargs="*")
    s.add_argument("--sample", type=int, default=None, help="use top-N stored wallets when no address is given")
    s.add_argument("--since", default="180d", help="window like 30d/180d, a UTC date, or 'all'; the resolved start "
                   "is stored on the first run and reused when resuming")
    s.add_argument("--max-pages", type=int, default=None, help="page budget per endpoint per run (newest first)")
    s.add_argument("--roles", action="store_true", help="infer maker/taker via taker_only (inference)")
    s.add_argument("--user-pnl", action="store_true", help="also take today's /v2/user-pnl snapshot")
    _add_mode(s)
    s.set_defaults(func=cmd_fetch_wallet, network=True)

    for name, fn, hlp in (("pnl", cmd_pnl, "PnL ledger (FIFO + average cost) and reconciliation"),
                          ("metrics", cmd_metrics, "wallet metrics per window")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("--wallet", nargs="*")
        if name == "metrics":
            s.add_argument("--as-of", default=None, help="UTC timestamp; default now")
        s.set_defaults(func=fn, network=False)

    s = sub.add_parser("score", help="hard filters + weighted score (preset from config)")
    s.add_argument("--preset", default=None, help="default | legacy_v1 | any preset in config")
    s.add_argument("--window", default=None)
    s.set_defaults(func=cmd_score, network=False)

    s = sub.add_parser("features", help="strategy features + 16 rule-based labels (inference/hypothesis)")
    s.add_argument("--wallet", nargs="*")
    s.add_argument("--min-confidence", type=float, default=0.0)
    s.set_defaults(func=cmd_features, network=False)

    s = sub.add_parser("record-books", help="record CLOB order books to staged Parquet (WebSocket, or REST with "
                       "--rest); no DuckDB lock -- load with `merge-books`")
    s.add_argument("--tokens", nargs="*")
    s.add_argument("--from-markets", type=int, default=4, help="soonest-ending open crypto markets to record")
    s.add_argument("--duration", type=float, default=300.0, help="seconds")
    s.add_argument("--rest", action="store_true")
    s.add_argument("--interval", type=float, default=5.0, help="REST polling interval seconds")
    s.set_defaults(func=cmd_record_books, network=True)

    s = sub.add_parser("merge-books", help="load staged order-book Parquet files into DuckDB (short transactions)")
    s.add_argument("--limit", type=int, default=None, help="merge at most N files")
    s.add_argument("--delete-staged", action="store_true", help="delete staged files after loading (default: move "
                   "them into data/parquet/orderbook_snapshots/)")
    s.set_defaults(func=cmd_merge_books, network=False)

    s = sub.add_parser("chain", help="Polygon eth_getLogs for V2 exchange / CTF / pUSD events (needs POLYGON_RPC_URL)")
    s.add_argument("--event", nargs="*", help="event names from config chain.events (default: chain.default_events)")
    s.add_argument("--wallet", nargs="*", help="only logs where these wallets sit in an indexed address slot")
    s.add_argument("--sample", type=int, default=None, help="use top-N stored wallets")
    s.add_argument("--unfiltered", action="store_true", help="no wallet filter (every log of the contracts)")
    s.add_argument("--since", default=None, help="start block, -N blocks, or 7d/12h (estimated via "
                   "chain.blocks_per_day); default chain.default_lookback_blocks; anchored on the first run")
    s.add_argument("--to-block", type=int, default=None, help="default: head minus chain.confirmations")
    s.add_argument("--max-chunks", type=int, default=None, help="eth_getLogs call budget per event and wallet")
    s.add_argument("--timestamps", action="store_true", help="look up block timestamps (one call per block)")
    s.add_argument("--skip-if-unconfigured", action="store_true", help="exit 0 when POLYGON_RPC_URL is unset")
    _add_mode(s)
    s.set_defaults(func=cmd_chain, network=True)

    s = sub.add_parser("klines", help="Binance klines (incremental from the newest stored bar)")
    s.add_argument("--symbol", nargs="*", help="default: apis.binance.symbols")
    s.add_argument("--interval", default="1m")
    s.add_argument("--market", choices=["spot", "usdm"], default="spot")
    s.add_argument("--since", default="30d", help="used for the first run or with --force")
    s.add_argument("--max-requests", type=int, default=None)
    _add_mode(s)
    s.set_defaults(func=cmd_klines, network=True)

    s = sub.add_parser("price-history", help="token price history (Data API v2 or CLOB), incremental, <=15-day slices")
    s.add_argument("--token", nargs="*")
    s.add_argument("--from-markets", type=int, default=None, help="tokens of the N up/down crypto markets with the "
                   "latest end date inside the markets.recent_* window")
    s.add_argument("--any-market", action="store_true", help="with --from-markets: not only up/down markets")
    s.add_argument("--source", choices=["data", "clob"], default="data")
    s.add_argument("--since", default="30d")
    s.add_argument("--fidelity", type=int, default=None, help="CLOB only: minutes per point")
    _add_mode(s)
    s.set_defaults(func=cmd_price_history, network=True)

    s = sub.add_parser("transfers", help="Blockscout token transfers of wallets -> wallet_transfers (incremental)")
    s.add_argument("wallet", nargs="*")
    s.add_argument("--sample", type=int, default=None)
    s.add_argument("--token-type", nargs="*", help="e.g. ERC-20 ERC-1155 (Blockscout `type` filter)")
    s.add_argument("--max-pages", type=int, default=5)
    _add_mode(s)
    s.set_defaults(func=cmd_transfers, network=True)

    s = sub.add_parser("holders", help="/v2/holders per condition -> holders_snapshots (daily snapshot)")
    s.add_argument("--condition", nargs="*")
    s.add_argument("--from-markets", type=int, default=None, help="the N up/down crypto markets with the latest "
                   "end date inside the markets.recent_* window")
    s.add_argument("--any-market", action="store_true", help="with --from-markets: not only up/down markets")
    s.add_argument("--include-pnl", action="store_true", help="per-holder PnL (one condition per request)")
    s.add_argument("--min-balance", type=float, default=None)
    s.add_argument("--max-pages", type=int, default=1)
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_holders, network=True)

    s = sub.add_parser("user-pnl", help="/v2/user-pnl series -> user_pnl_points (daily snapshot; fees kept separate)")
    s.add_argument("wallet", nargs="*")
    s.add_argument("--sample", type=int, default=None)
    s.add_argument("--interval", default="all")
    s.add_argument("--fidelity", default="1d")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_user_pnl, network=True)

    s = sub.add_parser("biggest-winners", help="/v2/biggest-winners -> biggest_winners (daily snapshot)")
    s.add_argument("--window", default="30d", choices=["24h", "7d", "30d", "all"])
    s.add_argument("--category", default=None, help="'none' or empty = all categories")
    s.add_argument("--max-pages", type=int, default=1)
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_biggest_winners, network=True)

    s = sub.add_parser("backtest", help="replay backtest (simulation only)")
    s.add_argument("--strategy", nargs="+", default=["pair_cost", "late_favorite"])
    s.add_argument("--scenarios", default="all", help="'all' or comma list: base,fees_x2,latency_plus_200ms,...")
    s.add_argument("--splits", choices=["none", "is_oos", "walk_forward"], default="is_oos")
    s.add_argument("--source", choices=["auto", "books", "history"], default="auto")
    s.add_argument("--with-tape", action="store_true", help="use stored trades as prints for maker fills")
    s.add_argument("--start", default=None)
    s.add_argument("--end", default=None)
    s.add_argument("--asset", default=None, help="BTC / ETH / SOL / XRP")
    s.add_argument("--any-market", action="store_true",
                   help="include non-Crypto markets (stored by markets --from-wallets); default: Crypto only")
    s.add_argument("--out", default=None)
    s.set_defaults(func=cmd_backtest, network=False)

    s = sub.add_parser("profile", help="stage D: strategy profile of wallets from their full history")
    s.add_argument("--wallet", nargs="*", default=None,
                   help="wallets (default: verified wallets with a Crypto share >= screening.min_crypto_share)")
    s.add_argument("--out", default=None, help="output directory (default: reports/generated/profiles/<UTC stamp>)")
    s.set_defaults(func=cmd_profile, network=False)

    s = sub.add_parser("market-calibration", help="stage E: edge of buying at price p near the end, all taker trades "
                                                  "of a sample of resolved Crypto up/down markets")
    s.add_argument("--start", required=True, help="first market end date (UTC), e.g. 2026-12-10")
    s.add_argument("--end", required=True, help="end dates before this (UTC), e.g. 2026-12-18")
    s.add_argument("--cadence", nargs="+", default=["5m", "15m", "1h", "4h"])
    s.add_argument("--asset", nargs="+", default=["BTC", "ETH", "SOL", "XRP"])
    s.add_argument("--per-group", type=int, default=6, help="markets per asset, cadence and UTC day (0 = all)")
    s.add_argument("--split", default=None, help="UTC time that splits fills into before / after periods")
    s.add_argument("--rule", nargs="*", default=None, help="favorite rules lo:hi:secs (price band, last secs)")
    s.add_argument("--lookback-days", type=float, default=2.0, help="fetch trades from this long before the end")
    s.add_argument("--trades-dir", default=None, help="Parquet cache of fetched trades (default data/market_trades)")
    s.add_argument("--out", default=None, help="output dir (default reports/generated/market_calibration/<stamp>)")
    s.set_defaults(func=cmd_market_calibration, network=True)


    s = sub.add_parser("strategy-backtest", help="replay the stage D/E rules over cached market-wide trades "
                                                 "(simulation only)")
    s.add_argument("--start", default="2026-11-16", help="first market end date (UTC)")
    s.add_argument("--end", default="2026-12-18", help="end dates before this (UTC)")
    s.add_argument("--split", default="2026-12-10", help="markets ending from here on are in-sample (rules were set "
                                                         "on them); earlier ones are out-of-sample; '' for none")
    s.add_argument("--variants", nargs="*", default=None, help="standard (default), config, or names from "
                                                               "pmresearch.strategy.variants")
    s.add_argument("--set", nargs="*", default=None, help="parameter overrides, e.g. favorite.shares=5")
    s.add_argument("--trades-dir", default=None, help="cached trades (default data/market_trades)")
    s.add_argument("--out", default=None, help="output dir (default reports/generated/strategy_backtest/<stamp>)")
    s.set_defaults(func=cmd_strategy_backtest, network=False)

    s = sub.add_parser("paper", help="paper trading on live public data: simulated ledger, no orders, no keys")
    s.add_argument("--minutes", type=float, default=60.0, help="how long to trade (then wait for settlement)")
    s.add_argument("--variant", default="config", help="config (strategy: section) or a backtest variant name")
    s.add_argument("--set", nargs="*", default=None, help="parameter overrides, e.g. favorite.shares=5")
    s.add_argument("--horizon-min", type=float, default=20.0, help="track rounds ending within this many minutes")
    s.add_argument("--settle-wait-min", type=float, default=10.0, help="after the run, wait this long for results")
    s.add_argument("--out", default=None, help="output dir (default reports/generated/paper/<stamp>)")
    s.add_argument("--carry-from", default=None, metavar="DIR",
                   help="earlier chunks of the same run under DIR (paper_loop.sh): seed the daily loss stop with "
                        "their settled pnl and skip markets they already hold")
    s.set_defaults(func=cmd_paper, network=True)

    s = sub.add_parser("paper-report", help="combine paper-trading chunks per variant (and settle leftovers)")
    s.add_argument("--root", default=None, help="paper output root (default reports/generated/paper)")
    s.add_argument("--variants", nargs="*", default=None)
    s.add_argument("--settle", action="store_true", help="ask Gamma how markets left open by a cut-off chunk resolved")
    s.add_argument("--out", default=None, help="where to write paper_summary.md (default: the root)")
    s.add_argument("--export", default=None, help="also copy every chunk as gzip CSV to this directory (to commit)")
    s.set_defaults(func=cmd_paper_report, network=False)

    s = sub.add_parser("progress", help="show the progress of a running command (from logs/progress.json)")
    s.add_argument("--watch", action="store_true", help="refresh until the command ends")
    s.add_argument("--interval", type=float, default=2.0, help="seconds between refreshes with --watch")
    s.set_defaults(func=cmd_progress, network=False)

    s = sub.add_parser("dq", help="data-quality checks -> pass/warn/fail table")
    s.add_argument("--strict", action="store_true", help="exit 1 when any check fails")
    s.set_defaults(func=cmd_dq, network=False)

    s = sub.add_parser("report", help="Markdown + CSV/Parquet report with provenance header")
    s.add_argument("--window", default="30d")
    s.add_argument("--out", default=None)
    s.set_defaults(func=cmd_report, network=False)

    s = sub.add_parser("run-phase", help="run a phase: " + "; ".join(f"{k}={v[0]}" for k, v in PHASES.items()))
    s.add_argument("phase")
    s.add_argument("--sample", type=int, default=None)
    _add_mode(s)
    s.set_defaults(func=cmd_run_phase, network=False)
    return p


def _add_mode(s: argparse.ArgumentParser) -> None:
    g = s.add_mutually_exclusive_group()
    g.add_argument("--refresh", action="store_true", help="re-take today's snapshots; continue append-type data from "
                   "the newest stored point minus an overlap (de-duplicated)")
    g.add_argument("--force", action="store_true", help="refetch everything in the window")


def main(argv: list[str] | None = None, _ctx_storage: Ctx | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        ctx = Ctx(args)
    except FileNotFoundError as exc:
        print(f"config not found: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if _ctx_storage is not None and _ctx_storage._storage is not None:
        ctx._storage = _ctx_storage._storage   # share one DuckDB connection inside run-phase
    started = datetime.now(timezone.utc)
    log_event(log, "command start", command=args.command, at=fmt_dual(started))
    if args.command != "progress" and not getattr(args, "no_progress", False) and not os.environ.get("PMRESEARCH_NO_PROGRESS"):
        PROGRESS.configure(path=ctx.cfg.path_of("storage.logs_dir") / "progress.json", command=" ".join(argv or sys.argv[1:]))
    try:
        with PROGRESS.task(args.command):
            rc = args.func(ctx)
    except KeyboardInterrupt:
        print("interrupted; re-run the same command to resume")
        rc = EXIT_ERR
    except Exception as exc:  # noqa: BLE001 - CLI must fail gracefully
        import httpx

        from pmresearch.http import HttpError, PaginationError
        if isinstance(exc, (httpx.HTTPError, HttpError, OSError)) and getattr(args, "network", False):
            print(f"network error: {type(exc).__name__}: {redact(str(exc))[:300]}\n"
                  "Progress so far is saved; re-run the same command to resume. Run `status` to check reachability.",
                  file=sys.stderr)
            rc = EXIT_UNREACHABLE
        elif isinstance(exc, PaginationError):
            print(f"pagination error: {redact(str(exc))}", file=sys.stderr)
            rc = EXIT_ERR
        else:
            log.exception("command failed")
            print(f"error: {type(exc).__name__}: {redact(str(exc))}", file=sys.stderr)
            rc = EXIT_ERR
    finally:
        if _ctx_storage is None or ctx._storage is not _ctx_storage._storage:
            ctx.close()
        elif ctx._client is not None:
            ctx._client.close()
    if _ctx_storage is None:
        PROGRESS.finish(rc)
    log_event(log, "command end", command=args.command, rc=rc,
              seconds=round((datetime.now(timezone.utc) - started).total_seconds(), 2))
    return rc


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
