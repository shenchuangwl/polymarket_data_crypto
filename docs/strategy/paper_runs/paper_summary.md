# Paper trading, all chunks

Simulation only. Definitions: `pmresearch/strategy/report.py`.

- r2_maker_5m: 6 chunks, 0 filled positions not settled yet
- r2_taker_5m: 6 chunks, 0 filled positions not settled yet

| variant | day | rounds_ordered | rounds_filled | fill_rate | shares | usdc | fees | pnl | cents_per_share | pnl_per_usdc | per_round_mean | per_round_se | t | round_win_rate | max_drawdown |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r2_maker_5m | all | 295 | 217 | 0.7356 | 2,007 | 1,716 | 0 | -39.4 | -1.963 | -0.023 | -0.1816 | 0.2708 | -0.6705 | 0.8479 | 92.05 |
| r2_maker_5m | 2026-12-18 | 120 | 81 | 0.675 | 755 | 646.5 | 0 | 8.498 | 1.126 | 0.0131 | 0.1049 | 0.4077 | 0.2573 | 0.8765 | 42.04 |
| r2_maker_5m | 2026-12-19 | 175 | 136 | 0.7771 | 1,252 | 1,070 | 0 | -47.89 | -3.827 | -0.0448 | -0.3522 | 0.3582 | -0.9832 | 0.8309 | 77.32 |
| r2_taker_5m | all | 305 | 303 | 0.9934 | 3,030 | 2,495 | 7.686 | 17.51 | 0.578 | 0.007 | 0.0578 | 0.2347 | 0.2463 | 0.8317 | 68.99 |
| r2_taker_5m | 2026-12-18 | 123 | 123 | 1 | 1,230 | 1,042 | 2.916 | 35.18 | 2.861 | 0.0338 | 0.286 | 0.361 | 0.7924 | 0.878 | 41.59 |
| r2_taker_5m | 2026-12-19 | 182 | 180 | 0.989 | 1,800 | 1,453 | 4.769 | -17.67 | -0.9816 | -0.0122 | -0.0982 | 0.3094 | -0.3172 | 0.8 | 64.52 |
