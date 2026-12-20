"""Paper trading: run the strategy engine on live public data, keep a simulated ledger, place no orders.

- markets: Gamma lists open Crypto up/down rounds ending within `horizon_min` (every `discover_every_s`), filtered
  to the cadences and assets of the enabled rules;
- data: the public CLOB market websocket (no auth): `book` / `price_change` give best bid / ask per outcome token,
  `last_trade_price` gives taker prints (used for maker fills, as in the replay); a PONG or any message counts as a
  heartbeat for R5 (a quiet book is not a stale one, a silent connection is);
- fills: SimBroker (core.py); taker orders also fill against the live best ask;
- settlement: after a round ends, Gamma is asked for the closed market; the winner pays 1.0 per share;
- output (journal, orders, fills, settlements, summary) is written every `flush_every_s` and at the end.
Nothing here holds keys, signs or sends an order: the only network calls are public reads.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from pmresearch.backtest.models import market_family
from pmresearch.log import get_logger, log_event
from pmresearch.strategy.core import MarketMeta
from pmresearch.strategy.engine import StrategyEngine
from pmresearch.strategy.params import CADENCE_SECONDS, StrategyParams
from pmresearch.strategy.report import frames, summarize

log = get_logger("paper")


def meta_from_row(r: dict) -> MarketMeta | None:
    end = pd.Timestamp(r.get("end_date")) if r.get("end_date") is not None else None
    if end is None or pd.isna(end):
        return None
    toks = r.get("token_ids")
    toks = json.loads(toks) if isinstance(toks, str) else list(toks or [])
    if len(toks) != 2:
        return None
    outs = r.get("outcomes")
    outs = json.loads(outs) if isinstance(outs, str) else list(outs or ["Up", "Down"])
    end_ts = (end - pd.Timestamp("1970-01-01")).total_seconds()
    secs = CADENCE_SECONDS.get(r.get("cadence"))
    return MarketMeta(condition_id=r["condition_id"], token_ids=[str(t) for t in toks], end_ts=end_ts,
                      start_ts=(end_ts - secs) if secs else None, cadence=r.get("cadence"), asset=r.get("crypto_asset"),
                      family=market_family(True, r.get("crypto_asset"), True, r.get("cadence")),
                      question=r.get("question") or "", outcomes=outs)


def eligible_rows(mdf: pd.DataFrame, params: StrategyParams) -> list[dict]:
    if mdf is None or mdf.empty:
        return []
    m = mdf[mdf["is_updown"].fillna(False).astype(bool) & mdf["cadence"].isin(params.cadences())]
    if params.assets:
        m = m[m["crypto_asset"].isin(params.assets)]
    if "closed" in m:
        m = m[~m["closed"].fillna(False).astype(bool)]
    return m.to_dict("records")


class PaperTrader:
    def __init__(self, cfg, params: StrategyParams, out_dir: Path, gamma=None, fee_model=None, delay_model=None,
                 horizon_min: float = 20.0, discover_every_s: float = 60.0, settle_every_s: float = 30.0,
                 flush_every_s: float = 300.0):
        self.cfg, self.p, self.out_dir = cfg, params, Path(out_dir)
        self.engine = StrategyEngine(params, fee_model, delay_model, live=True)
        self.gamma = gamma
        self.horizon_min, self.discover_every_s = horizon_min, discover_every_s
        self.settle_every_s, self.flush_every_s = settle_every_s, flush_every_s
        self.token_map: dict[str, tuple[str, int]] = {}
        self._timers = {"disc": 0.0, "settle": 0.0, "tick": 0.0, "flush": 0.0}
        self._tasks: dict = {}
        self.unresolved: dict[str, float] = {}
        self.stats = {"messages": 0, "prints": 0, "quotes": 0, "reconnects": 0, "discoveries": 0}
        ws = cfg.get("apis.clob.ws_market", {}) or {}
        self.url = ws.get("url")
        self.ping_every = float(ws.get("heartbeat_interval_seconds", 10))
        self.stale_after = float(ws.get("stale_after_seconds", 30))

    def carry_day_pnl(self, root: str | Path, open_within_s: float = 2 * 86400.0) -> dict[str, float]:
        """Seed the daily loss stop (R4) with the realized pnl of earlier chunks of the same run: every sibling
        directory of out_dir under `root` with a settlements file, summed by UTC day. Without this each chunk of a
        long run started its day at zero and the stop never saw the whole day. Positions an interrupted chunk left
        unsettled (rounds that ended within `open_within_s`) are settled here from Gamma (public, read-only) the same
        way paper-report --settle does; if Gamma can't be reached they are left out and stats say so."""
        from pmresearch.strategy.paper_report import _read, combine, leftovers, settle_leftovers
        root, own = Path(root), self.out_dir.resolve()
        sibs = [q for q in sorted(root.iterdir()) if q.is_dir() and q.resolve() != own] if root.exists() else []
        days: dict[str, float] = {}
        for d in sibs:
            st = _read(d, "settlements")
            if st.empty or "day" not in st or "pnl" not in st:
                continue
            for day, v in st.groupby("day")["pnl"].sum().items():
                days[str(day)] = days.get(str(day), 0.0) + float(v)
        n_open = 0
        if sibs and self.gamma is not None:
            fr = combine([("v", d) for d in sibs]).get("v", {})
            lo = leftovers(fr) if fr else pd.DataFrame()
            mk = fr.get("markets", pd.DataFrame()) if fr else pd.DataFrame()
            if not lo.empty and not mk.empty and "end_ts" in mk:
                recent = set(mk.loc[mk["end_ts"] >= time.time() - open_within_s, "cid"])
                cids = sorted(set(lo["cid"]) & recent)
                try:
                    winners = self.fetch_winners(cids)
                except Exception as e:                   # never block a chunk start on this
                    winners = {}
                    self.stats["carried_open_error"] = f"{type(e).__name__}: {e}"[:200]
                winners = {c: w for c, w in winners.items() if c in recent}
                st = settle_leftovers(fr, winners)["settlements"]
                if "settled_by" in st:
                    new = st[st["settled_by"] == "paper-report"]
                    n_open = len(new)
                    for day, v in new.groupby("day")["pnl"].sum().items():
                        days[str(day)] = days.get(str(day), 0.0) + float(v)
        for day, v in days.items():
            self.engine.broker.realized_by_day[day] += v
        self.stats["carried_day_pnl"] = {k: round(v, 4) for k, v in sorted(days.items())}
        self.stats["carried_open_positions"] = n_open
        return days

    def skip_held_markets(self, root: str | Path) -> int:
        """After a restart, do not enter a round again that an earlier chunk of the same run already holds: the
        R2 / R6 rule state is marked done for every market with a fill in another chunk under `root` (one entry
        per market, as within a chunk). Returns how many markets were marked."""
        from pmresearch.strategy.paper_report import _read
        from pmresearch.strategy.rules import LeaderBuy
        root, own = Path(root), self.out_dir.resolve()
        held: set[str] = set()
        for d in sorted(q for q in root.iterdir() if q.is_dir()) if root.exists() else []:
            if d.resolve() == own:
                continue
            o = _read(d, "orders")
            if not o.empty and {"cid", "filled"} <= set(o.columns):
                held |= set(o.loc[o["filled"] > 0, "cid"].astype(str))
        for r in self.engine.rules:
            if isinstance(r, LeaderBuy):
                for cid in held:
                    r.state.setdefault(cid, {"oid": None, "done": True})["done"] = True
        self.stats["skipped_held_markets"] = len(held)
        return len(held)

    # ------------------------------------------------------------------ markets
    def add_rows(self, rows: list[dict]) -> int:
        n = 0
        for r in rows:
            m = meta_from_row(r)
            if m is None or m.condition_id in self.engine.markets or m.end_ts <= time.time():
                continue
            self.engine.add_market(m)
            for k, t in enumerate(m.token_ids):
                self.token_map[t] = (m.condition_id, k)
            n += 1
        return n

    def fetch_rows(self, now: datetime | None = None) -> list[dict]:
        """Network part of discovery (runs in a worker thread; touches no engine state)."""
        now = now or datetime.now(timezone.utc)
        mdf, _ = self.gamma.collect_crypto_markets(closed_states=(False,), mode="force",
                                                   end_date_min=now - timedelta(minutes=1),
                                                   end_date_max=now + timedelta(minutes=self.horizon_min),
                                                   slice_hours=1)
        return eligible_rows(mdf, self.p)

    def discover(self, now: datetime | None = None) -> int:
        added = self.add_rows(self.fetch_rows(now))
        self.stats["discoveries"] += 1
        if added:
            log_event(log, "markets added", added=added, tracked=len(self.engine.markets))
        return added

    def lead_s(self, meta: MarketMeta) -> float:
        """How long before its end a market needs data: the longest window of an enabled rule for its cadence."""
        p, secs = self.p, CADENCE_SECONDS.get(meta.cadence, 900)
        lead = 0.0
        if p.favorite.enabled and meta.cadence in p.favorite.cadences:
            lead = max(lead, p.favorite.window_s)
        if p.mid.enabled and meta.cadence in p.mid.cadences:
            lead = max(lead, p.mid.window_s)
        if p.pair.enabled and meta.cadence in p.pair.cadences:
            lead = max(lead, secs)
        return lead + 60.0

    def live_tokens(self, now: float) -> list[str]:
        out = []
        for t, (cid, _) in self.token_map.items():
            m = self.engine.markets[cid]
            if now - 5 < m.end_ts <= now + self.lead_s(m):
                out.append(t)
        return out

    def due(self, now: float, wait_s: float = 30.0) -> list[str]:
        """Ended markets that hold a position or an order; ended markets without either are closed here."""
        b = self.engine.broker
        held = {c for (c, _, _), p in b.pos.items() if p["qty"] > 0} | {o.cid for o in b.open_orders()}
        out = []
        for c, m in self.engine.markets.items():
            if c in b.settled or m.end_ts + wait_s > now:
                continue
            if c in held:
                out.append(c)
            else:
                b.settled.add(c)                   # nothing to pay; counted as a round with no fill
        return out

    def fetch_winners(self, cids: list[str]) -> dict:
        """Network part of settlement (worker thread): condition id -> winning outcome index (closed markets)."""
        if not cids:
            return {}
        mdf, _ = self.gamma.collect_by_conditions(cids, force=True)
        if mdf.empty:
            return {}
        return {r["condition_id"]: r.get("winning_outcome_index") for r in mdf.to_dict("records")}

    def apply_winners(self, cids: list[str], winners: dict, now: float) -> int:
        n = 0
        for c in cids:
            w = winners.get(c)
            if w is not None and not pd.isna(w):
                self.engine.settle(c, int(w), now)
                self.unresolved.pop(c, None)
                n += 1
            else:
                self.unresolved.setdefault(c, now)
        return n

    def settle_due(self, now: float, wait_s: float = 30.0) -> int:
        cids = self.due(now, wait_s)
        return self.apply_winners(cids, self.fetch_winners(cids), now)

    # ------------------------------------------------------------------ data
    def handle_rows(self, rows: list[dict], now: float) -> None:
        for r in rows:
            tm = self.token_map.get(str(r.get("asset_id") or ""))
            if tm is None:
                continue
            cid, k = tm
            et = r.get("event_type")
            if et == "last_trade_price":
                side = str(r.get("side") or "").upper()
                if side in ("BUY", "SELL") and r.get("price") is not None and r.get("size"):
                    self.engine.on_print(cid, k, side, float(r["price"]), float(r["size"]), now)
                    self.stats["prints"] += 1
            elif et in ("book", "price_change", "best_bid_ask"):
                bid, ask = r.get("best_bid"), r.get("best_ask")
                if bid is not None or ask is not None:
                    self.engine.on_quote(cid, k, _num(bid), _num(ask), now)
                    self.stats["quotes"] += 1

    def heartbeat(self, now: float) -> None:
        """The connection is alive: books that have a quote are current (R5 watches the connection, not how often a
        quiet book changes)."""
        for b in self.engine.books.values():
            if b.updated is not None and (b.bid[0] is not None or b.ask[0] is not None or b.bid[1] is not None):
                b.updated = now

    # ------------------------------------------------------------------ output
    def flush(self) -> dict:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        fr = frames(self.engine)
        for k, df in fr.items():
            if not df.empty:
                df.to_parquet(self.out_dir / f"{k}.parquet", index=False)
        sm = summarize(fr, None, "paper")
        if len(sm):
            sm.to_parquet(self.out_dir / "summary.parquet", index=False)
        (self.out_dir / "params.json").write_text(json.dumps(self.p.to_dict(), indent=2), encoding="utf-8")
        st = {**self.stats, "tracked_markets": len(self.engine.markets), "settled": len(self.engine.broker.settled),
              "unresolved_with_positions": len(self.unresolved), "orders": len(self.engine.broker.orders),
              "fills": len(self.engine.broker.fills)}
        (self.out_dir / "stats.json").write_text(json.dumps(st, indent=2), encoding="utf-8")
        return st

    # ------------------------------------------------------------------ loop
    def _poll_tasks(self, now: float) -> None:
        """Start network work in worker threads and apply finished results on the event loop, so the websocket
        is always read (a blocked reader makes the server drop us: 1013 slow consumer)."""
        t = self._tasks
        if t.get("disc") is not None and t["disc"].done():
            rows = t.pop("disc").result() if not t["disc"].exception() else []
            self.add_rows(rows)
            self.stats["discoveries"] += 1
        if t.get("settle") is not None and t["settle"][1].done():
            cids, fut = t.pop("settle")
            self.apply_winners(cids, fut.result() if not fut.exception() else {}, now)
        if "disc" not in t and now - self._timers["disc"] >= self.discover_every_s:
            t["disc"] = asyncio.ensure_future(asyncio.to_thread(self.fetch_rows))
            self._timers["disc"] = now
        if "settle" not in t and now - self._timers["settle"] >= self.settle_every_s:
            cids = self.due(now)
            if cids:
                t["settle"] = (cids, asyncio.ensure_future(asyncio.to_thread(self.fetch_winners, cids)))
            self._timers["settle"] = now

    async def _session(self, deadline: float) -> None:
        import websockets
        from pmresearch.collectors.ws_recorder import flatten_message
        tokens = self.live_tokens(time.time())
        if not tokens:
            end = time.time() + min(5.0, max(0.0, deadline - time.time()))
            while time.time() < end:
                self._poll_tasks(time.time())
                self.engine.on_tick(time.time())
                await asyncio.sleep(1.0)
            return
        subscribed = set(tokens)
        async with websockets.connect(self.url, ping_interval=None, max_size=2 ** 23) as ws:
            await ws.send(json.dumps({"type": "market", "assets_ids": tokens, "custom_feature_enabled": False}))
            log_event(log, "subscribed", tokens=len(tokens))
            last_ping = last_pong = time.monotonic()
            last_msg = time.time()
            while time.time() < deadline:
                mono = time.monotonic()
                if mono - last_ping >= self.ping_every:
                    await ws.send("PING")
                    last_ping = mono
                if mono - last_pong > self.stale_after:
                    raise ConnectionError("stale stream (no PONG)")
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                except asyncio.TimeoutError:
                    raw = None
                now = time.time()
                if raw is not None:
                    self.stats["messages"] += 1
                    last_msg = now
                    if raw == "PONG":
                        last_pong = time.monotonic()
                    else:
                        try:
                            msg = json.loads(raw)
                        except ValueError:
                            msg = None
                        if msg is not None:
                            self.handle_rows(flatten_message(msg, time.time_ns()), now)
                if now - self._timers["tick"] >= 1.0:
                    if now - last_msg <= self.p.risk.stale_book_s:
                        self.heartbeat(now)
                    self.engine.on_tick(now)
                    self._timers["tick"] = now
                    self._poll_tasks(now)
                    if now - self._timers["flush"] >= self.flush_every_s:
                        self.flush()
                        self._timers["flush"] = now
                    if set(self.live_tokens(now)) - subscribed:
                        return                    # rounds coming up: reconnect with the new token set

    async def run(self, minutes: float, settle_wait_min: float = 10.0) -> dict:
        deadline = time.time() + minutes * 60
        await asyncio.to_thread(self.discover)
        now = time.time()
        self._timers = {"disc": now, "settle": now, "tick": now, "flush": now}
        self._tasks: dict = {}
        backoff = 1.0
        while time.time() < deadline:
            started = time.time()
            try:
                await self._session(deadline)
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001 - reconnect on any failure
                self.stats["reconnects"] += 1
                # a session that ran for a while was healthy: reconnect at once instead of backing off further
                # (connections here were dropped every 30-60 s without a close frame, by the server or a proxy)
                if time.time() - started >= 10.0:
                    backoff = 1.0
                log_event(log, "ws disconnected; reconnecting", err=str(exc)[:200], backoff=backoff)
                await asyncio.sleep(min(backoff, max(0.0, deadline - time.time())))
                backoff = min(60.0, backoff * 2)
        # no new orders after the run; wait for the rounds we hold to resolve
        for o in self.engine.broker.open_orders():
            self.engine.broker.cancel(o.oid)
        end_wait = time.time() + settle_wait_min * 60
        while time.time() < end_wait:
            cids = self.due(time.time())
            self.apply_winners(cids, await asyncio.to_thread(self.fetch_winners, cids), time.time())
            b = self.engine.broker
            if not [c for (c, _, _), p in b.pos.items() if p["qty"] > 0 and c not in b.settled]:
                break
            await asyncio.sleep(min(30.0, max(0.0, end_wait - time.time())))
        return self.flush()


def _num(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None
