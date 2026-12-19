# Paper trading, all chunks

Simulation only. Definitions: `pmresearch/strategy/report.py`.

- r2_maker_5m: 5 chunks, 0 filled positions not settled yet
- r2_taker_5m: 5 chunks, 0 filled positions not settled yet

| variant | day | rounds_ordered | rounds_filled | fill_rate | shares | usdc | fees | pnl | cents_per_share | pnl_per_usdc | per_round_mean | per_round_se | t | round_win_rate | max_drawdown |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r2_maker_5m | all | 235 | 171 | 0.7277 | 1,568 | 1,341 | 0 | -53.32 | -3.401 | -0.0398 | -0.3118 | 0.3102 | -1.005 | 0.8363 | 87.51 |
| r2_maker_5m | 2026-12-18 | 120 | 81 | 0.675 | 755 | 646.5 | 0 | 8.498 | 1.126 | 0.0131 | 0.1049 | 0.4077 | 0.2573 | 0.8765 | 42.04 |
| r2_maker_5m | 2026-12-19 | 115 | 90 | 0.7826 | 812.8 | 694.7 | 0 | -61.82 | -7.605 | -0.089 | -0.6868 | 0.4543 | -1.512 | 0.8 | 70.09 |
| r2_taker_5m | all | 241 | 239 | 0.9917 | 2,390 | 1,982 | 5.992 | -8.292 | -0.3469 | -0.0042 | -0.0347 | 0.2771 | -0.1252 | 0.8285 | 65.26 |
| r2_taker_5m | 2026-12-18 | 123 | 123 | 1 | 1,230 | 1,042 | 2.916 | 35.18 | 2.861 | 0.0338 | 0.286 | 0.361 | 0.7924 | 0.878 | 41.59 |
| r2_taker_5m | 2026-12-19 | 118 | 116 | 0.9831 | 1,160 | 940.4 | 3.075 | -43.48 | -3.748 | -0.0462 | -0.3748 | 0.4207 | -0.891 | 0.7759 | 62.08 |
