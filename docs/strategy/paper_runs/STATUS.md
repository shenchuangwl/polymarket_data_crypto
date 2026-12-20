# Paper run status

Last check: 2026-12-20T06:19:47Z. Simulation only (no orders, no keys).

- r2_maker_5m: 10 chunks; latest 20261220T002900Z (reconnects 9, orders 197, fills 372); all chunks: rounds filled 484, pnl -196.31 USDC, -4.30 cents/share, t -1.98
- r2_taker_5m: 10 chunks; latest 20261220T002900Z (reconnects 6, orders 141, fills 143); all chunks: rounds filled 662, pnl -111.49 USDC, -1.68 cents/share, t -0.95
- r2_taker_5m_skip60: 1 chunks; latest 20261220T061430Z (reconnects 0, orders 4, fills 4); all chunks: rounds filled 0, pnl 0.00 USDC, nan cents/share, t nan

Findings: none

Keepalive: keepalive started 2026-12-20T06:08:10Z, ends about 2026-12-20T08:06:10Z.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
