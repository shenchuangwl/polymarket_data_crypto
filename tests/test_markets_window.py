# SYNTHETIC TEST FIXTURE — not real Polymarket data (fake Gamma responses)
"""Gamma market listings windowed by end date: window bounds, slices, resume/skip, closed watermark, series
cadence, and the --from-markets selection. No test touches the network (httpx.MockTransport)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pandas as pd
import pytest

from pmresearch.cli import main
from pmresearch.collectors.gamma import (CryptoClassifier, GammaCollector, end_date_slices, normalize_market,
                                         parse_bound)
from pmresearch.collectors.price_history import recent_crypto_markets, recent_market_tokens
from pmresearch.http import ApiClient, MemoryFetchLog
from pmresearch.storage import Storage

NOW = datetime(2026, 12, 17, 3, 22, tzinfo=timezone.utc)


def _client(cfg, handler, flog=None):
    return ApiClient(cfg, transport=httpx.MockTransport(handler), fetch_log=flog or MemoryFetchLog(),
                     sleep=lambda s: None)


def _event(i: int, end: str, closed: bool, title: str = "Bitcoin Up or Down", recurrence: str | None = "5m",
           slug: str | None = None) -> dict:
    ev = {"id": str(1_570_000 + i), "slug": slug or f"btc-updown-5m-{i}", "title": title,
          "startTime": end, "markets": [{
              "id": str(9_000_000 + i), "conditionId": f"0xc{i}", "slug": slug or f"btc-updown-5m-{i}",
              "question": title, "outcomes": '["Up", "Down"]',
              "outcomePrices": '["1", "0"]' if closed else '["0.5", "0.5"]',
              "clobTokenIds": f'["{i}1", "{i}2"]', "endDate": end, "closed": closed, "active": not closed}]}
    if recurrence:
        ev["series"] = [{"slug": "btc-up-or-down-5m", "recurrence": recurrence}]
    return ev


def test_parse_bound_and_slices():
    assert parse_bound("-7d", NOW) == datetime(2026, 12, 10, 3, 22, tzinfo=timezone.utc)
    assert parse_bound("+48h", NOW) == datetime(2026, 12, 19, 3, 22, tzinfo=timezone.utc)
    assert parse_bound("now-7d", NOW) == parse_bound("-7d", NOW) and parse_bound("NOW+48h", NOW) == parse_bound("+48h", NOW)
    assert parse_bound("now", NOW) == NOW and parse_bound(None) is None and parse_bound("") is None
    assert parse_bound("2026-12-16", NOW) == datetime(2026, 12, 16, tzinfo=timezone.utc)
    assert parse_bound("2026-12-16T05:00:00Z", NOW) == datetime(2026, 12, 16, 5, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_bound("last tuesday", NOW)
    sl = end_date_slices(datetime(2026, 12, 15, 6, tzinfo=timezone.utc), NOW, 24)
    assert [s.isoformat() for s, _ in sl] == ["2026-12-15T06:00:00+00:00", "2026-12-16T00:00:00+00:00",
                                              "2026-12-17T00:00:00+00:00"]
    assert sl[-1][1] == NOW


def test_window_jobs_closed_and_open(cfg):
    g = GammaCollector(cfg, _client(cfg, lambda r: httpx.Response(500)), None)
    jobs = g.window_jobs(True, "resume", now=NOW)
    days = cfg.get("markets.closed_backfill_days")
    assert len(jobs) == days + 1                                    # N past UTC days + today so far
    first, last = jobs[0], jobs[-1]
    assert first[0]["end_date_min"] == "2026-11-17T00:00:00+00:00" and first[1] is None   # stable -> resumable
    assert last[0]["end_date_max"] == "2026-12-17T04:00:00+00:00" and last[1] == "2026-12-17T03"
    assert jobs[-3][1] == "2026-12-17T03"           # slices within the overlap are re-read (markets keep closing)
    op = g.window_jobs(False, "resume", now=NOW)
    assert op[0][0]["end_date_min"] == "2026-12-16T03:00:00+00:00"
    assert op[-1][0]["end_date_max"] == "2026-12-19T04:00:00+00:00"
    assert all(snap == "2026-12-17T03" for _, snap in op)
    lo, hi = parse_bound("-2d", NOW), parse_bound("2026-12-16", NOW)
    jobs = g.window_jobs(True, "resume", lo, hi, now=NOW)
    assert [j[0]["end_date_min"][:10] for j in jobs] == ["2026-12-15"]
    assert g.window_jobs(True, "resume", hi, lo, now=NOW) == []


def test_closed_watermark_ignores_future_end_dates(cfg):
    st = Storage(cfg)
    st.insert("markets", pd.DataFrame([
        {"condition_id": "c1", "closed": True, "is_crypto": True, "end_date": pd.Timestamp("2026-12-10 00:00")},
        {"condition_id": "c2", "closed": True, "is_crypto": True, "end_date": pd.Timestamp("2028-12-31 00:00")},
        {"condition_id": "c3", "closed": False, "is_crypto": True, "end_date": pd.Timestamp("2026-12-16 00:00")}]))
    g = GammaCollector(cfg, _client(cfg, lambda r: httpx.Response(500)), st)
    assert pd.Timestamp(g.closed_watermark(NOW)) == pd.Timestamp("2026-12-10 00:00")
    jobs = g.window_jobs(True, "refresh", now=NOW)
    assert jobs[0][0]["end_date_min"] == "2026-12-08T00:00:00+00:00"        # watermark - 48h overlap
    params, _ = g._refresh_params(True, "refresh", NOW)
    assert params["end_date_min"].startswith("2026-12-08T00:00:00")
    st.close()


def test_windowed_listing_stores_pages_and_skips_finished_days(cfg):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        q = {k: v[0] for k, v in parse_qs(urlparse(str(req.url)).query).items()}
        seen.append(q)
        lo = q["end_date_min"][:10]
        closed = q["closed"].lower() == "true"
        evs = [_event(int(lo.replace("-", "")[-4:]) * 10 + k, f"{lo}T12:0{k}:00Z", closed) for k in range(2)]
        if q.get("after_cursor"):
            return httpx.Response(200, json={"events": evs[1:], "next_cursor": None})
        return httpx.Response(200, json={"events": evs[:1], "next_cursor": "p2"})

    st = Storage(cfg)
    flog = MemoryFetchLog()
    g = GammaCollector(cfg, _client(cfg, handler, flog), st)
    lo = parse_bound("2026-12-14", NOW)
    mdf, tdf = g.collect_crypto_markets((True,), end_date_min=lo, now=NOW)
    assert all(q["limit"] == "100" and q["tag_slug"] == "crypto" and "end_date_max" in q for q in seen)
    assert {q["end_date_min"][:10] for q in seen} == {"2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17"}
    assert len(seen) == 8 and len(mdf) == 8 and len(tdf) == 16
    assert st.count("markets") == 8 and st.count("tokens") == 16
    m = st.df("SELECT cadence, cadence_source, series_recurrence FROM markets").drop_duplicates()
    assert m.to_dict("records") == [{"cadence": "5m", "cadence_source": "series", "series_recurrence": "5m"}]
    seen.clear()
    g.collect_crypto_markets((True,), end_date_min=lo, now=NOW)        # same hour: nothing new to read
    assert seen == []
    seen.clear()
    later = datetime(2026, 12, 17, 5, 1, tzinfo=timezone.utc)
    g.collect_crypto_markets((True,), end_date_min=lo, now=later)
    # 12-14 ended more than 48h before `later`: finished and skipped; the newer days are read again
    assert sorted({q["end_date_min"][:10] for q in seen}) == ["2026-12-15", "2026-12-16", "2026-12-17"]
    st.close()


def test_series_recurrence_wins_and_hourly_text_fallback(cfg):
    clf = CryptoClassifier(cfg)
    t = datetime(2026, 12, 17, tzinfo=timezone.utc)
    ev = _event(1, "2026-12-17T01:00:00Z", True, title="Bitcoin above 46,400 on December 16, 8PM ET?",
                recurrence="hourly", slug="bitcoin-above-on-december-16-8pm-et")
    row, _ = normalize_market(ev["markets"][0], ev, clf, t, None)
    assert (row["cadence"], row["cadence_minutes"], row["cadence_source"]) == ("1h", 60, "series")
    assert row["series_slug"] == "btc-up-or-down-5m" and not row["is_updown"]
    ev = _event(2, "2026-12-17T01:00:00Z", True, title="Bitcoin above 46,400 on December 16, 8PM ET?",
                recurrence=None, slug="bitcoin-above-on-december-16-8pm-et")
    row, _ = normalize_market(ev["markets"][0], ev, clf, t, None)
    assert (row["cadence"], row["cadence_source"]) == ("1h", "text")          # was labelled daily before 0.2.0
    ev = _event(3, "2026-12-17T01:00:00Z", True, title="Bitcoin Up or Down on December 16?",
                recurrence="fortnightly", slug="bitcoin-up-or-down-on-december-16")
    row, _ = normalize_market(ev["markets"][0], ev, clf, t, None)
    assert (row["cadence"], row["cadence_source"], row["series_recurrence"]) == ("daily", "text", "fortnightly")


def test_from_markets_keeps_recent_updown_only(cfg):
    st = Storage(cfg)
    now = pd.Timestamp("2026-12-17 03:00")
    st.insert("markets", pd.DataFrame([
        {"condition_id": "live", "is_crypto": True, "is_updown": True, "start_date": now - pd.Timedelta(minutes=2),
         "end_date": now + pd.Timedelta(minutes=3), "token_ids": '["a", "b"]'},
        {"condition_id": "ended", "is_crypto": True, "is_updown": True, "start_date": now - pd.Timedelta(hours=2),
         "end_date": now - pd.Timedelta(hours=1), "token_ids": '["c", "d"]'},
        {"condition_id": "long", "is_crypto": True, "is_updown": False, "start_date": now - pd.Timedelta(days=9),
         "end_date": pd.Timestamp("2028-12-31"), "token_ids": '["e", "f"]'},
        {"condition_id": "target", "is_crypto": True, "is_updown": False, "start_date": now - pd.Timedelta(hours=1),
         "end_date": now + pd.Timedelta(hours=1), "token_ids": '["g", "h"]'},
        {"condition_id": "stale", "is_crypto": True, "is_updown": True, "start_date": pd.Timestamp("2025-01-01"),
         "end_date": pd.Timestamp("2025-02-01"), "token_ids": '["i", "j"]'},
        {"condition_id": "future", "is_crypto": True, "is_updown": True, "start_date": now + pd.Timedelta(hours=5),
         "end_date": now + pd.Timedelta(hours=5, minutes=5), "token_ids": '["k", "l"]'}]))
    assert list(recent_crypto_markets(st, 10, now)["condition_id"]) == ["live", "ended"]
    assert recent_market_tokens(st, 1, now) == ["a", "b"]
    assert list(recent_crypto_markets(st, 10, now, updown_only=False)["condition_id"]) == ["target", "live", "ended"]
    st.close()


def test_markets_cli_rejects_bad_window(cfg, tmp_path, capsys):
    import yaml
    d = json.loads(json.dumps(cfg.data, default=str))
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(d), encoding="utf-8")
    assert main(["--config", str(p), "markets", "--end-date-min", "yesterday-ish"]) == 2
    assert main(["--config", str(p), "markets", "--end-date-min", "2026-12-16", "--end-date-max", "2026-12-15"]) == 2
    out = capsys.readouterr().out
    assert "bad --end-date-min" in out and "must be later" in out


def test_markets_by_condition_one_request_each_any_category(cfg):
    """A wallet's traded markets are fetched by condition id, whatever their category, so PnL knows outcomes.
    Gamma ignores comma-joined condition_ids (live check 2026-12-17): ids go as a repeated key, in batches."""
    book = {"0xa": {"conditionId": "0xa", "question": "Will X win the 2027 election?", "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0", "1"]', "clobTokenIds": '["a1", "a2"]', "closed": True,
                    "endDate": "2026-11-01T00:00:00Z"},
            "0xb": {"conditionId": "0xb", "question": "Bitcoin Up or Down - December 1, 5PM ET",
                    "slug": "btc-updown-1h-1", "outcomes": '["Up", "Down"]', "outcomePrices": '["1", "0"]',
                    "clobTokenIds": '["b1", "b2"]', "closed": True, "endDate": "2026-12-01T22:00:00Z"}}
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        assert urlparse(str(req.url)).path == "/markets/keyset"
        q = parse_qs(urlparse(str(req.url)).query)
        ids, closed = q.get("condition_ids", []), q.get("closed", ["false"])[0] == "true"
        calls.append((ids, closed))
        # like the live API: a comma-joined value matches nothing, and closed markets only come with closed=true
        assert all("," not in i for i in ids)                 # repeated key, never comma-joined
        found = [book[i] for i in ids if i in book and book[i]["closed"] == closed]
        return httpx.Response(200, json={"markets": found})

    flog = MemoryFetchLog()
    g = GammaCollector(cfg, _client(cfg, handler, flog), None)
    mdf, tdf = g.collect_by_conditions(["0xa", "0xb", "0xa", "0xmissing"], batch=2)
    # batches of ids, de-duplicated; closed first, then open only for what is still missing
    assert calls == [(["0xa", "0xb"], True), (["0xmissing"], True), (["0xmissing"], False)]
    m = mdf.set_index("condition_id")
    assert not m.loc["0xa", "is_crypto"] and m.loc["0xb", "is_crypto"] and m.loc["0xb", "cadence"] == "1h"
    assert set(m.index) == {"0xa", "0xb"}
    winners = tdf.set_index("token_id")["is_winner"]
    assert winners["a2"] and not winners["a1"] and winners["b1"]
    # a rerun (the CLI passes only ids not stored yet) skips requests already logged as complete
    GammaCollector(cfg, _client(cfg, handler, flog), None).collect_by_conditions(["0xmissing"], batch=2)
    assert len(calls) == 3
