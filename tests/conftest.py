# Test configuration. Tests never touch the network: HTTP goes through httpx.MockTransport.
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from pmresearch.config import load_config  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    """Project config with every writable path redirected into a temp dir."""
    c = load_config(ROOT / "config" / "config.yaml", env_file=tmp_path / "none.env")
    return c.with_overrides({
        "storage.root": str(tmp_path / "data"),
        "storage.raw_dir": str(tmp_path / "data" / "raw"),
        "storage.parquet_dir": str(tmp_path / "data" / "parquet"),
        "storage.book_staging_dir": str(tmp_path / "data" / "staging" / "orderbook_snapshots"),
        "storage.duckdb_path": str(tmp_path / "data" / "t.duckdb"),
        "storage.reports_dir": str(tmp_path / "reports"),
        "storage.logs_dir": str(tmp_path / "logs"),
        "storage.schema_sql": str(ROOT / "sql" / "schema.sql"),
    })
