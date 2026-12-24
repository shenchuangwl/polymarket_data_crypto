# SYNTHETIC TEST FIXTURE — not real Polymarket data (a fake Data API v2 serving hand-made records)
"""Incremental refresh, anchored windows, newest-first capping and snapshot partitions."""
from __future__ import annotations

from datetime import datetime, timezone

import httpx

from pmresearch.collectors.data_api import DataApiCollector
from pmresearch.http import ApiClient, MemoryFetchLog
from pmresearch.incremental import coverage, make_job_key, resolve_since, slices
from pmresearch.storage import DuckFetchLog, Storage

DAY = 86400
NOW = 1_780_000_000          # synthetic "now" (unix s)
W = "0x" + "a1" * 20


class FakeDataApi:
    """Serves /v2/activity and /v2/trades from an in-memory list, honouring start/end/sort_direction/cursor/limit."""

    def __init__(self, records, default_desc=False):
        self.records = records
        self.calls = []
        self.default_desc = default_desc       # order used when no sort_direction is sent (the live API: newest first)

    def __call__(self, req: httpx.Request) -> httpx.Response:
        q = req.url.params
        self.calls.append(dict(q))
        start, end = int(q.get("start", 0)), int(q.get("end", 10**12))
        rows = [r for r in self.records if start <= r["timestamp"] <= end and r["proxy_wallet"] == q.get("user")]
        desc = q.get("sort_direction") == "DESC" if "sort_direction" in q else self.default_desc
        rows.sort(key=lambda r: r["timestamp"], reverse=desc)
        off, lim = int(q.get("cursor") or 0), int(q.get("limit"))
        chunk = rows[off:off + lim]
        nxt = str(off + lim) if off + lim < len(rows) else None
        return httpx.Response(200, json={"data": chunk, "pagination": {"has_more": nxt is not None, "next_cursor": nxt}})


def _records(n, every=DAY, kind="activity"):
    out = []
    for i in range(n):
        ts = NOW - i * every - 60
        r = {"proxy_wallet": W, "timestamp": ts, "transaction_hash": f"0x{i:064x}", "token_id": "111",
             "condition_id": "0xc1", "size": 1.0, "price": 0.5, "side": "BUY"}
        if kind == "activity":
            r.update({"type": "TRADE", "usdc_size": 0.5})
        out.append(r)
    return out


def _collector(cfg, api, flog=None, storage=None, page_size=2):
    cfg = cfg.with_overrides({"apis.data.v2.defaults.page_size": page_size})
    client = ApiClient(cfg, transport=httpx.MockTransport(api), fetch_log=flog or MemoryFetchLog(), sleep=lambda s: None)
    return DataApiCollector(cfg, client, storage), client


def test_resolve_since_and_slices():
    assert resolve_since("180d", NOW) == NOW - 180 * DAY
    assert resolve_since("all", NOW) == 0
    assert resolve_since("2026-06-01", NOW) == int(datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp())
    assert slices(0, NOW, DAY) == [(0, NOW)]                     # unbounded -> one slice
    s = slices(NOW - 3 * DAY, NOW, DAY)
    assert s[0] == (NOW - DAY, NOW) and s[-1] == (NOW - 3 * DAY, NOW - 2 * DAY)   # newest first
    assert make_job_key("data", "/v2/activity", {"user": W, "type": None}, "180d") == \
        f"data:/v2/activity|user={W}|since=180d"                 # no clock values in the key
    assert coverage([(0, 50), (40, 100)], 0, 200) == (0.5, 100)


def test_activity_cap_drops_oldest_and_records_truncation(cfg):
    api = FakeDataApi(_records(10))
    d, client = _collector(cfg, api)
    df = d.activity(W, since="30d", max_pages=2, now=NOW)
    # newest-first: the 4 newest records survive the cap
    assert sorted(df["ts_unix"], reverse=True) == [NOW - i * DAY - 60 for i in range(4)]
    assert all(c.get("sort_direction") == "DESC" for c in api.calls)
    run = d.last_window.runs[0]
    assert run.status == "run_capped" and run.truncated
    assert run.covered_to == NOW and run.covered_from == NOW - 3 * DAY - 60
    capped = [r for r in client.fetch_log.rows if r["status"] == "capped"]
    assert capped and capped[-1]["truncated"] is True


def test_since_window_is_anchored_across_runs(cfg):
    api = FakeDataApi(_records(10))
    flog = MemoryFetchLog()
    d, _ = _collector(cfg, api, flog)
    d.activity(W, since="30d", max_pages=1, now=NOW)
    first_start = api.calls[0]["start"]
    d2, _ = _collector(cfg, api, flog)
    d2.activity(W, since="30d", max_pages=10, now=NOW + 5 * DAY)         # a later run, same spec
    # same absolute window start, and the stored cursor is continued instead of restarting
    assert api.calls[1]["start"] == first_start and api.calls[1]["end"] == api.calls[0]["end"]
    assert api.calls[1]["cursor"] == "2"
    run = d2.last_window.runs[0]
    assert run.status == "run_complete" and run.covered_from == NOW - 30 * DAY
    # finished window + resume mode -> nothing fetched
    n = len(api.calls)
    d2.activity(W, since="30d", now=NOW + 6 * DAY)
    assert len(api.calls) == n and d2.last_window.skipped


