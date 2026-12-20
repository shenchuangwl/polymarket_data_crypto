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
    Path(a.out).write_text("\n".join(md), encoding="utf-8")
    print(f"written {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
