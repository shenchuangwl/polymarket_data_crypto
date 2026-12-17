"""Gamma API collector: events / markets / series for the Crypto category (open AND closed/resolved).

Endpoints (verified in Polymarket/py-sdk, see config.yaml): /events/keyset, /markets/keyset (cursor param
`after_cursor`, response keys `events` / `markets` + `next_cursor`). Raw Gamma market fields used here
(`conditionId`, `outcomes`, `outcomePrices`, `clobTokenIds`, `negRisk`, `startDate`, `endDate`,
`closedTime`, `feeSchedule{rate,exponent,takerOnly,rebateRate}`) are the ones py-sdk's Market model parses.

Listings are bounded by an `end_date_min` / `end_date_max` window and split into slices (default one UTC day): the
keyset listing runs in ascending id order, so an unbounded listing with a page cap only ever reaches the oldest
events. Each page is stored as soon as it is read, so an interrupted run resumes without gaps.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Iterator

import pandas as pd

from pmresearch.collectors import first, json_list, naive_utc, to_float
from pmresearch.config import Config
from pmresearch.http import ApiClient
from pmresearch.log import get_logger, log_event
from pmresearch.progress import PROGRESS

log = get_logger("gamma")


class CryptoClassifier:
    """Keyword/regex classifier for crypto markets, up/down markets and their cadence.

    Cadence comes from the event's series recurrence when it maps to a known label
    (crypto_filter.series_recurrence); otherwise from the text patterns (crypto_filter.cadence_patterns, first match
    wins, a pattern may carry `label` to share a cadence with an earlier one)."""

    def __init__(self, cfg: Config):
        f = cfg.get("crypto_filter", {}) or {}
        self.assets = {a: [k.lower() for k in kws] for a, kws in (f.get("asset_keywords") or {}).items()}
        self.updown = [k.lower() for k in f.get("updown_keywords", [])]
        self.cadences = [(spec.get("label", name), re.compile(spec["regex"], re.I), int(spec["minutes"]))
                         for name, spec in (f.get("cadence_patterns") or {}).items()]
        self.tag_slugs = set(f.get("gamma_tag_slugs", []))
        self.recurrence = {str(k).strip().lower(): str(v) for k, v in (f.get("series_recurrence") or {}).items()}
        self.minutes = {str(k): int(v) for k, v in (f.get("cadence_minutes") or {}).items()}
        for label, _, mins in self.cadences:
            self.minutes.setdefault(label, mins)

    def classify(self, *texts: str, tags: list[str] | None = None, recurrence: str | None = None) -> dict:
        text = " ".join(t for t in texts if t).lower()
        tokens = set(re.split(r"[^a-z0-9]+", text))
        asset = None
        for a, kws in self.assets.items():
            if any((" " in k and k in text) or k in tokens for k in kws):
                asset = a
                break
        is_updown = any(k in text for k in self.updown)
        cadence, minutes, src = None, None, None
        label = self.recurrence.get(str(recurrence).strip().lower()) if recurrence else None
        if label is not None:
            cadence, minutes, src = label, self.minutes.get(label), "series"
        else:
            for name, rx, mins in self.cadences:
                if rx.search(text):
                    cadence, minutes, src = name, mins, "text"
                    break
        tagged = bool(tags and self.tag_slugs.intersection(t.lower() for t in tags))
        return {"is_crypto": bool(asset) or tagged, "crypto_asset": asset, "is_updown": is_updown,
                "cadence": cadence, "cadence_minutes": minutes, "cadence_source": src}


def _series(event: dict | None, market: dict) -> tuple[str | None, str | None]:
    """(series slug, recurrence) of the event's first series, if the payload carries one."""
    for holder in (event or {}, market):
        ser = holder.get("series")
        if isinstance(ser, list) and ser and isinstance(ser[0], dict):
            return ser[0].get("slug") or ser[0].get("ticker"), ser[0].get("recurrence")
        if isinstance(ser, dict):
            return ser.get("slug") or ser.get("ticker"), ser.get("recurrence")
    return first(event or {}, "seriesSlug") or first(market, "seriesSlug"), None


