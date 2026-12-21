# Paper run status

Last check: 2026-12-21T06:37:29Z. Simulation only (no orders, no keys).

- r2_maker_5m: 15 chunks; latest 20261221T063057Z (reconnects 0, orders 4, fills 6); all chunks: rounds filled 715, pnl -220.88 USDC, -3.26 cents/share, t -1.78
- r2_taker_5m: 14 chunks; latest 20261221T003035Z (reconnects 42, orders 288, fills 291); all chunks: rounds filled 1026, pnl -78.61 USDC, -0.76 cents/share, t -0.54
- r2_taker_5m_skip60: 5 chunks; latest 20261221T061604Z (reconnects 1, orders 16, fills 15); all chunks: rounds filled 458, pnl 14.01 USDC, 0.31 cents/share, t 0.14

Findings: none

Keepalive: keepalive started 2026-12-21T05:46:33Z, ends about 2026-12-21T07:44:33Z.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
