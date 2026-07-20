"""Marketing Radar — Phase 6 Telegram transport.

Long-polling client for the official Telegram Bot HTTP API. Wraps the
minimal `getUpdates` / `sendMessage` / `answerCallbackQuery` calls we
need for Phase 1, with these contract guarantees:

- Each accepted `update_id` is recorded into `telegram_updates` BEFORE
  any dispatch happens. Re-poll cycles silently skip already-seen ids
  (UNIQUE PRIMARY KEY on `update_id`).
- HTTP errors are logged + skipped — they NEVER crash the loop. The
  loop is best-effort; if Telegram is unreachable the bot stays up
  with `last_error` exposed for /api/health.
- `BotTokenMissing` is a typed exception (`telegram_credentials`) so
  callers can branch cleanly without string-matching an error text.
- Long-poll params: `timeout` (default 25), `poll_interval_sec`
  (default 1.0). The 25s window is what Telegram recommends; <1s
  interval would just hammer them.
- `request_kwargs` lets the test harness inject a fake `requests`
  session so unit tests don't hit the real network.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

import requests

from app.config import BASE_DIR
from app.services.telegram_credentials import (
    BotTokenMissing,
    redact_token,
    require_token,
)

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"

LOG = logging.getLogger("marketing_radar.telegram_transport")
LOG.setLevel(logging.INFO)

TELEGRAM_API_BASE = "https://api.telegram.org"
DEFAULT_POLL_INTERVAL_SEC = 1.0
DEFAULT_LONG_POLL_TIMEOUT = 25
DEFAULT_HTTP_TIMEOUT_SEC = 35


@dataclass
class Update:
    """A normalized Telegram update — only the fields we actually use.

    `raw` is the original JSON payload so handlers can dig in if they
    need a key we haven't promoted yet.
    """

    update_id: int
    chat_id: Optional[int] = None
    telegram_id: Optional[int] = None
    update_type: str = "unknown"
    text: Optional[str] = None
    message_id: Optional[int] = None
    voice_file_id: Optional[str] = None
    voice_duration: Optional[int] = None
    callback_data: Optional[str] = None
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict) -> "Update":
        if not isinstance(payload, dict):
            raise ValueError("update payload must be a JSON object")
        update_id = payload.get("update_id")
        if not isinstance(update_id, int):
            raise ValueError("update_id missing or not int")
        message = payload.get("message") or payload.get("edited_message") or {}
        callback = payload.get("callback_query") or {}
        callback_message = callback.get("message") or {}
        from_user = (
            message.get("from")
            or callback.get("from")
            or callback_message.get("from")
            or {}
        )
        # Telegram puts the chat inside the message for normal messages,
        # OR inside callback_query.message for callback updates. Cover both.
        chat = (
            message.get("chat")
            or callback_message.get("chat")
            or {}
        )
        chat_id = chat.get("id")
        telegram_id = from_user.get("id")
        text = message.get("text")
        message_id = message.get("message_id") or callback_message.get("message_id")
        voice = message.get("voice") or {}
        voice_file_id = voice.get("file_id")
        voice_duration = voice.get("duration")
        callback_data = callback.get("data")
        if callback:
            update_type = "callback_query"
        elif message:
            update_type = "message"
        else:
            update_type = str(next(iter(payload.keys()), "unknown"))
        return cls(
            update_id=update_id,
            chat_id=chat_id,
            telegram_id=telegram_id,
            update_type=update_type,
            text=text,
            message_id=message_id,
            voice_file_id=voice_file_id,
            voice_duration=voice_duration,
            callback_data=callback_data,
            raw=payload,
        )


# ============================================================ Idempotency log


def _conn(db_path: Optional[Path] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def has_update_been_seen(update_id: int, db_path: Optional[Path] = None) -> bool:
    """True iff `update_id` was already recorded (UNIQUE PK enforces this)."""
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            "SELECT 1 FROM telegram_updates WHERE update_id = ?",
            (update_id,),
        )
        return cur.fetchone() is not None
    finally:
        conn.close()


def record_update(
    update: Update,
    *,
    processed: bool = False,
    result: Optional[str] = None,
    error: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> bool:
    """Persist `update` into telegram_updates.

    Returns True if newly recorded, False if already present (and the
    caller should silently skip dispatch).
    """
    conn = _conn(db_path)
    try:
        try:
            conn.execute(
                """INSERT INTO telegram_updates
                       (update_id, telegram_id, chat_id, update_type,
                        payload, processed_at, result, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    update.update_id,
                    update.telegram_id,
                    update.chat_id,
                    update.update_type,
                    json.dumps(update.raw, ensure_ascii=False),
                    (
                        "1970-01-01T00:00:00+00:00"
                        if not processed
                        else None
                    ),
                    result if processed else None,
                    error if error else None,
                ),
            )
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            # PK conflict — duplicate update_id. Already seen.
            return False
    finally:
        conn.close()