def _winning_index(outcome_prices: list, closed: bool) -> int | None:
    if not closed or not outcome_prices:
        return None
    vals = [to_float(p) for p in outcome_prices]
    if any(v is None for v in vals):
        return None
    hi = max(vals)
    if hi >= 0.99 and sum(1 for v in vals if v <= 0.01) == len(vals) - 1:
        return vals.index(hi)
    return None


def normalize_market(m: dict, event: dict | None, clf: CryptoClassifier, fetched_at: datetime,
                     raw_ref: str | None) -> tuple[dict, list[dict]]:
    outcomes = json_list(m.get("outcomes"))
    prices = json_list(m.get("outcomePrices"))
    token_ids = [str(t) for t in json_list(m.get("clobTokenIds"))]
    tags = [t.get("slug") or t.get("label") for t in (m.get("tags") or (event or {}).get("tags") or [])
            if isinstance(t, dict)]
    fee = m.get("feeSchedule") or {}
    closed = bool(m.get("closed"))
    series_slug, recurrence = _series(event, m)
    cls = clf.classify(m.get("question") or "", m.get("slug") or "", (event or {}).get("title") or "",
                       (event or {}).get("slug") or "", tags=tags, recurrence=recurrence)
    win = _winning_index(prices, closed)
    cid = first(m, "conditionId", "condition_id")
    row = {
        "condition_id": cid,
        "market_id": str(m.get("id")) if m.get("id") is not None else None,
        "slug": m.get("slug"),
        "question": m.get("question"),
        "event_id": str((event or {}).get("id")) if event and event.get("id") is not None else None,
        "event_slug": (event or {}).get("slug"),
        "tags": json.dumps(tags),
        "outcomes": json.dumps(outcomes),
        "token_ids": json.dumps(token_ids),
        "outcome_prices": json.dumps(prices),
        "neg_risk": bool(m.get("negRisk")) if m.get("negRisk") is not None else None,
        # event `startTime` (py-sdk models/gamma/event.py) is preferred for timed rounds; else market startDate
        "start_date": naive_utc(first(event or {}, "startTime") or m.get("startDate")),
        "end_date": naive_utc(m.get("endDate")),
        "closed_time": naive_utc(m.get("closedTime")),
        "closed": closed,
        "active": bool(m.get("active")) if m.get("active") is not None else None,
        "volume": to_float(first(m, "volumeNum", "volume")),
        "liquidity": to_float(first(m, "liquidityNum", "liquidity")),
        "fees_enabled": m.get("feesEnabled"),
        "fee_rate": to_float(fee.get("rate")),
        "fee_exponent": to_float(fee.get("exponent")),
        "fee_taker_only": fee.get("takerOnly"),
        "fee_rebate_rate": to_float(fee.get("rebateRate")),
        "resolution_status": first(m, "resolutionStatus", "umaResolutionStatus"),
        "winning_outcome_index": win,
        "series_slug": series_slug,
        "series_recurrence": recurrence,
        **cls,
        "source": "gamma",
        "fetched_at_utc": fetched_at.replace(tzinfo=None),
        "raw_ref": raw_ref,
    }
    toks = [{"token_id": tid, "condition_id": cid, "outcome": outcomes[i] if i < len(outcomes) else None,
             "outcome_index": i, "is_winner": None if win is None else (i == win), "source": "gamma",
             "fetched_at_utc": fetched_at.replace(tzinfo=None)} for i, tid in enumerate(token_ids)]
    return row, toks


