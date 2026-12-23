"""Append-only local log of every credit-consuming call. See docs/rfc.md (D11).

Payload files can be redirected per call (`--output`, FIRECRAWL_CLI_OUTPUT_DIR), so they
cannot answer "what spent my credits". This log always goes to one place. Each call writes
a `start` row before the request and a `finish` row after it: a start without a finish is a
call that was killed, and it may still have been billed.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

ENV_VAR = "FIRECRAWL_CLI_USAGE_LOG"


def log_path() -> Path | None:
    """The log file, or None when logging is disabled with `off`."""
    configured = os.environ.get(ENV_VAR, "").strip()
    if configured.lower() == "off":
        return None
    if configured:
        return Path(configured).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    return Path(state_home).expanduser() / "firecrawl-skill" / "usage.jsonl"


def _append(row: dict[str, Any]) -> None:
    """One O_APPEND write per row, so parallel processes do not interleave. Never raises:
    a logging problem must not fail a call that has already been paid for."""
    try:
        path = log_path()
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(descriptor, line)
        finally:
            os.close(descriptor)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Warning: could not write the usage log: {exc}", file=sys.stderr)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _cwd() -> str | None:
    try:
        return os.getcwd()
    except OSError:
        return None


class Call:
    """One logged call: construct before the request, `finish` after it."""

    def __init__(self, command: str, targets: list[str], output: str) -> None:
        self._started = _now()
        self._row = {
            "call_id": uuid.uuid4().hex,
            "command": command,
            "targets": targets,
            "output": output,
            "cwd": _cwd(),
        }
        _append({"ts": self._started.isoformat(timespec="seconds"), "event": "start", **self._row})

    def finish(self, exit_code: int, credits_used: Any = None, error: str | None = None,
               pdf: dict[str, int] | None = None) -> None:
        now = _now()
        row = {
            "ts": now.isoformat(timespec="seconds"),
            "event": "finish",
            **self._row,
            "exit_code": exit_code,
            "credits_used": credits_used,
            "duration_s": round((now - self._started).total_seconds(), 1),
            "error": error,
        }
        if pdf:
            row["pdf"] = pdf
        _append(row)
