"""Secrets from env vars must never reach logs, raw archives or error messages.
SYNTHETIC TEST FIXTURE — not real Polymarket data (fake RPC URL)."""
import gzip
import json
import logging

from pmresearch.http import HttpError, RawArchive
from pmresearch.log import JsonFormatter, redact

FAKE_RPC = "https://polygon-mainnet.example-rpc.invalid/v2/FAKEKEY1234567890"


def test_redact_replaces_env_secret(monkeypatch):
    monkeypatch.setenv("POLYGON_RPC_URL", FAKE_RPC)
    out = redact(f"POST {FAKE_RPC} failed")
    assert "FAKEKEY" not in out and "<redacted:POLYGON_RPC_URL>" in out
    assert redact(None) is None and redact(5) == 5


def test_log_formatter_redacts(monkeypatch):
    monkeypatch.setenv("POLYGON_RPC_URL", FAKE_RPC)
    rec = logging.LogRecord("pmresearch.http", logging.INFO, __file__, 1, "retrying", None, None)
    rec.fields = {"url": FAKE_RPC}
    assert "FAKEKEY" not in JsonFormatter().format(rec)


def test_http_error_and_archive_redact(monkeypatch, tmp_path):
    monkeypatch.setenv("POLYGON_RPC_URL", FAKE_RPC)
    err = HttpError(f"HTTP 500 for {FAKE_RPC}", 500, FAKE_RPC, f"body {FAKE_RPC}")
    assert "FAKEKEY" not in str(err) and "FAKEKEY" not in err.url and "FAKEKEY" not in err.body
    ref = RawArchive(tmp_path).write("rpc", "/", FAKE_RPC, None, 200, {"result": "0x1"})
    path = ref.split("#")[0]
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        rec = json.loads(fh.readline())
    assert "FAKEKEY" not in rec["url"]
