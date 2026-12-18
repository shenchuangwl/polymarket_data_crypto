# Paper trading, all chunks

Simulation only. Definitions: `pmresearch/strategy/report.py`.

- r2_maker_5m: 1 chunks, 3 filled positions not settled yet
- r2_taker_5m: 1 chunks, 2 filled positions not settled yet

| variant | day | rounds_ordered | rounds_filled | fill_rate | shares | usdc | fees | pnl | cents_per_share | pnl_per_usdc | per_round_mean | per_round_se | t | round_win_rate | max_drawdown |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r2_maker_5m | all | 4 | 4 | 1 | 40 | 35.6 | 0 | -5.6 | -14 | -0.1573 | -1.4 |  |  | 0.75 | 8.5 |
| r2_maker_5m | 2026-12-18 | 4 | 4 | 1 | 40 | 35.6 | 0 | -5.6 | -14 | -0.1573 | -1.4 |  |  | 0.75 | 8.5 |
| r2_taker_5m | all | 4 | 4 | 1 | 40 | 35.2 | 0.0595 | -5.26 | -13.15 | -0.1494 | -1.315 |  |  | 0.75 | 7.817 |
| r2_taker_5m | 2026-12-18 | 4 | 4 | 1 | 40 | 35.2 | 0.0595 | -5.26 | -13.15 | -0.1494 | -1.315 |  |  | 0.75 | 7.817 |
