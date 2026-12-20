"""Stage W4 spot data: every Chainlink price update for BTC, ETH, SOL, XRP on Polygon, 2025-07-01 .. 2026-12-20. Read-only.

Source: the Chainlink USD price feeds on Polygon mainnet (EACAggregatorProxy contracts). Each proxy is checked first with
description() and decimals(); its aggregators come from phaseId() and phaseAggregators(i). The requested period lies
inside one phase per asset (the current one, started 2024-04); the previous aggregator's latestTimestamp() is
recorded to show it had stopped before the period.

How the updates are read (the provider limits eth_getLogs to 10 blocks per call, and each feed updates ~2,700 times a
day, so reading every AnswerUpdated log over 17 months would take ~2.6 million calls):
  1. all rounds of the period: proxy.getRoundData(phase << 64 | aggregatorRound) for every round, batched through the
     standard Multicall3 contract (0xcA11bde0..., aggregate3 with allowFailure) in one eth_call per 2,000 rounds;
  2. the daily 11:50-12:10 New York time window: AnswerUpdated logs of the aggregators (eth_getLogs, 10 blocks per
     call), which also give the block number; checked against the rounds of step 1.
Only read methods are sent: eth_chainId, eth_blockNumber, eth_getBlockByNumber, eth_call, eth_getLogs. The endpoint
comes from POLYGON_RPC_URL and is never printed or written.

Outputs (committed, gzip CSV): --out/chainlink_5m.csv.gz (asset, ts_unix = end of the 5-minute interval, price = last
update with updatedAt <= ts_unix, n_updates = updates in (ts_unix - 300, ts_unix]) and
--out/chainlink_noon_window.csv.gz (asset, ts_unix = updatedAt, price, round_id, block_number) for every update between
11:50 and 12:10 New York time each day. Local only: reports/generated/w4_spot/ (all rounds as parquet, block cache).

    .venv/bin/python scripts/w4_chainlink_spot.py rounds      # step 1 (resumable)
    .venv/bin/python scripts/w4_chainlink_spot.py window      # step 2 (resumable)
    .venv/bin/python scripts/w4_chainlink_spot.py build       # write the two files and print the summary
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pandas as pd

from pmresearch.collectors.chain import event_topic

LOCAL = Path("reports/generated/w4_spot")
T0 = int(datetime(2025, 7, 1, tzinfo=timezone.utc).timestamp())
T1 = int(datetime(2026, 12, 20, tzinfo=timezone.utc).timestamp())
NY = ZoneInfo("America/New_York")
PROXIES = {  # checked with description() / decimals() at run time
    "BTC": "0xc907E116054Ad103354f2D350FD2514433D57F6f",
    "ETH": "0xF9680D99D6C9589e2a93a78A04A279e509205945",
    "SOL": "0x10C8264C0935b3B9870013e057f330Ff3e9C56dC",
    "XRP": "0x785ba89291f676b5386652eB12b30cF361020694",
}
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
ANSWER_UPDATED = event_topic("AnswerUpdated(int256,uint256,uint256)")
SEL = {"description": "7284e416", "decimals": "313ce567", "phaseId": "58303b10", "phaseAggregators": "c1597304",
       "latestRoundData": "feaf968c", "getRoundData": "9a6fc8f5", "latestTimestamp": "8205bf6a",
       "aggregate3": "82ad56cb"}
ALLOWED = {"eth_chainId", "eth_blockNumber", "eth_getBlockByNumber", "eth_call", "eth_getLogs"}
BATCH = 2000


class Rpc:
    def __init__(self, url: str, min_gap: float = 0.25):
        self._url, self.gap, self.min_gap, self._last, self.calls = url, min_gap, min_gap, 0.0, 0
        self.cli = httpx.Client(timeout=120)

    def __call__(self, method: str, params: list):
        if method not in ALLOWED:
            raise PermissionError(method)
        last = ""
        for i in range(10):
            w = self.gap - (time.time() - self._last)
            if w > 0:
                time.sleep(w)
            self._last = time.time()
            self.calls += 1
            try:
                r = self.cli.post(self._url, json={"jsonrpc": "2.0", "id": self.calls, "method": method,
                                                   "params": params})
            except httpx.HTTPError as exc:
                last = type(exc).__name__
                time.sleep(min(30, 2 + 2 * i))
                continue
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                self.gap = min(2.0, self.gap * 1.5)
                time.sleep(min(30, 0.5 * 2 ** i))
                continue
            body = r.json()
            if "error" in body:
                raise RuntimeError(f"{method}: {str(body['error'])[:300]}".replace(self._url, "<rpc>"))
            self.gap = max(self.min_gap, self.gap * 0.97)
            return body["result"]
        raise RuntimeError(f"{method}: gave up ({last})")

    def call(self, to: str, data: str, block: str = "latest") -> str:
        return self("eth_call", [{"to": to, "data": "0x" + data}, block])


def _words(h: str) -> list[int]:
    h = h[2:] if h.startswith("0x") else h
    return [int(h[i:i + 64], 16) for i in range(0, len(h), 64)]


def _string(h: str) -> str:
    b = bytes.fromhex(h[2:])
    off = int.from_bytes(b[:32], "big")
    n = int.from_bytes(b[off:off + 32], "big")
    return b[off + 32:off + 32 + n].decode()


def _signed(v: int) -> int:
    return v - (1 << 256) if v >> 255 else v


def round_data(rpc: Rpc, proxy: str, rid: int):
    try:
        w = _words(rpc.call(proxy, SEL["getRoundData"] + f"{rid:064x}"))
    except RuntimeError:
        return None
    return w if w[3] else None


def multicall_rounds(rpc: Rpc, proxy: str, rids: list[int]) -> list[tuple | None]:
    """Multicall3.aggregate3 of proxy.getRoundData(rid) for each rid (allowFailure = true)."""
    elems = []
    for rid in rids:
        cd = SEL["getRoundData"] + f"{rid:064x}"
        elems.append(f"{int(proxy, 16):064x}" + f"{1:064x}" + f"{96:064x}" + f"{36:064x}" + cd + "0" * 56)
    offs, pos = [], 32 * len(rids)
    for e in elems:
        offs.append(f"{pos:064x}")
        pos += len(e) // 2
    w = rpc.call(MULTICALL3, SEL["aggregate3"] + f"{32:064x}" + f"{len(rids):064x}" + "".join(offs) + "".join(elems))[2:]

    def word(i: int) -> int:
        return int(w[i * 64:(i + 1) * 64], 16)
    out = []
    for k in range(word(1)):
        off = word(2 + k) // 32 + 2
        ok, boff = word(off), word(off + 1) // 32 + off
        if not ok or word(boff) < 160:
            out.append(None)
            continue
        b = [word(boff + 1 + j) for j in range(5)]
        out.append((b[0], _signed(b[1]), b[2], b[3], b[4]))
    return out


# ------------------------------------------------------------------------------------------------ step 0: contracts
def contracts(rpc: Rpc) -> dict:
    path = LOCAL / "contracts.json"
    if path.exists():
        return json.loads(path.read_text())
    out = {}
    for asset, proxy in PROXIES.items():
        desc = _string(rpc.call(proxy, SEL["description"]))
        decs = _words(rpc.call(proxy, SEL["decimals"]))[0]
        phase = _words(rpc.call(proxy, SEL["phaseId"]))[0]
        aggs = {i: "0x" + rpc.call(proxy, SEL["phaseAggregators"] + f"{i:064x}")[-40:] for i in range(1, phase + 1)}
        first = round_data(rpc, proxy, (phase << 64) + 1)
        prev_last = None
        if phase > 1:
            prev_last = _words(rpc.call(aggs[phase - 1], SEL["latestTimestamp"]))[0]
        expect = f"{asset} / USD"
        if desc != expect:
            raise SystemExit(f"{asset}: proxy {proxy} describes itself as {desc!r}, expected {expect!r}")
        out[asset] = {"proxy": proxy, "description": desc, "decimals": decs, "phase": phase,
                      "aggregators": aggs, "aggregator": aggs[phase], "phase_first_round_ts": first[3] if first else None,
                      "previous_aggregator_last_ts": prev_last}
        print(asset, json.dumps(out[asset]))
    LOCAL.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1))
    return out


# ------------------------------------------------------------------------------------------------ step 1: rounds
def find_round(rpc: Rpc, proxy: str, phase: int, t: int, hi: int) -> int:
    """Largest aggregator round with updatedAt <= t (binary search over 1..hi)."""
    lo = 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        r = round_data(rpc, proxy, (phase << 64) + mid)
        if r is not None and r[3] <= t:
            lo = mid
        else:
            hi = mid - 1
    return lo


def cmd_rounds(rpc: Rpc) -> None:
    cs = contracts(rpc)
    for asset, c in cs.items():
        proxy, phase = c["proxy"], c["phase"]
        out = LOCAL / f"rounds_{asset}.parquet"
        if out.exists():
            print(f"{asset}: rounds already fetched")
            continue
        latest = _words(rpc.call(proxy, SEL["latestRoundData"]))[0] & ((1 << 64) - 1)
        r0 = find_round(rpc, proxy, phase, T0 - 1, latest)       # last update before the period: price at T0
        r1 = find_round(rpc, proxy, phase, T1 - 1, latest)       # last update inside the period
        print(f"{asset}: aggregator rounds {r0} .. {r1} ({r1 - r0 + 1:,})", flush=True)
        parts, done = [], LOCAL / f"rounds_{asset}_parts"
        done.mkdir(parents=True, exist_ok=True)
        for start in range(r0, r1 + 1, BATCH):
            pp = done / f"{start}.parquet"
            if pp.exists():
                parts.append(pd.read_parquet(pp))
                continue
            rids = list(range(start, min(r1, start + BATCH - 1) + 1))
            res = multicall_rounds(rpc, proxy, [(phase << 64) + r for r in rids])
            rows = [{"round_id": r, "answer": x[1], "started_at": x[2], "updated_at": x[3],
                     "answered_in_round": x[4] & ((1 << 64) - 1)} if x else
                    {"round_id": r, "answer": None, "started_at": None, "updated_at": None, "answered_in_round": None}
                    for r, x in zip(rids, res)]
            df = pd.DataFrame(rows)
            df.to_parquet(pp)
            parts.append(df)
            if (start - r0) // BATCH % 50 == 0:
                print(f"  {asset}: {start - r0 + len(rids):,}/{r1 - r0 + 1:,} rounds, calls {rpc.calls}", flush=True)
        df = pd.concat(parts, ignore_index=True)
        df.to_parquet(out)
        print(f"{asset}: {len(df):,} rounds, missing {int(df.updated_at.isna().sum())}", flush=True)


# ------------------------------------------------------------------------------------------------ step 2: noon window
class Clock:
    def __init__(self, rpc: Rpc, path: Path):
        self.rpc, self.path = rpc, path
        self.c = {int(k): v for k, v in json.loads(path.read_text()).items()} if path.exists() else {}

    def ts(self, b: int) -> int:
        if b not in self.c:
            self.c[b] = int(self.rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"], 16)
        return self.c[b]

    def block_at(self, t: int) -> int:
        """First block with timestamp >= t."""
        if len(self.c) < 2:
            self.ts(int(self.rpc("eth_blockNumber", []), 16))
            self.ts(70_000_000)
        ks = sorted(self.c)
        lo = max([k for k in ks if self.c[k] < t], default=1)
        hi = min([k for k in ks if self.c[k] >= t], default=None)
        if hi is None:
            hi = int(self.rpc("eth_blockNumber", []), 16)
        self.ts(lo)
        while hi - lo > 1:
            tl, th = self.c[lo], self.ts(hi)
            g = lo + int((t - tl) * (hi - lo) / max(1, th - tl))
            g = min(hi - 1, max(lo + 1, g)) if hi - lo > 64 else (lo + hi) // 2
            if self.ts(g) >= t:
                hi = g
            else:
                lo = g
        return hi

    def save(self) -> None:
        self.path.write_text(json.dumps({str(k): v for k, v in sorted(self.c.items())}))


def noon_windows() -> list[tuple[str, int, int]]:
    out, d = [], date(2025, 7, 1)
    while d < date(2026, 12, 20):
        noon = datetime(d.year, d.month, d.day, 12, 0, tzinfo=NY)
        a, b = noon - timedelta(minutes=10), noon + timedelta(minutes=10)
        out.append((d.isoformat(), int(a.timestamp()), int(b.timestamp())))
        d += timedelta(days=1)
    return out


def cmd_window(rpc: Rpc) -> None:
    cs = contracts(rpc)
    addr = {c["aggregator"].lower(): a for a, c in cs.items()}
    clock = Clock(rpc, LOCAL / "block_ts.json")
    pdir = LOCAL / "noon_parts"
    pdir.mkdir(parents=True, exist_ok=True)
    for i, (day, a, b) in enumerate(noon_windows()):
        pp = pdir / f"{day}.parquet"
        if pp.exists():
            continue
        b0, b1 = clock.block_at(a), clock.block_at(b + 1) - 1          # blocks with a <= timestamp <= b
        rows = []
        lo = b0
        while lo <= b1:
            hi = min(b1, lo + 9)
            for lg in rpc("eth_getLogs", [{"fromBlock": hex(lo), "toBlock": hex(hi), "address": list(addr),
                                           "topics": [ANSWER_UPDATED]}]) or []:
                asset = addr[lg["address"].lower()]
                rows.append({"asset": asset, "ts_unix": int(lg["data"][2:66], 16),
                             "price": _signed(int(lg["topics"][1], 16)) / 10 ** cs[asset]["decimals"],
                             "round_id": int(lg["topics"][2], 16), "block_number": int(lg["blockNumber"], 16),
                             "log_index": int(lg["logIndex"], 16)})
            lo = hi + 1
        pd.DataFrame(rows, columns=["asset", "ts_unix", "price", "round_id", "block_number", "log_index"]).to_parquet(pp)
        if i % 20 == 0:
            clock.save()
            print(f"  {day}: blocks {b0:,}..{b1:,}, {len(rows)} updates, calls {rpc.calls}", flush=True)
    clock.save()


# ------------------------------------------------------------------------------------------------ step 3: build
def cmd_build(out: Path) -> None:
    cs = json.loads((LOCAL / "contracts.json").read_text())
    out.mkdir(parents=True, exist_ok=True)
    grid = np.arange(T0 + 300, T1 + 1, 300)
    frames, summary = [], {}
    days = noon_windows()
    missing = [d for d, _, _ in days if not (LOCAL / "noon_parts" / f"{d}.parquet").exists()]
    if missing:
        raise SystemExit(f"{len(missing)} noon windows not fetched yet (first {missing[0]}): run the window step first")
    win = pd.concat([pd.read_parquet(p) for p in sorted((LOCAL / "noon_parts").glob("*.parquet"))], ignore_index=True)
    for asset, c in cs.items():
        r = pd.read_parquet(LOCAL / f"rounds_{asset}.parquet").dropna(subset=["updated_at"])
        r = r.astype({"updated_at": "int64", "answer": "int64"}).sort_values("round_id")
        r["price"] = r["answer"] / 10 ** c["decimals"]
        ts = r["updated_at"].to_numpy()
        inside = r[(r.updated_at >= T0) & (r.updated_at < T1)]
        idx = np.searchsorted(ts, grid, side="right") - 1              # last update with updatedAt <= grid point
        n = np.diff(np.searchsorted(ts, np.concatenate([[T0], grid]), side="right"))
        g = pd.DataFrame({"asset": asset, "ts_unix": grid, "price": r["price"].to_numpy()[idx], "n_updates": n})
        frames.append(g)
        gaps = np.diff(inside["updated_at"].to_numpy())
        w = win[win.asset == asset]
        no_upd = [d for d, a, b in days if not ((w.ts_unix >= a) & (w.ts_unix <= b)).any()]
        # cross-check: logs in the windows vs the rounds read through the proxy
        m = w.merge(r[["round_id", "updated_at", "price"]], on="round_id", how="left", suffixes=("", "_r"))
        summary[asset] = {
            "proxy": c["proxy"], "aggregator": c["aggregator"], "phase": c["phase"], "decimals": c["decimals"],
            "description": c["description"],
            "rounds_in_period": int(len(inside)), "first_round": int(inside.round_id.min()),
            "last_round": int(inside.round_id.max()),
            "median_gap_s": float(np.median(gaps)), "p90_gap_s": float(np.percentile(gaps, 90)),
            "max_gap_s": int(gaps.max()), "gaps_over_5m": int((gaps > 300).sum()),
            "five_min_rows": int(len(g)), "five_min_intervals_without_update": int((n == 0).sum()),
            "noon_window_rows": int(len(w)), "days": len(days), "days_without_update_near_noon": len(no_upd),
            "days_without_update_list": no_upd[:20],
            "window_rows_matching_rounds": int(((m.updated_at == m.ts_unix) & (abs(m.price - m.price_r) < 1e-9)).sum()),
            "nonpositive_answers": int((inside.answer <= 0).sum()),
            "answered_in_round_mismatch": int((inside.answered_in_round != inside.round_id).sum()),
        }
    five = pd.concat(frames, ignore_index=True)
    five.to_csv(out / "chainlink_5m.csv.gz", index=False, float_format="%.8f", compression="gzip")
    win = win.sort_values(["asset", "ts_unix", "round_id"])[["asset", "ts_unix", "price", "round_id", "block_number"]]
    win.to_csv(out / "chainlink_noon_window.csv.gz", index=False, float_format="%.8f", compression="gzip")
    (out / "chainlink_summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=["rounds", "window", "build"])
    ap.add_argument("--out", default="docs/wallet_research/w4_spot")
    a = ap.parse_args()
    if a.step == "build":
        cmd_build(Path(a.out))
        return 0
    url = os.environ.get("POLYGON_RPC_URL")
    if not url:
        print("POLYGON_RPC_URL is not set")
        return 2
    rpc = Rpc(url, min_gap=0.2)
    if rpc("eth_chainId", []) != "0x89":
        print("not Polygon mainnet")
        return 2
    LOCAL.mkdir(parents=True, exist_ok=True)
    (cmd_rounds if a.step == "rounds" else cmd_window)(rpc)
    print(f"rpc calls {rpc.calls}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
