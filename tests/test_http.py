# SYNTHETIC TEST FIXTURE — not real Polymarket data (all HTTP responses below are hand-made)
from __future__ import annotations

from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from pmresearch.http import ApiClient, HttpError, TokenBucket, parse_retry_after


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def test_token_bucket_blocks_until_refilled():
    clk = FakeClock()
    b = TokenBucket(refill_per_second=2.0, capacity=2, clock=clk, sleep=clk.sleep)
    assert b.acquire() == 0.0 and b.acquire() == 0.0
    waited = b.acquire()                       # bucket empty: needs 1 token at 2/s
    assert waited == pytest.approx(0.5)
    clk.t += 10                                # refill is capped at capacity
    b.acquire(); b.acquire()
    assert b.acquire() == pytest.approx(0.5)


def test_token_bucket_rejects_bad_args():
    with pytest.raises(ValueError):
        TokenBucket(0, 1)
    b = TokenBucket(1, 1)
    with pytest.raises(ValueError):
        b.acquire(2)


def test_parse_retry_after_seconds_and_http_date():
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("soon") is None
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    hdr = format_datetime(now + timedelta(seconds=30), usegmt=True)
    assert parse_retry_after(hdr, now=now.timestamp()) == pytest.approx(30, abs=1)
    assert parse_retry_after(format_datetime(now - timedelta(seconds=30), usegmt=True), now=now.timestamp()) == 0.0


def _client(cfg, handler, sleeps):
    # generous bucket so the only sleeps recorded are retry back-offs
    return ApiClient(cfg.with_overrides({"http.max_retries": 3, "http.jitter_fraction": 0.0,
                                         "rate_limits.default": {"capacity": 1000, "refill_per_second": 1000}}),
                     transport=httpx.MockTransport(handler), sleep=sleeps.append, rng=lambda: 0.5)


def test_retry_after_is_honored_on_429(cfg):
    calls, sleeps = [], []

    def handler(req):
        calls.append(req)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "3"}, json={"error": "slow down"})
        return httpx.Response(200, json={"ok": True})

    c = _client(cfg, handler, sleeps)
    res = c.request("GET", "https://example.test/x", rate_group="default")
    assert res.payload == {"ok": True} and res.attempts == 2
    assert 3.0 in sleeps


def test_backoff_without_retry_after_then_give_up(cfg):
    sleeps = []
    c = _client(cfg, lambda req: httpx.Response(503, text="down"), sleeps)
    with pytest.raises(HttpError) as ei:
        c.request("GET", "https://example.test/x")
    assert ei.value.status_code == 503
    assert sleeps == pytest.approx([0.5, 1.0, 2.0])   # base 0.5 * 2^attempt, no jitter; then give up


def test_retry_after_above_cap_raises_immediately(cfg):
    sleeps = []
    c = _client(cfg, lambda req: httpx.Response(429, headers={"Retry-After": "9999"}), sleeps)
    with pytest.raises(HttpError, match="exceeds max"):
        c.request("GET", "https://example.test/x")


def test_client_errors_are_not_retried(cfg):
    calls, sleeps = [], []

    def handler(req):
        calls.append(1)
        return httpx.Response(404, text="nope")

    c = _client(cfg, handler, sleeps)
    with pytest.raises(HttpError):
        c.request("GET", "https://example.test/x")
    assert len(calls) == 1


def test_only_read_methods_allowed(cfg):
    c = _client(cfg, lambda r: httpx.Response(200, json={}), [])
    for m in ("PUT", "DELETE", "PATCH"):
        with pytest.raises(ValueError):
            c.request(m, "https://example.test/x")


def test_probe_never_raises(cfg):
    def boom(req):
        raise httpx.ConnectError("refused", request=req)

    c = _client(cfg, boom, [])
    ok, code, err = c.probe("https://example.test/ok")
    assert ok is False and code is None and "ConnectError" in err
