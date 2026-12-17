"""Structured logging: JSON lines to a file + concise console output."""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

_CONFIGURED = False

# Env vars whose values must never reach logs, raw archives, fetch_log rows or error messages.
# POLYGON_RPC_URL often embeds a provider key in its path or query string.
SECRET_ENV_KEYS = ("POLYGON_RPC_URL", "DUNE_API_KEY", "POLYGONSCAN_API_KEY", "BITQUERY_API_KEY", "HTTP_PROXY",
                   "HTTPS_PROXY")


def redact(value):
    """Replace any configured secret env value inside `value` (str or other) with <redacted:NAME>."""
    if value is None:
        return value
    text = value if isinstance(value, str) else str(value)
    for key in SECRET_ENV_KEYS:
        secret = os.environ.get(key)
        if secret and len(secret) >= 6 and secret in text:
            text = text.replace(secret, f"<redacted:{key}>")
    return text if isinstance(value, str) or text != str(value) else value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts_utc": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return redact(json.dumps(payload, default=str, ensure_ascii=False))


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        base = f"{datetime.now(timezone.utc).strftime('%H:%M:%SZ')} {record.levelname[:4]} {record.name}: {record.getMessage()}"
        extra = getattr(record, "fields", None)
        if isinstance(extra, dict) and extra:
            base += " " + " ".join(f"{k}={v}" for k, v in extra.items())
        return redact(base)


# Set by pmresearch.progress: clear the terminal status line before a console log line and redraw it after.
CONSOLE_HOOKS: dict = {"before": None, "after": None}


class _ConsoleHandler(logging.StreamHandler):
    def emit(self, record: logging.LogRecord) -> None:
        before, after = CONSOLE_HOOKS.get("before"), CONSOLE_HOOKS.get("after")
        if before:
            before()
        super().emit(record)
        if after:
            after()


def setup_logging(logs_dir: str | Path | None = None, level: str = "INFO", filename: str = "pmresearch.jsonl") -> None:
    global _CONFIGURED
    root = logging.getLogger("pmresearch")
    root.setLevel(level.upper())
    if _CONFIGURED:
        return
    console = _ConsoleHandler(sys.stderr)
    console.setFormatter(ConsoleFormatter())
    root.addHandler(console)
    if logs_dir:
        Path(logs_dir).mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(Path(logs_dir) / filename, encoding="utf-8")
        fh.setFormatter(JsonFormatter())
        root.addHandler(fh)
    root.propagate = False
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"pmresearch.{name}" if not name.startswith("pmresearch") else name)


def log_event(logger: logging.Logger, msg: str, level: int = logging.INFO, **fields) -> None:
    logger.log(level, msg, extra={"fields": fields})
