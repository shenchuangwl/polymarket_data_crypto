# SYNTHETIC TEST FIXTURE — not real Polymarket data
"""Terminal progress: nested levels, page counts, ETA, the progress file and `pmresearch progress`."""
from __future__ import annotations

import io
import json
import os

import pytest
import yaml

from pmresearch.progress import PROGRESS, Progress, read_state


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def _reset_progress():
    PROGRESS.reset()
    yield
    PROGRESS.reset()


def test_nested_levels_pages_eta_and_file(tmp_path):
    out, path = FakeTTY(), tmp_path / "progress.json"
    p = Progress()
    p.configure(path=path, stream=out, command="run-phase 3")
    with p.task("run-phase") as ph:
        ph.label, ph.total = "phase 3", 2
        p.step(ph, 0, "fetch-wallet")
        with p.task("fetch-wallet") as fw:
            fw.total = 13
            fw.started -= 30                          # 3 wallets took 30 s -> ETA for the other 10
            p.step(fw, 3, "wallet 0x751a2b86")
            p.page("/v2/activity", 500)
            p.page("/v2/activity", 500)
            line = p.line()
            assert "phase 3 0/2 fetch-wallet › fetch-wallet 3/13 wallet 0x751a2b86 /v2/activity 2 pages 1,000 rows" in line
            assert "ETA 1m40s" in line
            p._update(force=True)
            st = read_state(path)
            assert st["running"] and st["pid"] == os.getpid() and st["levels"][1]["pages"] == 2
            assert [lv["label"] for lv in st["levels"]] == ["phase 3", "fetch-wallet"]
        assert len(p.levels) == 1
    assert read_state(path)["running"] is False and p.levels == []
    assert "\r\x1b[2K" in out.getvalue()                 # drawn in place on a terminal


def test_iterate_and_plain_lines_when_not_a_terminal():
    out = io.StringIO()
    p = Progress()
    p.configure(stream=out, plain_interval=0)
    with p.task("pnl"):
        seen = []
        for w in p.iterate(["0xa", "0xb", "0xc"], "ledger wallets", detail=lambda x: x):
            seen.append((w, p.current().done, p.current().total))
        assert seen == [("0xa", 0, 3), ("0xb", 1, 3), ("0xc", 2, 3)] and p.current().label == "pnl"
    text = out.getvalue()
    assert "[progress] pnl › ledger wallets 2/3 0xc" in text and "\r" not in text


def test_disabled_progress_is_a_no_op():
    p = Progress()                                   # never configured
    with p.task("x"):
        p.page("/v2/activity", 5)
        assert p.current().pages == 1 and p.line().startswith("x")


def test_log_lines_do_not_break_the_status_line(tmp_path):
    import logging
    from pmresearch import log as plog
    out = FakeTTY()
    PROGRESS.configure(stream=out)
    rec = logging.LogRecord("pmresearch.t", logging.INFO, __file__, 1, "hello", None, None)
    h = plog._ConsoleHandler(out)
    with PROGRESS.task("fetch-wallet"):
        PROGRESS.redraw()
        h.emit(rec)
    text = out.getvalue()
    assert text.index("\r\x1b[2Khello") < text.rindex("\r\x1b[2Kfetch-wallet")   # cleared, logged, redrawn


def test_progress_command_reads_the_file(cfg, tmp_path, capsys):
    from pmresearch.cli import main
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(json.loads(json.dumps(cfg.data, default=str))), encoding="utf-8")
    logs = cfg.path_of("storage.logs_dir")
    logs.mkdir(parents=True, exist_ok=True)
    assert main(["--config", str(p), "progress"]) == 0
    assert "no progress recorded yet" in capsys.readouterr().out
    state = {"pid": os.getpid(), "command": "run-phase 3", "running": True, "started_at_unix": 1.0e9,
             "updated_at_unix": 4.0e9, "elapsed_seconds": 12, "line": "phase 3 0/2 fetch-wallet › wallet 4/13",
             "levels": []}
    (logs / "progress.json").write_text(json.dumps(state), encoding="utf-8")
    assert main(["--config", str(p), "progress"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("RUNNING") and "wallet 4/13" in out
    (logs / "progress.json").write_text(json.dumps({**state, "pid": 2 ** 22 + 12345}), encoding="utf-8")
    main(["--config", str(p), "progress"])
    assert capsys.readouterr().out.startswith("STOPPED")
    (logs / "progress.json").write_text(json.dumps({**state, "running": False}), encoding="utf-8")
    main(["--config", str(p), "progress"])
    assert capsys.readouterr().out.startswith("FINISHED")
    (logs / "progress.json").write_text(json.dumps({**state, "running": False, "exit_code": 3}), encoding="utf-8")
    main(["--config", str(p), "progress"])
    assert capsys.readouterr().out.startswith("FAILED (exit 3)")
    # the progress command itself never overwrites the file it reads
    assert json.loads((logs / "progress.json").read_text())["running"] is False


def test_commands_write_progress_and_can_opt_out(cfg, tmp_path):
    from pmresearch.cli import main
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(json.loads(json.dumps(cfg.data, default=str))), encoding="utf-8")
    path = cfg.path_of("storage.logs_dir") / "progress.json"
    main(["--config", str(p), "--log-level", "WARNING", "dq"])
    st = read_state(path)
    assert st["running"] is False and "dq" in st["command"] and st["exit_code"] == 0
    path.unlink()
    PROGRESS.reset()
    main(["--config", str(p), "--log-level", "WARNING", "--no-progress", "dq"])
    assert not path.exists()


def test_command_output_on_the_same_terminal_clears_the_status_line(monkeypatch):
    import sys
    err, out = FakeTTY(), FakeTTY()
    monkeypatch.setattr(sys, "stdout", out)
    p = Progress()
    p.configure(stream=err)
    with p.task("markets"):
        p.redraw()
        print("conditions traded: 6")
    assert out.getvalue() == "conditions traded: 6\n"
    assert err.getvalue().count("\r\x1b[2K") >= 3          # drawn, cleared for the print, redrawn
    p.reset()
    assert sys.stdout is out
