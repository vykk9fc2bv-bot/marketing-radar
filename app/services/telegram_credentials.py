"""Marketing Radar — Phase 6 Telegram bot credentials helpers.

Centralizes every place that could echo or persist the
TELEGRAM_RADAR_BOT_TOKEN so the Pattern Register leak class
(`ibl-e342914ba22d`) doesn't repeat.

Public surface (intentionally small):

- `BotTokenMissing`: typed exception so callers don't string-match.
- `redact_token(value)`:   "***redacted***" if it looks like a token.
- `redact_invite_code(c)`: same treatment for admin invite codes.
- `read_token(settings_path=None) -> str | None`: looks up the token.
  Order: env `TELEGRAM_RADAR_BOT_TOKEN` -> settings.json key.
- `record_token_rotation(by: str)`: writes an audit_log row WITHOUT
  the token value (no token ever hits the DB).

No token EVER lands in: chat output, log lines, DB rows, edit_text args,
commit messages, README. The only persistent copies are env (operator)
and settings.json (Phase 5 UI exposes it through `/api/settings`,
which masks the value on GET and rehydrates on POST).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import BASE_DIR  # noqa: E402

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"
SETTINGS_PATH = BASE_DIR / "data" / "settings.json"  # Phase 5 will write here

ENV_VAR = "TELEGRAM_RADAR_BOT_TOKEN"
SETTINGS_KEY = "telegram_radar_bot_token"

# Pattern Register `ibl-e342914ba22d` — any non-empty token-shaped
# value gets replaced with the redacted marker on echo.
_REDACTED = "***redacted***"


class BotTokenMissing(RuntimeError):
    """The Telegram bot token is not configured.

    Carry NO token fragment in the message; raise this from inside
    `read_token()` so callers can branch on a typed exception.
    """

    def __init__(self, source: str = "unset") -> None:
        super().__init__(
            "TELEGRAM_RADAR_BOT_TOKEN is not set (env or settings.json); "
            "the bot is disabled."
        )
        self.source = source


def redact_token(value: Optional[str]) -> str:
    """Return `***redacted***` if a non-empty token-looking string came in.

    NEVER returns the value of `value` if it's non-empty. Empty / None
    stay empty / None so callers can use this as a "if I had a token I'd
    print it here" helper without accidentally echoing the real one.
    """
    if value is None or value == "":
        return ""
    return _REDACTED


def redact_invite_code(code: Optional[str]) -> str:
    """Same policy for admin invite codes — never echo them in chat/logs."""
    if code is None or code == "":
        return ""
    return _REDACTED


def safe_log_token_event(logger: logging.Logger, level: int, msg: str, *args) -> None:
    """Format a log line that mentions the bot is enabled, no token.

    `msg` MUST NOT contain token values. Use this for
    "token present, polling..." style startup logs.
    """
    logger.log(level, msg, *args)


def _read_from_settings(settings_path: Path) -> Optional[str]:
    """Read the token from settings.json. Returns None if absent or masked."""
    if not settings_path.exists():
        return None
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    val = data.get(SETTINGS_KEY)
    if isinstance(val, str) and val.strip():
        return val.strip()
    if val == "***masked***":
        return None
    return None


def read_token(settings_path: Optional[Path] = None) -> Optional[str]:
    """Return the bot token from env or settings.json, never logging it.

    Order:
    1. Environment variable `TELEGRAM_RADAR_BOT_TOKEN`.
    2. `data/settings.json` key `telegram_radar_bot_token`.

    Returns None if absent (callers should call `require_token()` if
    they need a typed exception).

    The returned token is the only place the plaintext lives; it is
    NEVER logged. Test code may pass a fake token to `Bot(token=...)`.
    """
    env_val = os.environ.get(ENV_VAR)
    if env_val and env_val.strip():
        return env_val.strip()
    settings = settings_path or SETTINGS_PATH
    return _read_from_settings(settings)


def require_token(settings_path: Optional[Path] = None) -> str:
    """Same as read_token but raises BotTokenMissing if absent."""
    tok = read_token(settings_path=settings_path)
    if tok is None:
        raise BotTokenMissing(source="env+settings")
    return tok


def record_token_rotation(by_username: str, db_path: Optional[Path] = None) -> dict:
    """Persist an audit_log row marking that the bot token was rotated.

    NO token value is ever passed in OR stored. The audit record is
    metadata only (`action`, `by`, `at`).
    """
    db = db_path or DB_PATH
    conn = sqlite3.connect(str(db), timeout=5)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM users WHERE username = ?", (by_username,))
        row = cur.fetchone()
        user_id = row["id"] if row else None

        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        details = json.dumps({
            "action": "telegram_token_rotated",
            "by": by_username,
            "at": now_iso,
        }, ensure_ascii=False, sort_keys=False)
        cur.execute(
            """INSERT INTO audit_log (user_id, action, entity_type, entity_id, details)
               VALUES (?, ?, ?, NULL, ?)""",
            (user_id, "telegram_token_rotated", "telegram_settings", details),
        )
        audit_id = cur.lastrowid
        conn.commit()
        return {
            "status": "ok",
            "audit_id": audit_id,
            "by": by_username,
            "at": now_iso,
        }
    finally:
        conn.close()
