# Paper run status

Last check: 2026-12-22T00:37:45Z. Simulation only (no orders, no keys).

- r2_maker_5m: 17 chunks; latest 20261221T183120Z (reconnects 7, orders 28, fills 58); all chunks: rounds filled 755, pnl -253.34 USDC, -3.54 cents/share, t -1.98
- r2_taker_5m: 17 chunks; latest 20261221T184112Z (reconnects 9, orders 41, fills 41); all chunks: rounds filled 1588, pnl -193.85 USDC, -1.22 cents/share, t -1.05
- r2_taker_5m_skip60: 8 chunks; latest 20261222T002108Z (reconnects 2, orders 12, fills 12); all chunks: rounds filled 959, pnl -104.47 USDC, -1.09 cents/share, t -0.71

Findings: none

Keepalive: keepalive started 2026-12-21T23:29:37Z, ends about 2026-12-22T01:27:37Z.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
