# Paper run status

Last check: 2026-12-19T18:37:35Z. Simulation only (no orders, no keys).

- r2_maker_5m: 6 chunks; latest 20261219T171417Z (reconnects 2, orders 61, fills 98); all chunks: rounds filled 217, pnl -39.40 USDC, -1.96 cents/share, t -0.67
- r2_taker_5m: 6 chunks; latest 20261219T171417Z (reconnects 0, orders 64, fills 64); all chunks: rounds filled 303, pnl 17.51 USDC, 0.58 cents/share, t 0.25

Findings: none

Keepalive: keepalive started 2026-12-19T17:14:15Z, ends about 2026-12-19T19:12:15Z (renewed after a machine restart at about 17:14).
Open issue: R2 taker enters at the open of 5-minute rounds on a thin, wide book and fills far below the 0.85 band (31 of 228 settled taker fills); see NOTES.md 2026-12-19 17:16. Parameters unchanged pending the user's decision.
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
