"""Time helpers. Internal timestamps are UTC; UTC+7 is used only for display."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pandas as pd

UTC = timezone.utc
_WINDOW_RE = re.compile(r"^(\d+)([hdw])$")


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_utc_ts(value) -> pd.Timestamp | None:
    """Parse epoch seconds/ms, ISO strings or datetimes into a tz-aware UTC pandas Timestamp."""
    if value is None or (isinstance(value, float) and pd.isna(value)) or value == "":
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        unit = "ms" if v > 1e11 else "s"
        return pd.Timestamp(v, unit=unit, tz="UTC")
    if isinstance(value, str) and value.isdigit():
        return to_utc_ts(int(value))
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


def window_delta(name: str) -> timedelta | None:
    """'24h' -> 1 day, '7d' -> 7 days, 'all' -> None (unbounded)."""
    if name == "all":
        return None
    m = _WINDOW_RE.match(name)
    if not m:
        raise ValueError(f"bad window name {name!r}")
    n, unit = int(m.group(1)), m.group(2)
    return {"h": timedelta(hours=n), "d": timedelta(days=n), "w": timedelta(weeks=n)}[unit]


def window_start(name: str, as_of: datetime) -> datetime | None:
    d = window_delta(name)
    return None if d is None else as_of - d


def fmt_dual(ts: datetime, offset_hours: int = 7) -> str:
    """Format a UTC time as 'YYYY-mm-dd HH:MM:SSZ (UTC+7 HH:MM)'."""
    ts = ts.astimezone(UTC)
    local = ts + timedelta(hours=offset_hours)
    return f"{ts.strftime('%Y-%m-%d %H:%M:%SZ')} (UTC+{offset_hours} {local.strftime('%Y-%m-%d %H:%M')})"
