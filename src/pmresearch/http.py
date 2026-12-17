"""Shared read-only HTTP client.

Features
- per-endpoint-group token-bucket rate limiter
- retries with exponential backoff + jitter; honours Retry-After (seconds or HTTP-date) on 429/503
- timeouts, generic user agent (no personal info)
- cursor pagination helper (Data API v2 / Gamma keyset style) AND offset pagination helper (legacy style)
- checkpoint/resume through a fetch log (one row per page; 'complete' row at the end, 'capped' when a page cap
  stopped the run early). Each page row also records the time range its items cover (`ts_field`) so data-quality
  checks can report truncation honestly.
- snapshot mode: snapshot-type endpoints (leaderboard, positions, holders ...) put a snapshot id (UTC day) into the
  checkpoint key, so every new day starts again from the first page instead of paging onward.
- raw-response archive (gzip JSONL) so every number can be traced back to a fetched payload

Only GET requests are used for REST APIs. POST is used solely for read-only JSON-RPC (eth_getLogs ...),
and the chain collector enforces a method allow-list.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

import httpx

from pmresearch.config import Config, EndpointSpec
from pmresearch.log import get_logger, log_event, redact
from pmresearch.progress import PROGRESS

log = get_logger("http")


# ----------------------------------------------------------------------------- rate limiting
class TokenBucket:
    """Classic token bucket. `acquire` blocks (via injectable sleep) until enough tokens exist."""

    def __init__(self, refill_per_second: float, capacity: float, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if refill_per_second <= 0 or capacity <= 0:
            raise ValueError("refill_per_second and capacity must be positive")
        self.rate = float(refill_per_second)
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.clock = clock
        self.sleep = sleep
        self._last = clock()
        self._lock = threading.Lock()

    def _refill(self) -> None:
        now = self.clock()
        elapsed = max(0.0, now - self._last)
        self._last = now
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)

    def acquire(self, n: float = 1.0) -> float:
        """Take n tokens; returns total seconds waited."""
        if n > self.capacity:
            raise ValueError("request larger than bucket capacity")
        waited = 0.0
        while True:
            with self._lock:
                self._refill()
                if self.tokens >= n:
                    self.tokens -= n
                    return waited
                wait = (n - self.tokens) / self.rate
            self.sleep(wait)
            waited += wait


class RateLimiters:
    def __init__(self, cfg: Config, clock=time.monotonic, sleep=time.sleep):
        self._cfg = cfg.get("rate_limits", {}) or {}
        self._buckets: dict[str, TokenBucket] = {}
        self._clock, self._sleep = clock, sleep

    def get(self, group: str) -> TokenBucket:
        if group not in self._buckets:
            spec = self._cfg.get(group) or self._cfg.get("default") or {"capacity": 1, "refill_per_second": 1}
            self._buckets[group] = TokenBucket(spec["refill_per_second"], spec["capacity"], self._clock, self._sleep)
        return self._buckets[group]


# ----------------------------------------------------------------------------- helpers
def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """Retry-After may be delta-seconds or an HTTP-date (RFC 9110 10.2.3). Returns seconds >= 0 or None."""
    if value is None:
        return None
    value = value.strip()
    try:
        secs = float(value)
        return secs if secs >= 0 else None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = time.time() if now is None else now
    return max(0.0, dt.timestamp() - now)


def params_hash(endpoint: str, params: dict[str, Any] | None) -> str:
    blob = json.dumps({"endpoint": endpoint, "params": params or {}}, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:16]


def dig(payload: Any, dotted: str) -> Any:
    """dig({'a': {'b': 1}}, 'a.b') -> 1 ; '' returns payload itself."""
    if not dotted:
        return payload
    cur = payload
    for part in dotted.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


class HttpError(Exception):
    def __init__(self, msg: str, status_code: int | None = None, url: str = "", body: str = "",
                 retry_after: float | None = None):
        super().__init__(redact(msg))
        self.status_code, self.url, self.body, self.retry_after = status_code, redact(url), redact(body), retry_after


class PaginationError(Exception):
    pass


# ----------------------------------------------------------------------------- provenance
class RawArchive:
    """Append-only gzip JSONL archive: raw/<source>/<endpoint>/<date>/part-<pid>.jsonl.gz"""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def write(self, source: str, endpoint: str, url: str, params: dict | None, status: int, payload: Any) -> str:
        now = datetime.now(timezone.utc)
        safe_ep = endpoint.strip("/").replace("/", "_").replace("{", "").replace("}", "") or "root"
        d = self.root / (source or "unknown") / safe_ep / now.strftime("%Y-%m-%d")
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"part-{now.strftime('%H')}.jsonl.gz"
        body = json.dumps(payload, sort_keys=True, default=str)
        digest = hashlib.sha256(body.encode()).hexdigest()
        rec = {"fetched_at_utc": now.isoformat(), "url": redact(url), "params": params, "status": status,
               "sha256": digest, "payload": payload}
        with gzip.open(path, "at", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
        return f"{path}#sha256={digest[:16]}"


# Optional metadata columns of a fetch_log row (see sql/schema.sql). All default to NULL.
FETCH_META_FIELDS = ("row_kind", "job_key", "window_start", "window_end", "covered_from", "covered_to", "truncated",
                     "range_unit", "snapshot_id")


class FetchLog(Protocol):
    def record(self, *, source: str, endpoint: str, params_hash: str, params_json: str, page: int, cursor: str,
               rows: int, status: str, http_status: int | None = None, error: str | None = None,
               archive_path: str | None = None, **meta: Any) -> None: ...

    def last_state(self, source: str, endpoint: str, params_hash: str) -> dict | None: ...

    def runs(self, job_key: str) -> list[dict]: ...


_STATUS_RANK = {"page": 0, "run_start": 0}   # final statuses (complete, capped, error, run_*) rank above 'page'


class MemoryFetchLog:
    """In-memory fetch log (tests, dry runs). storage.DuckFetchLog persists the same rows."""

    def __init__(self):
        self.rows: list[dict] = []

    def record(self, **kw) -> None:
        kw.setdefault("fetched_at_utc", datetime.now(timezone.utc))
        for k in FETCH_META_FIELDS:
            kw.setdefault(k, None)
        kw["_seq"] = len(self.rows)
        self.rows.append(kw)

    def last_state(self, source: str, endpoint: str, params_hash: str) -> dict | None:
        for row in reversed(self.rows):
            if (row["source"], row["endpoint"], row["params_hash"]) == (source, endpoint, params_hash) \
                    and (row.get("row_kind") or "page") == "page":
                return row
        return None

    def runs(self, job_key: str) -> list[dict]:
        """Latest run-level row per run (params_hash) of a job, oldest run first."""
        latest: dict[str, dict] = {}
        for row in self.rows:
            if row.get("job_key") == job_key and row.get("row_kind") == "run":
                latest[row["params_hash"]] = row
        return sorted(latest.values(), key=lambda r: r["_seq"])


@dataclass
class FetchResult:
    payload: Any
    status_code: int
    url: str
    params: dict | None
    archive_ref: str | None
    fetched_at_utc: datetime
    attempts: int = 1


@dataclass
class Page:
    items: list
    page_no: int
    cursor_used: str | None
    next_cursor: str | None
    archive_ref: str | None
    fetched_at_utc: datetime
    params: dict = field(default_factory=dict)
    covered_from: int | None = None     # min item timestamp (unix s) when ts_field is known
    covered_to: int | None = None


def item_unix(v: Any) -> int | None:
    """Epoch seconds from seconds / milliseconds / ISO-8601 input (None when unparseable)."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        x = int(v)
        return x // 1000 if x > 10**11 else x
    if isinstance(v, str):
        if v.strip().lstrip("-").isdigit():
            return item_unix(int(v.strip()))
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    if isinstance(v, datetime):
        return int((v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp())
    return None


def items_range(items: list, ts_field: str | None) -> tuple[int | None, int | None]:
    if not ts_field:
        return None, None
    vals = [item_unix(dig(it, ts_field)) for it in items if isinstance(it, dict)]
    vals = [v for v in vals if v is not None]
    return (min(vals), max(vals)) if vals else (None, None)


# ----------------------------------------------------------------------------- client
class ApiClient:
    def __init__(self, cfg: Config, transport: httpx.BaseTransport | None = None, archive: RawArchive | None = None,
                 fetch_log: FetchLog | None = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, rng: Callable[[], float] = random.random):
        self.cfg = cfg
        h = cfg.get("http", {}) or {}
        self.timeout = float(h.get("timeout_seconds", 20))
        self.max_retries = int(h.get("max_retries", 5))
        self.backoff_base = float(h.get("backoff_base_seconds", 0.5))
        self.backoff_max = float(h.get("backoff_max_seconds", 30))
        self.jitter = float(h.get("jitter_fraction", 0.25))
        self.retry_statuses = set(h.get("retry_statuses", [429, 500, 502, 503, 504]))
        self.honor_retry_after = bool(h.get("honor_retry_after", True))
        self.max_retry_after = float(h.get("max_retry_after_seconds", 120))
        self.sleep, self.rng = sleep, rng
        self.limiters = RateLimiters(cfg, clock=clock, sleep=sleep)
        self.archive = archive
        self.fetch_log = fetch_log or MemoryFetchLog()
        headers = {"User-Agent": cfg.get("project.user_agent", "pmresearch/0.1"), "Accept": "application/json"}
        # trust_env=True lets httpx pick up HTTP_PROXY / HTTPS_PROXY from the environment.
        self.client = httpx.Client(timeout=self.timeout, headers=headers, transport=transport, trust_env=True,
                                   follow_redirects=True)

    def close(self) -> None:
        self.client.close()

    # -- core request with retries
    def backoff_delay(self, attempt: int) -> float:
        base = min(self.backoff_max, self.backoff_base * (2 ** attempt))
        return base * (1 + self.jitter * (2 * self.rng() - 1))

    def request(self, method: str, url: str, *, params: dict | None = None, json_body: Any = None,
                rate_group: str = "default", source: str = "", endpoint: str = "",
                max_retries: int | None = None, timeout: float | None = None, archive: bool = True) -> FetchResult:
        if method not in ("GET", "POST"):
            raise ValueError("only GET (REST) and POST (read-only JSON-RPC) are allowed")
        retries = self.max_retries if max_retries is None else max_retries
        limiter = self.limiters.get(rate_group)
        attempt = 0
        while True:
            limiter.acquire()
            try:
                resp = self.client.request(method, url, params=params, json=json_body,
                                           timeout=timeout if timeout is not None else self.timeout)
            except httpx.TransportError as exc:
                if attempt >= retries:
                    raise HttpError(f"transport error after {attempt + 1} attempts: {exc}", url=url) from exc
                delay = self.backoff_delay(attempt)
                log_event(log, "transport error, retrying", url=url, attempt=attempt, delay=round(delay, 2), err=str(exc))
                self.sleep(delay)
                attempt += 1
                continue
            status = resp.status_code
            if status in self.retry_statuses:
                ra = parse_retry_after(resp.headers.get("retry-after")) if self.honor_retry_after else None
                if attempt >= retries:
                    raise HttpError(f"HTTP {status} after {attempt + 1} attempts", status, url, resp.text[:300], ra)
                delay = ra if ra is not None else self.backoff_delay(attempt)
                if delay > self.max_retry_after:
                    raise HttpError(f"HTTP {status}: Retry-After {delay:.0f}s exceeds max", status, url, resp.text[:300], ra)
                log_event(log, "retryable status", url=url, status=status, attempt=attempt, delay=round(delay, 2),
                          retry_after=ra)
                self.sleep(delay)
                attempt += 1
                continue
            if status >= 400:
                raise HttpError(f"HTTP {status} for {url}", status, url, resp.text[:300])
            try:
                payload = resp.json()
            except ValueError as exc:
                raise HttpError(f"non-JSON response from {url}", status, url, resp.text[:300]) from exc
            ref = None
            if archive and self.archive is not None:
                ref = self.archive.write(source, endpoint, str(resp.url), params, status, payload)
            return FetchResult(payload, status, redact(str(resp.url)), params, ref, datetime.now(timezone.utc),
                               attempt + 1)

    def get_json(self, ep: EndpointSpec, params: dict | None = None, path_vars: dict | None = None,
                 **kw) -> FetchResult:
        return self.request("GET", ep.url(**(path_vars or {})), params=_clean(params), rate_group=ep.rate_group,
                            source=ep.api, endpoint=ep.path, **kw)

    def probe(self, url: str, params: dict | None = None, timeout: float = 6.0) -> tuple[bool, int | None, str]:
        """Single attempt, no retries, no archive. Used by `status`."""
        try:
            r = self.client.get(url, params=params, timeout=timeout)
            return (r.status_code < 400, r.status_code, "" if r.status_code < 400 else r.text[:120])
        except Exception as exc:  # noqa: BLE001 - status must never crash
            return (False, None, f"{type(exc).__name__}: {str(exc)[:160]}")

    # -- pagination
    def paginate(self, ep: EndpointSpec, params: dict | None = None, *, max_pages: int | None = None,
                 page_size: int | None = None, resume: bool = True, path_vars: dict | None = None,
                 force: bool = False, checkpoint: dict | None = None, snapshot: str | None = None,
                 ts_field: str | None = None, meta: dict | None = None,
                 stop_before: int | None = None) -> Iterator[Page]:
        """checkpoint: extra keys that identify the fetch in fetch_log but are NOT sent to the server.
        snapshot: snapshot id (e.g. the UTC day). Same snapshot id -> resume an interrupted fetch or skip a finished
        one (complete OR capped); a new snapshot id starts again from the first page.
        ts_field: item field holding the record time; used to log the covered time range per page.
        meta: extra fetch_log metadata (job_key, window_start, ...) written on every row.
        stop_before: newest-first endpoints without resume (next_page_params): stop, as complete, after the first
        page whose oldest item is older than this unix time (i.e. once already-stored data is reached)."""
        mode = ep.pagination or "none"
        ck = dict(checkpoint or {})
        if snapshot:
            ck["_snapshot"] = snapshot
        meta = dict(meta or {})
        if snapshot:
            meta.setdefault("snapshot_id", snapshot)
        kw = dict(max_pages=max_pages, path_vars=path_vars, checkpoint=ck, snapshot_mode=bool(snapshot),
                  ts_field=ts_field, meta=meta)
        if mode == "cursor":
            yield from self.paginate_cursor(ep, params, page_size=page_size, resume=resume, force=force, **kw)
        elif mode == "offset":
            yield from self.paginate_offset(ep, params, page_size=page_size, resume=resume, force=force, **kw)
        elif mode == "next_page_params":
            yield from self.paginate_next_page_params(ep, params, max_pages=max_pages, path_vars=path_vars,
                                                      checkpoint=ck, ts_field=ts_field, meta=meta,
                                                      stop_before=stop_before)
        else:
            res = self.get_json(ep, params, path_vars)
            items = dig(res.payload, ep.items_field)
            items = items if isinstance(items, list) else ([items] if items is not None else [])
            lo, hi = items_range(items, ts_field)
            self._record(ep, params, 0, "", len(items), "complete", res, checkpoint=ck,
                         meta={**meta, "covered_from": lo, "covered_to": hi, "truncated": False})
            PROGRESS.page(ep.path, len(items))
            yield Page(items, 0, None, None, res.archive_ref, res.fetched_at_utc, params or {}, lo, hi)

    @staticmethod
    def checkpoint_params(params: dict | None, checkpoint: dict | None = None) -> dict:
        """The dict that identifies a fetch in fetch_log: query params plus checkpoint-only keys."""
        out = dict(params or {})
        out.update(checkpoint or {})
        return out

    def _record(self, ep: EndpointSpec, params: dict | None, page: int, cursor: str, rows: int, status: str,
                res: FetchResult | None = None, error: str | None = None, checkpoint: dict | None = None,
                meta: dict | None = None) -> None:
        key = self.checkpoint_params(params, checkpoint)
        m = {k: v for k, v in (meta or {}).items() if k in FETCH_META_FIELDS}
        m.setdefault("row_kind", "page")
        self.fetch_log.record(source=ep.api, endpoint=ep.path, params_hash=params_hash(ep.path, key),
                              params_json=json.dumps(key, sort_keys=True, default=str), page=page,
                              cursor=cursor or "", rows=rows, status=status,
                              http_status=res.status_code if res else None, error=error,
                              archive_path=res.archive_ref if res else None, **m)

    def _resume_state(self, ep: EndpointSpec, params: dict | None, resume: bool, force: bool,
                      checkpoint: dict | None = None, snapshot_mode: bool = False) -> tuple[str, Any, int]:
        """Returns (action, cursor, next_page_no). action in {'start', 'continue', 'skip'}.

        'capped' (page cap reached) continues from the stored cursor next time, except in snapshot mode where a
        capped snapshot counts as taken for that snapshot id."""
        if not resume or force:
            return "start", None, 0
        st = self.fetch_log.last_state(ep.api, ep.path, params_hash(ep.path, self.checkpoint_params(params, checkpoint)))
        if not st:
            return "start", None, 0
        if st["status"] == "complete" or (snapshot_mode and st["status"] == "capped"):
            return "skip", None, 0
        if st["status"] in ("page", "capped") and st.get("cursor"):
            return "continue", st["cursor"], int(st.get("page", 0)) + 1
        return "start", None, 0

    def paginate_cursor(self, ep: EndpointSpec, params: dict | None = None, *, max_pages: int | None = None,
                        page_size: int | None = None, resume: bool = True, path_vars: dict | None = None,
                        force: bool = False, checkpoint: dict | None = None, snapshot_mode: bool = False,
                        ts_field: str | None = None, meta: dict | None = None) -> Iterator[Page]:
        """Opaque-cursor pagination. Stops when has_more is false / next cursor is null."""
        params = _clean(params) or {}
        meta = dict(meta or {})
        size = _cap(page_size or ep.page_size, ep.max_page_size)
        action, cursor, page_no = self._resume_state(ep, params, resume, force, checkpoint, snapshot_mode)
        if action == "skip":
            log_event(log, "already complete, skipping (use --refresh / --force to refetch)", endpoint=ep.path)
            return
        fetched = 0
        lo_all = hi_all = None
        while True:
            q = dict(params)
            q[ep.page_size_param] = size
            if cursor:
                q[ep.cursor_param] = cursor
            try:
                res = self.get_json(ep, q, path_vars)
            except HttpError as exc:
                self._record(ep, params, page_no, cursor or "", 0, "error", error=str(exc), checkpoint=checkpoint,
                             meta=meta)
                raise
            items = dig(res.payload, ep.items_field)
            if not isinstance(items, list):
                self._record(ep, params, page_no, cursor or "", 0, "error", res, "items field missing", checkpoint, meta)
                raise PaginationError(f"{ep.path}: expected list at '{ep.items_field}'")
            next_cursor = dig(res.payload, ep.next_cursor_field) if ep.next_cursor_field else None
            has_more = dig(res.payload, ep.has_more_field) if ep.has_more_field else next_cursor not in (None, "")
            if has_more and not next_cursor:
                self._record(ep, params, page_no, cursor or "", len(items), "error", res, "has_more without cursor",
                             checkpoint, meta)
                raise PaginationError(f"{ep.path}: has_more=true but no next cursor (gap)")
            if next_cursor and next_cursor == cursor:
                self._record(ep, params, page_no, cursor or "", len(items), "error", res, "cursor did not advance",
                             checkpoint, meta)
                raise PaginationError(f"{ep.path}: cursor did not advance")
            done = not has_more or not next_cursor
            lo, hi = items_range(items, ts_field)
            lo_all = lo if lo_all is None else (lo_all if lo is None else min(lo_all, lo))
            hi_all = hi if hi_all is None else (hi_all if hi is None else max(hi_all, hi))
            self._record(ep, params, page_no, "" if done else next_cursor, len(items), "page", res,
                         checkpoint=checkpoint, meta={**meta, "covered_from": lo, "covered_to": hi})
            PROGRESS.page(ep.path, len(items))
            yield Page(items, page_no, cursor, None if done else next_cursor, res.archive_ref, res.fetched_at_utc, q,
                       lo, hi)
            fetched += 1
            if done:
                self._record(ep, params, page_no, "", 0, "complete", res, checkpoint=checkpoint,
                             meta={**meta, "covered_from": lo_all, "covered_to": hi_all, "truncated": False})
                return
            if max_pages is not None and fetched >= max_pages:
                # record the cap explicitly: the run is resumable (cursor kept) and its data is truncated so far
                self._record(ep, params, page_no, next_cursor, 0, "capped", res, checkpoint=checkpoint,
                             meta={**meta, "covered_from": lo_all, "covered_to": hi_all, "truncated": True})
                log_event(log, "max_pages reached; resumable, data truncated so far", endpoint=ep.path, pages=fetched)
                return
            cursor, page_no = next_cursor, page_no + 1

    def paginate_offset(self, ep: EndpointSpec, params: dict | None = None, *, max_pages: int | None = None,
                        page_size: int | None = None, resume: bool = True, path_vars: dict | None = None,
                        force: bool = False, max_offset: int | None = None, checkpoint: dict | None = None,
                        snapshot_mode: bool = False, ts_field: str | None = None,
                        meta: dict | None = None) -> Iterator[Page]:
        """limit/offset pagination. Ends on a short or empty page."""
        params = _clean(params) or {}
        meta = dict(meta or {})
        size = _cap(page_size or ep.page_size, ep.max_page_size)
        max_offset = max_offset if max_offset is not None else ep.extra.get("max_offset")
        action, cursor, page_no = self._resume_state(ep, params, resume, force, checkpoint, snapshot_mode)
        if action == "skip":
            log_event(log, "already complete, skipping (use --refresh / --force to refetch)", endpoint=ep.path)
            return
        offset = int(cursor) if cursor else 0
        fetched = 0
        lo_all = hi_all = None
        while True:
            q = dict(params)
            q[ep.page_size_param] = size
            q[ep.offset_param] = offset
            try:
                res = self.get_json(ep, q, path_vars)
            except HttpError as exc:
                self._record(ep, params, page_no, str(offset), 0, "error", error=str(exc), checkpoint=checkpoint,
                             meta=meta)
                raise
            items = dig(res.payload, ep.items_field)
            if not isinstance(items, list):
                self._record(ep, params, page_no, str(offset), 0, "error", res, "items not a list", checkpoint, meta)
                raise PaginationError(f"{ep.path}: expected list at '{ep.items_field}'")
            done = len(items) < size
            next_offset = offset + len(items)
            truncated = False
            if max_offset is not None and next_offset > max_offset:
                done, truncated = True, True
                log_event(log, "offset cap reached; data may be truncated", endpoint=ep.path, offset=next_offset)
            lo, hi = items_range(items, ts_field)
            lo_all = lo if lo_all is None else (lo_all if lo is None else min(lo_all, lo))
            hi_all = hi if hi_all is None else (hi_all if hi is None else max(hi_all, hi))
            self._record(ep, params, page_no, "" if done else str(next_offset), len(items), "page", res,
                         checkpoint=checkpoint, meta={**meta, "covered_from": lo, "covered_to": hi})
            PROGRESS.page(ep.path, len(items))
            yield Page(items, page_no, str(offset), None if done else str(next_offset), res.archive_ref,
                       res.fetched_at_utc, q, lo, hi)
            fetched += 1
            if done:
                self._record(ep, params, page_no, "", 0, "capped" if truncated else "complete", res,
                             checkpoint=checkpoint,
                             meta={**meta, "covered_from": lo_all, "covered_to": hi_all, "truncated": truncated})
                return
            if max_pages is not None and fetched >= max_pages:
                self._record(ep, params, page_no, str(next_offset), 0, "capped", res, checkpoint=checkpoint,
                             meta={**meta, "covered_from": lo_all, "covered_to": hi_all, "truncated": True})
                return
            offset, page_no = next_offset, page_no + 1

    def paginate_next_page_params(self, ep: EndpointSpec, params: dict | None = None, *, max_pages: int | None = None,
                                  path_vars: dict | None = None, checkpoint: dict | None = None,
                                  ts_field: str | None = None, meta: dict | None = None,
                                  stop_before: int | None = None) -> Iterator[Page]:
        """Blockscout-style: response has `items` and `next_page_params` (dict merged into next query).
        Always starts from the first (newest) page; callers stop early once they reach stored data."""
        q = _clean(params) or {}
        meta = dict(meta or {})
        page_no = 0
        lo_all = hi_all = None
        while True:
            res = self.get_json(ep, q, path_vars)
            items = res.payload.get("items", []) if isinstance(res.payload, dict) else []
            nxt = res.payload.get("next_page_params") if isinstance(res.payload, dict) else None
            lo, hi = items_range(items, ts_field)
            lo_all = lo if lo_all is None else (lo_all if lo is None else min(lo_all, lo))
            hi_all = hi if hi_all is None else (hi_all if hi is None else max(hi_all, hi))
            self._record(ep, params, page_no, json.dumps(nxt) if nxt else "", len(items), "page", res,
                         checkpoint=checkpoint, meta={**meta, "covered_from": lo, "covered_to": hi})
            PROGRESS.page(ep.path, len(items))
            yield Page(items, page_no, None, json.dumps(nxt) if nxt else None, res.archive_ref, res.fetched_at_utc, q,
                       lo, hi)
            page_no += 1
            if nxt and stop_before is not None and lo is not None and lo < stop_before:
                self._record(ep, params, page_no - 1, "", 0, "complete", res, checkpoint=checkpoint,
                             meta={**meta, "covered_from": lo_all, "covered_to": hi_all, "truncated": False,
                                   "window_start": stop_before})
                return
            if not nxt or (max_pages is not None and page_no >= max_pages):
                self._record(ep, params, page_no - 1, json.dumps(nxt) if nxt else "", 0,
                             "complete" if not nxt else "capped", res, checkpoint=checkpoint,
                             meta={**meta, "covered_from": lo_all, "covered_to": hi_all, "truncated": bool(nxt)})
                return
            q = {**(_clean(params) or {}), **nxt}


class Repeated(list):
    """A query value sent as the key repeated once per item (?k=a&k=b), not comma-joined: Gamma reads
    `condition_ids` this way and returns nothing for a comma-joined list (checked 2026-12-17)."""


def _clean(params: dict | None) -> dict | None:
    if params is None:
        return None
    out = {}
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, Repeated):
            if v:
                out[k] = Repeated(str(x) for x in v)          # stays Repeated if cleaned again
        elif isinstance(v, (list, tuple)):
            if v:
                out[k] = ",".join(str(x) for x in v)
        else:
            out[k] = v
    return out


def _cap(size: int, max_size: int | None) -> int:
    return min(int(size), int(max_size)) if max_size else int(size)
