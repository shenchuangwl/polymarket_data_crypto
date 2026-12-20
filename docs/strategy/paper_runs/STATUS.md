# Paper run status

Last check: 2026-12-20T00:18:53Z. Simulation only (no orders, no keys).

- r2_maker_5m: 8 chunks; latest 20261220T001340Z (reconnects 0, orders 3, fills 2); all chunks: rounds filled 329, pnl -137.48 USDC, -4.47 cents/share, t -1.77
- r2_taker_5m: 8 chunks; latest 20261220T001340Z (reconnects 0, orders 4, fills 4); all chunks: rounds filled 509, pnl -53.31 USDC, -1.05 cents/share, t -0.51

Findings: machine booted 5 min ago (loops stopped while it was down); restarted: r2_taker_5m loop was not running; restarted: r2_maker_5m loop was not running

Keepalive: keepalive started 2026-12-20T00:13:38Z, ends about 2026-12-20T02:11:38Z (renewed after a machine restart at about 00:13).
Open issue: R2 taker enters at the open of 5-minute rounds on a thin, wide book and fills far below the 0.85 band (31 of 228 settled taker fills); see NOTES.md 2026-12-19 17:16. Parameters unchanged pending the user's decision.
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
