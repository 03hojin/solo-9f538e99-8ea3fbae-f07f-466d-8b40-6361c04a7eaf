"""Disk persistence for the duty-desk controller.

The drill state (clock, plan, per-host bookkeeping, event log, ...) lives in
the web process memory.  This module mirrors it onto disk as a single JSON
file so that *only the controller* being restarted -- the PDU simulator keeps
running -- loses nothing: on boot the controller re-reads the round and
reconciles it with the live simulator.

Writes are atomic (temp file + ``os.replace`` + ``fsync``) because a
"前进 5 秒" interruption demo may hard-exit the process at any instant,
including right after a breaker close was requested; a torn state file would
defeat the whole exercise.
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Optional

STATE_VERSION = 2


class StateStore:
    def __init__(self, path: Optional[str]) -> None:
        self.path = path

    def save(self, payload: dict) -> None:
        if not self.path:
            return
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".drill-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            # fsync the directory so the rename itself survives a power loss.
            try:
                dfd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def load(self) -> Optional[dict]:
        if not self.path or not os.path.exists(self.path):
            return None
        with open(self.path, "r", encoding="utf-8") as fh:
            data = fh.read()
        if not data.strip():
            return None
        try:
            payload = json.loads(data)
        except json.JSONDecodeError:
            # A partial write should be impossible thanks to atomic replace;
            # refuse to start from garbage rather than silently resetting.
            raise CorruptStateError(f"状态文件 {self.path} 不是合法 JSON")
        if not isinstance(payload, dict) or payload.get("version") != STATE_VERSION:
            raise CorruptStateError(f"状态文件 {self.path} 版本不受支持")
        return payload

    def clear(self) -> None:
        if self.path and os.path.exists(self.path):
            os.unlink(self.path)


class CorruptStateError(RuntimeError):
    pass


def default_state_path() -> Optional[str]:
    return os.environ.get("POWERDRILL_STATE_FILE") or None
