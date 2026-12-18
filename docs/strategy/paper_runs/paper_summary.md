# Paper trading, all chunks

Simulation only. Definitions: `pmresearch/strategy/report.py`.

- r2_maker_5m: 2 chunks, 0 filled positions not settled yet
- r2_taker_5m: 2 chunks, 0 filled positions not settled yet

| variant | day | rounds_ordered | rounds_filled | fill_rate | shares | usdc | fees | pnl | cents_per_share | pnl_per_usdc | per_round_mean | per_round_se | t | round_win_rate | max_drawdown |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r2_maker_5m | all | 116 | 79 | 0.681 | 735 | 629.5 | 0 | 5.498 | 0.7481 | 0.0087 | 0.0696 | 0.4164 | 0.1671 | 0.8734 | 38.72 |
| r2_maker_5m | 2026-12-18 | 116 | 79 | 0.681 | 735 | 629.5 | 0 | 5.498 | 0.7481 | 0.0087 | 0.0696 | 0.4164 | 0.1671 | 0.8734 | 38.72 |
| r2_taker_5m | all | 121 | 121 | 1 | 1,210 | 1,025 | 2.845 | 32.56 | 2.691 | 0.0318 | 0.2691 | 0.3667 | 0.7336 | 0.876 | 40.6 |
| r2_taker_5m | 2026-12-18 | 121 | 121 | 1 | 1,210 | 1,025 | 2.845 | 32.56 | 2.691 | 0.0318 | 0.2691 | 0.3667 | 0.7336 | 0.876 | 40.6 |
