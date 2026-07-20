"""Marketing Radar Telegram runtime ownership and delivery settings.

This module owns two small operational contracts:

* exactly one long-polling daemon may own ``getUpdates``;
* live push is an explicit owner setting, disabled by default.

The poller lease is an atomic PID file.  It is defense-in-depth around the
supervised process owner: a second cooperating process exits before it can call
Telegram, while a stale lock left by a crash is reclaimed safely.
"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
from typing import Optional

from app.config import BASE_DIR

POLLER_LOCK_PATH = BASE_DIR / "data" / "state" / "telegram_bot_poller.lock"
LIVE_PUSH_SETTINGS_KEY = "telegram_live_push_enabled"


class PollerAlreadyRunning(RuntimeError):
    """Raised when another live process owns the Radar poller lease."""

    def __init__(self, pid: Optional[int] = None) -> None:
        super().__init__("Marketing Radar Telegram poller is already running")
        self.pid = pid


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM


def _read_lock_pid(path: Path) -> Optional[int]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return int(payload.get("pid"))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


class PollerLease:
    """Atomic single-owner lease for the long-polling daemon."""

    def __init__(self, path: Path = POLLER_LOCK_PATH) -> None:
        self.path = Path(path)
        self.pid = os.getpid()
        self.acquired = False

    def acquire(self) -> "PollerLease":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _attempt in range(2):
            try:
                fd = os.open(
                    str(self.path),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
            except FileExistsError:
                owner_pid = _read_lock_pid(self.path)
                if owner_pid is not None and _pid_is_alive(owner_pid):
                    raise PollerAlreadyRunning(owner_pid)
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            try:
                payload = json.dumps({"pid": self.pid}, ensure_ascii=False) + "\n"
                os.write(fd, payload.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            self.acquired = True
            return self
        raise PollerAlreadyRunning(_read_lock_pid(self.path))

    def release(self) -> None:
        if not self.acquired:
            return
        if _read_lock_pid(self.path) == self.pid:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        self.acquired = False

    def __enter__(self) -> "PollerLease":
        return self.acquire()

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()


def parse_bool(value, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on", "enabled"}:
            return True
        if normalized in {"0", "false", "no", "off", "disabled", ""}:
            return False
    return default


def read_live_push_enabled(settings_path: Path) -> bool:
    """Read the non-secret owner switch. Missing/invalid means disabled."""
    try:
        payload = json.loads(Path(settings_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    return parse_bool(payload.get(LIVE_PUSH_SETTINGS_KEY), default=False)
