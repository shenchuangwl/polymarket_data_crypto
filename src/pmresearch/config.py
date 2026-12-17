"""Configuration loading: YAML file + environment variables (.env supported).

Credentials are only ever read from environment variables; nothing secret lives in config.yaml.
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

try:  # optional at runtime, listed in requirements
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

ENV_KEYS = ("POLYGON_RPC_URL", "DUNE_API_KEY", "POLYGONSCAN_API_KEY", "BITQUERY_API_KEY", "HTTP_PROXY")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "config.yaml"


@dataclass
class EndpointSpec:
    """Resolved endpoint: base url + path + pagination settings + provenance flags."""

    api: str
    name: str
    base_url: str
    path: str
    rate_group: str = "default"
    pagination: str = "none"  # none | cursor | offset | next_page_params
    cursor_param: str = "cursor"
    items_field: str = ""
    next_cursor_field: str = ""
    has_more_field: str = ""
    page_size_param: str = "limit"
    offset_param: str = "offset"
    page_size: int = 100
    max_page_size: int | None = None
    verified: bool = False
    source: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def url(self, **path_vars: str) -> str:
        return self.base_url.rstrip("/") + self.path.format(**path_vars)


class Config:
    """Thin wrapper around the parsed YAML with dotted-path access."""

    def __init__(self, data: dict[str, Any], path: Path | None = None, root: Path | None = None):
        self.data = data
        self.path = path
        self.root = root or (path.parent.parent if path else PROJECT_ROOT)

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.data
        for part in dotted.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def path_of(self, dotted: str) -> Path:
        """Resolve a storage path relative to the project root (unless absolute)."""
        p = Path(str(self.get(dotted)))
        return p if p.is_absolute() else (self.root / p)

    def env(self, key: str) -> str | None:
        val = os.environ.get(key)
        return val if val else None

    def endpoint(self, api: str, name: str) -> EndpointSpec:
        """Resolve endpoint `name` of `api`, applying Data API version defaults."""
        api_cfg = self.get(f"apis.{api}")
        if api_cfg is None:
            raise KeyError(f"unknown api {api!r}")
        base_url = api_cfg.get("base_url", "")
        defaults: dict[str, Any] = {}
        if api == "data":
            version = api_cfg.get("api_version", "v2")
            block = api_cfg.get(version, {})
            defaults = dict(block.get("defaults", {}))
            endpoints = block.get("endpoints", {})
        else:
            endpoints = api_cfg.get("endpoints", {})
        if name not in endpoints:
            raise KeyError(f"endpoint {name!r} not configured for api {api!r}")
        ep = {**defaults, **endpoints[name]}
        if api == "binance":
            base_url = api_cfg.get(f"{ep.get('base', 'spot')}_base_url", base_url)
        known = {f for f in EndpointSpec.__dataclass_fields__ if f not in {"api", "name", "base_url", "extra"}}
        kwargs = {k: v for k, v in ep.items() if k in known}
        extra = {k: v for k, v in ep.items() if k not in known}
        return EndpointSpec(api=api, name=name, base_url=base_url, extra=extra, **kwargs)

    def data_api_version(self) -> str:
        return str(self.get("apis.data.api_version", "v2"))

    def with_overrides(self, overrides: dict[str, Any]) -> "Config":
        data = copy.deepcopy(self.data)
        for dotted, value in overrides.items():
            cur = data
            parts = dotted.split(".")
            for p in parts[:-1]:
                cur = cur.setdefault(p, {})
            cur[parts[-1]] = value
        return Config(data, self.path, self.root)


def load_config(path: str | Path | None = None, env_file: str | Path | None = None) -> Config:
    """Load YAML config and .env (if present). Environment always wins for credentials."""
    if path:
        cfg_path = Path(path)
    elif os.environ.get("PMRESEARCH_CONFIG"):
        cfg_path = Path(os.environ["PMRESEARCH_CONFIG"])
    elif (Path.cwd() / "config" / "config.yaml").exists():   # non-editable install: run from the project dir
        cfg_path = Path.cwd() / "config" / "config.yaml"
    else:
        cfg_path = DEFAULT_CONFIG
    if load_dotenv is not None:
        env_path = Path(env_file) if env_file else cfg_path.parent.parent / ".env"
        if env_path.exists():
            load_dotenv(env_path, override=False)
    with open(cfg_path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    root = Path(os.environ.get("PMRESEARCH_ROOT", cfg_path.resolve().parent.parent))
    return Config(data, cfg_path.resolve(), root)
