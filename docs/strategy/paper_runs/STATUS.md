# Paper run status

Last check: 2026-12-20T00:29:26Z. Simulation only (no orders, no keys).

- r2_maker_5m: 9 chunks; latest 20261220T001853Z (reconnects 0, orders 11, fills 19); all chunks: rounds filled 335, pnl -129.21 USDC, -4.12 cents/share, t -1.65
- r2_taker_5m: 9 chunks; latest 20261220T001853Z (reconnects 0, orders 11, fills 11); all chunks: rounds filled 517, pnl -35.83 USDC, -0.69 cents/share, t -0.34

Findings: none

Keepalive: keepalive started 2026-12-20T00:13:38Z, ends about 2026-12-20T02:11:38Z (renewed after a machine restart at about 00:13).
Open issue: R2 taker enters at the open of 5-minute rounds on a thin, wide book and fills far below the 0.85 band (31 of 228 settled taker fills); see NOTES.md 2026-12-19 17:16. Parameters unchanged pending the user's decision.
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
