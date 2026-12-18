# Paper run status

Last check: 2026-12-18T18:37:36Z. Simulation only (no orders, no keys).

- r2_maker_5m: 1 chunks; latest 20261218T175255Z (reconnects 9, orders 11, fills 25); all chunks: rounds filled 10, pnl 3.30 USDC, 3.30 cents/share, t 0.31
- r2_taker_5m: 1 chunks; latest 20261218T175255Z (reconnects 8, orders 11, fills 11); all chunks: rounds filled 11, pnl 6.64 USDC, 6.04 cents/share, t 0.57

Findings: restarted: r2_taker_5m loop was not running; stale: r2_taker_5m last flush 2078s ago (reports/generated/paper/r2_taker_5m/20261218T175255Z/); restarted: r2_maker_5m loop was not running; stale: r2_maker_5m last flush 2078s ago (reports/generated/paper/r2_maker_5m/20261218T175255Z/)

Combined results: paper_summary.md (all chunks, per UTC day).

Investigation (2026-12-18 18:38 UTC): the machine had just booted (uptime 0 min) while the workspace files were kept.
The cloud machine is stopped soon after a session turn ends and started again for the next one, so the paper loops
stopped at ~18:03 (last flush 18:02:58, right after the previous turn ended) and only ran again from 18:37. With checks
every 6 hours the loops would run only minutes per check. Testing now whether a tracked background task keeps the
machine up between turns.

Test result (18:58 UTC): with a tracked background task open after the turn ended, the machine stayed up for the whole
20 minutes (uptime 20 min, no reboot) and both loops kept writing (last flush 18:57:40). So the loops run continuously
only while such a task is open; one task lasts at most 2 hours and has to be renewed by a new session turn each time.
