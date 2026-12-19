# Paper run status

Last check: 2026-12-19T00:37:25Z. Simulation only (no orders, no keys).

- r2_maker_5m: 2 chunks; latest 20261218T183736Z (reconnects 94, orders 110, fills 147); all chunks: rounds filled 81, pnl 8.50 USDC, 1.13 cents/share, t 0.26
- r2_taker_5m: 2 chunks; latest 20261218T183736Z (reconnects 99, orders 112, fills 112); all chunks: rounds filled 123, pnl 35.18 USDC, 2.86 cents/share, t 0.79

Findings: restarted: r2_taker_5m loop was not running; stale: r2_taker_5m last flush 13172s ago (reports/generated/paper/r2_taker_5m/20261218T183736Z/); restarted: r2_maker_5m loop was not running; stale: r2_maker_5m last flush 13171s ago (reports/generated/paper/r2_maker_5m/20261218T183736Z/)

Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
