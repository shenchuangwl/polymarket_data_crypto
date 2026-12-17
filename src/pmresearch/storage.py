"""Storage: partitioned parquet (table/source/date) + DuckDB tables & views.

- Collected rows are appended as parquet parts AND upserted into the DuckDB table defined in sql/schema.sql
  (INSERT OR IGNORE on the primary key, so re-fetching is idempotent).
- Derived tables (metrics, scores, labels ...) live in DuckDB and are exported by report.py.
- `refresh_views()` creates v_<table> views over all parquet parts for ad-hoc analysis.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import pandas as pd

from pmresearch.config import PROJECT_ROOT, Config
from pmresearch.log import get_logger, log_event

log = get_logger("storage")


class Storage:
    def __init__(self, cfg: Config, db_path: str | Path | None = None, parquet_dir: str | Path | None = None):
        self.cfg = cfg
        self.db_path = Path(db_path) if db_path else cfg.path_of("storage.duckdb_path")
        self.parquet_dir = Path(parquet_dir) if parquet_dir else cfg.path_of("storage.parquet_dir")
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.parquet_dir.mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect(str(self.db_path))
        self.init_schema()

    def close(self) -> None:
        self.con.close()

    def init_schema(self) -> None:
        schema = Path(self.cfg.path_of("storage.schema_sql"))
        if not schema.exists():  # e.g. PMRESEARCH_ROOT points at a data-only directory
            schema = PROJECT_ROOT / "sql" / "schema.sql"
        self.con.execute(schema.read_text(encoding="utf-8"))
        self._migrate()

    # ------------------------------------------------------------------ migrations (run once per database)
    def _migrate(self) -> None:
        self.con.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name VARCHAR PRIMARY KEY, "
                         "applied_at_utc TIMESTAMP, detail VARCHAR)")
        done = {r[0] for r in self.con.execute("SELECT name FROM schema_migrations").fetchall()}
        for name, fn in (("activity_uid_condition_v1", self._migrate_activity_uid_condition),):
            if name not in done:
                detail = fn()
                self.con.execute("INSERT INTO schema_migrations VALUES (?, ?, ?)",
                                 [name, datetime.now(timezone.utc).replace(tzinfo=None), detail])
                log_event(log, "migration applied", name=name, detail=detail)

    def _migrate_activity_uid_condition(self) -> str:
        """Re-key stored token-less activity rows (MERGE, REDEEM, ...) to the key that includes the condition
        (collectors.data_api.activity_uid), so re-fetching does not store them a second time. A row is re-keyed only
        when its old key is reproduced exactly from the stored columns; other rows are left as they are. Rows lost
        to the old key are recovered by re-fetching (fetch-wallet --force)."""
        from pmresearch.collectors import uid
        from pmresearch.collectors.data_api import activity_uid
        rows = self.con.execute("SELECT activity_uid, source, wallet, type, tx_hash, side, size, usdc_size, ts_unix, "
                                "condition_id FROM activity WHERE token_id IS NULL OR token_id = ''").fetchall()
        def f(x):
            return None if x is None or (isinstance(x, float) and x != x) else x
        moves, skipped = [], 0
        for old, src, w, typ, tx, side, size, usdc, ts, cid in rows:
            size, usdc, side = f(size), f(usdc), (side or "")
            if uid(src, w, typ, tx, "", side, size, usdc, ts) != old:
                skipped += 1
                continue
            new = activity_uid(src, w, typ, tx, "", side, size, usdc, ts, cid)
            if new != old:
                moves.append((new, old))
        if moves:
            self.con.executemany("UPDATE activity SET activity_uid = ? WHERE activity_uid = ?", moves)
        return f"re-keyed {len(moves)} token-less activity rows; left {skipped} whose old key did not reproduce"

    def table_columns(self, table: str) -> list[str]:
        rows = self.con.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position",
            [table]).fetchall()
        return [r[0] for r in rows]

    def has_primary_key(self, table: str) -> bool:
        if not hasattr(self, "_pk_cache"):
            self._pk_cache = {}
        if table not in self._pk_cache:
            n = self.con.execute("SELECT COUNT(*) FROM duckdb_constraints() WHERE table_name = ? AND "
                                 "constraint_type IN ('PRIMARY KEY', 'UNIQUE')", [table]).fetchone()[0]
            self._pk_cache[table] = n > 0
        return self._pk_cache[table]

    # ------------------------------------------------------------------ writes
    def write_parquet(self, table: str, df: pd.DataFrame, source: str, date: str | None = None) -> Path | None:
        if df is None or df.empty:
            return None
        date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        d = self.parquet_dir / table / f"source={source}" / f"date={date}"
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"part-{uuid.uuid4().hex[:12]}.parquet"
        df.to_parquet(path, index=False)
        return path

    def insert(self, table: str, df: pd.DataFrame, mode: str = "ignore") -> int:
        """Insert DataFrame rows into a DuckDB table, aligning to its columns.

        mode: 'ignore' (INSERT OR IGNORE on PK), 'replace' (INSERT OR REPLACE), 'append' (plain INSERT).
        """
        if df is None or df.empty:
            return 0
        cols = self.table_columns(table)
        aligned = pd.DataFrame({c: df[c] if c in df.columns else None for c in cols})
        self.con.register("_incoming", aligned)
        if mode != "append" and not self.has_primary_key(table):
            mode = "append"  # OR IGNORE / OR REPLACE need a key; keyless tables (snapshots, logs) just append
        verb = {"ignore": "INSERT OR IGNORE", "replace": "INSERT OR REPLACE", "append": "INSERT"}[mode]
        before = self.count(table)
        self.con.execute(f"{verb} INTO {table} SELECT * FROM _incoming")
        self.con.unregister("_incoming")
        return self.count(table) - before

    def ingest(self, table: str, df: pd.DataFrame, source: str, mode: str = "ignore") -> int:
        """Parquet part + DuckDB insert. Returns number of new DuckDB rows."""
        if df is None or df.empty:
            return 0
        self.write_parquet(table, df, source)
        n = self.insert(table, df, mode=mode)
        log_event(log, "ingested", table=table, source=source, rows=len(df), new=n)
        return n

    def replace_where(self, table: str, df: pd.DataFrame, where: str, params: list | None = None) -> int:
        """Delete rows matching `where` then append df (used for recomputed derived tables)."""
        self.con.execute(f"DELETE FROM {table} WHERE {where}", params or [])
        return self.insert(table, df, mode="append")

    # ------------------------------------------------------------------ reads
    def count(self, table: str) -> int:
        return int(self.con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    def df(self, sql: str, params: list | None = None) -> pd.DataFrame:
        return self.con.execute(sql, params or []).df()

    def table(self, table: str, where: str = "", params: list | None = None) -> pd.DataFrame:
        q = f"SELECT * FROM {table}" + (f" WHERE {where}" if where else "")
        return self.df(q, params)

    def refresh_views(self) -> list[str]:
        made = []
        if not self.parquet_dir.exists():
            return made
        for tdir in sorted(p for p in self.parquet_dir.iterdir() if p.is_dir()):
            if not any(tdir.rglob("*.parquet")):
                continue
            glob = str(tdir / "**" / "*.parquet").replace("'", "''")
            self.con.execute(
                f"CREATE OR REPLACE VIEW v_{tdir.name} AS SELECT * FROM "
                f"read_parquet('{glob}', hive_partitioning=1, union_by_name=1)")
            made.append(f"v_{tdir.name}")
        return made


_FETCH_COLS = ("source", "endpoint", "params_hash", "params_json", "page", "cursor", "rows", "status", "http_status",
               "error", "archive_path", "fetched_at_utc", "row_kind", "job_key", "window_start", "window_end",
               "covered_from", "covered_to", "truncated", "range_unit", "snapshot_id")


class DuckFetchLog:
    """Persists fetch log rows to DuckDB `fetch_log` (provenance + resume + incremental runs)."""

    def __init__(self, storage: Storage):
        self.s = storage

    def record(self, *, source: str, endpoint: str, params_hash: str, params_json: str, page: int, cursor: str,
               rows: int, status: str, http_status: int | None = None, error: str | None = None,
               archive_path: str | None = None, **meta) -> None:
        vals = dict(source=source, endpoint=endpoint, params_hash=params_hash, params_json=params_json, page=page,
                    cursor=cursor, rows=rows, status=status, http_status=http_status, error=error,
                    archive_path=archive_path,
                    fetched_at_utc=datetime.now(timezone.utc).replace(tzinfo=None))
        for k in _FETCH_COLS[12:]:
            vals[k] = meta.get(k)
        if vals["row_kind"] is None:
            vals["row_kind"] = "page"
        cols = ", ".join(_FETCH_COLS)
        self.s.con.execute(f"INSERT INTO fetch_log ({cols}) VALUES ({', '.join('?' * len(_FETCH_COLS))})",
                           [vals[c] for c in _FETCH_COLS])

    def last_state(self, source: str, endpoint: str, params_hash: str) -> dict | None:
        row = self.s.con.execute(
            "SELECT status, cursor, page FROM fetch_log WHERE source=? AND endpoint=? AND params_hash=? "
            "AND COALESCE(row_kind, 'page') = 'page' "
            "ORDER BY fetched_at_utc DESC, page DESC, CASE WHEN status='page' THEN 0 ELSE 1 END DESC LIMIT 1",
            [source, endpoint, params_hash]).fetchone()
        return None if row is None else {"status": row[0], "cursor": row[1], "page": row[2]}

    def runs(self, job_key: str) -> list[dict]:
        """Latest run-level row per run (params_hash) of a job, oldest run first."""
        df = self.s.df(
            "SELECT * EXCLUDE (rn) FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY params_hash "
            "ORDER BY fetched_at_utc DESC, CASE WHEN status='run_start' THEN 1 ELSE 0 END) AS rn "
            "FROM fetch_log WHERE job_key = ? AND row_kind = 'run') WHERE rn = 1 ORDER BY fetched_at_utc, window_start",
            [job_key])
        return [_clean_row(r) for r in df.to_dict("records")]

    def summary(self) -> pd.DataFrame:
        return self.s.df(
            "SELECT source, endpoint, COUNT(DISTINCT params_hash) AS requests, SUM(rows) AS rows, "
            "SUM(CASE WHEN status='complete' THEN 1 ELSE 0 END) AS complete_runs, "
            "SUM(CASE WHEN status='capped' THEN 1 ELSE 0 END) AS capped_runs, "
            "SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS errors, "
            "MIN(fetched_at_utc) AS first_fetch_utc, MAX(fetched_at_utc) AS last_fetch_utc "
            "FROM fetch_log WHERE COALESCE(row_kind, 'page') = 'page' GROUP BY 1,2 ORDER BY 1,2")


def _clean_row(r: dict) -> dict:
    out = {}
    for k, v in r.items():
        try:
            if pd.isna(v):
                v = None
        except (TypeError, ValueError):
            pass
        if hasattr(v, "item") and not isinstance(v, (str, bytes)):
            try:
                v = v.item()
            except (AttributeError, ValueError):
                pass
        out[k] = v
    return out


def max_value(storage: "Storage", table: str, column: str, where: str = "", params: list | None = None):
    """MAX(column) of a table (None when empty or the table/column is missing)."""
    try:
        row = storage.con.execute(f"SELECT MAX({column}) FROM {table}" + (f" WHERE {where}" if where else ""),
                                  params or []).fetchone()
    except duckdb.Error:
        return None
    v = row[0] if row else None
    return None if v is None else v


def to_json(value) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)
