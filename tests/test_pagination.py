# SYNTHETIC TEST FIXTURE — not real Polymarket data (envelopes are hand-made in the shapes the official SDK parses)
from __future__ import annotations

import httpx
import pytest

from pmresearch.http import ApiClient, MemoryFetchLog, PaginationError


def _client(cfg, handler, log=None):
    return ApiClient(cfg, transport=httpx.MockTransport(handler), fetch_log=log or MemoryFetchLog(),
                     sleep=lambda s: None)


def v2_handler(pages, seen):
    """Data API v2 envelope: {"data": [...], "pagination": {"has_more", "next_cursor"}}, cursor param `cursor`."""
    def handler(req):
        cur = req.url.params.get("cursor")
        seen.append((cur, req.url.params.get("limit")))
        i = 0 if cur is None else int(cur[1:])
        nxt = f"c{i + 1}" if i + 1 < len(pages) else None
        return httpx.Response(200, json={"data": pages[i], "pagination": {"has_more": nxt is not None, "next_cursor": nxt}})
    return handler


def test_v2_cursor_pagination_walks_all_pages(cfg):
    pages, seen = [[{"id": 1}, {"id": 2}], [{"id": 3}], [{"id": 4}]], []
    c = _client(cfg, v2_handler(pages, seen))
    got = [it["id"] for p in c.paginate(cfg.endpoint("data", "trades"), {"user": "0xabc"}) for it in p.items]
    assert got == [1, 2, 3, 4]
    assert [s[0] for s in seen] == [None, "c1", "c2"]
    assert seen[0][1] == str(cfg.endpoint("data", "trades").page_size)
    st = [r["status"] for r in c.fetch_log.rows]
    assert st == ["page", "page", "page", "complete"]


def test_cursor_pagination_is_resumable_and_skips_when_complete(cfg):
    pages, seen = [[{"id": 1}], [{"id": 2}], [{"id": 3}]], []
    log = MemoryFetchLog()
    c = _client(cfg, v2_handler(pages, seen), log)
    ep = cfg.endpoint("data", "activity")
    first = [it["id"] for p in c.paginate(ep, {"user": "0xabc"}, max_pages=1) for it in p.items]
    assert first == [1]
    rest = [it["id"] for p in c.paginate(ep, {"user": "0xabc"}) for it in p.items]   # continues from stored cursor
    assert rest == [2, 3]
    assert [s[0] for s in seen] == [None, "c1", "c2"]
    again = list(c.paginate(ep, {"user": "0xabc"}))                                  # complete -> skipped
    assert again == [] and len(seen) == 3
    forced = [it["id"] for p in c.paginate(ep, {"user": "0xabc"}, force=True) for it in p.items]
    assert forced == [1, 2, 3]


def test_has_more_without_cursor_is_a_gap(cfg):
    c = _client(cfg, lambda r: httpx.Response(200, json={"data": [{"id": 1}], "pagination": {"has_more": True, "next_cursor": None}}))
    with pytest.raises(PaginationError, match="gap"):
        list(c.paginate(cfg.endpoint("data", "trades"), {}))
    assert c.fetch_log.rows[-1]["status"] == "error"


def test_cursor_that_does_not_advance_is_rejected(cfg):
    def h(req):
        return httpx.Response(200, json={"data": [{"id": 1}], "pagination": {"has_more": True, "next_cursor": "same"}})
    c = _client(cfg, h)
    with pytest.raises(PaginationError, match="advance"):
        list(c.paginate(cfg.endpoint("data", "trades"), {}))


def test_gamma_keyset_uses_after_cursor(cfg):
    seen = []

    def h(req):
        cur = req.url.params.get("after_cursor")
        seen.append(cur)
        if cur is None:
            return httpx.Response(200, json={"markets": [{"id": "m1"}], "next_cursor": "k1"})
        return httpx.Response(200, json={"markets": [{"id": "m2"}], "next_cursor": None})
    c = _client(cfg, h)
    got = [m["id"] for p in c.paginate(cfg.endpoint("gamma", "markets_keyset"), {"closed": False}) for m in p.items]
    assert got == ["m1", "m2"] and seen == [None, "k1"]


def test_offset_pagination_ends_on_short_page(cfg):
    data = [{"id": i} for i in range(5)]
    seen = []

    def h(req):
        off, lim = int(req.url.params["offset"]), int(req.url.params["limit"])
        seen.append(off)
        return httpx.Response(200, json=data[off:off + lim])
    c = _client(cfg, h)
    ep = cfg.endpoint("gamma", "series")
    got = [it["id"] for p in c.paginate(ep, {}, page_size=2) for it in p.items]
    assert got == [0, 1, 2, 3, 4] and seen == [0, 2, 4]
