# Paper run status

Last check: 2026-12-19T06:37:28Z. Simulation only (no orders, no keys).

- r2_maker_5m: 3 chunks; latest 20261219T003725Z (reconnects 5, orders 5, fills 13); all chunks: rounds filled 85, pnl -16.28 USDC, -2.06 cents/share, t -0.39
- r2_taker_5m: 3 chunks; latest 20261219T003725Z (reconnects 4, orders 4, fills 3); all chunks: rounds filled 126, pnl 18.82 USDC, 1.49 cents/share, t 0.39

Findings: restarted: r2_taker_5m loop was not running; stale: r2_taker_5m last flush 21301s ago (reports/generated/paper/r2_taker_5m/20261219T003725Z/); restarted: r2_maker_5m loop was not running; stale: r2_maker_5m last flush 21301s ago (reports/generated/paper/r2_maker_5m/20261219T003725Z/)

Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
