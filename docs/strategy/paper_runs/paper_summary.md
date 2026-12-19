# Paper trading, all chunks

Simulation only. Definitions: `pmresearch/strategy/report.py`.

- r2_maker_5m: 4 chunks, 0 filled positions not settled yet
- r2_taker_5m: 4 chunks, 0 filled positions not settled yet

| variant | day | rounds_ordered | rounds_filled | fill_rate | shares | usdc | fees | pnl | cents_per_share | pnl_per_usdc | per_round_mean | per_round_se | t | round_win_rate | max_drawdown |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r2_maker_5m | all | 129 | 88 | 0.6822 | 813.2 | 696.3 | 0 | -23.06 | -2.836 | -0.0331 | -0.2621 | 0.48 | -0.5459 | 0.8409 | 46.62 |
| r2_maker_5m | 2026-12-18 | 120 | 81 | 0.675 | 755 | 646.5 | 0 | 8.498 | 1.126 | 0.0131 | 0.1049 | 0.4077 | 0.2573 | 0.8765 | 42.04 |
| r2_maker_5m | 2026-12-19 | 9 | 7 | 0.7778 | 58.27 | 49.83 | 0 | -31.56 | -54.16 | -0.6334 | -4.509 | 2.614 | -1.725 | 0.4286 | 31.56 |
| r2_taker_5m | all | 132 | 131 | 0.9924 | 1,310 | 1,110 | 3.094 | 16.91 | 1.29 | 0.0152 | 0.1291 | 0.37 | 0.3488 | 0.8626 | 44.03 |
| r2_taker_5m | 2026-12-18 | 123 | 123 | 1 | 1,230 | 1,042 | 2.916 | 35.18 | 2.861 | 0.0338 | 0.286 | 0.361 | 0.7924 | 0.878 | 41.59 |
| r2_taker_5m | 2026-12-19 | 9 | 8 | 0.8889 | 80 | 68.1 | 0.1776 | -18.28 | -22.85 | -0.2684 | -2.285 | 2.217 | -1.031 | 0.625 | 20.86 |
