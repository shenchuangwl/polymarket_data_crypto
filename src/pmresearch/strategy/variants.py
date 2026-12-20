"""Named backtest variants: overrides on top of the configured parameters (rules not named are switched off)."""

from __future__ import annotations

OFF = {"pair": {"enabled": False}, "favorite": {"enabled": False}, "mid": {"enabled": False}}


def _v(**sections) -> dict:
    out = {k: dict(v) for k, v in OFF.items()}
    for k, v in sections.items():
        out.setdefault(k, {}).update(v)
    return out


VARIANTS = {
    "r2_maker_5m": _v(favorite={"enabled": True}),
    "r2_maker_5m_queue0": _v(favorite={"enabled": True}, execution={"queue_share": 0.0}),
    "r2_maker_5m_queue1": _v(favorite={"enabled": True}, execution={"queue_share": 1.0}),
    "r2_taker_5m": _v(favorite={"enabled": True, "order_type": "taker"}),
    "r2_maker_15m_control": _v(favorite={"enabled": True, "cadences": ["15m"]}),
    "r6_maker": _v(mid={"enabled": True}),
    "r6_taker": _v(mid={"enabled": True, "order_type": "taker"}),
    "r1_maker": _v(pair={"enabled": True}),
    "r1_maker_5m": _v(pair={"enabled": True, "cadences": ["5m"]}),
}
STANDARD = list(VARIANTS)
# exploratory: one parameter changed after the standard run showed that fills at 0.85-0.87 (the first touch of the
# band) lose; judged on the out-of-sample period, not tuned further
EXPLORATORY = {
    "r2_maker_5m_min090": _v(favorite={"enabled": True, "min_price": 0.90}),
    "r2_taker_5m_min090": _v(favorite={"enabled": True, "min_price": 0.90, "order_type": "taker"}),
}
VARIANTS.update(EXPLORATORY)
# paper-trading variant added 2026-12-20 at the user's request: in the live paper run R2 taker bought at the open of
# 5-minute rounds on a thin, wide book and filled far below the band (docs/strategy/paper_runs/NOTES.md, 2026-12-19
# 17:16), so this one only enters in the last 240 s of a round. Chosen after seeing that data, so it is judged only on
# what it does from its own start onward; r2_taker_5m keeps running unchanged next to it.
PAPER = {
    "r2_taker_5m_skip60": _v(favorite={"enabled": True, "order_type": "taker", "window_s": 240.0}),
}
VARIANTS.update(PAPER)


def overrides_for(name: str) -> dict:
    if name == "config":
        return {}
    if name not in VARIANTS:
        raise KeyError(f"unknown variant {name!r}; available: config, {', '.join(VARIANTS)}")
    return VARIANTS[name]
