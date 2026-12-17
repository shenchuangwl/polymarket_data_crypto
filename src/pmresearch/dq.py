"""Data-quality checks -> pass / warn / fail table.

Every check is a pure function over DataFrames (testable without network or DuckDB); run_dq() wires them to
the local store. Thresholds come from config `dq:` (defaults below).
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

from pmresearch.config import Config
from pmresearch.timeutil import window_start

DEFAULTS = {"max_missing_frac": 0.01, "position_qty_tol": 1.0, "position_qty_tol_frac": 0.01,
            "min_reconcile_pass_frac": 0.8, "min_coverage_frac": 0.95, "max_seq_gap_frac": 0.001}

REQUIRED = {
    "trades": ["trade_uid", "wallet", "side", "token_id", "condition_id", "size", "price", "ts_unix"],
    "activity": ["activity_uid", "wallet", "type", "ts_unix"],
    "markets": ["condition_id", "token_ids", "end_date"],
    "positions": ["wallet", "token_id", "current_size", "snapshot_at_utc"],
}
NATURAL_KEYS = {
    "trades": ["wallet", "tx_hash", "token_id", "side", "size", "price", "ts_unix"],
    "activity": ["wallet", "tx_hash", "type", "token_id", "size", "usdc_size", "ts_unix"],
}


def _row(check: str, scope: str, value, threshold, status: str, detail: str = "") -> dict:
    return {"check": check, "scope": scope, "value": value, "threshold": threshold, "status": status, "detail": detail}


def check_duplicates(df: pd.DataFrame, table: str, uid_col: str) -> list[dict]:
    out = []
    if df is None or df.empty:
        return [_row("duplicate_ids", table, 0, 0, "warn", "table empty")]
    d = int(df[uid_col].duplicated().sum())
    out.append(_row("duplicate_ids", table, d, 0, "pass" if d == 0 else "fail", f"duplicated {uid_col}"))
    keys = [k for k in NATURAL_KEYS.get(table, []) if k in df.columns]
    if keys:
        nd = int(df.duplicated(subset=keys).sum())
        out.append(_row("duplicate_natural_key", table, nd, 0, "pass" if nd == 0 else "warn",
                        "same fill under different uid (e.g. two sources); keys=" + ",".join(keys)))
    return out


def _page_rows(fetch_log: pd.DataFrame) -> pd.DataFrame:
    if fetch_log is None or fetch_log.empty:
        return pd.DataFrame()
    if "row_kind" not in fetch_log.columns:
        return fetch_log
    return fetch_log[fetch_log["row_kind"].fillna("page") == "page"]


def _run_rows(fetch_log: pd.DataFrame) -> pd.DataFrame:
    """Latest row per windowed run (row_kind='run')."""
    if fetch_log is None or fetch_log.empty or "row_kind" not in fetch_log.columns:
        return pd.DataFrame()
    r = fetch_log[fetch_log["row_kind"] == "run"]
    if r.empty:
        return r
    r = r.assign(_start=(r["status"] == "run_start").astype(int))
    return (r.sort_values(["fetched_at_utc", "_start"], ascending=[True, False])
            .groupby("params_hash").tail(1).drop(columns="_start"))


def check_pagination(fetch_log: pd.DataFrame) -> list[dict]:
    """Every (source, endpoint, params_hash) request should end 'complete'. A request stopped by a page cap ends
    'capped' (resumable; its data is known to be truncated) and is reported separately from unexplained stops."""
    fl = _page_rows(fetch_log)
    if fl.empty:
        return [_row("pagination_complete", "fetch_log", None, 1.0, "warn", "no fetch_log rows")]
    fl = fl.sort_values(["fetched_at_utc", "page"])
    last = fl.groupby(["source", "endpoint", "params_hash"]).tail(1)
    capped = last[last["status"] == "capped"]
    incomplete = last[~last["status"].isin(["complete", "capped"])]
    frac = (last["status"] == "complete").mean()
    out = [_row("pagination_complete", "fetch_log", round(float(frac), 4), 1.0,
                "pass" if incomplete.empty and capped.empty else "warn",
                f"{len(last) - len(incomplete) - len(capped)} of {len(last)} requests complete; {len(capped)} capped by "
                f"--max-pages (truncated, resumable); {len(incomplete)} stopped early (resume with the same command)")]
    out.append(_row("pagination_capped", "fetch_log", int(len(capped)), 0, "pass" if capped.empty else "warn",
                    "requests whose newest stored state is a page cap: data truncated until a later run continues"))
    gaps = 0
    for _, g in fl[fl["status"].isin(["page", "complete"])].groupby(["source", "endpoint", "params_hash"]):
        pages = sorted(set(int(p) for p in g["page"].dropna()))
        if pages and pages != list(range(pages[0], pages[-1] + 1)):
            gaps += 1
    out.append(_row("pagination_page_gaps", "fetch_log", gaps, 0, "pass" if gaps == 0 else "fail",
                    "requests whose recorded page numbers are not contiguous"))
    errs = int((fl["status"] == "error").sum())
    out.append(_row("fetch_errors", "fetch_log", errs, 0, "pass" if errs == 0 else "warn", "error rows in fetch_log"))
    return out


def _fmt_range(a, b, unit) -> str:
    if a is None or b is None or a != a or b != b:
        return "none"
    if unit == "block":
        return f"blocks {int(a)}..{int(b)}"
    f = lambda v: pd.Timestamp(int(v), unit="s").strftime("%Y-%m-%d %H:%MZ")  # noqa: E731
    return f"{f(a)} .. {f(b)}"


def check_truncation(fetch_log: pd.DataFrame) -> list[dict]:
    """Windowed runs (trades, activity, chain logs ...) that ended capped/errored: reported with the time or block
    range they actually cover, so a cap is never mistaken for complete history."""
    runs = _run_rows(fetch_log)
    if runs.empty:
        return [_row("truncated_runs", "fetch_log", 0, 0, "pass", "no windowed runs recorded")]
    bad = runs[runs["status"] != "run_complete"]
    out = [_row("truncated_runs", "fetch_log", int(len(bad)), 0, "pass" if bad.empty else "warn",
                f"{len(bad)} of {len(runs)} windowed runs not complete (capped by --max-pages, interrupted or errored); "
                "per-run covered ranges below")]
    for r in bad.to_dict("records"):
        out.append(_row("truncated_run", str(r.get("job_key")), r["status"], "run_complete", "warn",
                        f"window {_fmt_range(r.get('window_start'), r.get('window_end'), r.get('range_unit'))}; "
                        f"covered {_fmt_range(r.get('covered_from'), r.get('covered_to'), r.get('range_unit'))}"))
    return out


def check_timestamps(trades: pd.DataFrame, now_unix: int | None = None, min_unix: int = 1_577_836_800) -> list[dict]:
    """No future or pre-2020 timestamps; ts and ts_unix agree."""
    if trades is None or trades.empty:
        return []
    now_unix = now_unix or int(pd.Timestamp.now(tz="UTC").timestamp())
    bad = int(((trades["ts_unix"] > now_unix + 300) | (trades["ts_unix"] < min_unix)).sum())
    out = [_row("timestamp_range", "trades", bad, 0, "pass" if bad == 0 else "fail", "ts_unix outside [2020-01-01, now]")]
    if "ts" in trades.columns:
        ts = pd.to_datetime(trades["ts"])
        secs = (ts - pd.Timestamp("1970-01-01")) // pd.Timedelta(seconds=1)   # unit-safe (ns or us storage)
        diff = (secs - trades["ts_unix"]).abs()
        mism = int((diff > 1).sum())
        out.append(_row("timestamp_consistency", "trades", mism, 0, "pass" if mism == 0 else "fail", "ts vs ts_unix"))
    return out


def check_monotonic(df: pd.DataFrame, group_col: str, ts_col: str, scope: str) -> list[dict]:
    """Rows in arrival order must not go back in time within a group (e.g. WS recorder per asset)."""
    if df is None or df.empty:
        return []
    back = 0
    for _, g in df.groupby(group_col, sort=False):
        v = g[ts_col].to_numpy()
        back += int((np.diff(v) < 0).sum())
    return [_row("timestamp_monotonic", scope, back, 0, "pass" if back == 0 else "fail",
                 f"{ts_col} decreases within {group_col} in arrival order")]


def check_seq_gaps(snap: pd.DataFrame, max_frac: float) -> list[dict]:
    if snap is None or snap.empty or "seq_gap" not in snap.columns:
        return []
    n = int(snap["seq_gap"].fillna(False).astype(bool).sum())
    frac = n / len(snap)
    return [_row("ws_sequence_gaps", "orderbook_snapshots", n, max_frac, "pass" if frac <= max_frac else "warn",
                 "epoch change or skipped seq (recorder resubscribes)")]


def check_missing(df: pd.DataFrame, table: str, max_frac: float) -> list[dict]:
    if df is None or df.empty:
        return []
    out = []
    for c in REQUIRED.get(table, []):
        if c not in df.columns:
            out.append(_row("missing_fields", f"{table}.{c}", 1.0, max_frac, "fail", "column absent"))
            continue
        frac = float(df[c].isna().mean())
        out.append(_row("missing_fields", f"{table}.{c}", round(frac, 6), max_frac, "pass" if frac <= max_frac else "fail"))
    return out


def check_positions_vs_trades(positions: pd.DataFrame, trades: pd.DataFrame, tol: float, tol_frac: float) -> list[dict]:
    """Latest open position size vs net traded shares per wallet/token. Splits, merges, redeems and transfers also
    move shares, so a mismatch is a WARN (explainable), not a failure."""
    if positions is None or positions.empty or trades is None or trades.empty:
        return []
    p = positions.sort_values("snapshot_at_utc").groupby(["wallet", "token_id"]).tail(1)
    if "status" in p.columns:
        p = p[p["status"].fillna("OPEN").str.upper() != "CLOSED"]
    net = (trades.assign(q=np.where(trades["side"] == "BUY", trades["size"], -trades["size"]))
           .groupby(["wallet", "token_id"])["q"].sum().rename("net_traded").reset_index())
    j = p.merge(net, on=["wallet", "token_id"], how="left").fillna({"net_traded": 0.0})
    diff = (j["current_size"] - j["net_traded"]).abs()
    bad = j[diff > np.maximum(tol, tol_frac * j["current_size"].abs())]
    rows = [_row("positions_vs_trades", "all", len(bad), 0, "pass" if bad.empty else "warn",
                 f"{len(bad)} of {len(j)} open positions differ from net traded shares (split/merge/redeem/transfer "
                 "or incomplete trade history)")]
    for w, g in bad.groupby("wallet"):
        rows.append(_row("positions_vs_trades", w, len(g), 0, "warn", "tokens: " + ",".join(map(str, g["token_id"][:5]))))
    return rows


def check_reconciliation(recon: pd.DataFrame, min_pass_frac: float) -> list[dict]:
    """Share of comparable reconciliation rows within tolerance. Rows marked not comparable (history fetched does not
    reach the wallet's join date, a capped fetch, current-positions-only API values) cannot pass or fail; they are
    counted per wallet as a scope warning. Rows from older databases without the flag count as comparable."""
    if recon is None or recon.empty:
        return [_row("pnl_reconciliation", "all", None, min_pass_frac, "warn", "no reconciliation rows (run `pnl`)")]
    out = []
    comp = recon["comparable"].fillna(True).astype(bool) if "comparable" in recon else pd.Series(True, index=recon.index)
    rc, rn = recon[comp], recon[~comp]
    if rc.empty:
        out.append(_row("pnl_reconciliation", "all", None, min_pass_frac, "warn",
                        f"no comparable rows ({len(rn)} not comparable: fetch more history, see scope rows)"))
    else:
        frac = float(rc["within_tolerance"].mean())
        out.append(_row("pnl_reconciliation", "all", round(frac, 4), min_pass_frac,
                        "pass" if frac >= min_pass_frac else "fail",
                        f"share of comparable rows within tolerance ({len(rc)} comparable, {len(rn)} not comparable)"))
    for w, g in rc.groupby("wallet"):
        if not g["within_tolerance"].all():
            worst = g.loc[g["diff"].abs().idxmax()]
            out.append(_row("pnl_reconciliation", w, round(float(worst["diff"]), 2), None, "warn",
                            f"{worst['computed_field']} vs {worst['api_field']}"))
    for w, g in rn.groupby("wallet"):
        notes = sorted({str(n) for n in g.get("scope_note", pd.Series(dtype=str)).dropna() if n})
        out.append(_row("pnl_reconciliation_scope", w, len(g), 0, "warn", "; ".join(notes)[:300]))
    return out


def fetched_history(fetch_log: pd.DataFrame, endpoints: tuple[str, ...] = ("/v2/activity", "/v2/trades")) -> dict:
    """Per wallet: what the windowed fetches of its ledger source cover, from the latest run rows.

    The first endpoint in `endpoints` with run rows for a wallet is used (activity feeds the ledger; trades only
    when there is no activity). covered_from = start of the span covered without gaps back from the newest covered
    point, over all its runs (a later complete run, e.g. since=all, covers what an older capped run missed);
    truncated = that span starts after the earliest point any run asked for. Returns
    {wallet: {"endpoint", "covered_from", "truncated"}}."""
    runs = _run_rows(fetch_log)
    if runs.empty:
        return {}
    runs = runs.assign(_wallet=runs["job_key"].map(_job_wallet))
    out: dict[str, dict] = {}
    for ep in endpoints:
        for w, g in runs[runs["endpoint"] == ep].groupby("_wallet"):
            if not w or w in out:
                continue
            lo = pd.to_numeric(g["covered_from"], errors="coerce")
            hi = pd.to_numeric(g["covered_to"], errors="coerce")
            ivs = sorted(((int(a), int(b)) for a, b in zip(lo, hi) if pd.notna(a) and pd.notna(b)),
                         key=lambda x: -x[1])
            start = None
            for a, b in ivs:                       # newest first: extend back while the ranges touch or overlap
                if start is None or b >= start:
                    start = a if start is None else min(start, a)
                else:
                    break
            wanted = pd.to_numeric(g["window_start"], errors="coerce").min()
            out[w] = {"endpoint": ep, "covered_from": start,
                      "truncated": start is None or (pd.notna(wanted) and start > int(wanted))}
    return out


def _job_wallet(job_key: str) -> str | None:
    for part in str(job_key or "").split("|"):
        if part.startswith("user="):
            return part[5:].lower()
    return None


def wallet_coverage(trades: pd.DataFrame, fetch_log: pd.DataFrame, wallets: list[str], windows: list[str],
                    as_of: pd.Timestamp) -> pd.DataFrame:
    """Coverage per wallet & window, from what was actually fetched.

    Windowed runs record the time range they cover (covered_from..covered_to) for /v2/trades and /v2/activity.
    Coverage of a window = |union of covered ranges ∩ window| / |window|, per endpoint; the wallet's coverage is the
    minimum over its endpoints. The window ends at `data_as_of` = min(as_of, newest covered point), so coverage
    measures holes and truncation; staleness is reported by the freshness check. Wallets without run rows (older
    databases, v1 API) fall back to the legacy estimate (earliest stored trade) and say so."""
    from pmresearch.incremental import coverage as _cov
    as_of = pd.Timestamp(as_of).tz_localize(None) if pd.Timestamp(as_of).tzinfo else pd.Timestamp(as_of)
    as_of_unix = int((as_of - pd.Timestamp("1970-01-01")) // pd.Timedelta(seconds=1))
    runs = _run_rows(fetch_log)
    if not runs.empty:
        runs = runs.assign(_wallet=runs["job_key"].map(_job_wallet))
    rows = []
    for w in wallets:
        wr = runs[runs["_wallet"] == w.lower()] if not runs.empty else pd.DataFrame()
        tw = trades[trades["wallet"] == w] if trades is not None and not trades.empty else pd.DataFrame()
        earliest = pd.to_datetime(tw["ts_unix"].min(), unit="s") if not tw.empty else None
        if wr.empty:
            rows += _legacy_coverage(w, tw, fetch_log, windows, as_of, earliest)
            continue
        for win in windows:
            st = window_start(win, as_of.to_pydatetime())
            per_ep, truncated, tops, starts = {}, False, [], []
            for ep, g in wr.groupby("endpoint"):
                ivs = [(a, b) for a, b in zip(g["covered_from"], g["covered_to"]) if pd.notna(a) and pd.notna(b)]
                top = max((int(b) for _, b in ivs), default=None)
                end = min(as_of_unix, top) if top is not None else as_of_unix
                if st is None:   # 'all': known only if a run started at the beginning of time and is complete
                    lo = int(g["window_start"].min())
                    per_ep[ep] = 1.0 if lo == 0 and (g["status"] == "run_complete").all() else float("nan")
                else:
                    length = as_of_unix - int(_to_unix(st, None))      # window length in seconds
                    per_ep[ep] = round(_cov([(int(a), int(b)) for a, b in ivs], end - length, end)[0], 6)
                truncated |= bool((g["status"] != "run_complete").any())
                tops.append(top)
                starts += [int(a) for a, _ in ivs]
            vals = [v for v in per_ep.values() if v == v]
            cov = min(vals) if vals else float("nan")
            rows.append({"wallet": w, "window_name": win, "fetch_complete": not truncated, "coverage": cov,
                         "coverage_by_endpoint": json.dumps(per_ep), "truncated": truncated,
                         "covered_from_utc": pd.to_datetime(min(starts), unit="s") if starts else None,
                         "data_as_of_utc": pd.to_datetime(min(t for t in tops if t is not None), unit="s")
                         if any(t is not None for t in tops) else None,
                         "earliest_trade_utc": earliest, "method": "fetch_log covered ranges"})
    return pd.DataFrame(rows)


def _legacy_coverage(w, tw, fetch_log, windows, as_of, earliest) -> list[dict]:
    fl = _page_rows(fetch_log)
    fl = fl[fl["params_json"].str.contains(w, case=False, na=False)] if not fl.empty else fl
    if fl.empty:
        complete = False
    else:
        last = fl.sort_values(["fetched_at_utc", "page"]).groupby(["source", "endpoint", "params_hash"]).tail(1)
        complete = bool((last["status"] == "complete").all())
    rows = []
    for win in windows:
        st = window_start(win, as_of.to_pydatetime())
        st = pd.Timestamp(st).tz_localize(None) if st is not None and pd.Timestamp(st).tzinfo else (pd.Timestamp(st) if st is not None else None)
        if complete:
            cov = 1.0
        elif earliest is None:
            cov = 0.0
        elif st is None:
            cov = float("nan")
        else:
            span = (as_of - st).total_seconds()
            cov = max(0.0, min(1.0, (as_of - max(st, earliest)).total_seconds() / span)) if span > 0 else float("nan")
        rows.append({"wallet": w, "window_name": win, "fetch_complete": complete, "coverage": cov,
                     "coverage_by_endpoint": None, "truncated": not complete, "covered_from_utc": earliest,
                     "data_as_of_utc": None, "earliest_trade_utc": earliest,
                     "method": "legacy estimate (no windowed run rows)"})
    return rows


def coverage_checks(cov: pd.DataFrame, min_cov: float) -> list[dict]:
    out = []
    for r in cov.to_dict("records"):
        v = r["coverage"]
        st = "warn" if v is None or (isinstance(v, float) and np.isnan(v)) else ("pass" if v >= min_cov else "fail")
        if st == "pass" and r.get("truncated"):
            st = "warn"   # covered so far, but a run is still capped: older history beyond the window may be missing
        detail = ("fetch complete" if r["fetch_complete"] else
                  f"TRUNCATED: covered from {r.get('covered_from_utc')} to {r.get('data_as_of_utc')} "
                  f"({r.get('method')})")
        out.append(_row("coverage", f"{r['wallet']}|{r['window_name']}", None if st == "warn" and v != v else round(v, 4),
                        min_cov, st, detail))
    return out


def _to_unix(v, unit: str | None) -> float | None:
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return None
    if unit == "ms":
        return float(v) / 1000.0
    if unit == "s":
        return float(v)
    ts = pd.Timestamp(v)
    ts = ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo else ts
    return (ts - pd.Timestamp("1970-01-01")) / pd.Timedelta(seconds=1)


def check_freshness(latest: dict, spec: dict, now: pd.Timestamp) -> list[dict]:
    """latest: table -> newest value of the configured column (None = table empty).
    spec: table -> {column, unit (s|ms|timestamp), max_age_hours, required}. Age > max_age -> warn
    (fail when > fail_after_hours, if set)."""
    now = pd.Timestamp(now)
    now_u = _to_unix(now.tz_convert("UTC").tz_localize(None) if now.tzinfo else now, None)
    out = []
    for table, sp in spec.items():
        v = latest.get(table)
        max_h = float(sp.get("max_age_hours", 26))
        if v is None:
            req = bool(sp.get("required", True))
            out.append(_row("freshness", table, None, max_h, "warn" if req else "pass",
                            "table empty" + ("" if req else " (optional source, not collected)")))
            continue
        age_h = (now_u - _to_unix(v, sp.get("unit"))) / 3600.0
        fail_h = sp.get("fail_after_hours")
        status = "pass" if age_h <= max_h else ("fail" if fail_h is not None and age_h > float(fail_h) else "warn")
        out.append(_row("freshness", table, round(age_h, 2), max_h, status,
                        f"newest {sp.get('column')} is {age_h:.1f} h old (threshold {max_h:g} h)"))
    return out


def latest_values(storage, spec: dict) -> dict:
    out = {}
    for table, sp in spec.items():
        try:
            out[table] = storage.con.execute(f"SELECT MAX({sp['column']}) FROM {table}").fetchone()[0]
        except Exception:  # noqa: BLE001 - missing table/column -> treated as empty
            out[table] = None
    return out


def summarize(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["check", "scope", "value", "threshold", "status", "detail"])
    df["value"] = df["value"].map(lambda v: json.dumps(v, default=str) if isinstance(v, (dict, list)) else v)
    # Some checks report a status string (e.g. a run's 'run_capped' vs threshold 'run_complete') where others report
    # numbers. Parquet needs one type per column, so a column holding anything but numbers is written as text.
    for col in ("value", "threshold"):
        present = df[col][df[col].notna()]
        if not present.map(lambda v: isinstance(v, (int, float, np.number)) and not isinstance(v, bool)).all():
            df[col] = df[col].map(lambda v: str(v) if pd.notna(v) else None)
    return df


def run_dq(storage, cfg: Config, as_of: pd.Timestamp | None = None) -> pd.DataFrame:
    th = {**DEFAULTS, **(cfg.get("dq", {}) or {})}
    as_of = as_of or pd.Timestamp.now(tz="UTC").tz_localize(None)
    trades, activity = storage.table("trades"), storage.table("activity")
    positions, markets = storage.table("positions"), storage.table("markets")
    fl, recon = storage.table("fetch_log"), storage.table("pnl_reconciliation")
    snap = storage.df("SELECT asset_id, recv_ns, seq_gap, source FROM orderbook_snapshots")
    rows: list[dict] = []
    rows += check_duplicates(trades, "trades", "trade_uid")
    rows += check_duplicates(activity, "activity", "activity_uid")
    rows += check_pagination(fl)
    rows += check_timestamps(trades)
    rows += check_monotonic(snap, "asset_id", "recv_ns", "orderbook_snapshots")
    rows += check_seq_gaps(snap, th["max_seq_gap_frac"])
    for name, df in (("trades", trades), ("activity", activity), ("markets", markets), ("positions", positions)):
        rows += check_missing(df, name, th["max_missing_frac"])
    rows += check_positions_vs_trades(positions, trades, th["position_qty_tol"], th["position_qty_tol_frac"])
    rows += check_reconciliation(recon, th["min_reconcile_pass_frac"])
    rows += check_truncation(fl)
    wallets = sorted(set(trades["wallet"]) | (set(activity["wallet"]) if not activity.empty else set())) \
        if not trades.empty or not activity.empty else []
    cov = wallet_coverage(trades, fl, wallets, cfg.get("windows", ["all"]), as_of)
    rows += coverage_checks(cov, th["min_coverage_frac"])
    fresh = cfg.get("dq.freshness", {}) or {}
    if fresh:
        rows += check_freshness(latest_values(storage, fresh), fresh, as_of)
    return summarize(rows)
