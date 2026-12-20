# Paper run status

Last check: 2026-12-20T18:37:34Z. Simulation only (no orders, no keys).

- r2_maker_5m: 13 chunks; latest 20261220T182933Z (reconnects 0, orders 0, fills 0); all chunks: rounds filled 484, pnl -196.31 USDC, -4.30 cents/share, t -1.98
- r2_taker_5m: 13 chunks; latest 20261220T182923Z (reconnects 0, orders 0, fills 0); all chunks: rounds filled 715, pnl -129.61 USDC, -1.81 cents/share, t -1.08
- r2_taker_5m_skip60: 3 chunks; latest 20261220T181451Z (reconnects 3, orders 0, fills 0); all chunks: rounds filled 143, pnl -56.90 USDC, -3.98 cents/share, t -1.14

Findings: none

Keepalive: keepalive started 2026-12-20T17:58:10Z, ends about 2026-12-20T19:56:10Z.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
