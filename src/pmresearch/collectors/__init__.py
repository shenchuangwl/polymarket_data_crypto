"""Collectors: read-only data acquisition. Shared normalisation helpers live here."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pandas as pd

from pmresearch.timeutil import to_utc_ts


def uid(*parts: Any) -> str:
    return hashlib.sha1("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()


def first(d: dict, *keys: str, default: Any = None) -> Any:
    """First present, non-empty value among alias keys (v2 snake_case first, then legacy camelCase)."""
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return default


def to_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def to_int(v: Any) -> int | None:
    f = to_float(v)
    return None if f is None else int(f)


def naive_utc(v: Any):
    """UTC timestamp without tzinfo (DuckDB TIMESTAMP columns are UTC by convention here)."""
    ts = to_utc_ts(v)
    return None if ts is None else ts.tz_convert("UTC").tz_localize(None)


def json_list(v: Any) -> list:
    """Gamma returns some arrays as JSON-encoded strings (outcomes, outcomePrices, clobTokenIds)."""
    if v is None or v == "":
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        try:
            out = json.loads(v)
            return out if isinstance(out, list) else [out]
        except ValueError:
            return [x.strip() for x in v.split(",") if x.strip()]
    return [v]


def frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows) if rows else pd.DataFrame()
