"""Explainable wallet scoring.

1. Hard filters (config `screening`) are applied first; every failed rule is recorded as a reason.
2. Each component (config `scoring.presets.<preset>.components`) records raw value, normalised value [0,1],
   weight and contribution = normalised * weight * scale. score = sum(contributions) + bonus points.
   Normalisation methods:
     identity : clip(raw, 0, 1)
     cap      : clip(raw / cap, 0, 1)
     linear   : clip(raw / divisor, 0, cap)               (used by legacy_v1)
     rank     : percentile rank within the scored cohort (same window), ties averaged
   direction lower_better maps x -> 1 - x after normalisation.
   Missing raw values contribute 0 and are noted.
3. Preset `legacy_v1` reproduces the user's historical formula
   score = (bilateral_ratio/0.8)*30 + bilateral_ratio*25 + timing_ratio*15 + hold_ratio*15 + maker_ratio*15 + bonuses
   with each term capped at its weight (so the base maximum is 100) and bonuses capped by max_bonus.
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

from pmresearch.config import Config


def hard_filter_reasons(row: dict, screening: dict) -> list[str]:
    reasons = []

    def val(k):
        v = row.get(k)
        return None if v is None or (isinstance(v, float) and np.isnan(v)) else v

    checks = [
        ("min_trades", "trade_count", lambda v, t: v >= t, "trade_count {v} < {t}"),
        ("min_active_days", "active_days", lambda v, t: v >= t, "active_days {v} < {t}"),
        ("min_history_days", "history_days", lambda v, t: v >= t, "history_days {v:.1f} < {t}"),
        ("min_volume_usd", "volume_usdc", lambda v, t: v >= t, "volume_usdc {v:.0f} < {t}"),
        ("max_dominance", "dominance", lambda v, t: v <= t, "dominance {v:.2f} > {t}"),
        ("max_drawdown_frac", "max_drawdown_frac", lambda v, t: v <= t, "max_drawdown_frac {v:.2f} > {t}"),
        ("max_roi", "roi", lambda v, t: v <= t, "roi {v:.2f} > {t} (outlier)"),
    ]
    for key, metric, ok, msg in checks:
        if key not in screening:
            continue
        t = screening[key]
        v = val(metric)
        if v is None:
            if key.startswith("min_"):
                reasons.append(f"{metric} missing (required by {key})")
            continue
        if not ok(v, t):
            reasons.append(msg.format(v=v, t=t))
    if screening.get("require_clean", False) and row.get("flag_contract_like"):
        reasons.append("flagged contract_like")
    if screening.get("min_crypto_share") is not None:
        share, known = val("crypto_share"), val("crypto_share_known")
        need_known = float(screening.get("min_crypto_share_known", 0.9))
        if share is None or known is None or known < need_known:
            k = "n/a" if known is None else f"{known:.0%}"
            reasons.append(f"crypto_share unknown: {k} of traded volume in stored markets < {need_known:.0%} "
                           "(run `markets --from-wallets`)")
        elif share < float(screening["min_crypto_share"]):
            reasons.append(f"crypto_share {share:.2f} < {screening['min_crypto_share']} (not mainly a Crypto trader)")
    return reasons


def _normalize(series: pd.Series, spec: dict) -> pd.Series:
    method = spec.get("norm", "identity")
    s = series.astype(float)
    if method == "identity":
        out = s.clip(0, 1)
    elif method == "cap":
        out = (s / float(spec.get("cap", 1.0))).clip(0, 1)
    elif method == "linear":
        out = (s / float(spec.get("divisor", 1.0))).clip(0, float(spec.get("cap", 1.0)))
    elif method == "rank":
        out = s.rank(pct=True, method="average")
    else:
        raise ValueError(f"unknown normalisation {method}")
    if spec.get("direction") == "lower_better":
        out = 1 - out
    return out


def verification_status(recon: pd.DataFrame | None, max_gap_pct: float | None = None,
                        max_gap_usd: float = 0.0) -> dict[str, tuple[bool, str]]:
    """Per wallet: is its computed PnL verified against the API? It must be comparable (at least one user-stats
    row comparable: fetch not cut by a page cap, history back to the join date or from the start; see
    pnl.history_scope) and, with max_gap_pct, its total PnL must agree with the API's economic_pnl within
    max(max_gap_pct * |API value|, max_gap_usd). The total on the API's own convention is used (local total + fees
    of still-open positions, which the API books only at close) when present. Wallets without user-stats rows are
    absent."""
    out: dict[str, tuple[bool, str]] = {}
    if recon is None or recon.empty or "comparable" not in recon:
        return out
    us = recon[recon["api_field"].astype(str).str.contains("user_stats", na=False)]
    for w, g in us.groupby(us["wallet"].astype(str).str.lower()):
        comp = g["comparable"].fillna(False).astype(bool)
        if comp.any():
            out[w] = (True, "")
            if max_gap_pct is not None:
                tot = g[comp & g["computed_field"].astype(str).str.startswith("total_pnl_")]
                conv = tot[tot["computed_field"].astype(str).str.endswith("+open_position_fees")]
                row = (conv if not conv.empty else tot).head(1)
                if row.empty:
                    out[w] = (False, "no total-PnL reconciliation row")
                else:
                    diff, api = float(row["diff"].iloc[0]), float(row["api_value"].iloc[0])
                    allowed = max(float(max_gap_pct) * abs(api), float(max_gap_usd or 0))
                    if abs(diff) > allowed:
                        pct = f"{diff / abs(api):+.1%}" if api else f"{diff:+,.0f} USDC"
                        out[w] = (False, f"total PnL {pct} vs API economic_pnl (allowed {float(max_gap_pct):.0%} "
                                         f"or {float(max_gap_usd or 0):,.0f} USDC)")
        else:
            notes = sorted({str(n).split("; user-stats as of")[0] for n in g["scope_note"].dropna() if n})
            out[w] = (False, "; ".join(notes) or "reconciliation not comparable")
    return out


def score_wallets(metrics: pd.DataFrame, cfg: Config, preset: str | None = None,
                  verification: dict[str, tuple[bool, str]] | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Returns (scores_df, components_df). Wallets failing hard filters get score NaN and passed_filters False
    (their components are still computed for transparency, normalised within the passing cohort only).

    verification (verification_status): with screening.require_verifiable_pnl, a wallet passes only when its PnL
    could be reconciled against the API: a page-capped fetch, or a history that does not reach the join date, books
    sells without their buys and can show profits that are not there. Not checked when verification is None."""
    preset = preset or cfg.get("scoring.preset", "default")
    pcfg = cfg.get(f"scoring.presets.{preset}")
    if pcfg is None:
        raise KeyError(f"scoring preset {preset!r} not found")
    scale = float(pcfg.get("scale", cfg.get("scoring.scale", 100)))
    screening = cfg.get("screening", {}) or {}
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)
    score_rows, comp_rows = [], []
    for win, grp in metrics.groupby("window_name", sort=False):
        grp = grp.copy()
        grp["_reasons"] = [hard_filter_reasons(r, screening) for r in grp.to_dict("records")]
        if verification is not None and screening.get("require_verifiable_pnl", False):
            for i, w in zip(grp.index, grp["wallet"].astype(str).str.lower()):
                ok, why = verification.get(w, (False, "no user-stats reconciliation (run fetch-wallet, then pnl)"))
                if not ok:
                    grp.at[i, "_reasons"] = grp.at[i, "_reasons"] + [f"PnL not verifiable: {why}"]
        grp["_pass"] = grp["_reasons"].map(len) == 0
        cohort = grp[grp["_pass"]] if grp["_pass"].any() else grp
        norms = {}
        for cname, spec in pcfg["components"].items():
            metric = spec.get("metric", cname)
            raw = grp[metric] if metric in grp else pd.Series(np.nan, index=grp.index)
            if spec.get("norm") == "rank":
                ranked = _normalize(raw.loc[cohort.index], spec)
                n = pd.Series(np.nan, index=grp.index)
                n.loc[cohort.index] = ranked
                # non-cohort rows: rank against cohort values
                rest = grp.index.difference(cohort.index)
                if len(rest):
                    base = raw.loc[cohort.index].dropna().values
                    for i in rest:
                        v = raw.loc[i]
                        n.loc[i] = np.nan if pd.isna(v) or base.size == 0 else float((base <= v).mean())
                        if spec.get("direction") == "lower_better" and not pd.isna(n.loc[i]):
                            n.loc[i] = 1 - n.loc[i]
            else:
                n = _normalize(raw, spec)
            norms[cname] = (metric, raw, n, float(spec["weight"]))
        bonuses = pcfg.get("bonuses", []) or []
        max_bonus = float(pcfg.get("max_bonus", 0) or 0)
        for idx, r in grp.iterrows():
            total, comps = 0.0, []
            for cname, (metric, raw, n, wgt) in norms.items():
                rv, nv = raw.loc[idx], n.loc[idx]
                missing = pd.isna(nv)
                contrib = 0.0 if missing else float(nv) * wgt * scale
                total += contrib
                comp = {"wallet": r["wallet"], "window_name": win, "preset": preset, "component": cname,
                        "metric": metric, "raw_value": None if pd.isna(rv) else float(rv),
                        "normalized_value": None if missing else float(nv), "weight": wgt,
                        "contribution": contrib, "note": "missing -> 0" if missing else "",
                        "computed_at_utc": now}
                comps.append(comp)
            bonus = 0.0
            for b in bonuses:
                v = r.get(b["metric"])
                if v is not None and not pd.isna(v) and v >= b.get("gte", np.inf):
                    bonus += float(b.get("points", 0))
            bonus = min(bonus, max_bonus) if max_bonus else bonus
            score = total + bonus
            score_rows.append({"wallet": r["wallet"], "window_name": win, "preset": preset,
                               "score": score if r["_pass"] else float("nan"), "passed_filters": bool(r["_pass"]),
                               "filter_reasons": json.dumps(r["_reasons"]), "bonus_points": bonus,
                               "components_json": json.dumps([{k: c[k] for k in ("component", "metric", "raw_value",
                                                                               "normalized_value", "weight",
                                                                               "contribution")} for c in comps]),
                               "computed_at_utc": now, "_base": total})
            comp_rows.extend(comps)
    scores = pd.DataFrame(score_rows)
    if not scores.empty:
        scores = scores.sort_values(["window_name", "score"], ascending=[True, False]).drop(columns="_base")
    return scores, pd.DataFrame(comp_rows)
