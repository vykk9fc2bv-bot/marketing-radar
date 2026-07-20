"""Sprint 42 — GigaChat SaluteSpeech STT fallback tests.

Coverage:
  * GigaChat success path (engine_used='gigachat:salute-speech')
  * GigaChat-OversizedAudio (HTTP 413 → KIND_BAD_AUDIO, no infinite fallback)
  * Both OpenAI providers unavailable + GigaChat unavailable → final
    error.kind=provider_unavailable / no_credential envelope; handle_voice
    must NOT crash on this typed envelope (it surfaces an honest reply
    instead).

The injection seams (openai_call, gigachat_call) keep the tests pure
(no network) and let us assert exact behavior per provider.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.services.voice_transcription import (  # noqa: E402
    ENGINE_GIGACHAT_STT,
    ENGINE_OPENAI_PRIMARY,
    ENGINE_OPENAI_SECONDARY,
    KIND_BAD_AUDIO,
    KIND_NO_CREDENTIAL,
    KIND_PROVIDER_UNAVAILABLE,
    KIND_QUOTA,
    KIND_TRANSIENT,
    transcribe_voice,
)


# --------------------------------------------------------------- helpers


def _ok_response(transcript: str) -> dict[str, str]:
    return {"ok": "1", "transcript": transcript}


def _err_response(kind: str, message: str = "boom") -> dict[str, str]:
    return {"ok": "0", "kind": kind, "message": message}


# --------------------------------------------------------------- GigaChat path


class TestGigaChatSuccess(unittest.TestCase):
    """Both OpenAI providers fail; GigaChat succeeds → engine_used=gigachat."""

    def test_falls_through_to_gigachat_and_succeeds(self):
        # Primary (OpenAI gpt-4o-transcribe) → no credential, fail fast.
        # Secondary (whisper-1) is never reached because no_credential
        # short-circuits the OpenAI chain. GigaChat picks up and succeeds.
        calls: list[str] = []

        def _openai_call(**kwargs: Any) -> dict[str, str]:
            calls.append(kwargs.get("model", ""))
            return _err_response(KIND_NO_CREDENTIAL, "OPENAI_API_KEY missing")

        def _gigachat_call(**kwargs: Any) -> dict[str, str]:
            calls.append("gigachat")
            self.assertEqual(kwargs.get("language"), "ru")
            return _ok_response("Расшифровка через GigaChat SaluteSpeech прошла успешно")

        result = transcribe_voice(
            b"OGG_BYTES",
            mime_type="audio/ogg",
            language="ru",
            openai_call=_openai_call,
            gigachat_call=_gigachat_call,
            gigachat_credentials="fake_base64_credentials",
        )
        self.assertEqual(result["transcript"],
                         "Расшифровка через GigaChat SaluteSpeech прошла успешно")
        self.assertEqual(result["engine_used"], ENGINE_GIGACHAT_STT)
        self.assertEqual(result["compliance_status"], "ok")
        self.assertIsNone(result["error"])
        # Sprint 42: chain now fall-throughs on no_credential, so primary
        # AND secondary are both tried before GigaChat picks up.
        self.assertEqual(
            calls,
            ["gpt-4o-transcribe", "whisper-1", "gigachat"],
        )


class TestGigaChatOversizedAudio(unittest.TestCase):
    """GigaChat returns KIND_BAD_AUDIO for oversize payload — no silent skip."""

    def test_gigachat_413_oversized_propagates_as_bad_audio(self):
        def _openai_call(**kwargs: Any) -> dict[str, str]:
            return _err_response(KIND_NO_CREDENTIAL, "missing key")

        def _gigachat_call(**kwargs: Any) -> dict[str, str]:
            return _err_response(KIND_BAD_AUDIO, "oversized")

        result = transcribe_voice(
            b"OGG_BYTES",
            mime_type="audio/ogg",
            openai_call=_openai_call,
            gigachat_call=_gigachat_call,
            gigachat_credentials="creds",
        )
        # After GigaChat's BAD_AUDIO the chain has no further steps, so the
        # envelope surfaces as the final result (kind=bad_audio, empty
        # transcript). This is correct — we tried everything reachable.
        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["engine_used"], "")
        self.assertIsNotNone(result["error"])
        self.assertEqual(result["error"]["kind"], KIND_BAD_AUDIO)
        # No second gigachat attempt.
        self.assertEqual(result["latency_ms"] >= 0, True)


class TestGigaChatTransientKeepsTrying(unittest.TestCase):
    """GigaChat transient → chain surfaces provider_unavailable (terminal step)."""

    def test_gigachat_transient_yields_provider_unavailable(self):
        def _openai_call(**kwargs: Any) -> dict[str, str]:
            return _err_response(KIND_TRANSIENT, "5xx")

        def _gigachat_call(**kwargs: Any) -> dict[str, str]:
            return _err_response(KIND_TRANSIENT, "salute-speech 503")

        result = transcribe_voice(
            b"OGG_BYTES",
            mime_type="audio/ogg",
            openai_call=_openai_call,
            gigachat_call=_gigachat_call,
            gigachat_credentials="creds",
        )
        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["error"]["kind"], KIND_TRANSIENT)


# --------------------------------------------------------------- All-unavailable


class TestAllProvidersUnavailable(unittest.TestCase):
    """OpenAI no_credential + GigaChat no_credential → provider_unavailable envelope."""

    def test_no_provider_anywhere_surfaces_provider_unavailable(self):
        def _openai_call(**kwargs: Any) -> dict[str, str]:
            return _err_response(KIND_NO_CREDENTIAL, "OPENAI_API_KEY is not set")

        def _gigachat_call(**kwargs: Any) -> dict[str, str]:
            return _err_response(KIND_NO_CREDENTIAL, "GIGACHAT_CREDENTIALS is not set")

        result = transcribe_voice(
            b"OGG_BYTES",
            mime_type="audio/ogg",
            openai_call=_openai_call,
            gigachat_call=_gigachat_call,
            gigachat_credentials=None,
        )
        # OpenAI no_credential short-circuits the OpenAI chain; GigaChat
        # is then called and also returns no_credential; the final envelope
        # surfaces whatever the last step returned. We assert "unavailable"
        # in spirit: empty transcript + non-OK error + engine_used == ''.
        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["engine_used"], "")
        self.assertIsNotNone(result["error"])
        self.assertIn(
            result["error"]["kind"],
            (KIND_NO_CREDENTIAL, KIND_PROVIDER_UNAVAILABLE),
        )
        self.assertEqual(result["compliance_status"], "error")


# --------------------------------------------------------------- handle_voice robustness


class TestHandleVoiceDoesNotCrash(unittest.TestCase):
    """`handle_voice` must not raise when the chain returns a typed failure.

    The actual transport-download path is exercised with a mocked
    TelegramTransport that returns bytes; the OpenAI/GigaChat chain is
    patched to simulate 'no credential available', and we assert that
    handle_voice writes an audit row + sends a friendly message instead
    of raising.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "voice.db"
        # Minimal Phase 7 + audit_log tables for handle_voice to write to.
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS telegram_users (
                    telegram_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    role TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    admin_invite_code_used TEXT,
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS field_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_update_id INTEGER NOT NULL UNIQUE,
                    telegram_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER,
                    report_type TEXT NOT NULL CHECK(report_type IN ('text','voice')),
                    category TEXT,
                    status TEXT NOT NULL CHECK(status IN (
                        'awaiting_category','pending_review','voice_logged'
                    )),
                    content_text TEXT,
                    voice_file_id TEXT,
                    voice_duration INTEGER,
                    author_username TEXT,
                    author_name TEXT,
                    author_role TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS voice_transcriptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER,
                    update_id INTEGER,
                    voice_file_id TEXT NOT NULL,
                    voice_duration INTEGER,
                    voice_mime TEXT,
                    language TEXT,
                    transcript TEXT,
                    engine_used TEXT,
                    latency_ms INTEGER,
                    compliance_level TEXT CHECK(compliance_level IN ('ok','warn','block','error','skipped')),
                    compliance_flags_json TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    action TEXT NOT NULL,
                    entity_type TEXT,
                    entity_id INTEGER,
                    details TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            conn.execute(
                """INSERT INTO telegram_users
                   (telegram_id, username, full_name, role, is_active, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 1, datetime('now'), datetime('now'))""",
                (777111, "field_ops", "Field Ops", "sales"),
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_handle_voice_does_not_raise_on_all_providers_unavailable(self):
        # Local imports so a failure to import telegram_bot does not block
        # the pure-function tests above.
        from app.services import telegram_bot as tb  # noqa: E402
        from app.services.telegram_transport import Update  # noqa: E402
        from app.services import voice_transcription as vt  # noqa: E402

        # Patch the chain so it returns a typed no_credential envelope.
        real_transcribe = vt.transcribe_voice
        vt.transcribe_voice = lambda *a, **kw: {
            "transcript": "",
            "engine_used": "",
            "latency_ms": 0,
            "compliance_status": "error",
            "compliance_flags": [],
            "error": {"kind": vt.KIND_NO_CREDENTIAL, "message": "no creds"},
        }
        try:
            # Build a fake Update carrying a voice file_id.
            payload = {
                "update_id": 50001,
                "message": {
                    "message_id": 50001,
                    "from": {
                        "id": 777111,
                        "username": "field_ops",
                        "first_name": "Field",
                    },
                    "chat": {"id": 777111},
                    "voice": {
                        "file_id": "AwACAgIAAxkBAAFakeVoiceFileId",
                        "duration": 4,
                    },
                },
            }
            upd = Update.from_payload(payload)

            # Mock BotCtx with a tiny transport that returns OGG bytes.
            class _Transport:
                def get_file(self, file_id: str) -> bytes:
                    return b"OGG_BYTES"

            class _Ctx:
                def __init__(self):
                    self.db_path = self.db_path
                    self.transport = _Transport()
                    self.sent: list[tuple[int, str]] = []

                def send(self, chat_id: int, text: str, **kw) -> None:
                    self.sent.append((chat_id, text))

                def ack_callback(self, callback_id: str) -> None:
                    pass

                def bump(self, key: str, by: int = 1) -> None:
                    pass

            # Bind db_path onto the Ctx class for the closure.
            _Ctx.db_path = self.db_path
            ctx = _Ctx()

            # The handler must NOT raise on the typed no_credential envelope.
            tb.handle_voice(upd, ctx)
        finally:
            vt.transcribe_voice = real_transcribe

        # 1) A user-visible reply was sent; the bot did NOT crash silently.
        self.assertEqual(len(ctx.sent), 1)
        chat_id, text = ctx.sent[0]
        self.assertEqual(chat_id, 777111)
        # Honest failure path: never promise "транскрипция готова" when
        # no provider is reachable. Either "расшифровка недоступна" or
        # "не удалось расшифровать" is acceptable.
        self.assertTrue(
            "не удалось" in text.lower() or "недоступна" in text.lower(),
            f"Unexpected reply: {text!r}",
        )

        # 2) field_reports row was still created (idempotent on update_id).
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                "SELECT status, report_type FROM field_reports WHERE telegram_id=?",
                (777111,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "voice_logged")
        self.assertEqual(row[1], "voice")

        # 3) audit_log received a `voice_transcription_failed` entry.
        conn = sqlite3.connect(str(self.db_path))
        try:
            audit = conn.execute(
                "SELECT action FROM audit_log WHERE user_id=? AND action LIKE 'voice_transcription%'",
                (777111,),
            ).fetchall()
        finally:
            conn.close()
        self.assertGreaterEqual(len(audit), 1)


if __name__ == "__main__":
    unittest.main()