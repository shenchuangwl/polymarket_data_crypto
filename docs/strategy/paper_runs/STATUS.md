# Paper run status

Last check: 2026-12-19T17:14:17Z. Simulation only (no orders, no keys).

- r2_maker_5m: 5 chunks; latest 20261219T145356Z (reconnects 6, orders 108, fills 180); all chunks: rounds filled 171, pnl -53.32 USDC, -3.40 cents/share, t -1.01
- r2_taker_5m: 5 chunks; latest 20261219T145356Z (reconnects 3, orders 109, fills 110); all chunks: rounds filled 239, pnl -8.29 USDC, -0.35 cents/share, t -0.13

Findings: machine booted 0 min ago (loops stopped while it was down); restarted: r2_taker_5m loop was not running; restarted: r2_maker_5m loop was not running

Keepalive: keepalive started 2026-12-19T17:14:15Z, ends about 2026-12-19T19:12:15Z (renewed after a machine restart at about 17:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
