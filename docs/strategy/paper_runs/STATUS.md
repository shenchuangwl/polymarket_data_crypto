# Paper run status

Last check: 2026-12-23T22:55:28Z. Simulation only (no orders, no keys).

**Stopped early by the user on 2026-12-23** (planned end was 2027-01-01). Last saved snapshot 22:54:23 UTC; the three paper processes ended by 22:55:17 UTC. Loops, keepalive and the 6-hourly scheduled check are stopped. Positions held at the stop were settled afterwards with `paper-report --settle`. See NOTES.md, 2026-12-23 22:55.

- r2_maker_5m: 19 chunks; latest 20261223T183841Z (reconnects 2, orders 202, fills 355); all chunks: rounds filled 1007, pnl -325.32 USDC, -3.40 cents/share, t -2.23
- r2_taker_5m: 19 chunks; latest 20261223T183841Z (reconnects 3, orders 203, fills 205); all chunks: rounds filled 1834, pnl -198.28 USDC, -1.08 cents/share, t -1.02
- r2_taker_5m_skip60: 9 chunks; latest 20261223T183841Z (reconnects 1, orders 199, fills 201); all chunks: rounds filled 1205, pnl -182.98 USDC, -1.52 cents/share, t -1.13

Findings: keepalive: no background task running (stopped on purpose with the run)

Keepalive: last window started 2026-12-23T22:35:20Z; stopped at 22:52 UTC with the run.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
