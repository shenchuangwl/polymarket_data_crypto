"""Data API collector (v2 default, v1 legacy switch via config apis.data.api_version).

v2 facts confirmed in Polymarket/py-sdk (see docs/api_surface_verification.md):
- envelope {"data": [...], "pagination": {"has_more", "next_cursor"}}, cursor sent back as `cursor`, size `limit`
- snake_case fields: proxy_wallet, token_id, condition_id, outcome_index, transaction_hash, usdc_size ...
- activity types: TRADE SPLIT MERGE REDEEM REWARD CONVERSION MIGRATION DEPOSIT WITHDRAWAL YIELD MAKER_REBATE
  TAKER_REBATE REFERRAL_REWARD TIP DIRECTIONAL_SPLIT/MERGE THRESHOLD_COMPOSE/DECOMPOSE
- positions status filter: OPEN REDEEMABLE REDEEMABLE_LOST MERGEABLE CLOSED
v1 field aliases (camelCase) and v1 params are NOT verified; they are fallbacks only.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import pandas as pd

from pmresearch.collectors import first, naive_utc, to_float, to_int, uid
from pmresearch.config import Config
from pmresearch.http import ApiClient
from pmresearch.log import get_logger, log_event

log = get_logger("data_api")

UNKNOWN_OUTCOME_INDEX = 999  # sentinel observed in official v2 sample fixture (py-sdk tests/fixtures/data_v2/trades.json)


def _oi(v: Any) -> int | None:
    i = to_int(v)
    return None if i is None or i >= UNKNOWN_OUTCOME_INDEX or i < 0 else i


def _unix(ts: Any) -> int | None:
    """Epoch seconds from seconds or milliseconds input."""
    v = to_int(ts)
    if v is None:
        t = naive_utc(ts)
        return None if t is None else int(t.timestamp())
    return v // 1000 if v > 10**11 else v


def _fetched(page) -> datetime:
    return page.fetched_at_utc.replace(tzinfo=None)


def keep_repeats(rows: list[dict], key: str) -> list[dict]:
    """Identical items in one API response are separate fills (seen 2026-12-17: three identical 877-share fills in
    one response, all needed to cover a later merge), but they share every field and so the row key. The first
    keeps its key (rows already stored stay valid); each repeat gets the key plus an occurrence number. Repeats
    split across two pages are not told apart (rare: the API pages newest-first)."""
    seen: dict[str, int] = {}
    for r in rows:
        k = r[key]
        n = seen.get(k, 0)
        seen[k] = n + 1
        if n:
            r[key] = uid(k, n)
    return rows


def normalize_trade(t: dict, source: str, page=None) -> dict:
    wallet = (first(t, "proxy_wallet", "proxyWallet") or "").lower()
    size, price = to_float(t.get("size")), to_float(t.get("price"))
    ts = first(t, "timestamp")
    tx = first(t, "transaction_hash", "transactionHash")
    token = str(first(t, "token_id", "asset", default="") or "")
    side = (t.get("side") or "").upper()
    return {
        "trade_uid": uid(source, wallet, tx, token, side, size, price, ts),
        "wallet": wallet, "side": side, "token_id": token,
        "condition_id": first(t, "condition_id", "conditionId"),
        "outcome": t.get("outcome"), "outcome_index": _oi(first(t, "outcome_index", "outcomeIndex")),
        "size": size, "price": price,
        "usdc_value": (size or 0.0) * (price or 0.0) if size is not None and price is not None else None,
        "fee_usdc": to_float(first(t, "fee_usdc", "fee")),
        "role": t.get("_role", "unknown"),
        "ts": naive_utc(ts), "ts_unix": _unix(ts),
        "title": t.get("title"), "slug": t.get("slug"), "event_slug": first(t, "event_slug", "eventSlug"),
        "tx_hash": tx, "source": source,
        "fetched_at_utc": _fetched(page) if page else None, "raw_ref": getattr(page, "archive_ref", None),
    }


def activity_uid(source, wallet, typ, tx, token, side, size, usdc, ts, condition_id) -> str:
    """Row key of an activity item. Rows without a token (MERGE, SPLIT, REDEEM, ...) also key on the condition: one
    batched transaction can merge or redeem equal amounts in several markets (seen 2026-12-17: 114 MERGE rows, $52k,
    had been dropped as duplicates). Rows with a token keep the original key."""
    parts = [source, wallet, typ, tx, token, side, size, usdc, ts]
    return uid(*parts) if token else uid(*parts, condition_id)


def normalize_activity(a: dict, source: str, page=None) -> dict:
    wallet = (first(a, "proxy_wallet", "proxyWallet") or "").lower()
    ts = first(a, "timestamp")
    tx = first(a, "transaction_hash", "transactionHash")
    typ = (a.get("type") or "").upper()
    token = str(first(a, "token_id", "asset", default="") or "")
    size, usdc = to_float(a.get("size")), to_float(first(a, "usdc_size", "usdcSize"))
    return {
        "activity_uid": activity_uid(source, wallet, typ, tx, token, a.get("side"), size, usdc, ts,
                                     first(a, "condition_id", "conditionId")),
        "wallet": wallet, "type": typ, "side": (a.get("side") or "").upper() or None, "token_id": token or None,
        "condition_id": first(a, "condition_id", "conditionId"), "outcome": a.get("outcome"),
        "outcome_index": _oi(first(a, "outcome_index", "outcomeIndex")),
        "size": size, "usdc_size": usdc, "price": to_float(a.get("price")),
        # the official v2 TradeActivity model has no fee field; kept only if a deployment returns one (UNVERIFIED)
        "fee_usdc": to_float(first(a, "fee_usdc", "fee")),
        "ts": naive_utc(ts), "ts_unix": _unix(ts),
        "title": a.get("title"), "slug": a.get("slug"), "event_slug": first(a, "event_slug", "eventSlug"),
        "tx_hash": tx, "source": source,
        "fetched_at_utc": _fetched(page) if page else None, "raw_ref": getattr(page, "archive_ref", None),
    }


def normalize_position(p: dict, source: str, snapshot_at, page=None) -> dict:
    return {
        "wallet": (first(p, "proxy_wallet", "proxyWallet") or "").lower(),
        "token_id": str(first(p, "token_id", "asset", default="") or ""),
        "condition_id": first(p, "condition_id", "conditionId"),
        "status": first(p, "status", default="CLOSED" if p.get("_closed") else None),
        "current_size": to_float(first(p, "current_size", "size")),
        "avg_price": to_float(first(p, "avg_price", "avgPrice")),
        "entry_cost_usdc": to_float(first(p, "entry_cost_usdc", "initialValue")),
        "entry_fees_usdc": to_float(p.get("entry_fees_usdc")),
        "total_cost_usdc": to_float(first(p, "total_cost_usdc", "totalBought")),
        "current_price": to_float(first(p, "current_price", "curPrice")),
        "current_value": to_float(first(p, "current_value", "currentValue")),
        "realized_pnl": to_float(first(p, "realized_pnl", "realizedPnl")),
        "unrealized_pnl": to_float(p.get("unrealized_pnl")),
        "total_pnl": to_float(first(p, "total_pnl", "cashPnl")),
        "redeemable": p.get("redeemable"), "mergeable": p.get("mergeable"),
        "negative_risk": first(p, "negative_risk", "negativeRisk"),
        "outcome": p.get("outcome"), "outcome_index": _oi(first(p, "outcome_index", "outcomeIndex")),
        "opposite_token_id": first(p, "opposite_token_id", "oppositeAsset"),
        "end_date": first(p, "end_date", "endDate"),
        "last_event_at": naive_utc(p.get("last_event_at")),
        "title": p.get("title"), "slug": p.get("slug"), "event_slug": first(p, "event_slug", "eventSlug"),
        "source": source, "snapshot_at_utc": snapshot_at, "raw_ref": getattr(page, "archive_ref", None),
    }


def snapshot_date(now: datetime | None = None) -> str:
    """Snapshot partition id for snapshot-type endpoints: the UTC day of the run."""
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d")


# py-sdk models/data/portfolio.py UserPnlPoint (@8d7f6a7): cumulative USDC amounts; fee fields are reported
# separately from PnL (fees, fees_paid, fees_refunded, maker_rebate, taker_rebate).
USER_PNL_NUMERIC = ("realized_pnl", "unrealized_pnl", "economic_pnl", "fees", "fees_paid", "fees_refunded",
                    "maker_rebate", "taker_rebate", "volume_usdc")


class DataApiCollector:
    """Data API reads.

    Append-type endpoints (trades, activity) go through incremental.WindowedFetcher: anchored window, newest-first,
    resumable, refresh mode with overlap. Snapshot-type endpoints (leaderboard, biggest-winners, positions, holders,
    user-pnl) are re-fetched once per UTC day into dated snapshots (fetch_log snapshot_id).
    """

    def __init__(self, cfg: Config, client: ApiClient, storage=None):
        self.cfg, self.client, self.storage = cfg, client, storage
        self.version = cfg.data_api_version()
        self.source = f"data_{self.version}"
        inc = cfg.get("incremental", {}) or {}
        self.overlap = int(inc.get("overlap_seconds", 3600))
        self.trades_slice = inc.get("trades_slice_seconds", 7 * 86400)
        self.activity_slice = inc.get("activity_slice_seconds")

    def ep(self, name: str):
        return self.cfg.endpoint("data", name)

    def _pages(self, name: str, params: dict, max_pages: int | None, force: bool = False,
               snapshot: str | None = None, ts_field: str | None = None):
        ep = self.ep(name)
        if not ep.verified:
            log_event(log, "using UNVERIFIED endpoint; check docs.polymarket.com", endpoint=ep.path)
        yield from self.client.paginate(ep, params, max_pages=max_pages, force=force, snapshot=snapshot,
                                        ts_field=ts_field)

    def _ingest(self, table: str, df: pd.DataFrame, mode: str = "ignore") -> int:
        if self.storage is not None and not df.empty:
            return self.storage.ingest(table, df, self.source, mode=mode)
        return 0

    def _latest_ts(self, table: str, wallet: str) -> int | None:
        if self.storage is None:
            return None
        from pmresearch.storage import max_value
        v = max_value(self.storage, table, "ts_unix", "wallet = ?", [wallet])
        return int(v) if v is not None else None

    # --------------------------------------------------------------- snapshot-type
    def leaderboard(self, window: str = "all", category: str | None = None, sort_by: str | None = None,
                    max_pages: int | None = 1, force: bool = False, snapshot: str | None = None) -> pd.DataFrame:
        lb = self.cfg.get("apis.data.leaderboard", {}) or {}
        period = (lb.get("window_map") or {}).get(window, window)
        sort_by = sort_by or lb.get("sort_by", "PNL")
        snap = snapshot or snapshot_date()
        if self.version == "v2":
            params = {"category": category, "time_period": period, "sort_by": sort_by}
        else:  # legacy param names: UNVERIFIED
            params = {"category": category, "timePeriod": period, "orderBy": sort_by}
        rows = []
        for page in self._pages("leaderboard", params, max_pages, force, snapshot=snap):
            for r in page.items:
                rows.append({"snapshot_date": snap,
                             "wallet": (first(r, "user_id", "proxyWallet", "wallet") or "").lower(),
                             "rank": to_int(r.get("rank")), "pnl": to_float(r.get("pnl")),
                             "volume": to_float(first(r, "volume", "vol")),
                             "name": first(r, "user_name", "userName", "name"),
                             "window": window, "window_name": window, "category": category or "", "sort_by": sort_by,
                             "fetched_at_utc": _fetched(page), "raw_ref": page.archive_ref})
        df = pd.DataFrame(rows)
        self._ingest("leaderboard_snapshots", df)
        return df

    def biggest_winners(self, window: str = "all", category: str | None = None, max_pages: int | None = 1,
                        force: bool = False, snapshot: str | None = None) -> pd.DataFrame:
        if self.version != "v2":
            return pd.DataFrame()
        period = (self.cfg.get("apis.data.leaderboard.window_map") or {}).get(window, window)
        snap = snapshot or snapshot_date()
        rows = []
        for page in self._pages("biggest_winners", {"category": category, "time_period": period}, max_pages, force,
                                snapshot=snap):
            for r in page.items:
                rows.append({"snapshot_date": snap, "window_name": window, "category": category or "",
                             "wallet": (first(r, "user_id", "proxy_wallet") or "").lower(), "pnl": to_float(r.get("pnl")),
                             "condition_id": r.get("condition_id"), "event_slug": r.get("event_slug"),
                             "resolved_at": naive_utc(r.get("resolved_at")), "kind": r.get("kind"),
                             "fetched_at_utc": _fetched(page), "raw_ref": page.archive_ref})
        df = pd.DataFrame(rows)
        if not df.empty and self.storage is not None:
            # keyless table: replace this snapshot's rows so a same-day --force does not duplicate them
            self.storage.con.execute("DELETE FROM biggest_winners WHERE snapshot_date=? AND window_name=? AND category=?",
                                     [snap, window, category or ""])
            self.storage.ingest("biggest_winners", df, self.source, mode="append")
        return df

    # --------------------------------------------------------------- append-type (windowed)
    def _fetcher(self, name: str, *, newest_first: bool, slice_seconds):
        from pmresearch.incremental import WindowedFetcher
        ep = self.ep(name)
        if not ep.verified:
            log_event(log, "using UNVERIFIED endpoint; check docs.polymarket.com", endpoint=ep.path)
        sort = ("sort_direction", "DESC") if newest_first else (None, None)
        return WindowedFetcher(self.client, ep, ts_field="timestamp", start_param="start", end_param="end",
                               sort_param=sort[0], sort_desc=sort[1], slice_seconds=slice_seconds,
                               overlap=self.overlap)

    def trades(self, user: str | None = None, since: str | int | None = "180d", taker_only: bool | None = None,
               condition_id: str | None = None, max_pages: int | None = None, mode: str = "resume",
               role: str = "unknown", ingest_mode: str = "ignore", now: int | None = None) -> pd.DataFrame:
        """/v2/trades over an anchored window. The endpoint has no sort parameter in official code, so the window is
        walked in time slices from newest to oldest; a page cap therefore loses the OLDEST slices only."""
        from pmresearch.incremental import make_job_key
        user = user.lower() if user else None
        if self.version != "v2":
            return self._trades_v1(user, taker_only, condition_id, max_pages, mode == "force")
        params = {"user": user, "taker_only": taker_only, "condition_id": condition_id}
        f = self._fetcher("trades", newest_first=False, slice_seconds=self.trades_slice)
        job = make_job_key(f.ep.api, f.ep.path, params, since)
        frames: list[pd.DataFrame] = []

        def sink(page) -> int:
            recs = keep_repeats([normalize_trade(t, self.source, page) for t in page.items], "trade_uid")
            if role != "unknown":
                for r in recs:
                    r["role"] = role
            df = pd.DataFrame(recs)
            frames.append(df)
            self._ingest("trades", df, mode=ingest_mode)
            return len(df)

        res = f.fetch(params, sink, job_key=job, since=since, mode=mode, max_pages=max_pages, now=now,
                      latest_stored=self._latest_ts("trades", user) if user else None)
        self.last_window = res
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def _trades_v1(self, user, taker_only, condition_id, max_pages, force) -> pd.DataFrame:
        params = {"user": user, "takerOnly": taker_only, "market": condition_id}   # legacy params: UNVERIFIED
        rows = []
        for page in self._pages("trades", params, max_pages, force, ts_field="timestamp"):
            rows.extend(keep_repeats([normalize_trade(t, self.source, page) for t in page.items], "trade_uid"))
        df = pd.DataFrame(rows)
        self._ingest("trades", df)
        return df

    def trades_with_roles(self, user: str, since: str | int | None = "180d", max_pages: int | None = None,
                          mode: str = "resume", now: int | None = None) -> pd.DataFrame:
        """Role inference: fills returned with taker_only=true are taker fills; the other fills of the unfiltered
        call inside the time range covered by the taker_only fetch are labelled maker. This relies on the semantics
        of `taker_only`, which official code exposes but does not document -> role is an INFERENCE."""
        user = user.lower()
        all_df = self.trades(user, since, taker_only=False, max_pages=max_pages, mode=mode, now=now)
        taker_df = self.trades(user, since, taker_only=True, max_pages=max_pages, mode=mode, role="taker",
                               ingest_mode="replace", now=now)
        lo_hi = [(r.covered_from, r.covered_to) for r in getattr(self, "last_window").runs
                 if r.covered_from is not None and r.covered_to is not None]
        key = ["tx_hash", "token_id", "side", "size", "price", "ts_unix"]
        taker_keys = set(map(tuple, taker_df[key].astype(str).values)) if not taker_df.empty else set()
        if not all_df.empty:
            def _role(row) -> str:
                if tuple(row) in taker_keys:
                    return "taker"
                ts = int(row[-1]) if str(row[-1]).lstrip("-").isdigit() else None
                return "maker" if ts is not None and any(a <= ts <= b for a, b in lo_hi) else "unknown"
            all_df["role"] = [_role(r) for r in all_df[key].astype(str).values]
        if self.storage is not None:
            for a, b in lo_hi:
                self.storage.con.execute("UPDATE trades SET role='maker' WHERE wallet=? AND role='unknown' "
                                         "AND ts_unix BETWEEN ? AND ?", [user, a, b])
        return all_df

    def activity(self, user: str, since: str | int | None = "180d", types: list[str] | None = None,
                 max_pages: int | None = None, mode: str = "resume", now: int | None = None) -> pd.DataFrame:
        """/v2/activity over an anchored window, requested newest-first (sort_direction=DESC, official
        SortDirection ASC|DESC in py-sdk models/data/common.py) so a page cap drops the OLDEST records."""
        from pmresearch.incremental import make_job_key
        user = user.lower()
        if self.version != "v2":
            params = {"user": user, "type": types}   # legacy: UNVERIFIED, no sort param known
            rows = []
            for page in self._pages("activity", params, max_pages, mode == "force", ts_field="timestamp"):
                rows.extend(keep_repeats([normalize_activity(a, self.source, page) for a in page.items], "activity_uid"))
            df = pd.DataFrame(rows)
            self._ingest("activity", df)
            return df
        params = {"user": user, "type": types}
        f = self._fetcher("activity", newest_first=True, slice_seconds=self.activity_slice)
        job = make_job_key(f.ep.api, f.ep.path, params, since)
        frames: list[pd.DataFrame] = []

        def sink(page) -> int:
            df = pd.DataFrame(keep_repeats([normalize_activity(a, self.source, page) for a in page.items], "activity_uid"))
            frames.append(df)
            self._ingest("activity", df)
            return len(df)

        res = f.fetch(params, sink, job_key=job, since=since, mode=mode, max_pages=max_pages, now=now,
                      latest_stored=self._latest_ts("activity", user))
        self.last_window = res
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    # --------------------------------------------------------------- per-wallet snapshots
    def positions(self, user: str, status: str | None = None, max_pages: int | None = None,
                  force: bool = False, snapshot: str | None = None) -> pd.DataFrame:
        snap_at = pd.Timestamp.now(tz="UTC").tz_localize(None)
        rows = []
        for page in self._pages("positions", {"user": user, "status": status}, max_pages, force,
                                snapshot=snapshot or snapshot_date()):
            rows.extend(normalize_position(p, self.source, snap_at, page) for p in page.items)
        df = pd.DataFrame(rows)
        self._ingest("positions", df)
        return df

    def closed_positions(self, user: str, max_pages: int | None = None, force: bool = False,
                         snapshot: str | None = None) -> pd.DataFrame:
        snap_at = pd.Timestamp.now(tz="UTC").tz_localize(None)
        if self.version == "v2":
            name, params = "positions", {"user": user, "status": "CLOSED"}
        else:
            name, params = "closed_positions", {"user": user}
        rows = []
        for page in self._pages(name, params, max_pages, force, snapshot=snapshot or snapshot_date()):
            for p in page.items:
                p = {**p, "_closed": True}
                rows.append(normalize_position(p, self.source, snap_at, page))
        df = pd.DataFrame(rows)
        self._ingest("closed_positions", df)
        return df

    def user_stats(self, user: str) -> dict:
        """Returns the raw v2 user-stats object (incl. all_time_pnl breakdown) or {}."""
        if self.version != "v2":
            return {}
        res = self.client.get_json(self.ep("user_stats"), {"user": user})
        data = res.payload.get("data") if isinstance(res.payload, dict) else None
        return {**(data or {}), "_raw_ref": res.archive_ref} if data else {}

    def user_pnl(self, user: str, interval: str = "all", fidelity: str = "1d", force: bool = False,
                 snapshot: str | None = None) -> pd.DataFrame:
        """/v2/user-pnl series -> user_pnl_points (dated snapshot). Fee fields kept separate, never netted."""
        if self.version != "v2":
            return pd.DataFrame()
        user = user.lower()
        snap = snapshot or snapshot_date()
        ep = self.ep("user_pnl")
        params = {"user": user, "interval": interval, "fidelity": fidelity}
        if not force:
            from pmresearch.http import params_hash
            st = self.client.fetch_log.last_state(ep.api, ep.path,
                                                  params_hash(ep.path, {**params, "_snapshot": snap}))
            if st and st["status"] == "complete":
                log_event(log, "user-pnl snapshot already taken today; --force to refetch", user=user, snapshot=snap)
                return pd.DataFrame()
        pages = list(self.client.paginate(ep, params, snapshot=snap, force=True))
        if not pages:
            return pd.DataFrame()
        page = pages[0]
        data = page.items[0] if page.items and isinstance(page.items[0], dict) else {}
        if "points" not in data and isinstance(data.get("data"), dict):
            data = data["data"]
        rows = []
        for pt in data.get("points") or []:
            row = {"snapshot_date": snap, "wallet": user, "interval": interval, "fidelity": fidelity,
                   "ts": naive_utc(pt.get("timestamp")), "ts_unix": _unix(pt.get("timestamp")),
                   "trade_count": to_int(pt.get("trade_count")),
                   "point_json": json.dumps(pt, default=str, sort_keys=True),
                   "fetched_at_utc": _fetched(page), "raw_ref": page.archive_ref}
            for k in USER_PNL_NUMERIC:
                row[k] = to_float(pt.get(k))
            rows.append(row)
        df = pd.DataFrame(rows)
        self._ingest("user_pnl_points", df, mode="replace")
        return df

    def user_volume(self, user: str, start: int | None = None, end: int | None = None) -> dict:
        if self.version != "v2":
            return {}
        res = self.client.get_json(self.ep("user_volume"), {"user": user, "start": start, "end": end})
        return (res.payload or {}).get("data") or {}

    # --------------------------------------------------------------- market-level
    def holders(self, condition_ids: list[str], include_pnl: bool | None = None, max_pages: int | None = 1,
                force: bool = False, snapshot: str | None = None, min_balance: float | None = None) -> pd.DataFrame:
        """/v2/holders -> holders_snapshots (dated). include_pnl requires exactly one condition (py-sdk check)."""
        snap = snapshot or snapshot_date()
        rows = []
        for cid in condition_ids:
            params = {"condition_id": [cid], "include_pnl": include_pnl, "min_balance": min_balance}
            for page in self._pages("holders", params, max_pages, force, snapshot=snap):
                for tok in page.items:
                    for h in (tok.get("holders") or []) if isinstance(tok, dict) else []:
                        rows.append({"snapshot_date": snap, "condition_id": cid,
                                     "token_id": str(first(tok, "token_id", "token") or ""),
                                     "wallet": (first(h, "proxy_wallet", "proxyWallet") or "").lower(),
                                     "amount": to_float(h.get("amount")), "outcome_index": _oi(h.get("outcome_index")),
                                     "total_pnl": to_float(h.get("total_pnl")), "fetched_at_utc": _fetched(page),
                                     "raw_ref": page.archive_ref})
        df = pd.DataFrame(rows)
        self._ingest("holders_snapshots", df, mode="replace")
        return df

    def prices_history(self, token_id: str, interval: str | None = None, start: int | None = None,
                       end: int | None = None, bucket_seconds: int | None = None,
                       max_pages: int | None = None, force: bool = False) -> pd.DataFrame:
        """Data API v2 prices-history (token_id + exactly one of interval|start; start..end <= 15 days)."""
        params = {"token_id": token_id, "interval": interval, "start": start, "end": end,
                  "bucket_seconds": bucket_seconds}
        rows = []
        for page in self._pages("prices_history", params, max_pages, force, ts_field="timestamp"):
            for p in page.items:
                rows.append({"token_id": str(token_id), "ts": naive_utc(p.get("timestamp")),
                             "ts_unix": _unix(p.get("timestamp")), "price": to_float(p.get("price")),
                             "resolution_seconds": to_int(p.get("resolution_seconds")), "source": self.source,
                             "fetched_at_utc": _fetched(page)})
        df = pd.DataFrame(rows)
        self._ingest("price_history", df)
        return df

    def resolutions(self, condition_ids: list[str]) -> pd.DataFrame:
        if self.version != "v2":
            return pd.DataFrame()
        res = self.client.get_json(self.ep("resolutions"), {"condition_id": condition_ids})
        return pd.DataFrame((res.payload or {}).get("data") or [])

    def status(self) -> dict:
        """/v2/status is UNVERIFIED (third-party claim). Returns payload or raises HttpError."""
        res = self.client.get_json(self.ep("status"), {}, max_retries=0)
        return res.payload if isinstance(res.payload, dict) else {"payload": res.payload}

    # --------------------------------------------------------------- orchestration
    def fetch_wallet(self, user: str, since: str | int | None = "180d", max_pages: int | None = None,
                     derive_roles: bool = False, mode: str = "resume", start: int | None = None,
                     with_user_pnl: bool = False, now: int | None = None) -> dict[str, Any]:
        """mode: resume (continue unfinished windows; skip finished ones), refresh (new data since the newest
        stored point minus overlap, then continue older unfinished windows), force (refetch the whole window).
        Positions/closed positions are daily snapshots (refetched once per UTC day; --force refetches now)."""
        user = user.lower()
        if start is not None:   # backward compatibility: an absolute start is a stable since spec
            since = int(start)
        force = mode == "force"
        out: dict[str, Any] = {}
        out["trades"] = (self.trades_with_roles(user, since, max_pages=max_pages, mode=mode, now=now)
                         if derive_roles else self.trades(user, since, max_pages=max_pages, mode=mode, now=now))
        out["trades_window"] = getattr(self, "last_window", None)
        out["activity"] = self.activity(user, since, max_pages=max_pages, mode=mode, now=now)
        out["activity_window"] = getattr(self, "last_window", None)
        out["positions"] = self.positions(user, max_pages=max_pages, force=force)
        out["closed_positions"] = self.closed_positions(user, max_pages=max_pages, force=force)
        try:
            out["user_stats"] = self.user_stats(user)
        except Exception as exc:  # noqa: BLE001 - optional enrichment
            log_event(log, "user_stats unavailable", user=user, err=str(exc))
            out["user_stats"] = {}
        if with_user_pnl:
            try:
                out["user_pnl"] = self.user_pnl(user, force=force)
            except Exception as exc:  # noqa: BLE001 - optional enrichment
                log_event(log, "user_pnl unavailable", user=user, err=str(exc))
        log_event(log, "wallet fetched", user=user, mode=mode, trades=len(out["trades"]),
                  activity=len(out["activity"]), positions=len(out["positions"]),
                  closed=len(out["closed_positions"]))
        return out
