# Paper trading, all chunks

Simulation only. Definitions: `pmresearch/strategy/report.py`.

- r2_maker_5m: 3 chunks, 0 filled positions not settled yet
- r2_taker_5m: 3 chunks, 0 filled positions not settled yet

| variant | day | rounds_ordered | rounds_filled | fill_rate | shares | usdc | fees | pnl | cents_per_share | pnl_per_usdc | per_round_mean | per_round_se | t | round_win_rate | max_drawdown |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r2_maker_5m | all | 125 | 85 | 0.68 | 791.1 | 677.4 | 0 | -16.28 | -2.057 | -0.024 | -0.1915 | 0.4923 | -0.389 | 0.8471 | 40.76 |
| r2_maker_5m | 2026-12-18 | 120 | 81 | 0.675 | 755 | 646.5 | 0 | 8.498 | 1.126 | 0.0131 | 0.1049 | 0.4077 | 0.2573 | 0.8765 | 42.04 |
| r2_maker_5m | 2026-12-19 | 5 | 4 | 0.8 | 36.17 | 30.94 | 0 | -24.77 | -68.5 | -0.8007 | -6.194 | 3.559 | -1.74 | 0.25 | 25.7 |
| r2_taker_5m | all | 127 | 126 | 0.9921 | 1,260 | 1,068 | 2.982 | 18.82 | 1.494 | 0.0176 | 0.1494 | 0.3823 | 0.3907 | 0.8651 | 39.11 |
| r2_taker_5m | 2026-12-18 | 123 | 123 | 1 | 1,230 | 1,042 | 2.916 | 35.18 | 2.861 | 0.0338 | 0.286 | 0.361 | 0.7924 | 0.878 | 41.59 |
| r2_taker_5m | 2026-12-19 | 4 | 3 | 0.75 | 30 | 26.3 | 0.065 | -16.36 | -54.55 | -0.6222 | -5.455 | 4.628 | -1.179 | 0.3333 | 17.85 |
