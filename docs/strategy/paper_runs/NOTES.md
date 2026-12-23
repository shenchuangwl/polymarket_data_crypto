# Paper run notes

Kept by hand; `scripts/paper_check.sh` rewrites STATUS.md on every check but leaves this file alone.
Simulation only: no orders, no keys, public market data only.

## 2026-12-18 18:38 UTC: why the loops stopped between checks

The machine had just booted (uptime 0 min) while the workspace files were kept. The cloud machine is stopped soon
after a session turn ends and started again for the next one, so the paper loops stopped at ~18:03 (last flush
18:02:58, right after the previous turn ended) and only ran again from 18:37. With checks every 6 hours the loops
would run only minutes per check.

## 2026-12-18 18:58 UTC: a tracked background task keeps the machine up

With a tracked background task open after the turn ended, the machine stayed up for the whole 20 minutes (uptime
20 min, no reboot) and both loops kept writing (last flush 18:57:40). So the loops run continuously only while such
a task is open; one task lasts at most 2 hours and has to be renewed by a new session turn each time.

## 2026-12-18 20:56 UTC: two-hour bridge ended

A second background task kept the machine up from 18:57 to 20:56 (uptime 2 h 19 min at the end, no reboot); both
loops ran the whole time and the 20:56 checkpoint holds their data. It was not renewed: whether to keep renewing it
every 2 hours is waiting on the user. Until then the loops stop when the machine stops and run again only for the
few minutes of each 6-hourly check.

## 2026-12-19 00:37 UTC: scheduled check

The machine had just booted (uptime 0 min); workspace files and .venv were kept, nothing to rebuild. Last flush of
both loops was about 20:58 on 12-18, right after the turn that ended the two-hour bridge, so there is no paper data
from about 20:58 to 00:37 (about 3 h 39 min). The check restarted both loops; with no keepalive task they stop again
when this turn ends. The two extra filled rounds per variant since the 20:56 checkpoint come from the last flush
before the stop.

## 2026-12-19 06:37 UTC: scheduled check

