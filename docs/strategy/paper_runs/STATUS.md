# Paper run status

Last check: 2026-12-19T12:37:36Z. Simulation only (no orders, no keys).

- r2_maker_5m: 4 chunks; latest 20261219T063728Z (reconnects 0, orders 4, fills 5); all chunks: rounds filled 88, pnl -23.06 USDC, -2.84 cents/share, t -0.55
- r2_taker_5m: 4 chunks; latest 20261219T063728Z (reconnects 0, orders 5, fills 5); all chunks: rounds filled 131, pnl 16.91 USDC, 1.29 cents/share, t 0.35

Findings: restarted: r2_taker_5m loop was not running; stale: r2_taker_5m last flush 21306s ago (reports/generated/paper/r2_taker_5m/20261219T063728Z/); restarted: r2_maker_5m loop was not running; stale: r2_maker_5m last flush 21306s ago (reports/generated/paper/r2_maker_5m/20261219T063728Z/)

Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
