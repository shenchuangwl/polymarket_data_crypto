"""Strategy parameters (config `strategy:`). Defaults are the parameter table of the stage D/E report (section 5);
every value can be overridden in config or with `--set section.key=value` on the command line.

What the values rest on (measured / from old notes / assumption) is written next to each field; assumptions are
there to be tuned in paper trading, not facts.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields, is_dataclass

CADENCE_SECONDS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "daily": 86400}


@dataclass
class PairParams:                     # R1: two-sided maker pair, cheap leg first
    enabled: bool = False             # backtest first; paper only after a positive backtest (your decision)
    cadences: list = field(default_factory=lambda: ["15m", "1h"])
    target_pair_cost: float = 0.95    # measured: up/down pairs pay only at <= 0.95 (report 3.1)
    min_lock_margin: float = 0.02     # assumption: keep >= 2 cents per set when completing
    cheap_leg_max: float = 0.35       # measured: first leg <= 0.35 +12.8%, negative above 0.45 (report 3.1)
    cheap_leg_min: float = 0.10       # assumption: do not open a pair with a deep longshot leg
    entry_start_s: float = 30.0       # measured: median entry 66-131 s after the round start
    entry_end_s: float = 300.0
    entry_start_s_5m: float = 15.0
    entry_end_s_5m: float = 120.0
    leg_timeout_s: float = 120.0      # measured: leg gap median 18-142 s
    leg_timeout_s_5m: float = 30.0
    shares_per_leg: float = 10.0      # assumption (capacity is small)
    max_sets_per_market: int = 1
    max_unhedged_shares: float = 20.0  # old notes ("net position about 20 shares per round"), unverified


@dataclass
class FavoriteParams:                 # R2: buy the leader of a 5-minute round at 0.85-0.95, fixed size, hold
    enabled: bool = True
    cadences: list = field(default_factory=lambda: ["5m"])
    min_price: float = 0.85           # measured in- and out-of-sample (report 3.3, 5.3)
    max_price: float = 0.95
    window_s: float = 300.0           # the whole 5-minute round
    shares: float = 10.0              # assumption
    order_type: str = "maker"         # maker | taker
    improve_ticks: int = 0            # maker: bid this many ticks above the best bid (0 = join it)


@dataclass
class MidParams:                      # R6 (candidate): leader at 0.60-0.80, one small fixed buy per round
    enabled: bool = False
    cadences: list = field(default_factory=lambda: ["5m", "15m"])
    min_price: float = 0.60
    max_price: float = 0.80
    window_s: float = 900.0
    shares: float = 10.0
    order_type: str = "maker"
    improve_ticks: int = 0


@dataclass
class RiskParams:                     # R3, R4, R5
    no_buy_below: float = 0.30        # R3, measured: buys below 0.30 lose on average (both samples)
    max_usdc_per_market: float = 50.0  # assumption: set to your capital
    max_gross_usdc: float = 500.0     # assumption
    daily_loss_stop_usdc: float = 50.0  # assumption
    stale_book_s: float = 5.0         # R5, live book (paper)
    stale_price_s: float = 120.0      # R5, replay: prices come from trade prints, which are sparse
    min_secs_to_end: float = 10.0     # R5: no new orders this close to the end; unfilled orders are cancelled
    no_size_up_after_loss: bool = True  # R4: sizes are fixed; nothing scales up after a loss


@dataclass
class ExecParams:
    tick: float = 0.01
    latency_ms: int = 250             # our decision -> exchange latency (config backtest.latency_ms by default)
    queue_share: float = 0.3          # ASSUMPTION: share of a print at exactly our price that fills us (queue)
    through_share: float = 1.0        # share of a print strictly through our price that fills us
    taker_ttl_s: float = 5.0          # an unfilled taker order is cancelled after this
    settle_delay_s: float = 60.0      # replay: payout this long after the end (the outcome is known by then)
    tick_s: float = 5.0               # replay: rules are also evaluated on a clock tick per active market


@dataclass
class StrategyParams:
    pair: PairParams = field(default_factory=PairParams)
    favorite: FavoriteParams = field(default_factory=FavoriteParams)
    mid: MidParams = field(default_factory=MidParams)
    risk: RiskParams = field(default_factory=RiskParams)
    execution: ExecParams = field(default_factory=ExecParams)
    assets: list = field(default_factory=lambda: ["BTC", "ETH", "SOL", "XRP"])

    def to_dict(self) -> dict:
        return asdict(self)

    def cadences(self) -> set:
        out = set()
        for r in (self.pair, self.favorite, self.mid):
            if r.enabled:
                out |= set(r.cadences)
        return out


def _coerce(old, value):
    if isinstance(old, bool):
        return value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on")
    if isinstance(old, int) and not isinstance(old, bool):
        return int(float(value))
    if isinstance(old, float):
        return float(value)
    if isinstance(old, list):
        return list(value) if isinstance(value, (list, tuple)) else [x.strip() for x in str(value).split(",") if x.strip()]
    return value if not isinstance(value, str) else value.strip()


def _apply(obj, values: dict, path: str = "") -> None:
    names = {f.name for f in fields(obj)}
    for k, v in (values or {}).items():
        if k not in names:
            raise KeyError(f"unknown strategy parameter {path + k!r}")
        cur = getattr(obj, k)
        if is_dataclass(cur):
            if not isinstance(v, dict):
                raise ValueError(f"strategy.{path + k} is a section, not a value")
            _apply(cur, v, f"{path}{k}.")
        else:
            setattr(obj, k, _coerce(cur, v))


def apply_sets(p: StrategyParams, items: list[str] | None) -> StrategyParams:
    """Apply "section.key=value" strings, e.g. "favorite.order_type=taker" or "favorite.cadences=5m,15m"."""
    for item in items or []:
        key, sep, val = str(item).partition("=")
        if not sep:
            raise ValueError(f"override {item!r} is not key=value")
        parts = key.strip().split(".")
        nested: dict = {}
        cur = nested
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = val
        _apply(p, nested)
    return p


def load_params(cfg=None, overrides: dict | None = None, sets: list[str] | None = None) -> StrategyParams:
    """Defaults <- config `strategy:` <- overrides (a nested dict, e.g. a backtest variant) <- sets (strings)."""
    p = StrategyParams()
    if cfg is not None:
        sect = cfg.get("strategy", {}) or {}
        _apply(p, sect)
        if not (sect.get("execution") or {}).get("latency_ms"):
            p.execution.latency_ms = int(cfg.get("backtest.latency_ms", p.execution.latency_ms))
    if overrides:
        _apply(p, overrides)
    return apply_sets(p, sets)
