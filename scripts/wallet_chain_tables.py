"""Wallet research, on-chain check: evidence tables for docs/wallet_research/W2_chain_tables.md (no network).

Reads the outputs of wallet_chain_roles.py, wallet_chain_orders.py (one or more --orders directories) and
wallet_chain_funding.py under --chain, and writes one Markdown file of tables. Every number is computed here from
those files; the hand-written report (W2_chain.md) refers to these tables.

    .venv/bin/python scripts/wallet_chain_tables.py --orders orders_e1 orders_a1 orders_b
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from pmresearch.chain_receipts import infra_addresses
from pmresearch.config import load_config
from pmresearch.profile import _md
from wallet_chain_common import OUT, load_wallets

V3 = "0xe3333700ca9d93003f00f0f71f8515005f6c00aa"


def pct(x, d=0):
    return "" if x is None or (isinstance(x, float) and np.isnan(x)) else f"{100 * x:.{d}f}%"


def short(a: str) -> str:
    return a[:10] if isinstance(a, str) and a.startswith("0x") else a


def roles_tables(chain: Path, wallets: list[dict]) -> list[str]:
    f = pd.read_parquet(chain / "roles_fills.parquet")
    s = pd.read_csv(chain / "roles_summary.csv")
    nm = {w["wallet"]: (w["name"] or w["wallet"][:10]) for w in wallets}
    f["version"] = np.where(f["chain_exchange"] == V3, "v3", f["chain_event"].str[-2:])
    out = ["## Table 1. Maker or taker: inferred (taker-only /v2/trades feed) vs on-chain, per wallet", "",
           "Sample: tier A, up to 10 random active UTC days and 25 random fills per day; tier B, 8 random hours of the "
           "W1 window and 30 random fills per hour. When a unit has more fills than --max-pages reaches, only the part "
           "both feeds cover is used ('units cut'). On-chain role from the wallet's own OrderFilled event (taker = the "
           "event names the emitting exchange as taker). Shares are fill-weighted (weight = fills in the unit / fills "
           "drawn; capped where --max-pages cut a unit), with a 95% interval that treats units as clusters (t, D-1 "
           "df; zero width when every sampled fill has the same role). W1 = W1's estimate (taker-feed rows / "
           "activity fills): tier A over the whole history, tier B over its 3-day window. Net fee = fee charged minus the V1 FeeModule refund, over on-chain "
           "notional.", ""]
    t = s.copy()
    t["wallet"] = [nm.get(w, w[:10]) for w in t["wallet"]]
    ci = lambda p_, lo, hi: f"{pct(p_)} [{pct(lo)}, {pct(hi)}]" if not np.isnan(lo) else pct(p_)  # noqa: E731
    t = t.assign(**{
        "agree": t["agree"].map(lambda x: pct(x, 1)),
        "units cut": t["units_truncated"],
        "taker by fills (chain)": [ci(a, lo, hi) for a, lo, hi in
                                   zip(t["taker_share_chain"], t["taker_share_chain_lo"], t["taker_share_chain_hi"])],
        "W1 est.": t["w1_taker_est"].map(pct),
        "taker by USDC (chain)": [ci(a, lo, hi) for a, lo, hi in zip(t["taker_usdc_share_chain"],
                                                                     t["taker_usdc_share_chain_lo"],
                                                                     t["taker_usdc_share_chain_hi"])],
        "taker net fee": t["fee_rate_taker"].map(lambda x: pct(x, 2)),
        "maker fills with net fee": t["maker_fills_with_fee"],
    })
    out += [_md(t[["wallet", "tier", "code", "unit", "units", "units cut", "resolved", "agree",
                   "taker by fills (chain)", "W1 est.", "taker by USDC (chain)", "taker net fee",
                   "maker fills with net fee"]]), ""]
    ok = f[f["chain_role"].isin(["maker", "taker"])]
    cm = pd.crosstab(ok["inferred"], ok["chain_role"], margins=True)
    out += ["## Table 2. All sampled fills: inferred vs on-chain role", "", _md(cm.reset_index()), ""]
    v = (ok.groupby(["version", "chain_exchange"]).agg(fills=("usdc", "size"), wallets=("wallet", "nunique"),
                                                       first=("ts", "min"), last=("ts", "max"),
                                                       agree=("inferred", lambda x: 0)).reset_index())
    v["agree"] = [pct((ok[ok["chain_exchange"] == e]["inferred"] == ok[ok["chain_exchange"] == e]["chain_role"]).mean(), 1)
                  for e in v["chain_exchange"]]
    v["first"] = pd.to_datetime(v["first"], unit="s").dt.date
    v["last"] = pd.to_datetime(v["last"], unit="s").dt.date
    out += ["## Table 3. Sampled fills by exchange contract", "", _md(v), ""]
    ok = ok.assign(q=pd.to_datetime(ok["ts"], unit="s").dt.to_period("Q").astype(str))
    fee = (ok[ok["ts"] >= 1767225600].groupby(["version", "q", "chain_role"])
           .agg(fills=("usdc", "size"), usdc=("chain_usdc", "sum"), charged=("chain_fee_usd", "sum"),
                net=("chain_fee_net_usd", "sum"), with_net_fee=("chain_fee_net_usd", lambda x: (x > 1e-9).mean()))
           .reset_index())
    fee["charged / USDC"] = (fee["charged"] / fee["usdc"]).map(lambda x: pct(x, 2))
    fee["net / USDC"] = (fee["net"] / fee["usdc"]).map(lambda x: pct(x, 2))
    fee["fills with net fee"] = fee["with_net_fee"].map(pct)
    out += ["## Table 4. Fees on sampled fills from 2026-01 (USD; V1 BUY fees are in shares, valued at the fill price)",
            "", "Before 2026-01 no sampled fill carried a fee. charged = OrderFilled.fee; net = charged minus "
            "FeeRefunded to the same order in the same transaction; usdc = on-chain notional (unweighted sample "
            "sums).", "",
            _md(fee[["version", "q", "chain_role", "fills", "usdc", "charged / USDC", "net / USDC",
                     "fills with net fee"]]), ""]
    ok = ok.assign(unit_id=ok["wallet"] + "|" + ok["day"].astype(str))
    ok = ok.assign(w=ok["day_fills"] / ok.groupby("unit_id")["tx_hash"].transform("size"))
    ok = ok.assign(wu=ok["w"] * ok["chain_usdc"])
    side = ok.groupby(["code", "side", "chain_role"])["wu"].sum().unstack(fill_value=0.0)
    side["taker share of USDC"] = (side.get("taker", 0) / side.sum(axis=1)).map(pct)
    side = side.rename(columns={"maker": "maker USDC (weighted)", "taker": "taker USDC (weighted)"})
    out += ["## Table 5. Taker share of USDC by strategy code and side (fill-weighted sample, all wallets of a code "
            "pooled)", "", _md(side.reset_index()), ""]
    return out


def orders_tables(dirs: list[Path], wallets: list[dict]) -> list[str]:
    nm = {w["wallet"]: (w["name"] or w["wallet"][:10]) for w in wallets}
    summ = pd.concat([pd.read_csv(d / "summary.csv") for d in dirs if (d / "summary.csv").exists()], ignore_index=True)
    mk = pd.concat([pd.read_csv(d / "markets.csv") for d in dirs if (d / "markets.csv").exists()], ignore_index=True)
    od = pd.concat([pd.read_parquet(d / "orders.parquet") for d in dirs if (d / "orders.parquet").exists()],
                   ignore_index=True)
    summ = summ.drop_duplicates("wallet", keep="last")
    summ["wallet_name"] = [nm.get(w, w[:10]) for w in summ["wallet"]]
    out = ["## Table 6. Orders rebuilt from OrderFilled events (all fills of the wallet in the sampled markets)", "",
           "Buy maker share by phase = share of shares bought with resting orders; phases relative to the market's "
           "eventStartTime and endDate (Gamma), only for markets that have both (up/down rounds, daily up/down "
           "markets and, for elPolloLoco, one e-sports match). Order life = last minus first "
           "fill of one order hash (a lower bound on how long it rested). Top counterparty = share of the wallet's "
           "USDC traded against its largest counterparty in these markets.", ""]
    cols = {"maker_share_shares": "maker share (shares)", "buy_maker_share_before_start": "buy maker: before start",
            "buy_maker_share_first_10s": "first 10 s", "buy_maker_share_10s_to_end-60s": "10 s .. end-60 s",
            "buy_maker_share_last_60s": "last 60 s", "buy_maker_share_after_end": "after end",
            "top_counterparty_usdc_share": "top counterparty"}
    t = summ.copy()
    for c in cols:
        t[c] = t[c].map(pct)
    t["maker prices on whole cents"] = t["share_maker_prices_on_cent"].map(pct)
    t = t.rename(columns=cols)
    out += [_md(t[["wallet_name", "code", "markets", "timed_markets", "fills", "orders", "maker_orders",
                   "taker_orders", *cols.values(), "median_fills_per_maker_order", "median_life_secs_maker_order",
                   "maker prices on whole cents", "counterparties", "fee_net_usd"]]), ""]
    # USDC bought by phase (where the money went), up/down codes
    bands = ["buy_usdc_before_start", "buy_usdc_first_10s", "buy_usdc_10s_to_end-60s", "buy_usdc_last_60s",
             "buy_usdc_after_end"]
    ph = summ[["wallet_name", "code", "timed_markets", "buy_usdc_timed"] + bands].copy()
    tot = ph[bands].sum(axis=1)
    for c in bands:
        ph[c] = (ph[c] / tot).map(pct)
    ph = ph[summ["timed_markets"].fillna(0).values > 0]
    out += ["## Table 7. Where the bought USDC sits in the round (rounds with eventStartTime and endDate only)", "",
            _md(ph), ""]
    # per-market detail for up/down rounds
    ud = mk[mk["question"].astype(str).str.contains("Up or Down")].copy()
    keep = ["name", "code", "question", "api_fills", "chain_fills", "pair_cost"]
    for o in ("Up", "Down"):
        for c in (f"first_buy_secs_from_start_{o}", f"maker_share_buy_{o}", f"avg_buy_{o}"):
            if c in ud.columns:
                keep.append(c)
    ud = ud[[c for c in keep if c in ud.columns]].copy()
    for c in [c for c in ud.columns if c.startswith("maker_share_buy_")]:
        ud[c] = ud[c].map(pct)
    ud["name"] = [n if isinstance(n, str) else "" for n in ud["name"]]
    out += ["## Table 8. Up/down rounds in the order sample: first buy of each side and pair cost", "", _md(ud), ""]
    # first leg vs second leg in markets where both outcomes were bought
    fl = pd.concat([pd.read_parquet(d / "fills.parquet") for d in dirs if (d / "fills.parquet").exists()],
                   ignore_index=True)
    fl = fl[fl["side"] == "BUY"]
    first_leg = (fl.sort_values(["block_number", "log_index"]).groupby(["wallet", "condition_id"])["outcome"]
                 .first().to_dict())                     # the first fill on-chain, by block and log index
    rows = []
    for (w, cid), g in od[od["side"] == "BUY"].groupby(["wallet", "condition_id"]):
        if g["outcome"].nunique() != 2:
            continue
        first = first_leg.get((w, cid), g.sort_values("first_ts").iloc[0]["outcome"])
        for leg, x in (("first leg", g[g["outcome"] == first]), ("second leg", g[g["outcome"] != first])):
            rows.append({"wallet": nm.get(w, w[:10]), "code": g["code"].iloc[0], "leg": leg,
                         "maker": float(x.loc[x["role"] == "maker", "shares"].sum()), "all": float(x["shares"].sum())})
    if rows:
        lg = pd.DataFrame(rows).groupby(["wallet", "code", "leg"])[["maker", "all"]].sum().reset_index()
        lg["maker share of shares"] = (lg["maker"] / lg["all"]).map(pct)
        lg["markets"] = [od[(od["wallet"].map(lambda x: nm.get(x, x[:10])) == w)]["condition_id"].nunique()
                         for w in lg["wallet"]]
        out += ["## Table 9. Paired markets: is the first or the second leg bought with resting orders?", "",
                _md(lg[["wallet", "code", "leg", "all", "maker share of shares"]]), ""]
    return out


def e1_tables(d: Path) -> list[str]:
    if not (d / "fills.parquet").exists():
        return []
    f = pd.read_parquet(d / "fills.parquet")
    c = pd.read_csv(d / "counterparties.csv")
    o = pd.read_parquet(d / "orders.parquet")
    out = ["## Table 10. 0x75973c on 2026-07-17: its orders and who filled them", ""]
    r = f.groupby("role").agg(fills=("shares", "size"), shares=("shares", "sum"), usdc=("usdc", "sum")).reset_index()
    out += [_md(r), ""]
    m = c[c["role"] == "maker"].groupby("cp")[["fills", "shares", "usdc"]].sum().sort_values("usdc", ascending=False)
    m["share of maker USDC"] = (m["usdc"] / m["usdc"].sum()).map(lambda x: pct(x, 1))
    out += [f"Maker fills: {int(m['fills'].sum())} against {len(m)} counterparties.", "",
            _md(m.head(6).reset_index()), ""]
    oo = o.sort_values("first_ts")[["outcome", "side", "role", "price", "fills", "shares", "usdc", "life_secs",
                                    "first_secs_from_start", "first_secs_to_end", "won"]]
    out += ["Orders (one row per order hash):", "", _md(oo), ""]
    return out


def funding_tables(d: Path, wallets: list[dict]) -> list[str]:
    if not (d / "owners.csv").exists():
        return []
    own = pd.concat([pd.read_csv(p) for p in (d / "owners.csv", d / "owners_only.csv") if p.exists()],
                    ignore_index=True).drop_duplicates("wallet")
    own["kind"] = own["kind"].str.replace(r"eip1167_proxy:0x44e999d5c2f66ef0861317f9a4805ac2e90aeb4f",
                                          "polymarket_proxy", regex=True)
    out = ["## Table 11. Wallet kind and owner (eth_getCode; Safe getOwners(), owner())", "",
           "polymarket_proxy = EIP-1167 clone of py-sdk proxy_implementation 0x44e999d5 (no readable owner); "
           "erc1967_beacon_proxy = deposit wallet (py-sdk deposit_wallet_beacon); eoa_7702 = an EOA with an "
           "EIP-7702 delegation.", ""]
    k = own.groupby("kind").size().rename("wallets").reset_index()
    out += [_md(k), ""]
    dup = own.assign(o=own["owners"].fillna("").str.split(",")).explode("o")
    dup = dup[dup["o"] != ""].groupby("o")["name"].agg(list)
    shared = dup[dup.map(len) > 1]
    out += [f"Owners shared by two or more sample wallets: {len(shared)}.", ""]
    if len(shared):
        out += [_md(shared.reset_index()), ""]
    out += [_md(own[["name", "code", "kind", "owners"]]), ""]
    if (d / "links.csv").exists() and (d / "groups.md").exists():
        out += ["## Table 12. Funding links (from wallet_chain_funding.py groups.md)", "",
                (d / "groups.md").read_text(encoding="utf-8").split("\n", 2)[-1], ""]
    if (d / "links.csv").exists():
        from wallet_chain_funding import GROUPS
        nm = {w["wallet"].lower(): (w["name"] or w["wallet"][:10]) for w in wallets}
        grp = [{nm.get(m.lower(), m) for m in mem} for mem in GROUPS.values()]
        lk = pd.read_csv(d / "links.csv")
        lk = lk[~lk["how"].str.contains("P2P|small")]
        lk = lk[[not any(a in g_ and b in g_ for g_ in grp) for a, b in zip(lk["a"], lk["b"])]]
        codes = dict(pd.read_csv(d / "cp_code.csv").values) if (d / "cp_code.csv").exists() else {}
        lk = lk.assign(via_kind=lk["via"].map(codes).fillna(""))
        out += ["## Table 13. Other receipt-confirmed links (pairs not inside one W2 group)", "",
                "Shared counterparties marked '(owner)' were reached through a Safe / deposit-wallet owner's own "
                "transfers. Large public addresses (exchange hot wallets, DEX routers, token contracts) also land "
                "here when fewer than 4 sample entities touch them; see W2_chain.md for which are which.", "",
                _md(lk[["a", "b", "how", "via", "via_kind", "n", "usd"]]), ""]
        p, q = d / "pair_classes.csv", d / "cp_profiles.csv"
        if p.exists() and q.exists():
            pc = pd.read_csv(p)
            prof = pd.read_csv(q)
            ents = pc[pc["cp_kind"] == "other"].groupby("cp").agg(
                entities=("entity", "nunique"), transfer_usd=("transfer", "sum"), trade_usd=("trade", "sum"),
                directions=("direction", lambda x: ",".join(sorted(set(x)))))
            prof = prof.join(ents, on="cp")
            prof = prof[prof["entities"].fillna(0) >= 2]
            prof["code"] = prof["cp"].map(codes).fillna("")
            prof["verdict"] = np.where((prof["distinct_cps"] > 40) | (prof["max_recipients_per_tx"] >= 10),
                                       "public (not evidence)", "private (evidence)")
            out += ["## Table 14. Shared counterparties (plain transfers of $1,000+ with 2+ sample entities) and the "
                    "public/private test", "",
                    "distinct_cps = distinct non-Polymarket counterparties in the address's own first 2 pages of "
                    "collateral transfers each way (4,000 transfers read = more exist); max_recipients_per_tx = most "
                    "addresses it paid in one transaction. Public: distinct_cps > 40 or a payout to 10+ addresses.", "",
                    _md(prof.sort_values(["verdict", "entities"], ascending=[True, False])[
                        ["cp", "code", "entities", "directions", "transfer_usd", "transfers_read", "distinct_cps",
                         "max_recipients_per_tx", "verdict"]]), ""]
    return out


def lookup_tables(d: Path, wallets: list[dict]) -> list[str]:
    lk = d / "lookups" / "lookups.csv"
    if not lk.exists():
        return []
    nm = {w["wallet"].lower(): (w["name"] or w["wallet"][:10]) for w in wallets}
    from pmresearch.config import load_config
    from pmresearch.chain_receipts import infra_addresses
    infra = infra_addresses(load_config(None))
    lab = lambda a: nm.get(a) or ("infra:" + infra[a] if a in infra else a)  # noqa: E731
    look = pd.read_csv(lk)
    out = ["## Table 15. Addresses quoted in the report: kind, owner and collateral transfers (archived lookups)", "",
           "Read with wallet_chain_funding.py --lookup (first 3 pages of collateral transfers each way).", ""]
    rows = []
    for a in look["address"]:
        t = pd.read_csv(d / "lookups" / f"{a}.csv")
        trunc = bool(t.get("truncated", pd.Series(dtype=bool)).fillna(False).any())
        t = t[t["direction"].isin(["in", "out"]) & t["ts"].notna()] if "ts" in t else t.iloc[0:0]
        rows.append({"address": a, "transfers_read": len(t), "more_exist": trunc,
                     "first": str(t["ts"].min())[:19] if len(t) else "", "last": str(t["ts"].max())[:19] if len(t) else ""})
    look = look.merge(pd.DataFrame(rows), on="address")
    out += [_md(look), ""]
    for a in look.loc[look["transfers_read"] <= 40, "address"]:
        t = pd.read_csv(d / "lookups" / f"{a}.csv")
        t = t[t["ts"].notna()].sort_values("ts")
        t["from"] = t["from"].map(lab)
        t["to"] = t["to"].map(lab)
        out += [f"Transfers of {a}:", "", _md(t[["ts", "direction", "asset", "value", "from", "to", "tx_hash"]]), ""]
    return out


# W1 table 1 "local ledger" (scripts/wallet_sample.py on the W1 database) for the wallets W1 could not reconcile
W1_LOCAL = {"0x55be7aa03ecfbe37aa5460db791205f7ac9ddca3": 1318432, "0x4a38e6e0330c2463fb5ac2188a620634039abfe8": 855555,
            "0xf705fa045201391d9632b7f3cde06a5e24453ca7": 3578417, "0xd189664c5308903476f9f079820431e4fd7d06f4": 3255576,
            "0xd69be738370bc835e854a447f2a8d96619f91ed8": 782124, "0xbd027484ac08dd72d33de877fdb7b1d1fc59aba7": 680863}


def settlement_tables(d: Path, tier: dict[str, str] | None = None, infra: dict[str, str] | None = None) -> list[str]:
    if not (d / "settlement_summary.csv").exists():
        return []
    sm = pd.read_csv(d / "settlement_summary.csv")
    un = pd.read_csv(d / "settlement_unmatched.csv")
    out = ["## Table 16. Splits, merges, redemptions and conversions: Data API rows vs on-chain settlement flows", "",
           "Settlement flow = a collateral transfer between the wallet and CTF, the NegRiskAdapter or its wrapped "
           "collateral, the V2 collateral adapters, the V3 position manager / modules, the batch redeemer, the "
           "auto-redeem operator, the pUSD contract or the zero address (pUSD mints). chain-only = such a transaction "
           "with no API row of the four types (deposits, withdrawals and pUSD wraps land here); API-only = a paid API "
           "row with no such flow; API-only zero = an API row with amount 0 (no money moves; mostly REDEEM, inferred "
           "to be losing positions, receipts not read). Type check = a random "
           "sample of matched transactions re-classed from the receipt (the contracts' own events, else the wallet's "
           "token and collateral flows) agrees with the API type.", ""]
    cols = ["name", "mode", "settlement_txs_chain", "matched_txs", "chain_only_txs", "api_only_txs",
            "api_only_zero_txs", "type_check", "matched_amount_diff_usd", "api_split_usd", "api_merge_usd",
            "api_redeem_usd", "api_conversion_usd", "chain_only_split_usd", "chain_only_merge_usd",
            "chain_only_redeem_usd", "chain_only_convert_usd"]
    out += [_md(sm[cols]), ""]
    agg = un.groupby(["side", "kind"], dropna=False).agg(txs=("txs", "sum"), usd=("net_usd", "sum")).reset_index()
    out += ["Unmatched transactions by receipt class (all wallets):", "", _md(agg), ""]
    if (d / "cash_pnl.csv").exists():
        cp = pd.read_csv(d / "cash_pnl.csv")
        if "cash_pnl_official_basis" not in cp:        # files written before the income split
            cp["cash_pnl_official_basis"] = cp["cash_pnl"]
        if "deposits_via_bridge" in cp:                # rows written before the column existed had none (checked)
            cp["deposits_via_bridge"] = cp["deposits_via_bridge"].fillna(0.0)
        unl = cp["cash_pnl"] - cp["cash_pnl_official_basis"]
        cp["bound_official_basis"] = cp["cash_pnl_if_unclassified_funding"] - unl
        cp["gap_vs_official"] = (cp["cash_pnl_official_basis"] / cp["official_economic_pnl"] - 1).map(lambda x: pct(x, 2))
        cp["w1_local_ledger"] = cp["wallet"].map(W1_LOCAL)
        lo = cp[["cash_pnl_official_basis", "bound_official_basis"]].min(axis=1)
        hi = cp[["cash_pnl_official_basis", "bound_official_basis"]].max(axis=1)
        cp["official_within_bound"] = (cp["official_economic_pnl"] >= lo - 1) & (cp["official_economic_pnl"] <= hi + 1)
        out += ["## Table 17. Cash-flow PnL on-chain vs the official economic PnL", "",
                "cash_pnl = collateral balance now + value of positions still held (Data API OPEN / REDEEMABLE / "
                "MERGEABLE, one value per token) + withdrawals - deposits. Deposits / withdrawals = plain transfers "
                "(receipt without OrderFilled) with non-Polymarket addresses, plus pUSD mints paid by someone else, "
                "USDC.e minted by the Polygon PoS bridge and unwraps paid to someone else; a payment through the Disperse batch-transfer contract belongs to "
                "the transaction sender. Income = transfers in transactions with a Data API REWARD / REBATE / YIELD / "
                "REFERRAL row (labelled), payments from the Polymarket payout senders in config "
                "chain.ops_payers_observed without such a row (ops_unlabelled) and other payout distributors. The "
                "official economic_pnl counts only the labelled income, so cash_pnl_official_basis = cash_pnl - "
                "ops_unlabelled - other payers, and gap_vs_official uses it. bound = the same with transfers left "
                "unclassified (below the receipt threshold, receipt_min_usd) counted as deposits / withdrawals. "
                "Outcome tokens moved by plain transfer carry their cost in the official numbers but not in cash "
                "(Table 21). The transfers are brought up to date first and the positions and official numbers are read "
                "minutes later in the same run; official_source_block (Table 17b) is the block the official figures "
                "are computed through (for a dormant wallet often its last trade), transfers_last_block the wallet's "
                "newest transfer: neither is a read time. w1_local_ledger: W1 table 1, only for the wallets W1 "
                "could not reconcile.", "",
                _md(cp[["name", "cash_pnl", "cash_pnl_official_basis", "bound_official_basis",
                        "official_economic_pnl", "gap_vs_official", "official_within_bound", "w1_local_ledger",
                        "deposits", "withdrawals", "balance_now", "held_positions", "unclassified_in",
                        "unclassified_out"]]), ""]
        inc_cols = [c for c in ["name", "income_labelled", "api_income_rows_usd", "official_wallet_income",
                                "income_ops_unlabelled", "income_other_payers", "deposits_via_disperse",
                                "deposits_via_pusd_mint", "deposits_via_bridge", "held_positions_undeduplicated",
                                "held_positions",
                                "receipt_min_usd", "transfers_last_block", "official_source_block"] if c in cp]
        out += ["Table 17b. Income, Disperse and bridge deposits, held-position duplicates and snapshot blocks. "
                "held_positions_undeduplicated = the sum over the three status queries as computed before the fix. "
                "deposits_via_bridge = USDC.e minted to the wallet by the zero address (Polygon PoS bridge); only "
                "elPolloLoco has one in any transfer cache, rows from runs before the column existed show 0.",
                "", _md(cp[inc_cols]), ""]
        g = (cp["cash_pnl_official_basis"] / cp["official_economic_pnl"] - 1).abs()
        gb = (cp["bound_official_basis"] / cp["official_economic_pnl"] - 1).abs()
        a = cp["wallet"].str.lower().map(tier or {}).eq("A")

        def counts(x):
            return (f"within 1% {int((x < 0.01).sum())}, within 2% {int((x < 0.02).sum())}, within 5% "
                    f"{int((x < 0.05).sum())}, median absolute gap {pct(float(x.median()), 2)}")
        out += [f"Tier A ({int(a.sum())}), official basis: {counts(g[a])}. Same wallets with unclassified transfers "
                f"counted as deposits / withdrawals instead: {counts(gb[a])}. All {len(cp)} rows incl. the wallets "
                f"W1 excluded: {counts(g)}. Held positions are valued with the Data API, so this is not fully "
                "independent of the official numbers.", ""]
    if (d / "token_transfers.csv").exists():
        tt = pd.read_csv(d / "token_transfers.csv")
        n0 = len(tt)
        tt = tt[~tt["cp"].str.lower().isin(set(infra or {}))]      # e.g. the NegRiskAdapter NO-token burn address
        dropped = n0 - len(tt)
        tt = tt.sort_values("shares", ascending=False)
        tt["first"], tt["last"] = tt["first"].str[:10], tt["last"].str[:10]
        out += ["## Table 20. Outcome-token transfers with non-Polymarket addresses (largest counterparties)", "",
                "trade receipts = shares in the largest transactions whose receipt holds an OrderFilled (V2/V3 "
                "fills move tokens peer to peer); transfer receipts = shares in the largest transactions without "
                "one (only the 5 largest transactions of the 30 largest pairs per direction were read). "
                f"{dropped} rows with configured Polymarket contracts removed (the NegRiskAdapter NO-token burn "
                "address 0xa5ef39c3 receives converted NO tokens: those are neg-risk conversions). The 0xd69be738 "
                "out rows go to contracts 0xd69be7 itself called; the tokens were losing outcomes of resolved "
                "markets.", "",
                _md(tt.groupby("name").head(4)[["name", "direction", "cp", "cp_name", "legs", "shares", "first",
                                                 "last", "shares_in_trade_receipts", "shares_in_transfer_receipts"]]),
                ""]
    return out


def carry_tables(d: Path) -> list[str]:
    if not (d / "wallets.csv").exists():
        return []
    lg = pd.read_csv(d / "legs.csv")
    w = pd.read_csv(d / "wallets.csv")
    lg = lg[lg["plain"]]
    pairs = (lg.groupby(["sender_name", "receiver_name"])
             .agg(txs=("tx_hash", "nunique"), tokens=("token_id", "nunique"), shares=("shares", "sum"),
                  first=("ts", "min"), last=("ts", "max"),
                  pre_close_legs=("phase", lambda x: int((x != "post").sum())),
                  post_close_legs=("phase", lambda x: int((x == "post").sum())),
                  carry_value=("carry_value", "sum"), payout_value=("payout_value", "sum"),
                  avg_missing_legs=("avg_source", lambda x: int((x == "missing").sum())),
                  avg_override_legs=("avg_source", lambda x: int((x == "override").sum())))
             .reset_index().sort_values("first"))
    pairs["first"], pairs["last"] = pairs["first"].str[:10], pairs["last"].str[:10]
    cols = ["name", "carry_in_pre", "carry_out_pre", "payout_in_post", "payout_out_post",
            "predicted_cash_minus_official", "cash_pnl_official_basis", "official_economic_pnl",
            "cash_minus_official", "residual"]
    return ["## Table 21. Outcome tokens moved by plain transfer: cost carried in the official PnL", "",
            "Pairs of wallets (scripts/wallet_chain_carry.py): ERC-1155 transfers whose receipt has no OrderFilled "
            "and no split / merge / redeem / convert event. Before the market's Gamma closedTime the official "
            "numbers move the cost with the tokens (carry = shares x the sender's /v2/positions avg_price); after it "
            "the holder at close is settled at the payout and the receiver's redemption is not counted (payout = "
            "shares x payout). Predicted cash - official = carry_in_pre - carry_out_pre + payout_in_post - "
            "payout_out_post; cash and official come from the same cash_pnl run (official basis). avg_override: "
            "the sender has no position row for that token, the price is passed on the command line (W2_chain.md "
            "section 9).", "", _md(pairs), "", _md(w[[c for c in cols if c in w]]), ""]


def carry_scan_tables(d: Path, names: dict[str, str]) -> list[str]:
    if not (d / "scan_stats.csv").exists():
        return []
    st = pd.read_csv(d / "scan_stats.csv")
    st.insert(0, "name", st["wallet"].map(lambda x: names.get(x, x[:10])))
    out = ["## Table 22. Tier-A wallets still more than 1% off official: outcome-token transfers outside trades", "",
           "scripts/wallet_chain_carry.py --scan: every ERC-1155 leg of the CTF / V3 position manager to or from the "
           "wallet (legs_in / legs_out); legs_with_counterparties = the ones whose counterparty is not a Polymarket "
           "contract or the zero address; of those, transactions without any Data API activity row of the wallet "
           "are read from their receipts (plain = no OrderFilled, no split / merge / redeem / convert event).", "",
           _md(st.drop(columns=["wallet"])), ""]
    if not (d / "legs.csv").exists() or (d / "legs.csv").stat().st_size < 10:
        return out + ["No transfers outside trades and settlements.", ""]
    lg = pd.read_csv(d / "legs.csv")
    if lg.empty or "plain" not in lg:
        return out + ["No transfers outside trades and settlements.", ""]
    cls = (lg.assign(kind=np.where(lg["plain"], "plain", "other"))
           .groupby(["scanned", "kind"]).agg(txs=("tx_hash", "nunique"), legs=("tx_hash", "size"),
                                              shares=("shares", "sum")).reset_index())
    cls["scanned"] = cls["scanned"].map(lambda x: names.get(x, x[:10]))
    pl = lg[lg["plain"]].copy()
    pl["cp"] = np.where(pl["sender"] == pl["scanned"], pl["receiver"], pl["sender"])
    pl["direction"] = np.where(pl["sender"] == pl["scanned"], "out", "in")
    pairs = (pl.groupby(["scanned", "direction", "cp"])
             .agg(txs=("tx_hash", "nunique"), tokens=("token_id", "nunique"), shares=("shares", "sum"),
                  first=("ts", "min"), last=("ts", "max"),
                  post_close_legs=("phase", lambda x: int((x == "post").sum())),
                  avg_missing_legs=("avg_source", lambda x: int(((x == "missing")).sum())),
                  carry_value=("carry_value", "sum"), payout_value=("payout_value", "sum"))
             .reset_index().sort_values(["scanned", "carry_value"], ascending=[True, False]))
    pairs["scanned"] = pairs["scanned"].map(lambda x: names.get(x, x[:10]))
    pairs["first"], pairs["last"] = pairs["first"].astype(str).str[:10], pairs["last"].astype(str).str[:10]
    w = pd.read_csv(d / "wallets.csv")
    w = w[w["wallet"].isin(set(lg["scanned"]))]
    cols = ["name", "carry_in_pre", "carry_out_pre", "payout_in_post", "payout_out_post",
            "predicted_cash_minus_official", "cash_pnl_official_basis", "official_economic_pnl",
            "cash_minus_official", "residual"]
    return out + ["Legs without an activity row, by receipt class:", "", _md(cls), "",
                  "Plain transfers by counterparty (largest carried cost first; at most 15 per wallet):", "",
                  _md(pairs.groupby("scanned").head(15)), "",
                  "Per wallet (same rule and columns as Table 21):", "", _md(w[[c for c in cols if c in w]]), ""]


def markets_tables(d: Path) -> list[str]:
    if not (d / "summary.csv").exists():
        return []
    sm = pd.read_csv(d / "summary.csv")
    sm["cash_minus_official"] = sm["chain_cash_official_basis"] - sm["user_stats_economic_pnl"]
    causes = ("no_official_rows", "official_zero_shares", "share_mismatch")
    for k in causes:
        if f"diff_{k}" in sm:
            sm[k] = [f"{v:,.0f} ({int(n)})" for v, n in zip(sm[f"diff_{k}"], sm[f"conditions_{k}"])]
    if "activity_missing_trades" in sm:
        sm["activity_missing_trades_n_usd"] = [f"{int(n)} / {v:,.0f}" for n, v in
                                               zip(sm["activity_missing_trades"], sm["activity_missing_trades_usd"])]
    cols = ["name", "chain_cash_official_basis", "user_stats_economic_pnl", "cash_minus_official", "chain_minus_ledger",
            "diff_sum", *causes, "diff_other", "positions_minus_user_stats", "activity_missing_trades_n_usd",
            "activity_amount_diff_usd"]
    out = ["## Table 23. Where cash and official part, market by market (scripts/wallet_chain_markets.py)", "",
           "ledger per condition = signed USDC of the wallet's Data API activity rows (trades, splits, merges, "
           "redemptions, conversions) + the value still held + the activity gaps found against the chain in that "
           "market: trades on chain with no activity row (receipt holds an OrderFilled of the wallet; "
           "activity_missing_trades = count / USD) and per-transaction amount differences (e.g. fees not deducted "
           "in the activity amount; activity_amount_diff_usd). official per condition = realized + unrealized of "
           "its /v2/positions rows (read together with /v2/user-stats). cash - official = chain_minus_ledger "
           "(what is left between chain cash and the corrected ledger: gaps that cannot be put on one market, "
           "flows read at different times) + diff_sum + positions_minus_user_stats. diff_sum by cause (USD and "
           "number of markets): no_official_rows = traded, no official position row; official_zero_shares = rows "
           "exist but no bought shares (e.g. tokens received by plain transfer); share_mismatch = no split, merge "
           "or conversion, a token's official total_size differs from the shares bought and |diff| >= 50; "
           "diff_other = the rest, including events with conversions (only event or wallet sums are meaningful "
           "there). Markets in an event with a conversion are never put in the first three causes. The chain cash "
           "comes from the cash_pnl run just before; the official numbers were read minutes later.", "",
           _md(sm[[c for c in cols if c in sm]]), ""]
    rows = []
    for f in sorted(d.glob("*_conditions.csv")):
        m = pd.read_csv(f)
        if "cause" not in m:
            continue
        w = f.name.split("_")[0]
        name = sm.loc[sm["wallet"] == w, "name"]
        name = name.iloc[0] if len(name) else w[:10]
        named = m[m["cause"] != "other"]
        top = named.reindex(named["diff"].abs().sort_values(ascending=False).index).head(5)
        for _, r in top.iterrows():
            rows.append({"name": name, "cause": r["cause"], "condition": str(r["condition_id"])[:12],
                         "title": r.get("title") if isinstance(r.get("title"), str) else "",
                         "ledger": r["ledger"], "official": r["official"], "diff": r["diff"],
                         "activity_gap": r.get("activity_gap", 0.0)})
    if rows:
        out += ["Largest markets of the named causes (at most 5 per wallet):", "", _md(pd.DataFrame(rows)), ""]
    return out


def links_b_tables(d: Path) -> list[str]:
    if not (d / "links.csv").exists():
        return []
    lk = pd.read_csv(d / "links.csv")
    lk["first"], lk["last"] = lk["first"].astype(str).str[:10], lk["last"].astype(str).str[:10]
    out = ["## Table 18. Tier B wallets and 0x06dc5182: transfers with known entities (targeted queries)", "",
           "Known entities: the 48 sample wallets, their owner addresses, private shared counterparties and the "
           "archived lookup addresses. receipt_classes: up to 20 largest transactions read (transfer = no "
           "OrderFilled).", "", _md(lk[["target", "asset", "from", "to", "n", "value", "first", "last",
                                       "receipt_classes"]]), ""]
    if (d / "window_cps.csv").exists():
        w = pd.read_csv(d / "window_cps.csv")
        big = w[(w["value"] >= 1000) & w["source"].str.startswith("window")]
        g = (big.groupby(["target", "cp", "direction"])
             .agg(n=("value", "size"), usd=("value", "sum"), known=("cp_known", "first"),
                  tx_class=("tx_class", lambda x: ",".join(sorted(set(x.dropna())))),
                  distinct_cps=("distinct_cps", "first"), max_recipients=("max_recipients_per_tx", "first"))
             .reset_index().sort_values(["target", "usd"], ascending=[True, False]))
        out += ["## Table 19. Tier B wallets and 0x06dc5182: counterparties of $1,000+ in the windows around the first "
                "and last trading day", "", _md(g), ""]
    if (d / "profiles.csv").exists():
        pr = pd.read_csv(d / "profiles.csv").T.reset_index()
        pr.columns = ["field", "value"]
        out += ["Profile (Data API, newest 400,000 activity rows):", "", _md(pr), ""]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chain", default=str(OUT))
    ap.add_argument("--orders", nargs="*", default=["orders_e1", "orders_a1", "orders_b"])
    ap.add_argument("--wallets-csv", default="docs/wallet_research/chain_wallets.csv")
    ap.add_argument("--out", default="docs/wallet_research/W2_chain_tables.md")
    a = ap.parse_args()
    chain = Path(a.chain)
    wallets = load_wallets(a.wallets_csv)
    md = ["# W2 on-chain check: tables (generated by scripts/wallet_chain_tables.py; do not edit by hand)", "",
          "Read-only: Polygon receipts, alchemy_getAssetTransfers and two view calls; public Data API and Gamma. "
          "See W2_chain.md for the reading.", ""]
    md += roles_tables(chain, wallets)
    dirs = [chain / x for x in a.orders]
    md += orders_tables([d for d in dirs if d.name != "orders_e1"], wallets)
    md += e1_tables(chain / "orders_e1")
    md += funding_tables(chain / "funding", wallets)
    md += lookup_tables(chain / "funding", wallets)
    tier = {str(w["wallet"]).lower(): str(w.get("tier") or "") for w in wallets}
    md += settlement_tables(chain / "settlement", tier, infra_addresses(load_config()))
    md += links_b_tables(chain / "links_b")
    md += carry_tables(chain / "carry")
    md += carry_scan_tables(chain / "carry_scan", {w["wallet"].lower(): (w["name"] or w["wallet"][:10]) for w in wallets})
    md += markets_tables(chain / "markets")
    Path(a.out).write_text("\n".join(md), encoding="utf-8")
    print(f"written {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
