"""Order-book recording without holding the DuckDB write lock.

DuckDB allows one writer per database file. `record-books` runs for minutes or hours, so it no longer opens the
database at all: every flush is written as a Parquet file into a staging directory (atomically: *.tmp then
rename). `merge-books` later loads the staged files into `orderbook_snapshots` in one short transaction per file,
records each file in `book_files_merged` (so a file is never loaded twice) and moves it into the regular
partitioned Parquet layout (orderbook_snapshots/source=.../date=...).
"""

from __future__ import annotations

import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from pmresearch.config import Config
from pmresearch.log import get_logger, log_event

log = get_logger("books")


def stage_dir(cfg: Config) -> Path:
    return Path(cfg.path_of("storage.book_staging_dir")) if cfg.get("storage.book_staging_dir") else \
        Path(cfg.path_of("storage.root")) / "staging" / "orderbook_snapshots"


def write_stage(df: pd.DataFrame, directory: Path, prefix: str = "ws") -> Path | None:
    """Write one staged Parquet file atomically. Returns its path (None when df is empty)."""
    if df is None or df.empty:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{prefix}-{time.time_ns()}-{uuid.uuid4().hex[:6]}.parquet"
    tmp = directory / (name + ".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, directory / name)
    return directory / name


def merge_books(storage, directory: Path, keep_files: bool = True, limit: int | None = None) -> dict:
    """Load staged files into orderbook_snapshots. Each file: one transaction (insert rows + mark merged)."""
    files = sorted(p for p in directory.glob("*.parquet")) if directory.exists() else []
    if limit:
        files = files[:limit]
    merged = skipped = rows = 0
    for f in files:
        done = storage.con.execute("SELECT COUNT(*) FROM book_files_merged WHERE file_name = ?", [f.name]).fetchone()[0]
        if not done:
            df = pd.read_parquet(f)
            storage.con.execute("BEGIN TRANSACTION")
            try:
                storage.insert("orderbook_snapshots", df, mode="append")
                storage.con.execute("INSERT INTO book_files_merged VALUES (?, ?, ?)",
                                    [f.name, len(df), datetime.now(timezone.utc).replace(tzinfo=None)])
                storage.con.execute("COMMIT")
            except Exception:
                storage.con.execute("ROLLBACK")
                raise
            merged += 1
            rows += len(df)
            src = str(df["source"].iloc[0]) if "source" in df.columns and len(df) else "clob_ws"
            day = (pd.Timestamp(df["recv_ts_utc"].min()).strftime("%Y-%m-%d")
                   if "recv_ts_utc" in df.columns and df["recv_ts_utc"].notna().any()
                   else datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        else:
            skipped += 1
            src, day = "clob_ws", datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if keep_files:
            dest = Path(storage.parquet_dir) / "orderbook_snapshots" / f"source={src}" / f"date={day}"
            dest.mkdir(parents=True, exist_ok=True)
            os.replace(f, dest / f.name)
        else:
            f.unlink()
    out = {"files_merged": merged, "files_already_merged": skipped, "rows": rows, "staging_dir": str(directory)}
    log_event(log, "books merged", **out)
    return out
