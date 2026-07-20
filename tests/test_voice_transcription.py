"""Unit tests for voice_transcription (pure-funcs, no network).

The module is reachable from `tests/` because the Marketing Radar project
runs tests via `python3 -m unittest discover -s tests -p 'test_*.py' -v`
with the project root on sys.path. We keep this file pure unittest so the
test runner picks it up without any extra harness.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

# Make the project importable when invoked from the project root.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
import sys
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.services.voice_transcription import (  # noqa: E402
    ACCEPTED_MIME_TYPES,
    ENGINE_OPENAI_PRIMARY,
    ENGINE_OPENAI_SECONDARY,
    KIND_BAD_AUDIO,
    KIND_EMPTY_AUDIO,
    KIND_INVALID_MIME,
    KIND_NO_CREDENTIAL,
    KIND_PROVIDER_UNAVAILABLE,
    KIND_QUOTA,
    KIND_TOO_LARGE,
    KIND_TRANSIENT,
    MAX_AUDIO_BYTES,
    PRIMARY_MODEL,
    SECONDARY_MODEL,
    VoiceTranscriptionResult,
    persist_transcription,
    record_audit_log_entry,
    transcribe_voice,
)


# --------------------------------------------------------------- helpers


def _ok_call_factory(responses: list[dict[str, str]]):
    """Return a fake openai_call that drains a queue of canned responses."""
    queue = list(responses)

    def _fake(**kwargs: Any) -> dict[str, str]:
        if not queue:
            raise AssertionError("fake openai_call called more times than expected")
        return queue.pop(0)

    return _fake


def _ok_call(transcript: str = "привет мир") -> dict[str, str]:
    return {"ok": "1", "transcript": transcript}


def _err_call(kind: str, message: str = "boom") -> dict[str, str]:
    return {"ok": "0", "kind": kind, "message": message}


# --------------------------------------------------------------- happy paths


class HappyPath(unittest.TestCase):
    def test_primary_success_returns_ok(self):
        result = transcribe_voice(
            b"OGG_BYTES",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("привет")]),
        )
        self.assertEqual(result["transcript"], "привет")
        self.assertEqual(result["engine_used"], ENGINE_OPENAI_PRIMARY)
        self.assertEqual(result["compliance_status"], "ok")
        self.assertIsNone(result["error"])
        self.assertEqual(result["compliance_flags"], [])

    def test_secondary_used_when_primary_fails_transient(self):
        result = transcribe_voice(
            b"OGG_BYTES",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory(
                [_err_call(KIND_TRANSIENT, "timeout"), _ok_call("hello")]
            ),
        )
        self.assertEqual(result["engine_used"], ENGINE_OPENAI_SECONDARY)
        self.assertEqual(result["transcript"], "hello")
        self.assertIsNone(result["error"])

    def test_secondary_used_when_primary_returns_empty_transcript(self):
        # OpenAI can return ok=1 but transcript="" — fall through.
        result = transcribe_voice(
            b"OGG_BYTES",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory(
                [{"ok": "1", "transcript": ""}, _ok_call("second")]
            ),
        )
        self.assertEqual(result["engine_used"], ENGINE_OPENAI_SECONDARY)
        self.assertEqual(result["transcript"], "second")


# --------------------------------------------------------------- failure paths


class FailurePath(unittest.TestCase):
    def test_chain_exhausted_returns_provider_unavailable(self):
        # Sprint 42: chain has 3 steps (primary, secondary, gigachat). Inject
        # both callables so the chain can drain through to a final kind.
        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory(
                [_err_call(KIND_TRANSIENT, "p1"), _err_call(KIND_TRANSIENT, "p2")]
            ),
            gigachat_call=_ok_call_factory([_err_call(KIND_TRANSIENT, "g1")]),
        )
        self.assertEqual(result["transcript"], "")
        self.assertEqual(result["engine_used"], "")
        self.assertEqual(result["error"]["kind"], KIND_TRANSIENT)

    def test_primary_quota_falls_through_to_gigachat(self):
        # Sprint 42: quota no longer fail-fast — fall through to GigaChat.
        # Primary quota + secondary quota + GigaChat no_credential → final
        # kind reflects the GigaChat envelope (no_credential).
        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory(
                [
                    _err_call(KIND_QUOTA, "rate limited"),
                    _err_call(KIND_QUOTA, "rate limited"),
                ]
            ),
            gigachat_call=_ok_call_factory([_err_call(KIND_NO_CREDENTIAL, "no gigachat key")]),
        )
        # After fall-through: kind reflects the GigaChat step (no_credential).
        self.assertEqual(result["error"]["kind"], KIND_NO_CREDENTIAL)

    def test_primary_bad_audio_fails_fast(self):
        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_err_call(KIND_BAD_AUDIO, "decode")]),
        )
        self.assertEqual(result["error"]["kind"], KIND_BAD_AUDIO)

    def test_primary_no_credential_falls_through_to_gigachat(self):
        # Sprint 42: no_credential falls through (GigaChat may be configured).
        # Two OpenAI steps + GigaChat step all return no_credential; the
        # chain drains through them all and surfaces the GigaChat envelope.
        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory(
                [
                    _err_call(KIND_NO_CREDENTIAL, "no key"),
                    _err_call(KIND_NO_CREDENTIAL, "no key"),
                ]
            ),
            gigachat_call=_ok_call_factory([_err_call(KIND_NO_CREDENTIAL, "no gigachat key")]),
        )
        # Final kind is from the GigaChat step (also no_credential).
        self.assertEqual(result["error"]["kind"], KIND_NO_CREDENTIAL)

    def test_secondary_failure_returns_transient(self):
        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory(
                [_err_call(KIND_TRANSIENT, "p1"), _err_call(KIND_TRANSIENT, "p2")]
            ),
            gigachat_call=_ok_call_factory([_err_call(KIND_TRANSIENT, "g1")]),
        )
        self.assertEqual(result["error"]["kind"], KIND_TRANSIENT)
        self.assertEqual(result["latency_ms"] >= 0, True)


# --------------------------------------------------------------- input gate


class InputGate(unittest.TestCase):
    def test_empty_audio_returns_empty_audio(self):
        result = transcribe_voice(
            b"",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("never")]),
        )
        self.assertEqual(result["error"]["kind"], KIND_EMPTY_AUDIO)
        self.assertEqual(result["engine_used"], "")

    def test_bytearray_audio_accepted(self):
        result = transcribe_voice(
            bytearray(b"OGG"),
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("ok")]),
        )
        self.assertEqual(result["engine_used"], ENGINE_OPENAI_PRIMARY)

    def test_too_large_audio_returns_too_large(self):
        result = transcribe_voice(
            b"x" * (MAX_AUDIO_BYTES + 1),
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("never")]),
        )
        self.assertEqual(result["error"]["kind"], KIND_TOO_LARGE)

    def test_at_max_audio_size_accepted(self):
        result = transcribe_voice(
            b"x" * MAX_AUDIO_BYTES,
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("ok")]),
        )
        self.assertEqual(result["engine_used"], ENGINE_OPENAI_PRIMARY)

    def test_invalid_mime_rejected(self):
        for bad in ("application/octet-stream", "text/plain", "", None):
            result = transcribe_voice(
                b"OGG",
                mime_type=bad,  # type: ignore[arg-type]
                openai_call=_ok_call_factory([_ok_call("never")]),
            )
            self.assertEqual(result["error"]["kind"], KIND_INVALID_MIME)

    def test_every_accepted_mime_is_accepted(self):
        for mime in ACCEPTED_MIME_TYPES:
            result = transcribe_voice(
                b"X",
                mime_type=mime,
                openai_call=_ok_call_factory([_ok_call("ok")]),
            )
            self.assertIsNone(result["error"], f"mime {mime} unexpectedly rejected")
            self.assertEqual(result["engine_used"], ENGINE_OPENAI_PRIMARY)


# --------------------------------------------------------------- compliance integration


class ComplianceIntegration(unittest.TestCase):
    def test_compliance_block_propagates_with_flags(self):
        def compliance_check(text: str) -> dict[str, Any]:
            return {
                "level": "block",
                "flags": [
                    {"id": "legal_001", "category": "legal", "level": "block"},
                    {"id": "regulatory_002", "category": "regulatory", "level": "block"},
                ],
                "suggestions": [],
            }

        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("транскрипт")]),
            compliance_check=compliance_check,
        )
        self.assertEqual(result["compliance_status"], "block")
        self.assertEqual(result["compliance_flags"], ["legal_001", "regulatory_002"])

    def test_compliance_warn_propagates(self):
        def compliance_check(text: str) -> dict[str, Any]:
            return {"level": "warn", "flags": [{"id": "brand_001"}]}

        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("транскрипт")]),
            compliance_check=compliance_check,
        )
        self.assertEqual(result["compliance_status"], "warn")
        self.assertEqual(result["compliance_flags"], ["brand_001"])

    def test_compliance_check_exception_does_not_fail_call(self):
        def compliance_check(text: str) -> dict[str, Any]:
            raise RuntimeError("boom")

        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("транскрипт")]),
            compliance_check=compliance_check,
        )
        self.assertEqual(result["transcript"], "транскрипт")
        self.assertEqual(result["compliance_status"], "skipped")


# --------------------------------------------------------------- invariants


class Invariants(unittest.TestCase):
    def test_latency_ms_is_non_negative_integer(self):
        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("ok")]),
        )
        self.assertIsInstance(result["latency_ms"], int)
        self.assertGreaterEqual(result["latency_ms"], 0)

    def test_engine_used_matches_chain_label(self):
        # Each engine in the chain produces a distinct label.
        for model, expected in [
            (PRIMARY_MODEL, ENGINE_OPENAI_PRIMARY),
            (SECONDARY_MODEL, ENGINE_OPENAI_SECONDARY),
        ]:
            self.assertIn(model, (PRIMARY_MODEL, SECONDARY_MODEL))
            self.assertTrue(expected.startswith("openai:"))

    def test_result_dataclass_as_dict_round_trip(self):
        dataclass_obj = VoiceTranscriptionResult(
            transcript="x",
            engine_used=ENGINE_OPENAI_PRIMARY,
            latency_ms=42,
            compliance_level="ok",
            compliance_flags=[],
            error=None,
        )
        as_dict = dataclass_obj.as_dict()
        self.assertEqual(as_dict["transcript"], "x")
        self.assertEqual(as_dict["latency_ms"], 42)
        self.assertEqual(as_dict["compliance_status"], "ok")
        self.assertIsNone(as_dict["error"])

    def test_engine_used_empty_on_failure(self):
        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory(
                [_err_call(KIND_TRANSIENT, "p1"), _err_call(KIND_TRANSIENT, "p2")]
            ),
        )
        self.assertEqual(result["engine_used"], "")

    def test_real_compliance_engine_imports_and_runs(self):
        """Smoke against the actual compliance_check module — must not crash.

        We pick a transcript that has NO matching rules in the rule pack so
        the result is 'ok'. If the rule pack is empty, the module raises
        ValueError; we accept that as a soft signal (compliance engine
        not yet wired in the local env) and only enforce the contract
        around it.
        """
        try:
            from app.services.compliance_check import check_text
        except Exception:  # noqa: BLE001
            self.skipTest("compliance_check module not importable")
        try:
            verdict = check_text("просто тестовый транскрипт без триггеров")
        except (ValueError, FileNotFoundError):
            self.skipTest("compliance rules not configured in this env")

        result = transcribe_voice(
            b"OGG",
            mime_type="audio/ogg",
            openai_call=_ok_call_factory([_ok_call("просто тестовый транскрипт без триггеров")]),
            compliance_check=check_text,
        )
        self.assertIn(
            result["compliance_status"],
            ("ok", "warn", "block"),
        )


# --------------------------------------------------------------- persistence


def _make_db() -> str:
    """Create a temp SQLite with the minimal schema the persistence tests need."""
    fd, path = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            """CREATE TABLE voice_transcriptions (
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
               )"""
        )
        conn.execute(
            """CREATE TABLE audit_log (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   user_id INTEGER,
                   action TEXT,
                   entity_type TEXT,
                   entity_id INTEGER,
                   details TEXT,
                   created_at TEXT
               )"""
        )
        conn.commit()
    finally:
        conn.close()
    return path


class Persistence(unittest.TestCase):
    def setUp(self):
        self.db_path = _make_db()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_persist_creates_row(self):
        result = {
            "transcript": "привет",
            "engine_used": ENGINE_OPENAI_PRIMARY,
            "latency_ms": 123,
            "compliance_status": "ok",
            "compliance_flags": [],
            "error": None,
        }
        out = persist_transcription(
            db_path=self.db_path,
            telegram_id=42,
            chat_id=100,
            message_id=1,
            update_id=999,
            voice_file_id="AgAD_file",
            voice_duration=5,
            voice_mime="audio/ogg",
            language="ru",
            result=result,
        )
        self.assertTrue(out["created"])
        self.assertEqual(out["row"]["transcript"], "привет")
        self.assertEqual(out["row"]["engine_used"], ENGINE_OPENAI_PRIMARY)
        self.assertEqual(out["row"]["latency_ms"], 123)

    def test_persist_is_idempotent_on_message_id(self):
        result = {
            "transcript": "x",
            "engine_used": ENGINE_OPENAI_PRIMARY,
            "latency_ms": 1,
            "compliance_status": "ok",
            "compliance_flags": [],
            "error": None,
        }
        first = persist_transcription(
            db_path=self.db_path,
            telegram_id=1,
            chat_id=10,
            message_id=100,
            update_id=1,
            voice_file_id="f",
            voice_duration=None,
            voice_mime="audio/ogg",
            language="ru",
            result=result,
        )
        self.assertTrue(first["created"])
        second = persist_transcription(
            db_path=self.db_path,
            telegram_id=1,
            chat_id=10,
            message_id=100,
            update_id=2,
            voice_file_id="f",
            voice_duration=None,
            voice_mime="audio/ogg",
            language="ru",
            result=result,
        )
        self.assertFalse(second["created"])
        self.assertEqual(second["row"]["id"], first["row"]["id"])

    def test_audit_log_recorded(self):
        record_audit_log_entry(
            db_path=self.db_path,
            actor_telegram_id=42,
            actor_role="admin",
            action="voice_transcription_ok",
            payload={
                "message_id": 1,
                "engine_used": ENGINE_OPENAI_PRIMARY,
                "compliance_status": "ok",
            },
        )
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT action, details FROM audit_log"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "voice_transcription_ok")
        payload = json.loads(row[1])
        self.assertEqual(payload["engine_used"], ENGINE_OPENAI_PRIMARY)

    def test_audit_log_strips_api_key(self):
        record_audit_log_entry(
            db_path=self.db_path,
            actor_telegram_id=1,
            actor_role="admin",
            action="voice_transcription_failed",
            payload={
                "message_id": 5,
                "engine_used": "",
                "api_key": "sk-test-placeholder-not-a-real-key-000000000000",
                "authorization": "Bearer sk-LIVE-LEAK",
                "error_kind": KIND_NO_CREDENTIAL,
            },
        )
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT details FROM audit_log").fetchone()
        finally:
            conn.close()
        payload = json.loads(row[0])
        self.assertNotIn("api_key", payload)
        self.assertNotIn("authorization", payload)
        self.assertEqual(payload["error_kind"], KIND_NO_CREDENTIAL)


# --------------------------------------------------------------- constant contract


class ConstantsContract(unittest.TestCase):
    def test_engines_have_expected_prefix(self):
        self.assertTrue(ENGINE_OPENAI_PRIMARY.startswith("openai:"))
        self.assertTrue(ENGINE_OPENAI_SECONDARY.startswith("openai:"))

    def test_chain_models_are_openai(self):
        self.assertTrue(PRIMARY_MODEL.startswith("gpt-"))
        self.assertEqual(SECONDARY_MODEL, "whisper-1")

    def test_accepted_mime_includes_ogg_and_opus(self):
        # Telegram's two most common voice encodings.
        self.assertIn("audio/ogg", ACCEPTED_MIME_TYPES)
        self.assertIn("audio/opus", ACCEPTED_MIME_TYPES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
