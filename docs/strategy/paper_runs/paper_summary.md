# Paper trading, all chunks

Simulation only. Definitions: `pmresearch/strategy/report.py`.

- r2_maker_5m: 1 chunks, 0 filled positions not settled yet
- r2_taker_5m: 1 chunks, 0 filled positions not settled yet

| variant | day | rounds_ordered | rounds_filled | fill_rate | shares | usdc | fees | pnl | cents_per_share | pnl_per_usdc | per_round_mean | per_round_se | t | round_win_rate | max_drawdown |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r2_maker_5m | all | 10 | 10 | 1 | 100 | 86.7 | 0 | 3.3 | 3.3 | 0.0381 | 0.33 | 1.056 | 0.3125 | 0.9 | 8.5 |
| r2_maker_5m | 2026-12-18 | 10 | 10 | 1 | 100 | 86.7 | 0 | 3.3 | 3.3 | 0.0381 | 0.33 | 1.056 | 0.3125 | 0.9 | 8.5 |
| r2_taker_5m | all | 11 | 11 | 1 | 110 | 93.1 | 0.2558 | 6.644 | 6.04 | 0.0714 | 0.604 | 1.068 | 0.5658 | 0.9091 | 7.817 |
| r2_taker_5m | 2026-12-18 | 11 | 11 | 1 | 110 | 93.1 | 0.2558 | 6.644 | 6.04 | 0.0714 | 0.604 | 1.068 | 0.5658 | 0.9091 | 7.817 |
