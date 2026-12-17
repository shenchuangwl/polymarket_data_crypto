"""Gamma API collector: events / markets / series for the Crypto category (open AND closed/resolved).

Endpoints (verified in Polymarket/py-sdk, see config.yaml): /events/keyset, /markets/keyset (cursor param
`after_cursor`, response keys `events` / `markets` + `next_cursor`). Raw Gamma market fields used here
(`conditionId`, `outcomes`, `outcomePrices`, `clobTokenIds`, `negRisk`, `startDate`, `endDate`,
`closedTime`, `feeSchedule{rate,exponent,takerOnly,rebateRate}`) are the ones py-sdk's Market model parses.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Iterator

import pandas as pd

from pmresearch.collectors import first, json_list, naive_utc, to_float
from pmresearch.config import Config
from pmresearch.http import ApiClient
from pmresearch.log import get_logger, log_event

log = get_logger("gamma")


class CryptoClassifier:
    """Keyword/regex classifier for crypto markets, up/down markets and their cadence."""

    def __init__(self, cfg: Config):
        f = cfg.get("crypto_filter", {}) or {}
        self.assets = {a: [k.lower() for k in kws] for a, kws in (f.get("asset_keywords") or {}).items()}
        self.updown = [k.lower() for k in f.get("updown_keywords", [])]
        self.cadences = [(name, re.compile(spec["regex"], re.I), int(spec["minutes"]))
                         for name, spec in (f.get("cadence_patterns") or {}).items()]
        self.tag_slugs = set(f.get("gamma_tag_slugs", []))

    def classify(self, *texts: str, tags: list[str] | None = None) -> dict:
        text = " ".join(t for t in texts if t).lower()
        tokens = set(re.split(r"[^a-z0-9]+", text))
        asset = None
        for a, kws in self.assets.items():
            if any((" " in k and k in text) or k in tokens for k in kws):
                asset = a
                break
        is_updown = any(k in text for k in self.updown)
        cadence, minutes = None, None
        for name, rx, mins in self.cadences:
            if rx.search(text):
                cadence, minutes = name, mins
                break
        tagged = bool(tags and self.tag_slugs.intersection(t.lower() for t in tags))
        return {"is_crypto": bool(asset) or tagged, "crypto_asset": asset, "is_updown": is_updown,
                "cadence": cadence, "cadence_minutes": minutes}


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
    cls = clf.classify(m.get("question") or "", m.get("slug") or "", (event or {}).get("title") or "",
                       (event or {}).get("slug") or "", tags=tags)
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

    def _refresh_params(self, closed: bool, mode: str) -> tuple[dict, str | None]:
        """refresh: open markets are a daily snapshot (restart from the first page each UTC day); closed markets
        are fetched incrementally from the newest stored end_date minus an overlap via `end_date_min`
        (param confirmed in py-sdk list_events_spec / list_markets_spec; ISO string as _coerce_timestamp_filter)."""
        if mode != "refresh":
            return {}, None
        from pmresearch.collectors.data_api import snapshot_date
        if not closed:
            return {}, snapshot_date()
        if self.storage is None:
            return {}, snapshot_date()
        from pmresearch.storage import max_value
        top = max_value(self.storage, "markets", "end_date", "COALESCE(closed, FALSE) AND COALESCE(is_crypto, FALSE)")
        if top is None:
            return {}, None
        hours = float(self.cfg.get("incremental.markets_overlap_hours", 48))
        start = (pd.Timestamp(top) - pd.Timedelta(hours=hours)).tz_localize("UTC").to_pydatetime()
        return {"end_date_min": start.isoformat()}, snapshot_date()

    def collect_crypto_markets(self, closed_states: tuple = (False, True), max_pages: int | None = None,
                               via: str = "events", extra_params: dict | None = None,
                               force: bool = False, mode: str | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Collect crypto markets. via='events' uses tag_slug filters; via='markets' scans markets and
        classifies locally (slower, but does not depend on the tag value).
        mode: resume (default; continue unfinished listings, skip finished ones), refresh (see _refresh_params),
        force (refetch everything)."""
        mode = mode or ("force" if force else "resume")
        force = mode == "force"
        markets, tokens = [], []
        if via == "events":
            for tag in self.clf.tag_slugs or {None}:
                for closed in closed_states:
                    rp, snap = self._refresh_params(closed, mode)
                    params = {"tag_slug": tag, "closed": closed, **rp, **(extra_params or {})}
                    for ev, page in self.iter_events(params, max_pages=max_pages, force=force, snapshot=snap):
                        for m in ev.get("markets") or []:
                            row, toks = normalize_market(m, ev, self.clf, page.fetched_at_utc, page.archive_ref)
                            if tag:
                                row["is_crypto"] = True
                            markets.append(row)
                            tokens.extend(toks)
        else:
            for closed in closed_states:
                rp, snap = self._refresh_params(closed, mode)
                for m, page in self.iter_markets({"closed": closed, **rp, **(extra_params or {})}, max_pages, force,
                                                 snapshot=snap):
                    ev = (m.get("events") or [None])[0]
                    row, toks = normalize_market(m, ev, self.clf, page.fetched_at_utc, page.archive_ref)
                    if row["is_crypto"]:
                        markets.append(row)
                        tokens.extend(toks)
        mdf = pd.DataFrame(markets).drop_duplicates("condition_id", keep="last") if markets else pd.DataFrame()
        tdf = pd.DataFrame(tokens).drop_duplicates("token_id", keep="last") if tokens else pd.DataFrame()
        if self.storage is not None and not mdf.empty:
            mdf = mdf[mdf["condition_id"].notna()]
            self.storage.ingest("markets", mdf, "gamma", mode="replace")
            self.storage.ingest("tokens", tdf, "gamma", mode="replace")
        log_event(log, "crypto markets collected", markets=len(mdf), tokens=len(tdf), via=via,
                  at=datetime.now(timezone.utc).isoformat())
        return mdf, tdf