def mark_update_processed(
    update_id: int,
    *,
    result: Optional[str] = None,
    error: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> None:
    """Update processed_at + result/error after dispatch."""
    conn = _conn(db_path)
    try:
        conn.execute(
            """UPDATE telegram_updates
                  SET processed_at = datetime('now'),
                      result = COALESCE(?, result),
                      error = COALESCE(?, error)
                WHERE update_id = ?""",
            (result, error, update_id),
        )
        conn.commit()
    finally:
        conn.close()


def log_delivery(
    *,
    telegram_id: int,
    kind: str,
    payload_hash: str,
    update_id: Optional[int],
    status: str,
    error: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> Optional[int]:
    """Append a row to telegram_delivery_log. Returns the new id (or None)."""
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            """INSERT INTO telegram_delivery_log
                   (telegram_id, delivery_kind, payload_hash, update_id,
                    status, error)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (telegram_id, kind, payload_hash, update_id, status, error),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


# ============================================================ HTTP client


class TelegramTransport:
    """Thin Telegram Bot HTTP client.

    Usage:
        bot = TelegramTransport(token=read_token())
        for upd in bot.poll_loop():
            handle(upd)
            bot.send_message(chat_id=upd.chat_id, text="...")

    The constructor accepts a `requests_session` so tests can substitute
    a fake one (no real network in unit tests).
    """

    def __init__(
        self,
        token: Optional[str] = None,
        *,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        long_poll_timeout: int = DEFAULT_LONG_POLL_TIMEOUT,
        http_timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
        requests_session: Optional[Any] = None,
    ) -> None:
        self._token = token or require_token()
        if not self._token:
            raise BotTokenMissing()
        self._poll_interval_sec = float(poll_interval_sec)
        self._long_poll_timeout = int(long_poll_timeout)
        self._http_timeout_sec = float(http_timeout_sec)
        self._session = requests_session or requests.Session()
        self.last_error: Optional[str] = None
        self.calls: int = 0  # for tests + health probes

    @property
    def token(self) -> str:
        """Token accessor — DO NOT print or log the return value."""
        return self._token

    def _base(self) -> str:
        # token never appears in logs / URLs printed back; safe to
        # compose here, but NEVER log this string.
        return f"{TELEGRAM_API_BASE}/bot{self._token}"

    def get_updates(
        self,
        offset: Optional[int] = None,
        timeout: Optional[int] = None,
    ) -> list[Update]:
        """Long-poll one batch. Returns parsed Update objects.

        Telegram returns `{"ok": bool, "result": [...]}`. We translate
        network / JSON errors into empty list + a `last_error` capture
        so the poll loop never crashes.
        """
        params: dict = {"timeout": int(timeout or self._long_poll_timeout)}
        if offset is not None:
            params["offset"] = int(offset)
        url = self._base() + "/getUpdates"
        try:
            resp = self._session.get(
                url,
                params=params,
                timeout=self._http_timeout_sec,
            )
            self.calls += 1
        except requests.RequestException as e:
            self.last_error = f"getUpdates transport error: {type(e).__name__}"
            LOG.warning("getUpdates transport error: %s", type(e).__name__)
            return []
        if resp.status_code != 200:
            # Telegram returns 401/403/429/5xx on auth, rate, and infra.
            # We don't bubble — log + skip, the next poll retries.
            self.last_error = (
                f"getUpdates http {resp.status_code}: "
                + redact_token(resp.text[:120])
            )
            LOG.warning("getUpdates http %s", resp.status_code)
            return []
        try:
            body = resp.json()
        except ValueError as e:
            self.last_error = f"getUpdates JSON: {type(e).__name__}"
            LOG.warning("getUpdates JSON parse failed")
            return []
        if not body.get("ok"):
            self.last_error = f"getUpdates not ok: {body.get('description', 'unknown')}"
            LOG.warning("getUpdates not ok: %s", body.get("description"))
            return []
        raw_updates = body.get("result") or []
        updates: list[Update] = []
        for item in raw_updates:
            try:
                updates.append(Update.from_payload(item))
            except ValueError:
                # skip malformed update, log nothing — token never enters log
                continue
        return updates

    def poll_once(self, offset: Optional[int] = None) -> tuple[list[Update], Optional[int]]:
        """One poll cycle. Returns (new_updates, next_offset).

        `next_offset` is `max(update_id) + 1` across the batch (or the
        original offset if the batch was empty). The caller passes this
        back into the next call to advance the long-poll cursor.
        """
        updates = self.get_updates(offset=offset)
        if not updates:
            return [], offset
        next_offset = max(u.update_id for u in updates) + 1
        return updates, next_offset

    def poll_loop(
        self,
        on_update: Any,
        *,
        stop_after_sec: Optional[float] = None,
    ) -> None:
        """Run polling until `stop_after_sec` elapses (or forever if None).

        `on_update(update)` is called for every UNSEEN update. The
        transport does the idempotency check, dispatching only if
        record_update() returned True.

        Designed for unit tests / smoke / dry-run. The real daemon
        uses the same primitive through `Bot(dispatch)`.
        """
        offset: Optional[int] = None
        started = time.monotonic()
        while True:
            if stop_after_sec is not None:
                if time.monotonic() - started > stop_after_sec:
                    return
            updates, next_offset = self.poll_once(offset=offset)
            for u in updates:
                recorded = record_update(u)
                if not recorded:
                    # Already seen — skip silently. No dispatch.
                    continue
                try:
                    on_update(u)
                    mark_update_processed(u.update_id, result="ok")
                except Exception as e:
                    LOG.warning("on_update raised: %s", type(e).__name__)
                    mark_update_processed(u.update_id, error=str(e)[:200])
                offset = max(offset or 0, u.update_id + 1)
            if updates:
                offset = next_offset
            time.sleep(self._poll_interval_sec)

    # ============================================================ Polling ownership

    def get_webhook_info(self) -> dict:
        """Return a redacted webhook-state summary for polling preflight."""
        try:
            resp = self._session.get(
                self._base() + "/getWebhookInfo",
                timeout=self._http_timeout_sec,
            )
            self.calls += 1
            body = resp.json()
        except (requests.RequestException, ValueError) as exc:
            self.last_error = f"getWebhookInfo transport: {type(exc).__name__}"
            return {"ok": False, "error": "transport_error"}
        result = body.get("result") if isinstance(body, dict) else {}
        result = result if isinstance(result, dict) else {}
        return {
            "ok": bool(isinstance(body, dict) and body.get("ok")),
            "configured": bool(result.get("url")),
            "pending_update_count": int(result.get("pending_update_count") or 0),
            "last_error_present": bool(result.get("last_error_message")),
        }

    def delete_webhook(self) -> dict:
        """Remove a webhook without dropping pending updates."""
        try:
            resp = self._session.post(
                self._base() + "/deleteWebhook",
                json={"drop_pending_updates": False},
                timeout=self._http_timeout_sec,
            )
            self.calls += 1
            body = resp.json()
        except (requests.RequestException, ValueError) as exc:
            self.last_error = f"deleteWebhook transport: {type(exc).__name__}"
            return {"ok": False, "error": "transport_error"}
        return {"ok": bool(isinstance(body, dict) and body.get("ok"))}

    def ensure_polling_mode(self) -> dict:
        """Ensure Telegram accepts getUpdates for the single poller owner."""
        info = self.get_webhook_info()
        if not info.get("ok"):
            return {"ok": False, "stage": "get_webhook_info", **info}
        if not info.get("configured"):
            return {"ok": True, "webhook_was_configured": False, **info}
        deleted = self.delete_webhook()
        if not deleted.get("ok"):
            return {
                "ok": False,
                "stage": "delete_webhook",
                "webhook_was_configured": True,
            }
        return {
            "ok": True,
            "webhook_was_configured": True,
            "pending_update_count": info.get("pending_update_count", 0),
        }

    # ============================================================ Send

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: Optional[str] = "HTML",
        reply_markup: Optional[dict] = None,
        reply_to_message_id: Optional[int] = None,
    ) -> dict:
        """Send a message; returns the JSON body (which itself never
        contains the token). On error returns `{"ok": False, ...}`.

        `text` is what we SEND to Telegram — we don't echo it back,
        so even text body leakage is limited to Telegram's logs.
        """
        params: dict = {"chat_id": int(chat_id), "text": text}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_markup is not None:
            # Inline keyboards JSON-serialize here so callers can pass dicts.
            params["reply_markup"] = (
                reply_markup if isinstance(reply_markup, str)
                else json.dumps(reply_markup, ensure_ascii=False)
            )
        if reply_to_message_id is not None:
            params["reply_to_message_id"] = int(reply_to_message_id)
        url = self._base() + "/sendMessage"
        try:
            resp = self._session.post(
                url,
                json=params,
                timeout=self._http_timeout_sec,
            )
            self.calls += 1
            body = resp.json()
        except (requests.RequestException, ValueError) as e:
            self.last_error = f"sendMessage transport: {type(e).__name__}"
            LOG.warning("sendMessage transport: %s", type(e).__name__)
            return {"ok": False, "error": "transport_error",
                    "description": redact_token(self.last_error)}
        return body if isinstance(body, dict) else {"ok": False}

    def answer_callback_query(
        self,
        callback_query_id: str,
        *,
        text: Optional[str] = None,
        show_alert: bool = False,
    ) -> dict:
        """Acknowledge a callback_query so the loading spinner goes away."""
        params = {"callback_query_id": callback_query_id}
        if text is not None:
            params["text"] = text
        if show_alert:
            params["show_alert"] = True
        url = self._base() + "/answerCallbackQuery"
        try:
            resp = self._session.post(url, json=params, timeout=self._http_timeout_sec)
            self.calls += 1
            return resp.json() if resp.headers.get("content-type", "").startswith(
                "application/json"
            ) else {"ok": False}
        except (requests.RequestException, ValueError):
            LOG.warning("answerCallbackQuery transport error")
            return {"ok": False}

    # ============================================================ File downloads

    def get_file(self, file_id: str) -> Optional[bytes]:
        """Download a Telegram-hosted file by `file_id`.

        Sprint 38 — voice transcription pipeline uses this to fetch the
        OGG/Opus payload for an incoming voice message. Returns the raw
        bytes on success, or `None` on any failure (transport error,
        non-200, missing file_path, empty payload).

        The bot token never appears in the returned error path. We
        surface typed conditions via `last_error` and never echo
        raw Telegram responses back to the caller.
        """
        if not file_id:
            self.last_error = "get_file: empty file_id"
            return None
        try:
            resp = self._session.get(
                self._base() + "/getFile",
                params={"file_id": file_id},
                timeout=self._http_timeout_sec,
            )
            self.calls += 1
        except requests.RequestException as exc:
            self.last_error = f"getFile transport: {type(exc).__name__}"
            LOG.warning("getFile transport: %s", type(exc).__name__)
            return None
        if resp.status_code != 200:
            self.last_error = f"getFile http {resp.status_code}"
            LOG.warning("getFile http %s", resp.status_code)
            return None
        try:
            body = resp.json()
        except ValueError:
            self.last_error = "getFile JSON parse failed"
            LOG.warning("getFile JSON parse failed")
            return None
        if not isinstance(body, dict) or not body.get("ok"):
            self.last_error = f"getFile not ok: {body.get('description', 'unknown') if isinstance(body, dict) else 'unknown'}"
            LOG.warning("getFile not ok: %s", body.get("description") if isinstance(body, dict) else None)
            return None
        result = body.get("result") or {}
        file_path = result.get("file_path") if isinstance(result, dict) else None
        if not file_path:
            self.last_error = "getFile: missing file_path in result"
            LOG.warning("getFile missing file_path")
            return None
        # Compose the file URL: https://api.telegram.org/file/bot<TOKEN>/<file_path>
        file_url = f"{TELEGRAM_API_BASE}/file/bot{self._token}/{file_path}"
        try:
            file_resp = self._session.get(file_url, timeout=self._http_timeout_sec)
            self.calls += 1
        except requests.RequestException as exc:
            self.last_error = f"file download transport: {type(exc).__name__}"
            LOG.warning("file download transport: %s", type(exc).__name__)
            return None
        if file_resp.status_code != 200 or not file_resp.content:
            self.last_error = f"file download http {file_resp.status_code}"
            LOG.warning("file download http %s", file_resp.status_code)
            return None
        return bytes(file_resp.content)


# ============================================================ CLI helper


def _build_parser():
    import argparse
    p = argparse.ArgumentParser(
        prog="python -m app.services.telegram_transport",
        description="Marketing Radar — Phase 6 transport smoke (read-only).",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Run ONE getUpdates cycle (no loop). Safe without polling loop.",
    )
    p.add_argument("--offset", type=int, default=None,
                   help="Resume from this update_id (admin convenience)")
    p.add_argument("--json", action="store_true", help="JSON output")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    """CLI for smoke testing the transport without the full bot."""
    import argparse
    args = _build_parser().parse_args(argv)

    try:
        token = require_token()
    except BotTokenMissing as e:
        print(e)
        return 0  # graceful exit 0

    transport = TelegramTransport(token=token)
    updates, next_offset = transport.poll_once(offset=args.offset)

    if args.json:
        print(json.dumps({
            "count": len(updates),
            "next_offset": next_offset,
            "updates": [
                {
                    "update_id": u.update_id,
                    "chat_id": u.chat_id,
                    "telegram_id": u.telegram_id,
                    "type": u.update_type,
                    "text": u.text,
                    "callback": u.callback_data,
                }
                for u in updates
            ],
        }, ensure_ascii=False))
    else:
        print(f"poll_once → {len(updates)} updates, next_offset={next_offset}")
        for u in updates:
            print(
                f"  #{u.update_id} type={u.update_type} "
                f"telegram_id={u.telegram_id} chat_id={u.chat_id}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
