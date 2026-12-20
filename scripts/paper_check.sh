#!/usr/bin/env bash
# Periodic check of the long paper run (simulation only): redeploy if the machine is new, restart a stopped loop,
# export every chunk to docs/strategy/paper_runs (gzip CSV, committed), rebuild the combined summary, write STATUS.md,
# and commit + push to the current branch only. Prints one STATUS line per finding.
#
# Usage:  scripts/paper_check.sh [UNTIL_UTC_DATE=2027-01-01] [--no-push]
set -uo pipefail
cd "$(dirname "$0")/.."
UNTIL="${1:-2027-01-01}"
PUSH=1; [ "${2:-}" = "--no-push" ] && PUSH=0
VARIANTS="r2_taker_5m r2_maker_5m r2_taker_5m_skip60"   # skip60 added 2026-12-20 (see NOTES.md)
ROOT="reports/generated/paper"
DEST="docs/strategy/paper_runs"
PY=".venv/bin/python"
NOW="$(date -u +%FT%TZ)"
notes=()

if [ ! -x "$PY" ]; then                                   # a fresh machine: rebuild the environment
  python3 -m venv .venv && .venv/bin/pip install -q -e . && notes+=("redeployed: new machine, venv rebuilt")
fi
mkdir -p logs "$ROOT" "$DEST"
up_s=$(cut -d. -f1 /proc/uptime)
[ "$up_s" -lt 600 ] && notes+=("machine booted $((up_s / 60)) min ago (loops stopped while it was down)")
# the keepalive is a tracked background task of the checking session (sleep 7080, renewed every ~2 h)
KEEPALIVE="none"; [ -f logs/keepalive.txt ] && KEEPALIVE="$(cat logs/keepalive.txt)"
pgrep -f "sleep 7080" > /dev/null || notes+=("keepalive: no background task running")
export KEEPALIVE
for v in $VARIANTS; do
  if [[ "$(date -u +%F)" > "$UNTIL" ]]; then break; fi
  if ! pgrep -f "paper_loop.sh $v " > /dev/null; then
    setsid nohup scripts/paper_loop.sh "$v" 360 "$UNTIL" > /dev/null 2>&1 < /dev/null &
    notes+=("restarted: $v loop was not running")
  fi
  latest="$(ls -1d "$ROOT/$v"/*/ 2>/dev/null | tail -1)"
  if [ -n "$latest" ] && [ -f "$latest/stats.json" ]; then
    age=$(( $(date +%s) - $(stat -c %Y "$latest/stats.json") ))
    [ "$age" -gt 900 ] && notes+=("stale: $v last flush ${age}s ago ($latest)")
  fi
done

"$PY" -m pmresearch --no-progress paper-report --root "$ROOT" --export "$DEST" > /dev/null 2>&1 \
  || notes+=("export failed")
"$PY" -m pmresearch --no-progress paper-report --root "$DEST" --settle --out "$DEST" > logs/paper_check_last.txt 2>&1 \
  || notes+=("summary failed (see logs/paper_check_last.txt)")
"$PY" - "$DEST" "$NOW" "${notes[@]+"${notes[@]}"}" <<'PYEOF'
import json, os, sys
from pathlib import Path
import pandas as pd
dest, now, notes = Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
lines = [f"# Paper run status", "", f"Last check: {now}. Simulation only (no orders, no keys).", ""]
sm = pd.read_parquet(dest / "paper_summary.parquet") if (dest / "paper_summary.parquet").exists() else pd.DataFrame()
for v in sorted(p.name for p in dest.iterdir() if p.is_dir()):
    chunks = sorted(p for p in (dest / v).iterdir() if p.is_dir())
    st = json.loads((chunks[-1] / "stats.json").read_text()) if chunks and (chunks[-1] / "stats.json").exists() else {}
    row = sm[(sm.get("variant") == v) & (sm.get("day") == "all")] if len(sm) else pd.DataFrame()
    tot = row.iloc[0].to_dict() if len(row) else {}
    lines.append(f"- {v}: {len(chunks)} chunks; latest {chunks[-1].name if chunks else '-'} "
                 f"(reconnects {st.get('reconnects', '-')}, orders {st.get('orders', '-')}, fills {st.get('fills', '-')}); "
                 f"all chunks: rounds filled {int(tot.get('rounds_filled', 0))}, pnl {tot.get('pnl', 0):.2f} USDC, "
                 f"{tot.get('cents_per_share', float('nan')):.2f} cents/share, t {tot.get('t', float('nan')):.2f}")
lines += ["", "Findings: " + ("; ".join(notes) if notes else "none"), "",
          "Keepalive: " + os.environ.get("KEEPALIVE", "none") + ".",
          ] + [ln.strip() for ln in   # lines of NOTES.md that start with these are copied here
               ((dest / "NOTES.md").read_text(encoding="utf-8").splitlines() if (dest / "NOTES.md").exists() else [])
               if ln.startswith(("Variant added:", "Open issue:"))] + [
          "Combined results: paper_summary.md (all chunks, per UTC day).",
          "Run notes (kept by hand): NOTES.md."]
(dest / "STATUS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
print("\n".join(lines))
PYEOF

if [ "$PUSH" = "1" ]; then
  git add "$DEST" && git commit -q -m "paper: checkpoint $NOW

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_01DTeWQ89Cp1CijiVv6iqy4m" || echo "STATUS nothing to commit"
  br="$(git rev-parse --abbrev-ref HEAD)"
  for i in 1 2 3 4; do git push -u origin "$br" > /dev/null 2>&1 && { echo "STATUS pushed $br"; break; }; sleep $((2 ** i)); done
fi
