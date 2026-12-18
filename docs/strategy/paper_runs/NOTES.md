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
