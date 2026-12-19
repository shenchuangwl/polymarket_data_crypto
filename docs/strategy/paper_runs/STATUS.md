# Paper run status

Last check: 2026-12-19T14:56:28Z. Simulation only (no orders, no keys).

- r2_maker_5m: 4 chunks; latest 20261219T063728Z (reconnects 0, orders 4, fills 5); all chunks: rounds filled 88, pnl -23.06 USDC, -2.84 cents/share, t -0.55
- r2_taker_5m: 4 chunks; latest 20261219T063728Z (reconnects 0, orders 5, fills 5); all chunks: rounds filled 131, pnl 16.91 USDC, 1.29 cents/share, t 0.35

Findings: machine booted 2 min ago (loops stopped while it was down); stale: r2_taker_5m last flush 29638s ago (reports/generated/paper/r2_taker_5m/20261219T063728Z/); stale: r2_maker_5m last flush 29638s ago (reports/generated/paper/r2_maker_5m/20261219T063728Z/)

Keepalive: keepalive started 2026-12-19T14:54:11Z, ends about 2026-12-19T16:52:11Z.
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