The machine had just booted again. The loops restarted at 00:37 ran only until about 00:42 (last flush 00:42:27,
right after that check's turn ended), so there is no paper data from about 00:42 to 06:37 (about 5 h 55 min). The
check restarted both loops; with no keepalive task they stop again when this turn ends.

The 00:42 chunk turned both variants from a gain to a loss, almost all from one 5-minute round ending 00:40:
- taker: BTC Down at 0.91 and SOL Down at 0.87 (filled 00:38:08), both lost: -17.85 USDC; SOL Down ending 00:45 won.
- maker: BTC Down 0.85, SOL Down 0.85 and ETH Up 0.87 (filled 00:38:19 to 00:38:50), all lost: -25.70 USDC.
Checked against public data: Gamma lists btc/sol-updown-5m-1797640500 as resolved Up and eth-updown-5m-1797640500
as Down, which matches the paper settlements. Data API trades show the reversal: BTC Up traded 0.09-0.24 in
00:38:00-00:38:20, then 0.85-0.99 from 00:38:40; SOL Up went from 0.14-0.30 to 0.72-0.99; ETH Up reached 0.81-0.90
around 00:38:40 and fell to 0.01-0.12 in the last 20 seconds. So these are real market moves, not a fill or
settlement fault: several assets reversing in the same round is the correlated tail the backtest also shows (a lost
round costs 85-91 cents per share; per-round standard errors are clustered by end time for this reason).

## 2026-12-19 12:37 UTC: scheduled check

Same as before: fresh boot, loops last flushed about 06:42, no paper data from about 06:42 to 12:37 (about 5 h 55 min);
both loops restarted. The 06:42 chunk holds one 5-minute round per variant plus one more: taker 5 fills (one loss),
maker 2 fills plus a 2.1-share partial (one loss). Nothing else unusual; one taker fill was at 0.74, below the 0.85
band, the known case of the taker filling at the next printed ask (stage F report).

## 2026-12-19 14:53 UTC: continuous run in the cloud approved

The user chose to renew the keepalive every 2 hours. At 14:53 the machine had just booted; the loops restarted at
12:37 had run until about 12:42 without reaching their first flush (every 300 s), so that window left no data.
No paper data from about 06:42 to 14:54. Both loops were restarted at 14:54 and a background task (sleep 7080, about
1 h 58 min) now keeps the machine up; it is renewed when it ends, and the 6-hourly checks go on as before.
STATUS.md now shows the keepalive window, flags a machine booted in the last 10 minutes and a missing keepalive task.
If a renewal is missed, the loops stop with the machine and the next check restarts them; that is written here.
Exports are now byte-stable (gzip mtime 0); this commit rewrites the earlier chunk files once, data unchanged.

## 2026-12-19 17:14 UTC: machine restarted during a keepalive task

The keepalive renewed at 16:52 held only until about 17:14: the container was restarted by the platform while the
task was running (uptime 0 min at 17:14), so the task and both loops stopped. Last flush 17:09:25, so about 5 minutes
of paper data are lost; positions open at that flush are settled from Gamma by paper-report --settle. Loops restarted
and a new keepalive started at 17:14. So a keepalive task does not protect against every restart; each one costs the
minutes since the last flush (at most 5) plus the time until the next turn of this session.

## 2026-12-19 17:16 UTC: the 14:54-17:09 chunk lost money; R2 taker enters at round open on a wide book

Chunk 20261219T145356Z: taker 108 fills, 104 settled in the run, 82 won / 22 lost, -25.19 USDC; maker 83 fills,
81 settled, 67 won / 14 lost, -32.96 USDC. Losing rounds spread over the two hours (up to three assets in one round:
16:25 and 16:55). Spot-checked six losses of 16:25 and 16:55 on Gamma: resolutions match the paper settlements.

Finding (a model problem, not a market fault): 34 of the 108 taker fills were below 0.84, down to 0.52. Every one
looked at had been placed with 299-300 s left, i.e. at the open of the 5-minute round. R2 taker checks only the
leader's ask against [0.85, 0.95]; at round open the live book is thin and wide (ask about 0.85 with a low bid), so
the "leader" is really near 50/50, and 0.35-0.6 s later the ask has dropped and the simulated taker fills there.
Placement time vs result, fills settled inside the runs (all paper chunks up to 17:09; leftovers not included):

| variant | time left at placement | fills | mean fill | win rate | pnl USDC | cents/share |
|---|---|---|---|---|---|---|
| taker | <= 240 s | 169 | 0.858 | 0.858 | -3.70 | -0.22 |
| taker | 240-280 s | 28 | 0.854 | 0.821 | -9.84 | -3.52 |
| taker | 280-300 s (round open) | 31 | 0.662 | 0.645 | -5.75 | -1.86 |
| maker | <= 240 s | 143 | 0.856 | 0.825 | -61.75 | -4.73 |
| maker | 240-280 s | 19 | 0.854 | 0.895 | 5.81 | 3.29 |
| maker | 280-300 s (round open) | 2 | 0.850 | 0.500 | -7.00 | -35.00 |

The same split of the standard backtest (stage F, 2026-11-16 to 12-17): taker round-open fills 22 of 680 (mean
fill 0.870, +2.01 cents/share), no taker fill below 0.84 at round open from that cause; the 240-300 s part is weak
in both backtest variants (taker 240-280 s -3.42, maker -11.23 cents/share). So round-open entries on a wide book are
a live-only artifact (replay prices come from real prints), and they are not the main source of this chunk's loss:
most of it is ordinary losing rounds at 0.85-0.87 and maker fills taken just before reversals.
No parameter was changed: the running variants stay as approved. Possible fixes, both chosen after seeing data and
so needing a fresh out-of-sample check: skip the first 60 s of a round (window 240 s), or require a tight spread
(ask - bid <= 0.03) before a taker entry. Waiting on the user.
Issue (addressed on 2026-12-20 by the separate variant r2_taker_5m_skip60; r2_taker_5m unchanged): R2 taker enters at the open of 5-minute rounds on a thin, wide book and fills far below the 0.85 band (31 of 228 settled taker fills); see NOTES.md 2026-12-19 17:16.

## 2026-12-19 18:37 UTC: first stage check (is the run healthy?)

Since the keepalive started (14:54): yes, apart from the platform restart at 17:14 (about 5 minutes lost). Both loops
ran 14:54-17:09 and 17:14-now, flushed every 5 minutes, reconnects 0-6 per chunk (about 95 per 2.3 h on 12-18).
Before 14:54: no. Paper data so far covers about 6.3 of the 24.8 hours since 12-18 17:52 (25%), because the
machine stopped between turns until the keepalive was approved.
Totals (all chunks, leftovers settled from Gamma; simulation only):
taker 303 rounds filled, +17.51 USDC, +0.58 cents/share, +0.007 per USDC, per-round mean +0.058 USDC, t 0.25;
maker 217 rounds filled, -39.40 USDC, -1.96 cents/share, -0.023 per USDC, per-round mean -0.182 USDC, t -0.67.
Same sign as the stage F backtest (taker +0.99 cents/share, t 0.66; maker -0.82, t -0.47) and well inside noise;
the comparison is for the mid-term check after 12-25. The open issue of 17:16 still stands.

## 2026-12-20 00:13 UTC: second platform restart during a keepalive

Keepalive renewals at 19:12, 21:10 and 23:08 went through (machine up 5 h 54 min at 23:08, both loops writing).
The container was restarted again at about 00:13 while the 23:08 keepalive was running. Last flush 00:09:35, so
about 4 minutes of paper data are lost. Loops and keepalive restarted at 00:13.

## 2026-12-20 00:18 UTC: losses since 18:37, and the daily loss stop did not hold across chunks

Totals at 00:13 (all chunks, simulation only): taker 508 rounds filled, -53.95 USDC, -1.06 cents/share, t -0.52;
maker 329 rounds filled, -137.48 USDC, -4.47 cents/share, t -1.77. At 18:37 they were +17.51 and -39.40.
Chunk 17:14-23:14 lost -61.36 (taker) and -54.88 (maker), almost all in 19:30-21:55, a stretch with many rounds
where two or three assets reversed together (19:30, 20:15, 20:50, 21:40: three each). All 17 taker losses of 20:xx
checked on Gamma: resolutions match the paper settlements. The daily loss stop fired inside that chunk (taker 62,
maker 115 refused entries).

In the same chunk the round-open issue (17:16) was larger: taker entries placed with 280-300 s left made 55 of 225
fills, 46 of them below 0.84 (mean 0.588, win rate 52%), -48.4 USDC of the chunk's -61.4.

Bug found and fixed: each chunk is a new process and started its UTC day at zero, so the 50 USDC daily stop only saw
the part of a day inside one chunk. Settled pnl on 12-19 across chunks: taker -112.09 USDC (maker see
paper_summary.md per day), against a 50 USDC stop. Results on 12-18 and 12-19 were produced without a whole-day stop
and are not comparable with the backtest, which enforces it; from 12-20 they are.
A second, smaller fault showed up when the loops were restarted for the fix at 00:18:43: the new chunk entered two
markets of the 00:20 round that the stopped chunk already held, so that round counts twice for the taker (two
10-share positions). The same can happen after any restart.
Fixes: commit 88f1361 (whole-day stop) and 926d268 (`paper --carry-from DIR`, used by paper_loop.sh: seed the stop
with the settled pnl by UTC day of the other chunks, and skip markets they already hold). Positions an interrupted
chunk left unsettled are not carried into the stop; they settle in paper-report --settle. Loops restarted right
after a flush at 00:18:43 and again at 00:28:58 (no data lost; the chunks stopped then hold open positions on the
00:20 and 00:30 rounds, settled from Gamma by paper-report).

## 2026-12-20 00:37 UTC: scheduled check

Healthy: machine up 23 min since the 00:13 restart, keepalive running until about 02:11, both loops writing with the
two fixes (carry-from: taker carried +24.61 USDC for 12-20 and skips 521 held markets, maker +8.27 and 339). No
market was entered twice after the 00:28:58 restart; the only double entry is the one noted above (two taker
positions on the 00:20 round). Maker total went from -129.21 (00:29 checkpoint) to -147.31: positions of the 00:30
and 00:35 rounds settled since (00:30 round checked on Gamma: 3 won, ETH Up lost).

## 2026-12-20 03:26 and 04:35 UTC: daily loss stop reached

The whole-day stop (fix 88f1361) fired for the first time: r2_taker_5m at 03:26:43 and r2_maker_5m at 04:35:49. The
loops keep running and log each blocked entry as "R4: daily loss stop reached".

Fault found at 06:20 (fixed in a1fa44c): the stop only counted the settlement rows of earlier chunks, not positions that
chunks stopped by a restart still held. At the end of 12-20's stops the stop counted taker -51.13 and maker -54.73 USDC;
with those positions settled from Gamma (as paper-report --settle does) the 12-20 results are taker -38.64 and maker
-52.83 (paper_summary.md, rounds ending 12-20). The taker stop therefore fired too early: 11 taker positions from the
chunks stopped around 00:13-00:29 won +12.49 net and were not counted. The maker stop would have fired anyway. With the
fix, each new chunk settles such positions from Gamma (public, read-only) before it starts; checked with a 6-second dry
run at 06:25 against the real taker chunks: it carried -38.64 for 12-20 (22 positions settled), matching paper_summary.
So from the next taker chunk (about 06:30-06:40) r2_taker_5m may trade again on 12-20 until the whole-day loss reaches
50 USDC; r2_maker_5m stays stopped until 00:00 UTC on 12-21.

## 2026-12-20 06:14 UTC: new variant r2_taker_5m_skip60

The user agreed (message relayed with their Allow at 06:12 UTC) to run a fixed R2 taker next to the other two, keeping
those two unchanged, with its own records and summary for a later out-of-sample comparison.

- Rule: the same as r2_taker_5m, but it only enters with 240 s or less left in a 5-minute round
  (`favorite.window_s` 240 instead of 300), so it skips the first 60 s of each round.
- Why this fix and not the spread check (spread <= 0.03): the spread at placement is not recorded, so that check can't
  be tested on the data we have; the time left is. Settled live taker fills up to the 04:09 flush, by time left at
  placement: <= 240 s 407 fills, -19.57 USDC (-0.48 cents/share); 240-280 s 101, -21.73; 280-300 s 134, -93.68 (mean
  fill 0.627, win rate 56%). The backtest points the same way (240-280 s: 82 fills, -3.42 cents/share).
- Caveat: the rule was chosen after seeing this data, so only what it does from its start onward counts.
- Kept apart: its own directory (`reports/generated/paper/r2_taker_5m_skip60/`), log (`logs/paper_r2_taker_5m_skip60.log`),
  daily stop, exports and rows in paper_summary.md. paper_check.sh restarts it like the other two.
- Started 2026-12-20 06:14:30 UTC (first chunk 20261220T061430Z), code commit 8de153d. Its first four entries
  (06:16) were all placed at exactly 240 s left, the first moment the rule allows; to watch: whether fills there
  stay inside the band or show the same thin-book effect one minute later.
- Comparing: on 12-20 the other two are already stopped for the day and skip60 is not, so compare skip60 with
  r2_taker_5m from 2026-12-21 00:00 UTC onward, same days, each with its own daily stop.

Variant added: r2_taker_5m_skip60 (R2 taker, enters only with 240 s or less left in a 5-minute round), started 2026-12-20 06:14:30 UTC, code commit 8de153d; compare with r2_taker_5m from 2026-12-21 00:00 UTC (NOTES.md 2026-12-20 06:14).

Checked at 06:29: the new chunks started with the fix (taker 20261220T062910Z carried -38.64 USDC for 12-20 with 22
positions settled from Gamma; maker 20261220T062911Z carried -52.83 with 15), matching paper_summary.md.

## 2026-12-20 06:37 UTC: scheduled check

Healthy: machine up 6 h 24 min since the 00:13 restart, keepalive until about 08:06, three loops writing, findings none.
r2_taker_5m trades again on 12-20 after the stop fix (4 orders in the new chunk); r2_maker_5m stays stopped for the day.
r2_taker_5m_skip60 after 23 minutes: 16 filled rounds, 12 settled, all 12 won, +23.79 USDC. Far too few rounds to judge,
and its t (16.39) means nothing with no losses yet. 4 of its 16 fills were below 0.85 (lowest 0.78), so some fills
below the band still happen when it enters at 240 s left.

## 2026-12-20 12:37 UTC: scheduled check

Healthy: three loops running, the 12:14 and 12:29 chunk starts were the normal 6-hour boundaries (no restarts),
journals had no gap over 7 minutes between 07:00 and 11:20 while the wallet research fetch ran, findings none.
Keepalive renewed at 10:04 and 12:02 (until about 14:00); logs/keepalive.txt had not been updated at those renewals,
so STATUS.md showed the 08:06 one; fixed by hand in STATUS.md, the next check rewrites it.

Daily loss stops on 12-20 (each stop is per variant, UTC day, settled PnL by round end):
- r2_taker_5m: resumed at 06:29 with -38.64 carried, stopped again at 07:37:26. 12-20 total -56.76 over 219 rounds
  (the last fills before the stop settle after it, so the total passes -50).
- r2_maker_5m: stopped since 04:35:49, 12-20 total -52.83 over 159 filled rounds.
- r2_taker_5m_skip60: stopped at 09:21:08. Since its start at 06:14: 143 settled rounds, 117 won, 26 lost, -56.90 USDC
  (-3.98 cents/share, t -1.14). Its +23.79 at 06:37 came from the first 12 rounds, all won.
  In the same hours r2_taker_5m had 53 settled rounds, 40 won, 13 lost, -18.13 (it stopped earlier, at 07:37).
- One day is too little to judge skip60; the comparison stays as planned, same days from 2026-12-21 00:00 UTC.

## 2026-12-21 18:37 UTC: scheduled check

- Findings: none. All three loops running.
- Large intraday swing (simulation): r2_taker_5m was +146.2 USDC for 12-21 at the 12:37 check and -48.88 at 18:37; r2_taker_5m_skip60 went from +102.8 to -50.61 and reached the daily loss stop (R4). Settled PnL by UTC hour shows the losses in 13:00-17:59 for both (favourite win rate 0.55-0.67 in 16:00-17:59 against about 0.8-0.9 earlier). skip60's chunk had 0 reconnects, so this is the market, not the connection.
- r2_taker_5m's chunk from 12:41 logged 58 websocket reconnects (42 and 17 in its two previous chunks; the other loops 0 to 7). Orders and fills continued (239 / 241). Watch at the next checks.
- r2_maker_5m has been on the daily loss stop since about 07:00 (-59.17 for 12-21).
- Totals: maker 732 rounds -255.48 (-3.68 c/share, t -2.02); taker 1,550 rounds -178.49 (-1.15, t -0.98); skip60 931 rounds -107.51 (-1.15, t -0.73).

## 2026-12-23 18:38 UTC: gap of about 39 hours (machine down)

- The machine stopped at about 2026-12-22 03:25 UTC and came back at 2026-12-23 18:37 (uptime 0 min at the check). The last events of all three loops are 03:23 to 03:25 on 12-22, the minute the keepalive window ended (03:25:48); the next renewal did not happen, and the seven scheduled checks from 12-22 06:37 to 12-23 18:37 reached this session only after the restart. Cause not known; inference: the session was suspended when its keepalive task ended. The disk survived (DuckDB, raw archives, chunk files, .venv).
- Lost: no paper data from 2026-12-22 03:25 to 2026-12-23 18:38 UTC (about 39 h, roughly 470 five-minute rounds per variant and asset not seen). Nothing recorded before 03:25 was lost; the interrupted chunks (12-22 00:21 to 00:46 starts) were exported by this check.
- paper_check.sh restarted all three loops at 18:38 (new chunks) and a new keepalive window was started at 18:39.
- 12-22 up to the stop: taker 71 rounds -53.70 and skip60 75 rounds -53.04 (both had reached the daily loss stop), maker 130 rounds -36.45.
- Totals now: maker 862 rounds -291.93 (-3.56 c/share, t -2.14); taker 1,631 rounds -235.38 (-1.44, t -1.27); skip60 1,006 rounds -160.55 (-1.60, t -1.06). The summary lists 0 filled positions not settled; the mid-term report (first check after 12-25) runs paper-report --settle as planned.

## 2026-12-23 22:55 UTC: run stopped early (user's decision)

- After the 39-hour gap the user chose to stop the paper runs (「停掉模拟盘」, relayed 22:50 UTC). Planned end was 2027-01-01.
- 22:51 UTC: scheduled check trig_015nwUixDPPwnZN6KUiTxtGY disabled (not deleted) and the keepalive task stopped, so nothing restarts the loops.
- The three loop scripts were stopped right after their 22:54:21-22:54:23 snapshots. The paper processes did not exit on SIGINT (sent twice); they exited on SIGTERM by 22:55:17. Up to about 1 minute after the last snapshot was not saved.
- The last chunks (20261223T183841Z) were exported with `paper_check.sh 2026-12-22 --no-push` (a past date, so it restarts no loop), and the combined summary was rebuilt with `paper-report --settle`: 26 markets checked, 0 filled positions left unsettled.
- Data covered: r2_taker_5m and r2_maker_5m from 2026-12-18 17:52 UTC, r2_taker_5m_skip60 from 2026-12-20 06:14, all to 2026-12-23 22:54, with no data 2026-12-22 03:25 to 2026-12-23 18:38.
- 12-23 (18:38 to 22:54): taker 203 rounds +37.10, maker 145 rounds -33.39, skip60 199 rounds -22.43.
- Final totals (settled, per share = 100 x PnL / shares bought; t from per-round PnL clustered by round end):
  - r2_maker_5m: 1,007 filled rounds of 1,354 ordered, -325.32 USDC, -3.40 c/share, -0.040 per USDC, -0.323 per round (se 0.145), t -2.23.
  - r2_taker_5m: 1,834 of 1,838, -198.28 USDC (fees 47.85), -1.08 c/share, -0.013 per USDC, -0.108 per round (se 0.105), t -1.02.
  - r2_taker_5m_skip60: 1,205 of 1,210, -182.98 USDC (fees 29.08), -1.52 c/share, -0.018 per USDC, -0.152 per round (se 0.135), t -1.13.
- Against the backtest (stage_f_strategy_report.md section 3, 2026-11-16 to 12-17): R2 taker +0.99 c/share (t 0.66), R2 maker -0.82 (t -0.47). Both paper results are lower; none is significantly different from zero except maker (t -2.23). The run is about 5 days, so this is weak evidence.
- Same days for skip60 and taker (12-21 to 12-23, simple sums of the daily rows): taker 1,119 rounds -68.67 USDC (-0.61 c/share), skip60 1,062 rounds -126.08 (-1.19 c/share). Skip60 did not do better here; no t value computed for this split.