def test_refresh_fetches_new_data_with_overlap_and_dedups(cfg):
    recs = _records(4)
    api = FakeDataApi(recs)
    st = Storage(cfg)
    flog = DuckFetchLog(st)
    d, _ = _collector(cfg, api, flog, st)
    d.activity(W, since="10d", now=NOW)
    assert st.count("activity") == 4
    # two new records arrive later; refresh asks only for [top - overlap, now]
    recs += [{**recs[0], "timestamp": NOW + 3600, "transaction_hash": "0xnew1"},
             {**recs[0], "timestamp": NOW + 7200, "transaction_hash": "0xnew2"}]
    n = len(api.calls)
    d.activity(W, since="10d", mode="refresh", now=NOW + 3 * 3600)
    new_calls = api.calls[n:]
    assert int(new_calls[0]["start"]) == NOW - d.overlap
    assert st.count("activity") == 6                      # overlap re-fetched recs[0] but it is not duplicated
    runs = flog.runs(make_job_key("data", "/v2/activity", {"user": W}, "10d"))
    assert [r["status"] for r in runs] == ["run_complete", "run_complete"]
    st.close()


def test_trades_use_newest_first_slices(cfg):
    cfg2 = cfg.with_overrides({"incremental.trades_slice_seconds": 2 * DAY})
    api = FakeDataApi(_records(8, kind="trade"))
    d, _ = _collector(cfg2, api, page_size=5)
    d.trades(W, since="8d", max_pages=2, now=NOW)
    ends = [int(c["end"]) for c in api.calls]
    assert ends == sorted(ends, reverse=True) and "sort_direction" not in api.calls[0]
    run = d.last_window.runs[0]
    assert run.status == "run_capped"
    # without server-side ordering only fully fetched slices count as covered
    assert run.covered_from == NOW - 4 * DAY and run.covered_to == NOW


def test_capped_trades_slice_counts_as_covered_only_when_seen_newest_first(cfg):
    """/v2/trades takes no sort parameter. When a slice is cut by the cap, the part fetched is contiguous from the
    slice end only if the items arrived newest-first; that is checked on the items, never assumed."""
    hourly = _records(10, every=3600, kind="trade")                 # all inside one 7-day slice
    d, _ = _collector(cfg, FakeDataApi(hourly, default_desc=True), page_size=2)
    d.trades(W, since="7d", max_pages=2, now=NOW)
    run = d.last_window.runs[0]
    assert run.status == "run_capped" and run.truncated
    assert run.covered_to == NOW and run.covered_from == NOW - 3 * 3600 - 60     # 4 newest items seen
    d2, _ = _collector(cfg, FakeDataApi(hourly, default_desc=False), page_size=2)
    d2.trades(W, since="7d", max_pages=2, now=NOW)
    run2 = d2.last_window.runs[0]
    assert run2.status == "run_capped" and run2.covered_to is None and run2.covered_from is None   # oldest-first


def test_snapshot_endpoints_restart_each_day(cfg):
    calls = []

    def h(req):
        calls.append(dict(req.url.params))
        cur = req.url.params.get("cursor")
        page = [{"rank": 1 if cur is None else 2, "user_id": W, "pnl": 1, "volume": 2}]
        nxt = "p2" if cur is None else None
        return httpx.Response(200, json={"data": page, "pagination": {"has_more": nxt is not None, "next_cursor": nxt}})
    flog = MemoryFetchLog()
    d, _ = _collector(cfg, h, flog)
    a = d.leaderboard("30d", max_pages=1, snapshot="2026-12-15")
    assert len(a) == 1 and calls[-1].get("cursor") is None
    d.leaderboard("30d", max_pages=1, snapshot="2026-12-15")          # same day: capped snapshot already taken
    assert len(calls) == 1
    d.leaderboard("30d", max_pages=1, snapshot="2026-12-16")          # next day: back to the top page
    assert len(calls) == 2 and calls[-1].get("cursor") is None


def test_unbounded_window_still_sends_a_start(cfg):
    # since='all' resolves to window start 0; the live /v2/activity then returns only the last ~3 years unless a
    # start is sent, so the fetcher sends start=1
    api = FakeDataApi(_records(3))
    d, _ = _collector(cfg, api)
    d.activity(W, since="all", max_pages=5, now=NOW)
    assert api.calls and all(c.get("start") == "1" for c in api.calls)
