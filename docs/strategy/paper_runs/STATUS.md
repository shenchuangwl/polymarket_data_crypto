# Paper run status

Last check: 2026-12-20T00:38:02Z. Simulation only (no orders, no keys).

- r2_maker_5m: 10 chunks; latest 20261220T002900Z (reconnects 0, orders 4, fills 11); all chunks: rounds filled 343, pnl -147.31 USDC, -4.58 cents/share, t -1.86
- r2_taker_5m: 10 chunks; latest 20261220T002900Z (reconnects 0, orders 4, fills 4); all chunks: rounds filled 525, pnl -37.36 USDC, -0.71 cents/share, t -0.36

Findings: none

Keepalive: keepalive started 2026-12-20T00:13:38Z, ends about 2026-12-20T02:11:38Z (renewed after a machine restart at about 00:13).
Open issue: R2 taker enters at the open of 5-minute rounds on a thin, wide book and fills far below the 0.85 band (31 of 228 settled taker fills); see NOTES.md 2026-12-19 17:16. Parameters unchanged pending the user's decision.
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
