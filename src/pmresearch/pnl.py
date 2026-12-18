"""Per-wallet cash-flow ledger and PnL engine.

Cash flows are kept in separate categories so that capital movements are never mistaken for profit:

  category    kinds                                         counts toward PnL?
  ----------  --------------------------------------------  -------------------------------------------
  external    DEPOSIT, WITHDRAWAL, TRANSFER_IN, TRANSFER_OUT never (capital, not profit)
  trading     TRADE_BUY, TRADE_SELL, SPLIT, MERGE           realized PnL on SELL / MERGE
  settlement  REDEEM, SETTLEMENT (resolved, unredeemed)     payout (winner=1, loser=0) minus cost basis
  income      REWARD, MAKER_REBATE, TAKER_REBATE,           yes, reported separately (pnl.include_income_in_total)
              REFERRAL_REWARD, YIELD
  fee         FEE                                           yes (negative), ALWAYS also reported separately
  unmodeled   CONVERSION, MIGRATION, DIRECTIONAL_*, ...     no; counted and reported for review

Realized PnL is computed with FIFO lots and with average cost simultaneously.
Unrealized PnL = qty * mark - remaining cost basis (unresolved markets only).

Identity checked in tests:  total_pnl == sum(non-external cash flows) + value of holdings
(holdings valued at mark, or 1/0 when resolved).

Fees (never netted silently): trades are booked at their gross amount (size * price) and fees as separate FEE
events, chosen per (wallet, tx) by source priority:
  1. chain   OrderFilled V2 `fee` (collateral, charged to the order's `maker`; ctf-exchange-v2 Trading.sol) and
             OrderFilled V1 `fee` (collateral when the maker sells; shares valued at the fill price when it buys)
  2. api     fee fields on activity rows, then on trade rows (field names `fee_usdc` / `fee` are UNVERIFIED: the
             official v2 Trade and TradeActivity models have no fee field). Such amounts are taken as fee-EXCLUSIVE.
  3. implied live /v2/activity TRADE rows carry no fee field, but their `usdc_size` INCLUDES the fee: a BUY pays
             size * price + fee, a SELL receives size * price - fee (checked 2026-12-17: for a fully fetched wallet the
             sum of these differences equals user-stats `fees_paid` to the cent). The difference is booked as
             FEE:activity_implied and the trade at size * price, so the net cash flow is unchanged and a chain fee for
             the same transaction replaces it instead of adding to it.
The summary reports `fees` with a per-source split (`fees_chain`, `fees_api`), `fee_basis`, the share of trade
events that have fee information (`fee_coverage`) and pre-fee totals (`total_pnl_gross_*`).
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from pmresearch.progress import PROGRESS

INCOME_TYPES = {"REWARD", "MAKER_REBATE", "TAKER_REBATE", "REFERRAL_REWARD", "YIELD"}
UNMODELED_TYPES = {"CONVERSION", "MIGRATION", "DIRECTIONAL_SPLIT", "DIRECTIONAL_MERGE", "THRESHOLD_COMPOSE",
                   "THRESHOLD_DECOMPOSE"}
KIND_ORDER = {"DEPOSIT": 0, "TRANSFER_IN": 1, "SPLIT": 2, "TRADE_BUY": 3, "TRADE_SELL": 4, "MERGE": 5, "FEE": 6,
              "REDEEM": 7, "INCOME": 8, "UNMODELED": 9, "WITHDRAWAL": 10, "TRANSFER_OUT": 11}
CATEGORY = {"DEPOSIT": "external", "WITHDRAWAL": "external", "TRANSFER_IN": "external", "TRANSFER_OUT": "external",
            "TRADE_BUY": "trading", "TRADE_SELL": "trading", "SPLIT": "trading", "MERGE": "trading",
            "REDEEM": "settlement", "SETTLEMENT": "settlement", "INCOME": "income", "FEE": "fee",
            "UNMODELED": "unmodeled"}
EPS = 1e-9


# ----------------------------------------------------------------------------- event building
def _num(v, default=0.0) -> float:
    try:
        f = float(v)
        return default if np.isnan(f) else f
    except (TypeError, ValueError):
        return default


def implied_activity_fees(activity: pd.DataFrame) -> pd.Series:
    """Fee contained in each activity TRADE row's usdc_size (see module docstring), for rows without an explicit
    fee field: BUY usdc_size - size * price, SELL size * price - usdc_size, floored at 0. NaN where not derivable."""
    out = pd.Series(np.nan, index=activity.index, dtype=float)
    if activity.empty or not {"type", "side", "size", "price", "usdc_size"}.issubset(activity.columns):
        return out
    size = pd.to_numeric(activity["size"], errors="coerce")
    price = pd.to_numeric(activity["price"], errors="coerce")
    usdc = pd.to_numeric(activity["usdc_size"], errors="coerce")
    side = activity["side"].astype(str).str.upper()
    gross = size * price
    diff = np.where(side == "BUY", usdc - gross, gross - usdc)
    explicit = (pd.to_numeric(activity["fee_usdc"], errors="coerce").notna() if "fee_usdc" in activity
                else pd.Series(False, index=activity.index))
    ok = ((activity["type"].astype(str).str.upper() == "TRADE") & side.isin(["BUY", "SELL"]) & (size > 0)
          & price.notna() & (usdc > 0) & ~explicit)
    out[ok] = np.clip(diff[ok.to_numpy()], 0.0, None)
    return out


def events_from_activity(activity: pd.DataFrame) -> pd.DataFrame:
    """Map Data API activity rows to canonical ledger events. TRADE amounts are booked net of any implied fee
    (column fee_implied_usdc, added by build_events), i.e. at size * price."""
    rows = []
    for a in activity.to_dict("records"):
        typ = str(a.get("type") or "").upper()
        side = str(a.get("side") or "").upper()
        size, usdc = _num(a.get("size")), _num(a.get("usdc_size"))
        price = _num(a.get("price"), np.nan)
        if usdc == 0 and size and not np.isnan(price):
            usdc = size * price
        implied = _num(a.get("fee_implied_usdc"))
        if typ == "TRADE" and implied > 0:
            usdc = usdc - implied if side == "BUY" else usdc + implied
        base = {"wallet": str(a.get("wallet", "")).lower(), "ts_unix": int(_num(a.get("ts_unix"))),
                "condition_id": a.get("condition_id"), "token_id": a.get("token_id") or None,
                "outcome_index": a.get("outcome_index"), "ref_uid": a.get("activity_uid"), "subtype": typ}
        if typ == "TRADE":
            kind = "TRADE_BUY" if side == "BUY" else "TRADE_SELL"
            rows.append({**base, "kind": kind, "qty": size, "usdc": usdc})
        elif typ in ("SPLIT", "MERGE"):
            rows.append({**base, "kind": typ, "qty": size or usdc, "usdc": usdc or size})
        elif typ == "REDEEM":
            rows.append({**base, "kind": "REDEEM", "qty": size, "usdc": usdc})
        elif typ == "DEPOSIT":
            rows.append({**base, "kind": "DEPOSIT", "qty": 0.0, "usdc": usdc or size})
        elif typ == "WITHDRAWAL":
            rows.append({**base, "kind": "WITHDRAWAL", "qty": 0.0, "usdc": usdc or size})
        elif typ == "TIP":  # py-sdk TipSide IN/OUT: wallet-to-wallet value transfer, not PnL
            rows.append({**base, "kind": "TRANSFER_IN" if side == "IN" else "TRANSFER_OUT", "qty": 0.0,
                         "usdc": usdc or size})
        elif typ in ("TRANSFER_IN", "TRANSFER_OUT"):
            rows.append({**base, "kind": typ, "qty": 0.0, "usdc": usdc or size})
        elif typ in INCOME_TYPES:
            rows.append({**base, "kind": "INCOME", "qty": 0.0, "usdc": usdc or size})
        else:
            rows.append({**base, "kind": "UNMODELED", "qty": size, "usdc": usdc})
    return pd.DataFrame(rows)


def events_from_trades(trades: pd.DataFrame, with_fees: bool = False) -> pd.DataFrame:
    """Trade rows -> TRADE_BUY/TRADE_SELL events. Fees are booked by fee_events (with_fees kept for callers that
    use trades alone without build_events)."""
    rows = []
    for t in trades.to_dict("records"):
        size, price = _num(t.get("size")), _num(t.get("price"))
        base = {"wallet": str(t.get("wallet", "")).lower(), "ts_unix": int(_num(t.get("ts_unix"))),
                "condition_id": t.get("condition_id"), "token_id": t.get("token_id"),
                "outcome_index": t.get("outcome_index"), "ref_uid": t.get("trade_uid"), "subtype": "TRADE"}
        kind = "TRADE_BUY" if str(t.get("side")).upper() == "BUY" else "TRADE_SELL"
        rows.append({**base, "kind": kind, "qty": size, "usdc": size * price})
        fee = _num(t.get("fee_usdc"))
        if with_fees and fee > 0:
            rows.append({**base, "kind": "FEE", "qty": 0.0, "usdc": fee, "subtype": "FEE:api_trades"})
    return pd.DataFrame(rows)


def chain_fee_rows(chain_logs: pd.DataFrame | None, trades: pd.DataFrame | None = None,
                   activity: pd.DataFrame | None = None) -> pd.DataFrame:
    """Fee rows from decoded chain_logs OrderFilled events: wallet (= the order's maker), tx_hash, fee_usdc, ts_unix.
    ts comes from block_ts_unix, else from a trade/activity row of the same wallet+tx; rows without either are
    returned with ts_unix NaN (reported as unplaced, not booked)."""
    cols = ["wallet", "tx_hash", "log_index", "fee_usdc", "ts_unix", "token_id", "source"]
    if chain_logs is None or chain_logs.empty:
        return pd.DataFrame(columns=cols)
    import json
    rows = []
    for r in chain_logs[chain_logs["event_name"].isin(["order_filled_v2", "order_filled_v1"])].to_dict("records"):
        d = json.loads(r.get("decoded_json") or "{}")
        fee = d.get("fee_usdc")
        if fee is None and d.get("fee_shares") is not None and d.get("price") is not None:
            fee = float(d["fee_shares"]) * float(d["price"])      # V1 BUY: fee taken in shares, valued at fill price
            src = "chain_v1_shares_valued"
        else:
            src = "chain_v2" if r["event_name"] == "order_filled_v2" else "chain_v1"
        if fee is None:
            continue
        ts = r.get("block_ts_unix")
        rows.append({"wallet": str(d.get("maker") or "").lower(), "tx_hash": str(r.get("tx_hash") or "").lower(),
                     "log_index": r.get("log_index"), "fee_usdc": float(fee),
                     "ts_unix": None if ts is None or (isinstance(ts, float) and np.isnan(ts)) else int(ts),
                     "token_id": d.get("token_id"), "source": src})
    df = pd.DataFrame(rows, columns=cols)
    if df.empty:
        return df
    lookup = {}
    for frame in (trades, activity):
        if frame is not None and not frame.empty and "tx_hash" in frame:
            for w, tx, ts in zip(frame["wallet"].astype(str).str.lower(), frame["tx_hash"].astype(str).str.lower(),
                                 frame["ts_unix"]):
                if pd.notna(ts):
                    lookup.setdefault((w, tx), int(ts))
    df["ts_unix"] = [t if pd.notna(t) else lookup.get((w, tx))
                     for t, w, tx in zip(df["ts_unix"], df["wallet"], df["tx_hash"])]
    return df


def fee_events(activity: pd.DataFrame | None, trades: pd.DataFrame | None,
               chain_fees: pd.DataFrame | None = None) -> tuple[pd.DataFrame, dict]:
    """FEE events chosen per (wallet, tx_hash) by source priority chain > activity > trades (no double counting).
    Returns (events, info) where info has per-wallet counts used for fee_coverage."""
    out, seen = [], set()
    info: dict[str, dict] = defaultdict(lambda: defaultdict(float))
    if chain_fees is not None and not chain_fees.empty:
        for r in chain_fees.to_dict("records"):
            w, tx = str(r["wallet"]).lower(), str(r["tx_hash"]).lower()
            if r.get("ts_unix") is None or r["ts_unix"] != r["ts_unix"]:
                info[w]["fees_unplaced"] += float(r["fee_usdc"])
                continue
            seen.add((w, tx))
            out.append({"wallet": w, "ts_unix": int(r["ts_unix"]), "condition_id": None,
                        "token_id": r.get("token_id"), "outcome_index": None,
                        "ref_uid": f"{tx}:{r.get('log_index')}", "subtype": f"FEE:{r.get('source', 'chain')}",
                        "kind": "FEE", "qty": 0.0, "usdc": float(r["fee_usdc"])})
    for label, frame, uid, col in (("api_activity", activity, "activity_uid", "fee_usdc"),
                                   ("api_trades", trades, "trade_uid", "fee_usdc"),
                                   ("activity_implied", activity, "activity_uid", "fee_implied_usdc")):
        if frame is None or frame.empty or col not in frame:
            continue
        api_seen = set()
        for r in frame.to_dict("records"):
            fee = r.get(col)
            if not pd.notna(fee):
                continue
            w, tx = str(r.get("wallet", "")).lower(), str(r.get("tx_hash") or "").lower()
            key = (w, tx) if tx else (w, r.get(uid))
            if key in seen:
                continue                     # a higher-priority source already booked this transaction
            api_seen.add(key)
            if _num(fee) <= 0:
                continue
            out.append({"wallet": w, "ts_unix": int(_num(r.get("ts_unix"))), "condition_id": r.get("condition_id"),
                        "token_id": r.get("token_id"), "outcome_index": r.get("outcome_index"),
                        "ref_uid": r.get(uid), "subtype": f"FEE:{label}", "kind": "FEE", "qty": 0.0,
                        "usdc": _num(fee)})
        seen |= api_seen
    # fee coverage: trade events whose transaction has fee information from any source
    tr = activity if activity is not None and not activity.empty else trades
    if tr is not None and not tr.empty:
        is_trade = (tr["type"].astype(str).str.upper() == "TRADE") if "type" in tr else pd.Series(True, index=tr.index)
        for w, tx in zip(tr.loc[is_trade, "wallet"].astype(str).str.lower(),
                         tr.loc[is_trade, "tx_hash"].astype(str).str.lower() if "tx_hash" in tr
                         else [""] * int(is_trade.sum())):
            info[w]["trade_events"] += 1
            if (w, tx) in seen:
                info[w]["trade_events_with_fee_info"] += 1
    return pd.DataFrame(out), {k: dict(v) for k, v in info.items()}


def build_events(activity: pd.DataFrame | None = None, trades: pd.DataFrame | None = None,
                 transfers: pd.DataFrame | None = None, chain_fees: pd.DataFrame | None = None) -> pd.DataFrame:
    """Prefer activity (it contains TRADE plus splits/merges/redeems/deposits); fall back to trades only.
    Fees are booked from chain OrderFilled fees and API fee fields whichever event source is used (fee_events).
    `transfers` (optional, e.g. from chain/Blockscout): wallet, ts_unix, direction in|out, amount, kind.
    The returned frame carries per-wallet fee coverage in .attrs['fee_info']."""
    parts = []
    if activity is not None and not activity.empty:
        activity = activity.assign(fee_implied_usdc=implied_activity_fees(activity))
        parts.append(events_from_activity(activity))
    elif trades is not None and not trades.empty:
        parts.append(events_from_trades(trades))
    fev, finfo = fee_events(activity, trades, chain_fees)
    if not fev.empty:
        parts.append(fev)
    if transfers is not None and not transfers.empty:
        t = transfers.copy()
        kind = t.get("kind")
        if kind is None:
            kind = np.where(t["direction"] == "in", "TRANSFER_IN", "TRANSFER_OUT")
        parts.append(pd.DataFrame({"wallet": t["wallet"].str.lower(), "ts_unix": t["ts_unix"].astype(int),
                                   "condition_id": None, "token_id": None, "outcome_index": None,
                                   "ref_uid": t.get("tx_hash"), "subtype": "TRANSFER", "kind": kind,
                                   "qty": 0.0, "usdc": t["amount"].astype(float)}))
    if not parts:
        return pd.DataFrame(columns=["wallet", "ts_unix", "kind", "condition_id", "token_id", "qty", "usdc"])
    ev = pd.concat(parts, ignore_index=True)
    ev["_o"] = ev["kind"].map(KIND_ORDER).fillna(99)
    ev = ev.sort_values(["wallet", "ts_unix", "_o"], kind="stable").drop(columns="_o").reset_index(drop=True)
    ev.attrs["fee_info"] = finfo
    return ev


def unlisted_split_events(events: pd.DataFrame, cond_tokens: dict, tol: float = 1e-6,
                          skip_conditions: set | None = None) -> tuple[pd.DataFrame, dict]:
    """SPLIT events the activity feed does not list, inferred from shares that were disposed of but never acquired.

    Seen 2026-12-17: market-making wallets split $1 into both outcomes of a short Crypto market, sell one side and
    redeem the rest, but /v2/activity listed 363 SPLIT rows for one such wallet across 16,141 markets. Without the
    split the ledger books every sale and redemption against zero cost. The API's own positions price the two
    outcomes of such a market at e.g. 0.505 + 0.495 = $1.00 a set, and its realized PnL matches a $1 split exactly.

    Per wallet and market (two-outcome markets with known tokens), each token's running balance is followed in time
    order: buys and splits add; sells, merges and the token's own redeem rows remove. The shortfall of a token is
    the deepest its balance went below zero. When both outcomes fall short, at least min(shortfalls) complete sets
    were acquired off the feed: one SPLIT of that many sets at $1 is inferred just before the first shortfall
    (subtype SPLIT:inferred). A shortfall on one side only is left as it is (anomaly). Returns (events, stats)."""
    cols = ["wallet", "ts_unix", "kind", "condition_id", "token_id", "outcome_index", "qty", "usdc", "ref_uid", "subtype"]
    if events is None or events.empty:
        return pd.DataFrame(columns=cols), {}
    out, stats = [], defaultdict(lambda: defaultdict(float))
    ev = events[events["kind"].isin(["TRADE_BUY", "TRADE_SELL", "SPLIT", "MERGE", "REDEEM"])]
    for (w, cid), g in ev.groupby(["wallet", "condition_id"], sort=False):
        toks = [str(t) for t in (cond_tokens.get(cid) or [])]
        if len(toks) != 2 or (skip_conditions and cid in skip_conditions):
            continue
        bal = {t: 0.0 for t in toks}
        low = {t: 0.0 for t in toks}
        first_short = None
        for e in g.sort_values("ts_unix", kind="stable").to_dict("records"):
            kind, q = e["kind"], _num(e["qty"])
            tok = str(e["token_id"]) if e.get("token_id") else None
            if kind == "TRADE_BUY" and tok in bal:
                bal[tok] += q
            elif kind == "TRADE_SELL" and tok in bal:
                bal[tok] -= q
            elif kind == "SPLIT":
                for t in toks:
                    bal[t] += q
            elif kind == "MERGE":
                for t in toks:
                    bal[t] -= q
            elif kind == "REDEEM" and tok in bal:
                bal[tok] -= q
            for t in toks:
                if bal[t] < low[t] - tol:
                    low[t] = bal[t]
                    if first_short is None:
                        first_short = int(e["ts_unix"])
        short = {t: -low[t] for t in toks}
        # min, not max: checked 2026-12-17 on 30 wallets against the API's economic_pnl, min left every wallet that
        # already reconciled unchanged; inferring the larger shortfall (or any one-sided one) broke some of them
        sets = min(short.values())
        if sets > tol and first_short is not None:
            out.append({"wallet": w, "ts_unix": first_short - 1, "kind": "SPLIT", "condition_id": cid,
                        "token_id": None, "outcome_index": None, "qty": sets, "usdc": sets,
                        "ref_uid": f"inferred:{cid}", "subtype": "SPLIT:inferred"})
            stats[w]["inferred_split_markets"] += 1
            stats[w]["inferred_split_usdc"] += sets
        if max(short.values()) - max(sets, 0.0) > tol:
            stats[w]["one_sided_shortfall_markets"] += 1
    return pd.DataFrame(out, columns=cols), {k: dict(v) for k, v in stats.items()}


# ----------------------------------------------------------------------------- ledger
@dataclass
class TokenBook:
    lots: deque = field(default_factory=deque)  # [qty, unit_cost, open_ts]
    avg_qty: float = 0.0
    avg_cost_total: float = 0.0

    @property
    def qty(self) -> float:
        return sum(l[0] for l in self.lots)

    @property
    def fifo_cost(self) -> float:
        return sum(l[0] * l[1] for l in self.lots)

    def add(self, qty: float, unit_cost: float, ts: int) -> None:
        if qty <= EPS:
            return
        self.lots.append([qty, unit_cost, ts])
        self.avg_qty += qty
        self.avg_cost_total += qty * unit_cost

    def remove(self, qty: float, ts: int) -> tuple[float, float, float, list]:
        """Remove qty. Returns (matched_qty, fifo_cost, avg_cost, closed_lot_pieces)."""
        matched = min(qty, self.qty)
        need, fifo_cost, pieces = matched, 0.0, []
        while need > EPS and self.lots:
            lot = self.lots[0]
            take = min(lot[0], need)
            fifo_cost += take * lot[1]
            pieces.append((take, lot[1], lot[2], ts))
            lot[0] -= take
            need -= take
            if lot[0] <= EPS:
                self.lots.popleft()
        avg_unit = self.avg_cost_total / self.avg_qty if self.avg_qty > EPS else 0.0
        avg_cost = matched * avg_unit
        self.avg_qty = max(0.0, self.avg_qty - matched)
        self.avg_cost_total = max(0.0, self.avg_cost_total - avg_cost) if self.avg_qty > EPS else 0.0
        return matched, fifo_cost, avg_cost, pieces


@dataclass
class LedgerResult:
    ledger: pd.DataFrame
    summary: pd.DataFrame
    closed_lots: pd.DataFrame
    open_positions: pd.DataFrame


def _tokens_for(condition_id, token_id, outcome_index, cond_tokens: dict) -> list[str]:
    toks = cond_tokens.get(condition_id)
    if toks:
        return list(toks)
    if token_id:
        return [str(token_id)]
    return [f"{condition_id}#0", f"{condition_id}#1"]  # pseudo ids when market metadata is missing


def run_ledger(events: pd.DataFrame, cond_tokens: dict | None = None, winners: dict | None = None,
               marks: dict | None = None, include_income: bool = True, infer_splits: bool = True,
               neg_risk: set | None = None) -> LedgerResult:
    """cond_tokens: condition_id -> [token_id,...]; winners: token_id -> True/False (resolved markets);
    marks: token_id -> price for unresolved holdings. infer_splits: add SPLITs the feed does not list
    (unlisted_split_events), except in `neg_risk` markets, where conversions between the event's markets also
    leave such shortfalls (one wallet's inferred splits fell 99% on neg-risk markets and overshot the API by
    -253%); the summary reports inferred_split_markets / inferred_split_usdc."""
    cond_tokens, winners, marks = cond_tokens or {}, winners or {}, marks or {}
    fee_info = events.attrs.get("fee_info", {}) if hasattr(events, "attrs") else {}
    inferred: dict = {}
    if infer_splits and cond_tokens and not events.empty:
        extra, inferred = unlisted_split_events(events, cond_tokens, skip_conditions=neg_risk)
        if not extra.empty:
            events = pd.concat([events, extra], ignore_index=True)
            events["_o"] = events["kind"].map(KIND_ORDER).fillna(99)
            events = (events.sort_values(["wallet", "ts_unix", "_o"], kind="stable").drop(columns="_o")
                      .reset_index(drop=True))
    led, lots_out, open_rows, summaries = [], [], [], []
    groups = list(events.groupby("wallet", sort=False))
    for wallet, ev in PROGRESS.iterate(groups, "ledger wallets", detail=lambda g: g[0][:10]):
        prog, n_ev = PROGRESS.current(), len(ev)
        books: dict[str, TokenBook] = defaultdict(TokenBook)
        tok_cond: dict[str, str] = {}
        fees_by_token: dict[str, float] = defaultdict(float)
        acquired_by_token: dict[str, float] = defaultdict(float)
        s = defaultdict(float)
        anomalies = 0
        for j, e in enumerate(ev.to_dict("records")):
            if j % 50_000 == 0 and n_ev > 50_000:
                PROGRESS.step(prog, detail=f"{wallet[:10]} {j:,}/{n_ev:,} events")
            kind, ts, qty, usdc = e["kind"], int(e["ts_unix"]), _num(e["qty"]), _num(e["usdc"])
            cid, tok = e.get("condition_id"), (str(e["token_id"]) if e.get("token_id") else None)
            rec = {"wallet": wallet, "ts_unix": ts, "ref_uid": e.get("ref_uid"), "kind": kind,
                   "category": CATEGORY[kind], "condition_id": cid, "token_id": tok, "qty_delta": 0.0,
                   "cash_flow_usdc": 0.0, "realized_fifo": 0.0, "realized_avg": 0.0, "note": ""}
            if tok and cid:
                tok_cond[tok] = cid
            if kind == "TRADE_BUY":
                if qty > EPS:
                    books[tok].add(qty, usdc / qty, ts)
                    acquired_by_token[tok] += qty
                rec.update(qty_delta=qty, cash_flow_usdc=-usdc)
            elif kind == "TRADE_SELL":
                matched, fc, ac, pieces = books[tok].remove(qty, ts)
                frac = matched / qty if qty > EPS else 0.0
                proceeds = usdc * frac
                rec.update(qty_delta=-qty, cash_flow_usdc=usdc, realized_fifo=proceeds - fc, realized_avg=proceeds - ac)
                if qty - matched > 1e-6:
                    anomalies += 1
                    rec["note"] = f"oversell {qty - matched:.6f} unmatched (missing history?)"
                    s["unmatched_sell_proceeds"] += usdc - proceeds
                lots_out += [dict(wallet=wallet, token_id=tok, condition_id=cid, qty=p[0], unit_cost=p[1],
                                  open_ts=p[2], close_ts=p[3], close_kind="SELL", unit_proceeds=usdc / qty)
                             for p in pieces]
            elif kind == "SPLIT":
                toks = _tokens_for(cid, None, None, cond_tokens)
                for t in toks:
                    books[t].add(qty, (usdc / qty) / len(toks) if qty > EPS else 0.0, ts)
                    tok_cond[t] = cid
                    acquired_by_token[t] += qty
                rec.update(qty_delta=qty, cash_flow_usdc=-usdc, note=f"split into {len(toks)} outcomes")
            elif kind == "MERGE":
                toks = _tokens_for(cid, None, None, cond_tokens)
                fc_sum = ac_sum = 0.0
                for t in toks:
                    m, fc, ac, pieces = books[t].remove(qty, ts)
                    fc_sum, ac_sum = fc_sum + fc, ac_sum + ac
                    lots_out += [dict(wallet=wallet, token_id=t, condition_id=cid, qty=p[0], unit_cost=p[1],
                                      open_ts=p[2], close_ts=p[3], close_kind="MERGE", unit_proceeds=1.0 / len(toks))
                                 for p in pieces]
                rec.update(qty_delta=-qty, cash_flow_usdc=usdc, realized_fifo=usdc - fc_sum, realized_avg=usdc - ac_sum)
            elif kind == "REDEEM":
                toks = [t for t, c in tok_cond.items() if c == cid] or _tokens_for(cid, tok, None, cond_tokens)
                fc_sum = ac_sum = 0.0
                for t in toks:
                    q = books[t].qty
                    m, fc, ac, pieces = books[t].remove(q, ts)
                    fc_sum, ac_sum = fc_sum + fc, ac_sum + ac
                    win = winners.get(t)
                    lots_out += [dict(wallet=wallet, token_id=t, condition_id=cid, qty=p[0], unit_cost=p[1],
                                      open_ts=p[2], close_ts=p[3], close_kind="REDEEM",
                                      unit_proceeds=1.0 if win else (0.0 if win is False else np.nan))
                                 for p in pieces]
                rec.update(cash_flow_usdc=usdc, realized_fifo=usdc - fc_sum, realized_avg=usdc - ac_sum)
            elif kind in ("DEPOSIT", "TRANSFER_IN"):
                rec.update(cash_flow_usdc=usdc)
                s["deposits" if kind == "DEPOSIT" else "transfers_in"] += usdc
            elif kind in ("WITHDRAWAL", "TRANSFER_OUT"):
                rec.update(cash_flow_usdc=-usdc)
                s["withdrawals" if kind == "WITHDRAWAL" else "transfers_out"] += usdc
            elif kind == "INCOME":
                rec.update(cash_flow_usdc=usdc, note=e.get("subtype", ""))
                s["income"] += usdc
            elif kind == "FEE":
                rec.update(cash_flow_usdc=-usdc, note=str(e.get("subtype") or "FEE"))
                s["fees"] += usdc
                if e.get("token_id"):
                    fees_by_token[str(e["token_id"])] += usdc
                src = str(e.get("subtype") or "FEE:api").split(":", 1)[-1]
                s["fees_chain" if src.startswith("chain") else "fees_api"] += usdc
            else:
                rec.update(cash_flow_usdc=usdc if e.get("subtype") else 0.0, note=f"unmodeled {e.get('subtype')}")
                s["unmodeled_count"] += 1
                s["unmodeled_cash"] += rec["cash_flow_usdc"]
            cat = rec["category"]
            if cat == "trading":
                s["trading_realized_fifo"] += rec["realized_fifo"]
                s["trading_realized_avg"] += rec["realized_avg"]
            elif cat == "settlement":
                s["settlement_realized_fifo"] += rec["realized_fifo"]
                s["settlement_realized_avg"] += rec["realized_avg"]
            if cat != "external":
                s["non_external_cash"] += rec["cash_flow_usdc"]
            led.append(rec)

        # end of history: resolved-but-unredeemed holdings settle at 1/0; others are marked
        holdings_value = 0.0
        for t, b in books.items():
            q = b.qty
            if q <= EPS:
                continue
            fifo_cost, avg_cost = b.fifo_cost, (b.avg_cost_total if b.avg_qty > EPS else 0.0)
            win = winners.get(t)
            if win is not None:
                val = q * (1.0 if win else 0.0)
                s["settlement_unredeemed_fifo"] += val - fifo_cost
                s["settlement_unredeemed_avg"] += val - avg_cost
                status = "resolved_unredeemed"
            else:
                mark = marks.get(t)
                val = q * mark if mark is not None else np.nan
                if mark is None:
                    s["unmarked_positions"] += 1
                    val_for_pnl = 0.0
                    s["unmarked_cost"] += fifo_cost
                else:
                    val_for_pnl = val
                s["unrealized_fifo"] += (val_for_pnl - fifo_cost) if mark is not None else 0.0
                s["unrealized_avg"] += (val_for_pnl - avg_cost) if mark is not None else 0.0
                # fees paid on positions still open, in proportion to the acquired shares still held (a partly sold
                # position has realized the rest; dust left by rounding carries next to nothing)
                acq = acquired_by_token.get(t, 0.0)
                s["fees_open_positions"] += fees_by_token.get(t, 0.0) * (min(1.0, q / acq) if acq > EPS else 1.0)
                status = "open"
            holdings_value += 0.0 if np.isnan(val) else val
            open_rows.append({"wallet": wallet, "token_id": t, "condition_id": tok_cond.get(t), "qty": q,
                              "fifo_cost": fifo_cost, "avg_cost": avg_cost, "value": val, "status": status})
        inc = s["income"] if include_income else 0.0
        for m in ("fifo", "avg"):
            s[f"realized_{m}"] = s[f"trading_realized_{m}"] + s[f"settlement_realized_{m}"]
            s[f"total_pnl_gross_{m}"] = (s[f"realized_{m}"] + s[f"settlement_unredeemed_{m}"] + s[f"unrealized_{m}"]
                                         + inc)
            s[f"total_pnl_{m}"] = s[f"total_pnl_gross_{m}"] - s["fees"]
        fi = fee_info.get(wallet, {})
        n_tr = fi.get("trade_events", 0.0)
        s["fee_coverage"] = (fi.get("trade_events_with_fee_info", 0.0) / n_tr) if n_tr else (1.0 if s["fees"] else 0.0)
        s["fees_unplaced"] = fi.get("fees_unplaced", 0.0)
        for k in ("inferred_split_markets", "inferred_split_usdc", "one_sided_shortfall_markets"):
            s[k] = (inferred.get(wallet) or {}).get(k, 0.0)
        s["holdings_value"] = holdings_value
        s["net_external"] = s["deposits"] + s["transfers_in"] - s["withdrawals"] - s["transfers_out"]
        s["anomalies"] = anomalies
        summaries.append({"wallet": wallet, **dict(s)})
    summary = pd.DataFrame(summaries).fillna(0.0)
    if not summary.empty:
        for c in ("fees_chain", "fees_api"):
            if c not in summary:
                summary[c] = 0.0
        summary["fee_basis"] = np.select(
            [(summary["fees_chain"] > 0) & (summary["fees_api"] > 0), summary["fees_chain"] > 0,
             summary["fees_api"] > 0, summary["fee_coverage"] > 0],
            ["chain+api", "chain", "api", "reported_zero"], default="unknown")
    ledger = pd.DataFrame(led)
    if not ledger.empty:
        ledger["ts"] = pd.to_datetime(ledger["ts_unix"], unit="s")
    return LedgerResult(ledger, summary, pd.DataFrame(lots_out), pd.DataFrame(open_rows))


def maps_from_markets(markets: pd.DataFrame | None, tokens: pd.DataFrame | None) -> tuple[dict, dict]:
    """condition -> token list, token -> is_winner (resolved only)."""
    cond_tokens, winners = {}, {}
    if tokens is not None and not tokens.empty:
        for cid, grp in tokens.sort_values("outcome_index").groupby("condition_id"):
            cond_tokens[cid] = [str(t) for t in grp["token_id"]]
        for r in tokens.dropna(subset=["is_winner"]).to_dict("records"):
            winners[str(r["token_id"])] = bool(r["is_winner"])
    return cond_tokens, winners


def nearest_user_stats(candidates: list[tuple[pd.Timestamp, dict]], target: pd.Timestamp | None) -> dict | None:
    """From (fetched_at_utc, stats) snapshots of one wallet, the one computed closest to `target` (the positions
    snapshot whose prices mark the open holdings); the latest when there is no target. The API's own computation
    time (all_time_pnl.timestamp, unix s; it recomputes hourly) is used when present, else the fetch time. The
    returned dict carries that time as `_as_of`."""
    if not candidates:
        return None

    def as_of(fetched, stats):
        ts = ((stats or {}).get("all_time_pnl") or {}).get("timestamp")
        try:
            return pd.to_datetime(int(ts), unit="s") if ts is not None else pd.Timestamp(fetched)
        except (TypeError, ValueError):
            return pd.Timestamp(fetched)

    def naive(t):
        t = pd.Timestamp(t)
        return t.tz_convert(None) if t.tzinfo else t

    timed = [(naive(as_of(f, s)), s) for f, s in candidates]
    if target is None or pd.isna(target):
        t, best = max(timed, key=lambda x: x[0])
    else:
        target = naive(target)
        t, best = min(timed, key=lambda x: abs(x[0] - target))
    return {**best, "_as_of": str(t)}


def history_scope(stats: dict | None, history: dict | None, slack_s: int = 86400) -> tuple[bool, str]:
    """Can a ledger built from this fetched history be compared with the API's all-time user-stats?

    Only when the fetch was not cut by a page cap and its covered range starts no later than the wallet's
    join_date (+ slack). `history`: {"covered_from": unix s | None, "truncated": bool, "endpoint": str}."""
    def day(t):
        return pd.to_datetime(int(t), unit="s").strftime("%Y-%m-%d")
    if not history:
        return False, "fetch history unknown (no windowed run recorded)"
    ep = history.get("endpoint", "history")
    if history.get("truncated"):
        return False, f"{ep} fetch cut by the page cap: the oldest history is missing"
    cf = history.get("covered_from")
    if cf is None or (isinstance(cf, float) and np.isnan(cf)):
        return False, f"{ep}: no covered range recorded"
    if int(cf) <= 0:                       # fetched from the very start (since=all): complete whatever the join date
        return True, f"{ep} fetched from the start"
    join = (stats or {}).get("join_date")
    if join is None or (isinstance(join, float) and np.isnan(join)):
        return False, "join_date unknown: cannot tell whether the history is complete"
    if int(cf) > int(join) + slack_s:
        return False, f"{ep} fetched from {day(cf)}, wallet joined {day(join)}: all-time API values cover more"
    return True, f"{ep} fetched from {day(cf)}, wallet joined {day(join)}"


def reconcile(summary: pd.DataFrame, positions: pd.DataFrame | None = None, user_stats: dict | None = None,
              method: str = "fifo", tol_usd: float = 5.0, tol_pct: float = 0.02,
              history: dict | None = None) -> pd.DataFrame:
    """Compare computed PnL with API-reported numbers. Field semantics on the API side are documented only
    by name in official code, so differences are reported, never 'corrected'.

    Every row says whether the comparison is meaningful (`comparable`, `scope_note`): user-stats values are
    all-time, so they are comparable only when `history[wallet]` shows a complete fetch back to the join date
    (history_scope); positions-based values describe currently listed positions only and are never comparable
    with all-time totals. Rows that are not comparable are still reported, for disclosure."""
    rows = []
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    history = history or {}

    def add(wallet, cf, cv, af, av, comparable=True, note=""):
        if av is None or (isinstance(av, float) and np.isnan(av)):
            return
        diff = cv - av
        ok = abs(diff) <= max(tol_usd, tol_pct * max(abs(av), abs(cv)))
        rows.append({"wallet": wallet, "computed_field": cf, "computed_value": cv, "api_field": af,
                     "api_value": av, "diff": diff, "within_tolerance": bool(ok), "computed_at_utc": now,
                     "comparable": bool(comparable), "scope_note": note})

    for r in summary.to_dict("records"):
        w = r["wallet"]
        comp_pos = r[f"realized_{method}"] + r[f"settlement_unredeemed_{method}"] + r[f"unrealized_{method}"]
        if positions is not None and not positions.empty:
            p = positions[positions["wallet"] == w]
            if not p.empty and p["total_pnl"].notna().any():
                add(w, f"realized+unrealized_{method}", comp_pos, "positions.sum(total_pnl)", float(p["total_pnl"].sum()),
                    False, "positions lists current positions only; computed value is all history fetched")
        stats = (user_stats or {}).get(w) if user_stats else None
        if stats:
            atp = stats.get("all_time_pnl") or {}
            ok_scope, note = history_scope(stats, history.get(w))    # user-stats values are all-time
            scope = (ok_scope, note + (f"; user-stats as of {stats['_as_of']}" if stats.get("_as_of") else ""))
            # all_time_pnl.realized_pnl is net of fees (realized_pnl = trade_pnl + fees_paid; fees_paid < 0) and counts
            # resolved positions that were not redeemed yet: its unrealized_pnl leaves them out (checked 2026-12-17 on a
            # wallet with 166 resolved, unredeemed losing tokens: local unrealized without them matched within 0.5%)
            add(w, f"realized_net+unredeemed_{method}",
                r[f"realized_{method}"] - r.get("fees", 0.0) + r.get(f"settlement_unredeemed_{method}", 0.0),
                "user_stats.realized_pnl", atp.get("realized_pnl"), *scope)
            add(w, f"unrealized_{method}", r[f"unrealized_{method}"], "user_stats.unrealized_pnl",
                atp.get("unrealized_pnl"), *scope)
            add(w, "income", r["income"], "user_stats.wallet_income", atp.get("wallet_income"), *scope)
            add(w, f"total_pnl_{method}", r[f"total_pnl_{method}"], "user_stats.economic_pnl", atp.get("economic_pnl"),
                *scope)
            # The API books the entry fees of still-open positions only when they close (an open position's PnL is
            # value - entry cost without fees; checked 2026-12-17: per open market, local - API = the fees paid),
            # while the ledger books fees when paid. Same total on the API's convention:
            add(w, f"total_pnl_{method}+open_position_fees",
                r[f"total_pnl_{method}"] + r.get("fees_open_positions", 0.0), "user_stats.economic_pnl",
                atp.get("economic_pnl"), *scope)
            # fee fields of the official UserPnlPoint model (py-sdk models/data/portfolio.py): compared, never netted
            # the API reports fees paid as negative amounts; the ledger keeps them positive
            if atp.get("fees_paid") is not None:
                add(w, "fees", r.get("fees", 0.0), "-user_stats.fees_paid", -_num(atp.get("fees_paid"), np.nan), *scope)
            elif atp.get("fees") is not None:
                add(w, "fees", r.get("fees", 0.0), "-user_stats.fees", -_num(atp.get("fees"), np.nan), *scope)
        if positions is not None and not positions.empty and "entry_fees_usdc" in positions:
            p = positions[positions["wallet"] == w]
            if not p.empty and p["entry_fees_usdc"].notna().any():
                # disclosure only (entry fees of currently listed positions), so a lower API value is expected
                add(w, "fees", r.get("fees", 0.0), "positions.sum(entry_fees_usdc)",
                    float(p["entry_fees_usdc"].fillna(0).sum()), False,
                    "entry fees of currently listed positions only (disclosure)")
    return pd.DataFrame(rows)
