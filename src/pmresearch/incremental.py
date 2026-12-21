"""Incremental, resumable windowed fetching for append-type endpoints (trades, activity, chain logs, klines ...).

Why this exists (data-correctness fixes):

1. Stable checkpoints. `--since 180d` used to be turned into a new absolute start on every run, so the page
   checkpoint key changed every time and an interrupted fetch never resumed. Now the window is resolved ONCE:
   the first run writes a run row to fetch_log (row_kind='run', window_start/window_end absolute) and later runs
   reuse those stored bounds. The job key contains only stable values (endpoint, stable params, the since *spec*).

2. Page caps drop the OLDEST data, never the newest. Windows are fetched newest-first: server-side
   `sort_direction=DESC` where the endpoint supports it (Data API v2 activity), otherwise in time slices walked
   from newest to oldest. A cap leaves a run `run_capped` with `truncated=true` and the covered time range
   recorded; the next run continues it.

3. Refresh mode. `refresh` first fetches a new run from (newest covered/stored point - overlap) up to now, then
   spends any remaining page budget continuing older unfinished runs. Overlapping rows are de-duplicated by the
   tables' primary keys (INSERT OR IGNORE).

Ranges are unix seconds (range_unit 's') or block numbers (range_unit 'block').
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from pmresearch.http import ApiClient, EndpointSpec, Page, _clean, dig, item_unix, params_hash
from pmresearch.log import get_logger, log_event

log = get_logger("incremental")

MODES = ("resume", "refresh", "force")
_SINCE_RE = re.compile(r"^(\d+)([smhdw])$")
_UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def now_unix() -> int:
    return int(datetime.now(timezone.utc).timestamp())


def resolve_since(spec: str | int | None, now: int) -> int:
    """'180d' -> now - 180 days; '2026-06-01' -> that UTC midnight; 1767225600 -> as is; None/'all' -> 0."""
    if spec is None or spec == "" or spec == "all":
        return 0
    if isinstance(spec, int):
        return spec
    s = str(spec).strip()
    if s.isdigit():
        return int(s)
    m = _SINCE_RE.match(s)
    if m:
        return now - int(m.group(1)) * _UNIT_S[m.group(2)]
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def make_job_key(source: str, endpoint: str, stable: dict | None = None, since: str | int | None = None) -> str:
    """Stable identity of a windowed job: never contains clock-derived values."""
    parts = [f"{source}:{endpoint}"]
    for k in sorted(stable or {}):
        v = (stable or {})[k]
        if v is None or v == "" or v == []:
            continue
        parts.append(f"{k}={','.join(map(str, v)) if isinstance(v, (list, tuple)) else v}")
    parts.append(f"since={since if since not in (None, '') else 'all'}")
    return "|".join(parts)


def slices(start: int, end: int, size: int | None) -> list[tuple[int, int]]:
    """Window [start, end] cut into slices, NEWEST first. start == 0 (unbounded) -> one slice."""
    if not size or start <= 0 or end - start <= size:
        return [(start, end)]
    out, hi = [], end
    while hi > start:
        lo = max(start, hi - size)
        out.append((lo, hi))
        hi = lo
    return out


@dataclass
class Run:
    job_key: str
    run_id: str
    window_start: int
    window_end: int
    status: str = "run_start"
    covered_from: int | None = None
    covered_to: int | None = None
    truncated: bool = False
    kind: str = "base"
    pages: int = 0
    rows: int = 0


@dataclass
class WindowResult:
    pages: int = 0
    rows: int = 0
    runs: list[Run] = field(default_factory=list)
    skipped: bool = False

    @property
    def truncated(self) -> bool:
        return any(r.status != "run_complete" for r in self.runs)


def coverage(intervals: Iterable[tuple[int | None, int | None]], start: int, end: int) -> tuple[float, int]:
    """Fraction of [start, end] covered by the union of intervals; also returns covered seconds/blocks."""
    if end <= start:
        return 1.0, 0
    iv = sorted((max(start, a), min(end, b)) for a, b in intervals
                if a is not None and b is not None and b > start and a < end)
    total, cur_a, cur_b = 0, None, None
    for a, b in iv:
        if b <= a:
            continue
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                total += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        total += cur_b - cur_a
    return total / (end - start), total


class WindowedFetcher:
    """Runs anchored, newest-first windowed fetches for one endpoint.

    sink(page) -> int   called once per page (normalize + ingest) so an interruption keeps what was fetched.
    """

    def __init__(self, client: ApiClient, ep: EndpointSpec, *, ts_field: str | None = "timestamp",
                 start_param: str | None = "start", end_param: str | None = "end",
                 sort_param: str | None = None, sort_desc: Any = None, slice_seconds: int | None = None,
                 overlap: int = 0, range_unit: str = "s"):
        self.client, self.ep = client, ep
        self.ts_field, self.start_param, self.end_param = ts_field, start_param, end_param
        self.sort_param, self.sort_desc = sort_param, sort_desc
        self.newest_first = sort_param is not None
        self.slice_seconds, self.overlap, self.range_unit = slice_seconds, int(overlap or 0), range_unit

    # ------------------------------------------------------------------ fetch log rows
    @property
    def flog(self):
        return self.client.fetch_log

    def _run_id(self, job_key: str, ws: int, we: int) -> str:
        return params_hash("run:" + job_key, {"window_start": ws, "window_end": we})

    def _record_run(self, run: Run, stable: dict, error: str | None = None) -> None:
        self.flog.record(source=self.ep.api, endpoint=self.ep.path, params_hash=run.run_id,
                         params_json=json.dumps({"job_key": run.job_key, "kind": run.kind, **(stable or {}),
                                                 "window_start": run.window_start, "window_end": run.window_end},
                                                sort_keys=True, default=str),
                         page=run.pages, cursor="", rows=run.rows, status=run.status, error=error,
                         row_kind="run", job_key=run.job_key, window_start=run.window_start,
                         window_end=run.window_end, covered_from=run.covered_from, covered_to=run.covered_to,
                         truncated=run.truncated, range_unit=self.range_unit)

    def stored_runs(self, job_key: str) -> list[Run]:
        out = []
        for r in self.flog.runs(job_key):
            out.append(Run(job_key, r["params_hash"], int(r["window_start"] or 0), int(r["window_end"] or 0),
                           r["status"], _int(r.get("covered_from")), _int(r.get("covered_to")),
                           bool(r.get("truncated")), json.loads(r.get("params_json") or "{}").get("kind", "base")))
        return out

    # ------------------------------------------------------------------ main entry
    def fetch(self, base_params: dict, sink: Callable[[Page], int], *, job_key: str, since: str | int | None,
              mode: str = "resume", max_pages: int | None = None, now: int | None = None,
              latest_stored: int | None = None, stable: dict | None = None) -> WindowResult:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        now = now if now is not None else now_unix()
        stable = dict(stable if stable is not None else {k: v for k, v in base_params.items() if v is not None})
        budget = [max_pages]          # shared page budget across runs and slices (None = unlimited)
        result = WindowResult()
        runs = [] if mode == "force" else self.stored_runs(job_key)
        todo: list[Run] = []
        if not runs:
            ws = resolve_since(since, now)
            todo.append(Run(job_key, self._run_id(job_key, ws, now), ws, now, kind="base"))
        else:
            unfinished = sorted((r for r in runs if r.status != "run_complete"), key=lambda r: -r.window_end)
            if mode == "refresh":
                tops = [r.covered_to for r in runs if r.covered_to is not None]
                tops += [r.window_end for r in runs if r.status == "run_complete"]
                if latest_stored is not None:
                    tops.append(int(latest_stored))
                top = max(tops) if tops else max(r.window_start for r in runs)
                ws = max(0, min(top, now) - self.overlap)
                if now > ws:
                    todo.append(Run(job_key, self._run_id(job_key, ws, now), ws, now, kind="incremental"))
            todo.extend(unfinished)
            if not todo:
                result.skipped = True
                log_event(log, "window already complete; use --refresh for new data or --force to refetch",
                          job=job_key)
                return result
        for run in todo:
            if budget[0] is not None and budget[0] <= 0:
                break
            self._fetch_run(run, base_params, sink, budget, force=(mode == "force"), stable=stable)
            result.runs.append(run)
            result.pages += run.pages
            result.rows += run.rows
        return result

    def _fetch_run(self, run: Run, base_params: dict, sink, budget: list, *, force: bool, stable: dict) -> None:
        if run.status == "run_start" and run.pages == 0:
            self._record_run(run, stable)          # anchor: persist resolved absolute window before fetching
        complete = True
        contiguous_from = run.covered_from
        try:
            for s, e in slices(run.window_start, run.window_end, self.slice_seconds):
                q = dict(base_params)
                if self.start_param:
                    # always send a start: measured 2026-12-21, /v2/activity without one returns only the last ~3
                    # years (a rolling window); an unbounded run (since 'all') therefore sends start=1
                    q[self.start_param] = max(s, 1)
                if self.end_param:
                    q[self.end_param] = e
                if self.sort_param:
                    q[self.sort_param] = self.sort_desc
                key = _clean(q) or {}
                st = None if force else self.flog.last_state(self.ep.api, self.ep.path, params_hash(self.ep.path, key))
                if st and st["status"] == "complete":
                    contiguous_from = s
                    run.covered_to = max(run.covered_to or e, e)
                    continue
                if budget[0] is not None and budget[0] <= 0:
                    complete = False
                    break
                last: Page | None = None
                lows = []
                # Endpoints without a sort parameter (e.g. /v2/trades) have no documented order. If every item this
                # slice returned came newest-first, a cap still leaves [oldest item seen, slice end] contiguous.
                seen_desc, prev_ts = True, None
                meta = {"job_key": run.job_key, "window_start": run.window_start, "window_end": run.window_end,
                        "range_unit": self.range_unit}
                for page in self.client.paginate(self.ep, q, max_pages=budget[0], force=force, ts_field=self.ts_field,
                                                 meta=meta):
                    last = page
                    run.pages += 1
                    if budget[0] is not None:
                        budget[0] -= 1
                    run.rows += int(sink(page) or 0)
                    if page.covered_from is not None:
                        lows.append(page.covered_from)
                    if not self.newest_first and self.ts_field and seen_desc:
                        for it in page.items:
                            t = item_unix(dig(it, self.ts_field)) if isinstance(it, dict) else None
                            if t is None or (prev_ts is not None and t > prev_ts):
                                seen_desc = False
                                break
                            prev_ts = t
                if last is not None and last.next_cursor is None:
                    contiguous_from = s
                    run.covered_to = max(run.covered_to or e, e)
                    continue
                if last is None:  # paginate skipped: a stored final status for this slice
                    st2 = self.flog.last_state(self.ep.api, self.ep.path, params_hash(self.ep.path, key))
                    if st2 and st2["status"] == "complete":
                        contiguous_from = s
                        run.covered_to = max(run.covered_to or e, e)
                        continue
                complete = False
                if self.newest_first or (seen_desc and lows):
                    # newest-first slice cut by the cap (requested, or observed for every item returned):
                    # [oldest item seen, slice end] is covered contiguously
                    run.covered_to = max(run.covered_to or e, e)
                    known = [x for x in (lows + ([run.covered_from] if run.covered_from is not None else []))
                             if x >= s]
                    if known:
                        contiguous_from = min(known)
                break
        except Exception as exc:
            run.status, run.truncated = "run_error", True
            run.covered_from = contiguous_from if run.covered_to is not None else run.covered_from
            self._record_run(run, stable, error=f"{type(exc).__name__}: {str(exc)[:200]}")
            raise
        run.covered_from = contiguous_from if run.covered_to is not None else run.covered_from
        run.status = "run_complete" if complete else "run_capped"
        run.truncated = not complete
        self._record_run(run, stable)
        log_event(log, "window run", job=run.job_key, kind=run.kind, status=run.status, pages=run.pages,
                  rows=run.rows, window=[run.window_start, run.window_end],
                  covered=[run.covered_from, run.covered_to])


def _int(v) -> int | None:
    try:
        return None if v is None else int(v)
    except (TypeError, ValueError):
        return None
