# Paper run status

Last check: 2026-12-19T17:16:28Z. Simulation only (no orders, no keys).

- r2_maker_5m: 5 chunks; latest 20261219T145356Z (reconnects 6, orders 108, fills 180); all chunks: rounds filled 171, pnl -53.32 USDC, -3.40 cents/share, t -1.01
- r2_taker_5m: 5 chunks; latest 20261219T145356Z (reconnects 3, orders 109, fills 110); all chunks: rounds filled 239, pnl -8.29 USDC, -0.35 cents/share, t -0.13

Findings: machine booted 2 min ago (loops stopped while it was down)

Keepalive: keepalive started 2026-12-19T17:14:15Z, ends about 2026-12-19T19:12:15Z (renewed after a machine restart at about 17:14).
Open issue: R2 taker enters at the open of 5-minute rounds on a thin, wide book and fills far below the 0.85 band (31 of 228 settled taker fills); see NOTES.md 2026-12-19 17:16. Parameters unchanged pending the user's decision.
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
