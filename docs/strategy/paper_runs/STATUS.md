# Paper run status

Last check: 2026-12-18T18:37:36Z. Simulation only (no orders, no keys).

- r2_maker_5m: 1 chunks; latest 20261218T175255Z (reconnects 9, orders 11, fills 25); all chunks: rounds filled 10, pnl 3.30 USDC, 3.30 cents/share, t 0.31
- r2_taker_5m: 1 chunks; latest 20261218T175255Z (reconnects 8, orders 11, fills 11); all chunks: rounds filled 11, pnl 6.64 USDC, 6.04 cents/share, t 0.57

Findings: restarted: r2_taker_5m loop was not running; stale: r2_taker_5m last flush 2078s ago (reports/generated/paper/r2_taker_5m/20261218T175255Z/); restarted: r2_maker_5m loop was not running; stale: r2_maker_5m last flush 2078s ago (reports/generated/paper/r2_maker_5m/20261218T175255Z/)

Combined results: paper_summary.md (all chunks, per UTC day).