class GammaCollector:
    def __init__(self, cfg: Config, client: ApiClient, storage=None):
        self.cfg, self.client, self.storage = cfg, client, storage
        self.clf = CryptoClassifier(cfg)

    def iter_events(self, params: dict, max_pages: int | None = None, force: bool = False,
                    snapshot: str | None = None) -> Iterator[tuple[dict, object]]:
        ep = self.cfg.endpoint("gamma", "events_keyset")
        for page in self.client.paginate(ep, params, max_pages=max_pages, force=force, snapshot=snapshot):
            for ev in page.items:
                yield ev, page

    def iter_markets(self, params: dict, max_pages: int | None = None, force: bool = False,
                     snapshot: str | None = None) -> Iterator[tuple[dict, object]]:
        ep = self.cfg.endpoint("gamma", "markets_keyset")
        for page in self.client.paginate(ep, params, max_pages=max_pages, force=force, snapshot=snapshot):
            for m in page.items:
                yield m, page

    def _now(self, now: datetime | None = None) -> datetime:
        return (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    def closed_watermark(self, now: datetime | None = None):
        """Newest end_date among stored closed crypto markets that have already ended. Markets closed early with
        end dates far in the future are ignored, so they cannot push the watermark past today."""
        if self.storage is None:
            return None
        from pmresearch.storage import max_value
        now_naive = self._now(now).replace(tzinfo=None)
        return max_value(self.storage, "markets", "end_date",
                         "COALESCE(closed, FALSE) AND COALESCE(is_crypto, FALSE) AND end_date <= ?", [now_naive])

    def _refresh_params(self, closed: bool, mode: str, now: datetime | None = None) -> tuple[dict, str | None]:
        """Unbounded listings only (--unbounded). refresh: open markets are a daily snapshot; closed markets are
        fetched from the closed watermark minus an overlap via `end_date_min` (param confirmed in py-sdk
        list_events_spec / list_markets_spec; ISO string as _coerce_timestamp_filter)."""
        if mode != "refresh":
            return {}, None
        from pmresearch.collectors.data_api import snapshot_date
        if not closed or self.storage is None:
            return {}, snapshot_date(now)
        top = self.closed_watermark(now)
        if top is None:
            return {}, None
        hours = float(self.cfg.get("incremental.markets_overlap_hours", 48))
        start = (pd.Timestamp(top) - pd.Timedelta(hours=hours)).tz_localize("UTC").to_pydatetime()
        return {"end_date_min": start.isoformat()}, snapshot_date(now)

    def default_window(self, closed: bool, mode: str, now: datetime | None = None) -> tuple[datetime, datetime]:
        """end_date window used when none is given.
        closed: refresh -> [closed watermark - overlap, now] (backfill window when nothing is stored yet);
                otherwise [start of the UTC day `markets.closed_backfill_days` ago, now].
        open:   [now - markets.open_lookback_hours, now + markets.open_horizon_hours]."""
        now = self._now(now)
        if not closed:
            lb = float(self.cfg.get("markets.open_lookback_hours", 24))
            hz = float(self.cfg.get("markets.open_horizon_hours", 48))
            return now - timedelta(hours=lb), now + timedelta(hours=hz)
        days = float(self.cfg.get("markets.closed_backfill_days", 30))
        start = (now - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
        if mode == "refresh":
            top = self.closed_watermark(now)
            if top is not None:
                hours = float(self.cfg.get("incremental.markets_overlap_hours", 48))
                start = pd.Timestamp(top).tz_localize("UTC").to_pydatetime() - timedelta(hours=hours)
        return start, now

    def window_jobs(self, closed: bool, mode: str, end_date_min: datetime | None = None,
                    end_date_max: datetime | None = None, slice_hours: float | None = None,
                    now: datetime | None = None) -> list[tuple[dict, str | None]]:
        """(params, snapshot id) per slice of the end_date window. A slice that ends more than
        incremental.markets_overlap_hours ago is stable: once complete it is skipped on later runs. Newer slices
        (and every open-market slice) carry the current UTC hour as snapshot id, so they are re-read at most once
        an hour (markets keep closing and resolving after their end date)."""
        now = self._now(now)
        lo, hi = self.default_window(closed, mode, now)
        hours = float(slice_hours or self.cfg.get("markets.slice_hours", 24))
        # snap to the slice grid / whole hours so that repeated runs ask with the same params (resume, skip)
        lo = _floor(end_date_min or lo, int(hours * 3600) if closed else 3600)
        hi = _ceil(end_date_max or hi, 3600)
        if hi <= lo:
            return []
        settle = now - timedelta(hours=float(self.cfg.get("incremental.markets_overlap_hours", 48)))
        hour_id = now.strftime("%Y-%m-%dT%H")
        jobs = []
        for s, e in end_date_slices(lo, hi, hours):
            snap = None if (closed and e <= settle and mode != "force") else hour_id
            jobs.append(({"end_date_min": s.isoformat(), "end_date_max": e.isoformat()}, snap))
        return jobs

    def collect_crypto_markets(self, closed_states: tuple = (False, True), max_pages: int | None = None,
                               via: str = "events", extra_params: dict | None = None,
                               force: bool = False, mode: str | None = None,
                               end_date_min: datetime | None = None, end_date_max: datetime | None = None,
                               slice_hours: float | None = None, unbounded: bool = False,
                               now: datetime | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Collect crypto markets. via='events' uses tag_slug filters; via='markets' scans markets and
        classifies locally (slower, but does not depend on the tag value).
        mode: resume (default; continue unfinished listings, skip finished ones), refresh (closed markets continue
        from the closed watermark), force (refetch everything).
        Windowed by end date (see window_jobs); max_pages applies to each slice. unbounded=True lists without a
        window (ascending id order: with a page cap this only reaches the oldest events)."""
        mode = mode or ("force" if force else "resume")
        force = mode == "force"
        markets, tokens = [], []
        stats = {"slices": 0, "pages": 0}

        def jobs_for(closed: bool) -> list[tuple[dict, str | None]]:
            if unbounded:
                return [self._refresh_params(closed, mode, now)]
            return self.window_jobs(closed, mode, end_date_min, end_date_max, slice_hours, now)

        def store(rows: list[dict], toks: list[dict]) -> None:
            markets.extend(rows)
            tokens.extend(toks)
            self._store(rows, toks)

        if via == "events":
            for tag in self.clf.tag_slugs or {None}:
                for closed in closed_states:
                    for rp, snap in PROGRESS.iterate(jobs_for(closed), f"listing {'closed' if closed else 'open'} slices",
                                                     detail=lambda j: str(j[0].get("end_date_min", ""))[:10]):
                        stats["slices"] += 1
                        params = {"tag_slug": tag, "closed": closed, **rp, **(extra_params or {})}
                        for page in self.client.paginate(self.cfg.endpoint("gamma", "events_keyset"), params,
                                                         max_pages=max_pages, force=force, snapshot=snap):
                            stats["pages"] += 1
                            rows, toks = [], []
                            for ev in page.items:
                                for m in ev.get("markets") or []:
                                    row, tk = normalize_market(m, ev, self.clf, page.fetched_at_utc,
                                                               page.archive_ref)
                                    if tag:
                                        row["is_crypto"] = True
                                    rows.append(row)
                                    toks.extend(tk)
                            store(rows, toks)
        else:
            for closed in closed_states:
                for rp, snap in PROGRESS.iterate(jobs_for(closed), f"listing {'closed' if closed else 'open'} slices",
                                                 detail=lambda j: str(j[0].get("end_date_min", ""))[:10]):
                    stats["slices"] += 1
                    params = {"closed": closed, **rp, **(extra_params or {})}
                    for page in self.client.paginate(self.cfg.endpoint("gamma", "markets_keyset"), params,
                                                     max_pages=max_pages, force=force, snapshot=snap):
                        stats["pages"] += 1
                        rows, toks = [], []
                        for m in page.items:
                            ev = (m.get("events") or [None])[0]
                            row, tk = normalize_market(m, ev, self.clf, page.fetched_at_utc, page.archive_ref)
                            if row["is_crypto"]:
                                rows.append(row)
                                toks.extend(tk)
                        store(rows, toks)
        mdf = pd.DataFrame(markets).drop_duplicates("condition_id", keep="last") if markets else pd.DataFrame()
        tdf = pd.DataFrame(tokens).drop_duplicates("token_id", keep="last") if tokens else pd.DataFrame()
        if not mdf.empty:
            mdf = mdf[mdf["condition_id"].notna()]
        log_event(log, "crypto markets collected", markets=len(mdf), tokens=len(tdf), via=via, **stats,
                  at=datetime.now(timezone.utc).isoformat())
        return mdf, tdf

    def collect_by_conditions(self, condition_ids, force: bool = False,
                              batch: int | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Markets by condition id, any category: e.g. every market a wallet traded, so the PnL ledger knows how they
        resolved (the windowed Crypto listing only holds recent markets). Each market keeps its own classification
        (is_crypto may be False), so Crypto-only consumers are unaffected.

        Up to `batch` ids per request (markets.condition_batch, default 50), sent as a repeated `condition_ids` key
        (a comma-joined list matches nothing; 100 ids per request were all returned, checked 2026-12-17). The keyset
        listing returns open markets only unless closed=true is sent, so closed markets are asked for first and open
        ones only for the ids still not found. Requests are logged per (batch, closed), so a rerun of the same ids
        skips what is done unless force=True."""
        from pmresearch.http import Repeated
        ep = self.cfg.endpoint("gamma", "markets_keyset")
        batch = int(batch or self.cfg.get("markets.condition_batch", 50) or 50)
        ids = list(dict.fromkeys(str(c) for c in condition_ids if c))
        markets, tokens, found = [], [], set()
        for closed in (True, False):
            todo = [c for c in ids if c not in found]
            starts = range(0, len(todo), batch)
            for i in PROGRESS.iterate(starts, f"market lookups ({'closed' if closed else 'open'}, {len(todo):,} ids)"):
                params = {"condition_ids": Repeated(todo[i:i + batch]), "closed": closed}
                for page in self.client.paginate(ep, params, force=force):
                    rows, toks = [], []
                    for m in page.items:
                        ev = (m.get("events") or [None])[0]
                        row, tk = normalize_market(m, ev, self.clf, page.fetched_at_utc, page.archive_ref)
                        rows.append(row)
                        toks.extend(tk)
                        found.add(row["condition_id"])
                    self._store(rows, toks)
                    markets.extend(rows)
                    tokens.extend(toks)
        mdf = pd.DataFrame(markets).drop_duplicates("condition_id", keep="last") if markets else pd.DataFrame()
        tdf = pd.DataFrame(tokens).drop_duplicates("token_id", keep="last") if tokens else pd.DataFrame()
        log_event(log, "markets by condition collected", requested=len(ids), markets=len(mdf), tokens=len(tdf))
        return mdf, tdf

    def _store(self, rows: list[dict], toks: list[dict]) -> None:
        if self.storage is None or not rows:
            return
        mdf = pd.DataFrame(rows).drop_duplicates("condition_id", keep="last")
        mdf = mdf[mdf["condition_id"].notna()]
        if mdf.empty:
            return
        self.storage.ingest("markets", mdf, "gamma", mode="replace")
        if toks:
            self.storage.ingest("tokens", pd.DataFrame(toks).drop_duplicates("token_id", keep="last"), "gamma",
                                mode="replace")


_REL = re.compile(r"^(?:now)?([+-])(\d+(?:\.\d+)?)([mhdw])$")


def parse_bound(value: str | None, now: datetime | None = None) -> datetime | None:
    """CLI window bound -> aware UTC datetime. Accepts '', None, 'now', offsets like now-7d / now+48h / now-30m
    (also -7d / +48h; on the command line write those as --end-date-min=-7d), or an ISO date / datetime (a value
    without zone is taken as UTC)."""
    if value is None or str(value).strip() == "":
        return None
    v = str(value).strip().lower()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if v == "now":
        return now
    m = _REL.match(v)
    if m:
        unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[m.group(3)]
        delta = timedelta(**{unit: float(m.group(2))})
        return now + delta if m.group(1) == "+" else now - delta
    try:
        ts = pd.Timestamp(str(value).strip())
    except (ValueError, TypeError) as exc:
        raise ValueError(f"not a date, 'now' or an offset like now-7d / now+48h: {value!r}") from exc
    if pd.isna(ts):
        raise ValueError(f"not a date: {value!r}")
    ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return ts.to_pydatetime()


def _floor(dt: datetime, step: int) -> datetime:
    step = max(60, int(step))
    return datetime.fromtimestamp(int(dt.timestamp()) // step * step, tz=timezone.utc)


def _ceil(dt: datetime, step: int) -> datetime:
    step = max(60, int(step))
    t = int(dt.timestamp())
    return datetime.fromtimestamp(-(-t // step) * step, tz=timezone.utc) if t % step else dt.astimezone(timezone.utc)


def end_date_slices(lo: datetime, hi: datetime, hours: float) -> list[tuple[datetime, datetime]]:
    """Split [lo, hi] at multiples of `hours` counted from the Unix epoch (24 -> UTC midnights)."""
    step = max(60, int(float(hours) * 3600))
    out, s = [], lo
    while s < hi:
        nxt = datetime.fromtimestamp((int(s.timestamp()) // step + 1) * step, tz=timezone.utc)
        e = min(hi, nxt)
        out.append((s, e))
        s = e
    return out
