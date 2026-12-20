#!/usr/bin/env bash
# Long paper-trading run as a series of chunks (simulation only: no keys, no signing, no orders).
# Each chunk is one `pmresearch paper` process with its own output directory, so a crash, a reboot or a stop loses
# at most the last few minutes of one chunk. Combine all chunks with:  python -m pmresearch paper-report --settle
#
# Usage:  scripts/paper_loop.sh VARIANT [CHUNK_MINUTES=360] [UNTIL_UTC_DATE]
#   e.g.  scripts/paper_loop.sh r2_taker_5m 360 2027-01-01      (stops after that UTC date)
# Env:    VENV (default .venv), PAPER_ROOT (default reports/generated/paper)
# Output: $PAPER_ROOT/<variant>/<UTC stamp>/{journal,orders,fills,settlements,markets,summary}.parquet, stats.json
# Log:    logs/paper_<variant>.log
set -uo pipefail
cd "$(dirname "$0")/.."
VARIANT="${1:?usage: scripts/paper_loop.sh VARIANT [CHUNK_MINUTES] [UNTIL_UTC_DATE]}"
CHUNK="${2:-360}"
UNTIL="${3:-}"
PY="${VENV:-.venv}/bin/python"
ROOT="${PAPER_ROOT:-reports/generated/paper}"
mkdir -p logs "$ROOT/$VARIANT"
[ -x "$PY" ] || { echo "venv not found at ${VENV:-.venv} (python3 -m venv .venv && .venv/bin/pip install -e .)"; exit 2; }
while :; do
  if [ -n "$UNTIL" ] && [[ "$(date -u +%F)" > "$UNTIL" ]]; then
    echo "$(date -u +%FT%TZ) past $UNTIL, stopping" >> "logs/paper_${VARIANT}.log"
    break
  fi
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
  echo "$(date -u +%FT%TZ) chunk $STAMP start (${CHUNK} min)" >> "logs/paper_${VARIANT}.log"
  "$PY" -m pmresearch --no-progress paper --variant "$VARIANT" --minutes "$CHUNK" --settle-wait-min 10 \
      --out "$ROOT/$VARIANT/$STAMP" --carry-day-pnl "$ROOT/$VARIANT" >> "logs/paper_${VARIANT}.log" 2>&1
  rc=$?
  echo "$(date -u +%FT%TZ) chunk $STAMP end rc=$rc" >> "logs/paper_${VARIANT}.log"
  [ "$rc" -eq 0 ] || sleep 30
done
