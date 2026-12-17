"""Minimal job runner for the `jobs:` section of config.yaml.

    python -m pmresearch.scheduler --list
    python -m pmresearch.scheduler --once        # run jobs that are due now, then exit (cron / systemd timer)
    python -m pmresearch.scheduler --loop        # long-running loop (docker / systemd service)

Job spec: {name, args: [cli args...], at_utc: "HH:MM"} (daily, UTC) or {name, args, every_minutes: N}
or {name, args, after: <job name>} (runs once after each SUCCESSFUL run of that job, e.g. report after dq).
`enabled: false` keeps a job listed but never runs it.
Times are UTC; for a machine on UTC+7, 00:10 UTC is 07:10 local. Each job runs as a subprocess
(`python -m pmresearch ...`), so a crash in one job never kills the runner. Last-run times are kept in
<storage.root>/scheduler_state.json, so a restart does not re-run a job that already ran in its slot.
Jobs are evaluated in config order and the state is updated after each job, so an `after:` job placed below
its predecessor runs in the same pass.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pmresearch.config import Config, load_config
from pmresearch.log import get_logger, log_event, setup_logging

log = get_logger("scheduler")


def _parse_hhmm(s: str) -> tuple[int, int]:
    h, m = str(s).split(":")
    return int(h), int(m)


def last_slot(job: dict, now: datetime) -> datetime:
    """Most recent scheduled time at or before `now` (UTC)."""
    if "every_minutes" in job:
        step = int(job["every_minutes"])
        epoch = datetime(2000, 1, 1, tzinfo=timezone.utc)
        n = int((now - epoch).total_seconds() // (step * 60))
        return epoch + timedelta(minutes=n * step)
    h, m = _parse_hhmm(job["at_utc"])
    slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return slot if slot <= now else slot - timedelta(days=1)


def is_due(j: dict, state: dict, now: datetime) -> bool:
    if j.get("enabled", True) is False:
        return False
    last = state.get(j["name"])
    if "after" in j:
        ok = (state.get("_ok") or {}).get(j["after"])
        return ok is not None and (last is None or datetime.fromisoformat(last) < datetime.fromisoformat(ok))
    slot = last_slot(j, now)
    return last is None or datetime.fromisoformat(last) < slot


def due_jobs(jobs: list[dict], state: dict, now: datetime) -> list[dict]:
    return [j for j in jobs if is_due(j, state, now)]


class Scheduler:
    def __init__(self, cfg: Config, config_path: str | None = None, runner=None):
        self.cfg = cfg
        self.jobs = list(cfg.get("jobs", []) or [])
        self.state_path = cfg.path_of("storage.root") / "scheduler_state.json"
        self.config_path = config_path or str(cfg.path)
        self.runner = runner or self._subprocess

    def load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def save_state(self, state: dict) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def _subprocess(self, args: list[str]) -> int:
        cmd = [sys.executable, "-m", "pmresearch", "--config", self.config_path, *map(str, args)]
        return subprocess.run(cmd, check=False).returncode

    def run_due(self, now: datetime | None = None) -> list[tuple[str, int]]:
        now = now or datetime.now(timezone.utc)
        state = self.load_state()
        ran = []
        for j in self.jobs:
            if not is_due(j, state, now):
                continue
            log_event(log, "job start", job=j["name"], args=j["args"])
            rc = self.runner(list(j["args"]))
            log_event(log, "job end", job=j["name"], rc=rc)
            state[j["name"]] = now.isoformat()   # mark the slot as attempted, even on failure (no hot loop)
            state.setdefault("_rc", {})[j["name"]] = rc
            if rc == 0:
                state.setdefault("_ok", {})[j["name"]] = now.isoformat()   # releases `after:` jobs
            self.save_state(state)
            ran.append((j["name"], rc))
        return ran

    def loop(self, poll_seconds: float = 30.0) -> None:
        while True:
            self.run_due()
            time.sleep(poll_seconds)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="pmresearch.scheduler")
    p.add_argument("--config", default=None)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--list", action="store_true")
    g.add_argument("--once", action="store_true")
    g.add_argument("--loop", action="store_true")
    p.add_argument("--poll-seconds", type=float, default=30.0)
    a = p.parse_args(argv)
    cfg = load_config(a.config)
    setup_logging(cfg.path_of("storage.logs_dir"))
    s = Scheduler(cfg, a.config)
    if a.list:
        state = s.load_state()
        now = datetime.now(timezone.utc)
        for j in s.jobs:
            when = (f"after {j['after']}" if "after" in j else
                    f"daily {j['at_utc']} UTC" if "at_utc" in j else f"every {j['every_minutes']} min")
            if j.get("enabled", True) is False:
                when += " (disabled)"
            print(f"{j['name']:<16} {when:<22} last={state.get(j['name'], '-')}  due={j in due_jobs([j], state, now)}  "
                  f"args={' '.join(map(str, j['args']))}")
        return 0
    if a.once:
        ran = s.run_due()
        print("ran: " + (", ".join(f"{n}(rc={rc})" for n, rc in ran) or "nothing due"))
        return 0 if all(rc == 0 for _, rc in ran) else 1
    s.loop(a.poll_seconds)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
