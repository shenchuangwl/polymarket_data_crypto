# Paper run status

Last check: 2026-12-23T18:38:40Z. Simulation only (no orders, no keys).

- r2_maker_5m: 18 chunks; latest 20261222T003532Z (reconnects 18, orders 134, fills 335); all chunks: rounds filled 862, pnl -291.93 USDC, -3.56 cents/share, t -2.14
- r2_taker_5m: 18 chunks; latest 20261222T004554Z (reconnects 15, orders 36, fills 36); all chunks: rounds filled 1631, pnl -235.38 USDC, -1.44 cents/share, t -1.27
- r2_taker_5m_skip60: 8 chunks; latest 20261222T002108Z (reconnects 19, orders 59, fills 59); all chunks: rounds filled 1006, pnl -160.55 USDC, -1.60 cents/share, t -1.06

Findings: machine booted 1 min ago (loops stopped while it was down); keepalive: no background task running; restarted: r2_taker_5m loop was not running; stale: r2_taker_5m last flush 141148s ago (reports/generated/paper/r2_taker_5m/20261222T004554Z/); restarted: r2_maker_5m loop was not running; stale: r2_maker_5m last flush 141171s ago (reports/generated/paper/r2_maker_5m/20261222T003532Z/); restarted: r2_taker_5m_skip60 loop was not running; stale: r2_taker_5m_skip60 last flush 141134s ago (reports/generated/paper/r2_taker_5m_skip60/20261222T002108Z/)

Keepalive: keepalive started 2026-12-22T01:27:48Z, ends about 2026-12-22T03:25:48Z.
Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).
Combined results: paper_summary.md (all chunks, per UTC day).
Run notes (kept by hand): NOTES.md.
