# Paper run status

Last check: 2026-12-21T00:37:31Z. Simulation only (no orders, no keys).

- r2_maker_5m: 14 chunks; latest 20261221T003045Z (reconnects 0, orders 4, fills 8); all chunks: rounds filled 506, pnl -224.42 USDC, -4.70 cents/share, t -2.22
- r2_taker_5m: 14 chunks; latest 20261221T003035Z (reconnects 0, orders 5, fills 5); all chunks: rounds filled 743, pnl -134.17 USDC, -1.80 cents/share, t -1.10
- r2_taker_5m_skip60: 4 chunks; latest 20261221T001554Z (reconnects 7, orders 16, fills 17); all chunks: rounds filled 171, pnl -98.86 USDC, -5.78 cents/share, t -1.69

Findings: none

Keepalive: keepalive started 2026-12-20T23:52:22Z, ends about 2026-12-21T01:50:22Z.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
