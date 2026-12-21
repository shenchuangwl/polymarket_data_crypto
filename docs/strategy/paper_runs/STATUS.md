# Paper run status

Last check: 2026-12-21T12:37:41Z. Simulation only (no orders, no keys).

- r2_maker_5m: 16 chunks; latest 20261221T123109Z (reconnects 0, orders 0, fills 0); all chunks: rounds filled 732, pnl -255.48 USDC, -3.68 cents/share, t -2.02
- r2_taker_5m: 15 chunks; latest 20261221T063548Z (reconnects 17, orders 283, fills 284); all chunks: rounds filled 1308, pnl 16.55 USDC, 0.13 cents/share, t 0.10
- r2_taker_5m_skip60: 6 chunks; latest 20261221T122046Z (reconnects 0, orders 12, fills 12); all chunks: rounds filled 742, pnl 45.94 USDC, 0.62 cents/share, t 0.39

Findings: none

Keepalive: keepalive started 2026-12-21T11:40:47Z, ends about 2026-12-21T13:38:47Z.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
