# Paper trading, all chunks

Simulation only. Definitions: `pmresearch/strategy/report.py`.

- r2_maker_5m: 2 chunks, 0 filled positions not settled yet
- r2_taker_5m: 2 chunks, 0 filled positions not settled yet

| variant | day | rounds_ordered | rounds_filled | fill_rate | shares | usdc | fees | pnl | cents_per_share | pnl_per_usdc | per_round_mean | per_round_se | t | round_win_rate | max_drawdown |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r2_maker_5m | all | 120 | 81 | 0.675 | 755 | 646.5 | 0 | 8.498 | 1.126 | 0.0131 | 0.1049 | 0.4077 | 0.2573 | 0.8765 | 42.04 |
| r2_maker_5m | 2026-12-18 | 120 | 81 | 0.675 | 755 | 646.5 | 0 | 8.498 | 1.126 | 0.0131 | 0.1049 | 0.4077 | 0.2573 | 0.8765 | 42.04 |
| r2_taker_5m | all | 123 | 123 | 1 | 1,230 | 1,042 | 2.916 | 35.18 | 2.861 | 0.0338 | 0.286 | 0.361 | 0.7924 | 0.878 | 41.59 |
| r2_taker_5m | 2026-12-18 | 123 | 123 | 1 | 1,230 | 1,042 | 2.916 | 35.18 | 2.861 | 0.0338 | 0.286 | 0.361 | 0.7924 | 0.878 | 41.59 |
