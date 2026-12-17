"""Progress of long-running commands, for the terminal.

A process-wide stack of levels, outermost first, e.g.::

    phase 3 1/2 fetch-wallet › wallet 4/13 0x751a2b86 › /v2/activity 880 pages 440,000 rows · 9m12s · 1.6 pages/s

Each level has a label, an optional total and a position; the innermost level also counts API pages and rows.
Levels with a total show an ETA from the average time per finished unit.

Where it shows:
- stderr: an in-place status line when stderr is a terminal (redrawn around log lines); otherwise a plain
  "[progress] ..." line at most every `plain_interval` seconds, so redirected logs stay readable.
- a JSON file (storage logs dir / progress.json), rewritten at most every `file_interval` seconds, so another
  terminal can follow a background run with `pmresearch progress --watch`.

Nothing here changes what a command does; with progress disabled every call is a no-op.
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from pmresearch import log as _log


def _fmt_secs(s: float) -> str:
    s = int(max(0, s))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else (f"{m}m{sec:02d}s" if m else f"{sec}s")


@dataclass
class Level:
    label: str
    total: int | None = None
    done: int = 0
    detail: str = ""
    started: float = field(default_factory=time.monotonic)
    pages: int = 0
    rows: int = 0
    endpoint: str = ""
    endpoint_started: float = field(default_factory=time.monotonic)

    def text(self, now: float) -> str:
        parts = [self.label]
        if self.total:
            parts.append(f"{min(self.done, self.total)}/{self.total}")
        elif self.done:
            parts.append(str(self.done))
        if self.detail:
            parts.append(self.detail)
        if self.pages:
            parts.append(f"{self.endpoint} {self.pages:,} pages {self.rows:,} rows".strip())
        return " ".join(parts)

    def eta(self, now: float) -> float | None:
        if not self.total or self.done <= 0 or self.done >= self.total:
            return None
        per = (now - self.started) / self.done
        return per * (self.total - self.done)


class _ClearingStdout:
    """stdout that clears the status line before command output and redraws it after each finished line, when
    stdout and the status line share a terminal."""

    def __init__(self, inner, prog: "Progress"):
        self._inner, self._prog = inner, prog

    def write(self, text: str) -> int:
        self._prog.clear()
        n = self._inner.write(text)
        if text.endswith("\n"):
            self._inner.flush()
            self._prog.redraw()
        return n

    def __getattr__(self, name):
        return getattr(self._inner, name)


class Progress:
    def __init__(self) -> None:
        self.levels: list[Level] = []
        self.enabled = False
        self._stream = None              # None: sys.stderr at write time (it can be replaced, e.g. by pytest)
        self.tty = False
        self.path: Path | None = None
        self.plain_interval = 15.0
        self.file_interval = 1.0
        self.command = ""
        self.started = time.monotonic()
        self.started_wall = time.time()
        self._last_draw = 0.0
        self._last_plain = 0.0
        self._last_file = 0.0
        self._drawn = False

    # ------------------------------------------------------------------ setup
    def configure(self, *, enabled: bool = True, path: str | Path | None = None, stream=None,
                  command: str = "", plain_interval: float = 15.0) -> None:
        """Called by the CLI for each top-level command; nested commands (run-phase steps) keep the outer one."""
        if self.levels:
            return
        self.enabled = enabled
        self._stream = stream
        try:
            self.tty = bool(self.stream.isatty())
        except (AttributeError, ValueError):
            self.tty = False
        try:
            same_terminal = self.tty and sys.stdout.isatty() and not isinstance(sys.stdout, _ClearingStdout)
        except (AttributeError, ValueError):
            same_terminal = False
        if same_terminal:
            sys.stdout = _ClearingStdout(sys.stdout, self)
        self.path = Path(path) if path else None
        self.plain_interval = plain_interval
        self.command = command
        self.exit_code = None
        self.started, self.started_wall = time.monotonic(), time.time()
        self._last_plain = self.started          # first plain line after one interval: short commands stay quiet
        _log.CONSOLE_HOOKS["before"] = self.clear
        _log.CONSOLE_HOOKS["after"] = self.redraw

    def reset(self) -> None:
        """Back to disabled (tests)."""
        self.clear()
        if isinstance(sys.stdout, _ClearingStdout):
            sys.stdout = sys.stdout._inner
        self.__init__()
        _log.CONSOLE_HOOKS["before"] = _log.CONSOLE_HOOKS["after"] = None

    @property
    def stream(self):
        return self._stream if self._stream is not None else sys.stderr

    # ------------------------------------------------------------------ levels
    @contextmanager
    def task(self, label: str, total: int | None = None):
        lvl = Level(label, total)
        self.levels.append(lvl)
        self._update(force=True)
        try:
            yield lvl
        finally:
            if self.levels and self.levels[-1] is lvl:
                self.levels.pop()
            elif lvl in self.levels:
                self.levels.remove(lvl)
            self._update(force=True, final=not self.levels)

    def iterate(self, items, label: str, total: int | None = None, detail=None):
        """Yield from items inside a level of their own, advancing it per item; detail(item) labels the current one."""
        if total is None and hasattr(items, "__len__"):
            total = len(items)
        with self.task(label, total) as lvl:
            n = 0
            for n, it in enumerate(items):
                self.step(lvl, n, detail(it) if detail else None)
                yield it
            self.step(lvl, total if total is not None else n + 1)

    def step(self, lvl: Level, done: int | None = None, detail: str | None = None) -> None:
        """Set a level's position (done units) and detail, e.g. step(t, i, wallet)."""
        if done is not None:
            lvl.done = done
        if detail is not None:
            lvl.detail = detail
            lvl.pages = lvl.rows = 0
            lvl.endpoint = ""
            lvl.endpoint_started = time.monotonic()
        self._update()

    def current(self) -> Level:
        """The innermost level (a command's own level inside main), or a detached one when nothing runs."""
        return self.levels[-1] if self.levels else Level("")

    def page(self, endpoint: str, rows: int) -> None:
        """One API page fetched (called by the HTTP paginators); counted on the innermost level."""
        if not self.levels:
            return
        lvl = self.levels[-1]
        if lvl.endpoint != endpoint:
            lvl.endpoint, lvl.pages, lvl.rows = endpoint, 0, 0
            lvl.endpoint_started = time.monotonic()
        lvl.pages += 1
        lvl.rows += int(rows or 0)
        self._update()

    # ------------------------------------------------------------------ rendering
    def line(self, now: float | None = None) -> str:
        now = time.monotonic() if now is None else now
        if not self.levels:
            return ""
        text = " › ".join(l.text(now) for l in self.levels)
        inner = self.levels[-1]
        tail = [_fmt_secs(now - self.started)]
        if inner.pages and now - inner.endpoint_started > 1:
            tail.append(f"{inner.pages / (now - inner.endpoint_started):.1f} pages/s")
        eta = next((e for e in (l.eta(now) for l in reversed(self.levels)) if e is not None), None)
        if eta is not None:
            tail.append(f"ETA {_fmt_secs(eta)}")
        return f"{text} · {' · '.join(tail)}"

    def finish(self, exit_code: int) -> None:
        """Record the top-level command's exit code in the progress file (FINISHED vs FAILED)."""
        self.exit_code = int(exit_code)
        if self.enabled and not self.levels:
            self._update(force=True, final=True)

    def state(self, final: bool = False) -> dict:
        now = time.monotonic()
        return {"pid": os.getpid(), "command": self.command, "running": not final,
                "exit_code": getattr(self, "exit_code", None) if final else None,
                "started_at_unix": round(self.started_wall, 3), "updated_at_unix": round(time.time(), 3),
                "elapsed_seconds": round(now - self.started, 1), "line": self.line(now) if not final else "",
                "levels": [{"label": l.label, "done": l.done, "total": l.total, "detail": l.detail,
                            "endpoint": l.endpoint, "pages": l.pages, "rows": l.rows} for l in self.levels]}

    def _update(self, force: bool = False, final: bool = False) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        if self.path and (force or final or now - self._last_file >= self.file_interval):
            self._last_file = now
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.state(final)), encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                pass
        if final:
            self.clear()
            return
        if self.tty:
            if force or now - self._last_draw >= 0.2:
                self._last_draw = now
                self.redraw()
        elif self.levels and (now - self._last_plain >= self.plain_interval):
            self._last_plain = now
            try:
                print(f"[progress] {self.line(now)}", file=self.stream, flush=True)
            except (ValueError, OSError):
                pass

    def clear(self) -> None:
        if self.tty and self._drawn:
            try:
                self.stream.write("\r\033[2K")
                self.stream.flush()
            except (ValueError, OSError):
                pass
            self._drawn = False

    def redraw(self) -> None:
        if not (self.enabled and self.tty and self.levels):
            return
        try:
            width = os.get_terminal_size(self.stream.fileno()).columns
        except (OSError, ValueError, AttributeError):
            width = 0
        if width < 40:                       # unknown or implausible (e.g. a pty without a size)
            width = 160
        text = self.line()
        if len(text) > width - 1:
            text = text[: max(10, width - 2)] + "…"
        try:
            self.stream.write("\r\033[2K" + text)
            self.stream.flush()
            self._drawn = True
        except (ValueError, OSError):
            pass


PROGRESS = Progress()


def read_state(path: str | Path) -> dict | None:
    """The last state written by a running (or finished) command, or None."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True                      # exists, owned by someone else
    except (OSError, ValueError, TypeError):
        return False
    return True
