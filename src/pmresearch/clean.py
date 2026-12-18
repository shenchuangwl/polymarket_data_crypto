"""Data cleaning with an explicit cleaning log.

Rules (action per rule configurable as drop | flag in config.yaml cleaning.actions):
- excluded_address : wallet is a known exchange/adapter/CTF/collateral/factory/operator contract
- missing_fields   : no wallet / token / side / size / price / timestamp
- invalid_price    : price outside (0, 1] or size <= 0
- dust             : usdc_value below cleaning.dust_usd
- duplicate_fill   : same (wallet, tx_hash, token_id, side, size, price, ts_unix) seen more than once
- self_trade       : same wallet BUY and SELL of the same token in the same transaction (wash pattern)
- tight_roundtrip  : BUY then SELL (or SELL then BUY) of the same token within N seconds at ~same price
- extreme_outlier  : size above quantile(q) * multiplier
Wallet-level: contract_like = huge trade count with |pnl|/volume ~ 0 (flag only).
"""

from __future__ import annotations

from datetime import datetime, timezone

import numpy as np
import pandas as pd

from pmresearch.config import Config


def excluded_addresses(cfg: Config) -> set[str]:
    """Protocol contracts that must never be treated as trader wallets.

    Every entry of chain.contracts (V2 exchanges, pUSD proxy + implementation, on/off-ramps, permissioned ramp,
    both collateral adapters incl. the py-sdk-listed variants, NegRisk adapter, CTF, factories, operators, V1
    exchanges, legacy collateral) is excluded unless it sets `exclude: false`; cleaning.extra_excluded_addresses
    adds more (e.g. addresses found to be contracts during research)."""
    out = {str(c["address"]).lower() for c in (cfg.get("chain.contracts") or {}).values()
           if c.get("address") and c.get("exclude", True) is not False}
    out |= {str(a).lower() for a in (cfg.get("cleaning.extra_excluded_addresses") or []) if a}
    return out


def _log(rows: list, table: str, df: pd.DataFrame, mask: pd.Series, rule: str, action: str, detail: str,
         uid_col: str) -> None:
    if not mask.any():
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sub = df.loc[mask]
    for u, w in zip(sub[uid_col].astype(str), sub.get("wallet", pd.Series([None] * len(sub))).astype(str)):
        rows.append({"table_name": table, "row_uid": u, "wallet": w, "rule": rule, "action": action,
                     "detail": detail, "logged_at_utc": now})


def clean_trades(df: pd.DataFrame, cfg: Config, uid_col: str = "trade_uid") -> tuple[pd.DataFrame, pd.DataFrame]:
    """Returns (clean_df with boolean flag_* columns, cleaning_log_df)."""
    if df is None or df.empty:
        return df, pd.DataFrame()
    c = cfg.get("cleaning", {}) or {}
    actions = c.get("actions", {}) or {}
    d = df.copy()
    d["wallet"] = d["wallet"].astype(str).str.lower()
    logs: list[dict] = []
    drop = pd.Series(False, index=d.index)

    def apply(rule: str, mask: pd.Series, detail: str) -> None:
        nonlocal drop
        mask = mask.fillna(False).astype(bool)
        act = actions.get(rule, "flag")
        d[f"flag_{rule}"] = mask
        _log(logs, "trades", d, mask, rule, act, detail, uid_col)
        if act == "drop":
            drop = drop | mask

    excl = excluded_addresses(cfg)
    apply("excluded_address", d["wallet"].isin(excl), "wallet is a protocol contract")
    req = ["wallet", "token_id", "side", "size", "price", "ts_unix"]
    missing = d[req].isna().any(axis=1) | (d["wallet"].isin(["", "none", "nan"])) | (d["token_id"].astype(str) == "")
    apply("missing_fields", missing, f"one of {req} missing")
    apply("invalid_price", (d["price"] <= 0) | (d["price"] > 1) | (d["size"] <= 0), "price not in (0,1] or size<=0")
    usdc = d["size"] * d["price"]
    apply("dust", usdc < float(c.get("dust_usd", 1.0)), f"usdc_value < {c.get('dust_usd', 1.0)}")
    # Same row key = the same fill stored twice. Identical fields are not enough: identical fills in one API response
    # are separate fills (needed to cover later merges, 2026-12-17) and get distinct keys when fetched
    # (collectors.data_api.keep_repeats). The field key is used only for rows without a row key.
    key = ["wallet", "tx_hash", "token_id", "side", "size", "price", "ts_unix"]
    if uid_col in d and d[uid_col].notna().all():
        dup = d.duplicated(subset=[uid_col], keep="first")
    else:
        dup = d.duplicated(subset=key, keep="first")
    apply("duplicate_fill", dup, "duplicate of an earlier fill (same row key)")

    # self trade: same wallet both sides of same token in same tx
    if "tx_hash" in d.columns:
        g = d.dropna(subset=["tx_hash"]).groupby(["wallet", "tx_hash", "token_id"])["side"].nunique()
        st_keys = set(g[g > 1].index)
        mask = pd.Series([(w, t, k) in st_keys for w, t, k in zip(d["wallet"], d["tx_hash"], d["token_id"])],
                         index=d.index)
        apply("self_trade", mask, "BUY and SELL of same token in same tx")

    # tight round trips
    win = float(c.get("roundtrip_seconds", 30))
    tol = float(c.get("roundtrip_price_tolerance", 0.005))
    rt = pd.Series(False, index=d.index)
    srt = d.sort_values("ts_unix")
    for (_, _), grp in srt.groupby(["wallet", "token_id"]):
        if len(grp) < 2:
            continue
        ts, side, price = grp["ts_unix"].values, grp["side"].values, grp["price"].values
        for i in range(1, len(grp)):
            if side[i] != side[i - 1] and ts[i] - ts[i - 1] <= win and abs(price[i] - price[i - 1]) <= tol:
                rt.loc[grp.index[i]] = True
                rt.loc[grp.index[i - 1]] = True
    apply("tight_roundtrip", rt, f"opposite fill within {win}s at |dp|<={tol}")

    q = float(c.get("outlier_size_quantile", 0.999))
    mult = float(c.get("outlier_size_multiplier", 20))
    if len(d) >= 20:
        thr = d["size"].quantile(q) * mult
        apply("extreme_outlier", d["size"] > thr, f"size > q{q} * {mult}")
    else:
        d["flag_extreme_outlier"] = False

    out = d.loc[~drop].copy()
    return out, pd.DataFrame(logs)


def flag_contract_like(metrics: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """Wallet-level: very many trades but |pnl|/volume ~ 0 -> likely a contract/market-making relay (flag)."""
    if metrics is None or metrics.empty:
        return metrics
    c = cfg.get("cleaning.contract_like", {}) or {}
    m = metrics.copy()
    ratio = (m["total_pnl"].abs() / m["volume_usdc"].replace(0, np.nan))
    m["flag_contract_like"] = (m["trade_count"] >= int(c.get("min_trades", 5000))) & (
        ratio.fillna(0) <= float(c.get("max_abs_pnl_per_volume", 0.0005)))
    return m
