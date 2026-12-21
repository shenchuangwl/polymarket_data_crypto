# Paper run status

Last check: 2026-12-21T18:37:34Z. Simulation only (no orders, no keys).

- r2_maker_5m: 17 chunks; latest 20261221T183120Z (reconnects 0, orders 0, fills 0); all chunks: rounds filled 732, pnl -255.48 USDC, -3.68 cents/share, t -2.02
- r2_taker_5m: 16 chunks; latest 20261221T124100Z (reconnects 58, orders 239, fills 241); all chunks: rounds filled 1550, pnl -178.49 USDC, -1.15 cents/share, t -0.98
- r2_taker_5m_skip60: 7 chunks; latest 20261221T182057Z (reconnects 0, orders 0, fills 0); all chunks: rounds filled 931, pnl -107.51 USDC, -1.15 cents/share, t -0.73

Findings: none

Keepalive: keepalive started 2026-12-21T17:35:13Z, ends about 2026-12-21T19:33:13Z.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
