#!/usr/bin/env bash
# End-to-end local run on a small wallet sample: phases 3-6 (phases 1-2 run first only if their tables are empty).
# Read-only research: nothing here places orders, signs or connects a wallet.
#
# Usage:  scripts/run_local.sh [SAMPLE_WALLETS]        (default 3)
# Env:    PMRESEARCH_CONFIG (optional), VENV (default .venv)
set -euo pipefail
cd "$(dirname "$0")/.."
SAMPLE="${1:-3}"
VENV="${VENV:-.venv}"
PY="${VENV}/bin/python"
[ -x "$PY" ] || { echo "venv not found at $VENV (python3 -m venv .venv && .venv/bin/pip install -e .)"; exit 2; }
export PYTHONPATH="${PYTHONPATH:-}:$(pwd)/src"
PM="$PY -m pmresearch"

echo "== status (exit 3 = Polymarket APIs unreachable; nothing is fetched)"
$PM status || { rc=$?; echo "status failed (rc=$rc); stopping"; exit $rc; }

count() { $PY - "$1" <<'PYEOF'
import sys, duckdb
from pmresearch.config import load_config
cfg = load_config()
p = cfg.path_of("storage.duckdb_path")
try:
    con = duckdb.connect(str(p), read_only=True)
    print(con.execute(f"SELECT COUNT(*) FROM {sys.argv[1]}").fetchone()[0])
except Exception:
    print(0)
PYEOF
}

if [ "$(count markets)" = "0" ]; then $PM run-phase 1; fi
if [ "$(count wallets)" = "0" ]; then $PM run-phase 2; fi

$PM run-phase 3 --sample "$SAMPLE" --refresh
$PM run-phase 4
$PM run-phase 5
$PM run-phase 6
echo "== done. Reports: reports/generated/<UTC timestamp>/report.md ; logs: logs/pmresearch.jsonl"
