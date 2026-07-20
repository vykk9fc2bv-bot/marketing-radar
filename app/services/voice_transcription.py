"""Sprint 38 — Voice transcription pipeline (pure-funcs).

Telegram voice messages are downloaded as OGG/Opus bytes. We try a chain of
STT providers and run compliance_check on the transcript before persisting.

Provider chain (in order, each independent — failure moves to the next):

  1. OpenAI gpt-4o-transcribe (primary, response_format='json')
  2. OpenAI whisper-1 (fallback, response_format='json')
  3. GigaChat / SaluteSpeech (tertiary, only if GIGACHAT_CREDENTIALS env
     is present and `gigachat` library is importable — out of scope for
     Sprint 38a; the chain leaves a structured `provider_unavailable`
     envelope if no provider responds)

Each call goes through `openai_call(model, audio_bytes, mime_type, language)`
which is injectable so tests never hit the network.

Compliance check reuses `compliance_check.check_text` (54 rules, ФЗ-230/152/115
and CBR Указание). It is intentionally NOT re-implemented here.

Token-safety: OPENAI_API_KEY is read from env at call time. The value is
NEVER logged, NEVER echoed back in results, NEVER passed to audit_log.
Pattern ibl-e342914ba22d.

I/O discipline:
  * No global state, no threads, no shared module-level mutable defaults.
  * Network call is synchronous (one provider per attempt).
  * Latency is measured in ms around the successful provider call only.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

LOG = logging.getLogger("voice_transcription")

# Accepted MIME types for Telegram voice/audio messages.
# gpt-4o-transcribe accepts: flac, mp3, mp4, mpeg, mpga, m4a, ogg, opus, wav, webm.
ACCEPTED_MIME_TYPES: frozenset[str] = frozenset(
    {
        "audio/ogg",
        "audio/opus",
        "audio/mp4",
        "audio/mpeg",
        "audio/mp3",
        "audio/wav",
        "audio/x-wav",
        "audio/webm",
        "audio/flac",
        "audio/m4a",
    }
)

# Max audio size we will even try to transcribe (25 MB hard cap, mirrors
# OpenAI's documented limit). Larger payloads return a typed error envelope.
MAX_AUDIO_BYTES = 25 * 1024 * 1024

# Models in the chain, in order.
PRIMARY_MODEL = "gpt-4o-transcribe"
SECONDARY_MODEL = "whisper-1"

# Engines that the module may report in `engine_used`.
ENGINE_OPENAI_PRIMARY = "openai:gpt-4o-transcribe"
ENGINE_OPENAI_SECONDARY = "openai:whisper-1"
ENGINE_GIGACHAT_STT = "gigachat:salute-speech"

# Error kinds returned in `error.kind` when no provider succeeds.
KIND_OK = "ok"
KIND_TRANSIENT = "transient"
KIND_QUOTA = "quota"
KIND_BAD_AUDIO = "bad_audio"
KIND_PROVIDER_UNAVAILABLE = "provider_unavailable"
KIND_NO_CREDENTIAL = "no_credential"
KIND_INVALID_MIME = "invalid_mime"
KIND_EMPTY_AUDIO = "empty_audio"
KIND_TOO_LARGE = "too_large"


@dataclass(frozen=True)
class VoiceTranscriptionResult:
    """Structured result for a single transcribe_voice() call.

    The returned dict shape is exactly this dataclass's asdict(); we keep
    the dataclass so tests can introspect fields without string keys.
    """

    transcript: str
    engine_used: str
    latency_ms: int
    compliance_level: str  # 'ok' | 'warn' | 'block' | 'error' | 'skipped'
    compliance_flags: list[str]
    error: Optional[dict[str, str]] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "transcript": self.transcript,
            "engine_used": self.engine_used,
            "latency_ms": self.latency_ms,
            "compliance_status": self.compliance_level,
            "compliance_flags": list(self.compliance_flags),
            "error": dict(self.error) if self.error else None,
        }


def _validate_inputs(audio_bytes: bytes, mime_type: str) -> Optional[dict[str, str]]:
    """Return a typed error envelope if inputs are unusable, else None."""
    if not isinstance(audio_bytes, (bytes, bytearray)):
        return {"kind": KIND_BAD_AUDIO, "message": "audio_bytes must be bytes"}
    if not audio_bytes:
        return {"kind": KIND_EMPTY_AUDIO, "message": "audio_bytes is empty"}
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return {
            "kind": KIND_TOO_LARGE,
            "message": f"audio_bytes exceeds {MAX_AUDIO_BYTES} bytes",
        }
    if not mime_type or mime_type not in ACCEPTED_MIME_TYPES:
        return {
            "kind": KIND_INVALID_MIME,
            "message": f"mime_type {mime_type!r} is not in the accepted set",
        }
    return None


def _read_openai_key() -> Optional[str]:
    """Read OPENAI_API_KEY from env. Mask every log reference."""
    return os.environ.get("OPENAI_API_KEY") or None


def _read_gigachat_credentials() -> Optional[str]:
    """Read GigaChat SaluteSpeech credentials from env or settings.json.

    Returns the credentials token (or None when missing). Pattern ibl-e342914ba22d
    applies: the value is NEVER echoed back, NEVER logged.
    """
    # 1. env (GIGACHAT_CREDENTIALS — base64 client_id:secret).
    for key in ("GIGACHAT_CREDENTIALS", "GIGACHAT_AUTH_KEY"):
        val = os.environ.get(key)
        if val:
            return val.strip() or None
    # 2. settings.json — defensive read; tolerate absent/malformed file.
    try:
        from pathlib import Path
        settings_path = Path(
            os.environ.get(
                "OUROBOROS_SETTINGS_PATH",
                "/Users/dimabragin/Desktop/marketing-radar/data/settings.json",
            )
        )
        if settings_path.exists():
            import json as _json
            data = _json.loads(settings_path.read_text(encoding="utf-8") or "{}")
            if isinstance(data, dict):
                for key in ("GIGACHAT_CREDENTIALS", "GIGACHAT_AUTH_KEY"):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
    except Exception as exc:  # noqa: BLE001
        LOG.debug("gigachat credentials read failed: %s", type(exc).__name__)
    return None


def _default_openai_call(
    *,
    model: str,
    audio_bytes: bytes,
    mime_type: str,
    language: Optional[str],
    timeout_sec: float,
) -> dict[str, str]:
    """Make the actual OpenAI multipart POST. NEVER injected into logs.

    Imports requests inside the function so unit tests can monkeypatch
    `requests.post` without needing the library at import time.
    """
    import requests  # local import for testability

    api_key = _read_openai_key()
    if not api_key:
        return {"ok": "0", "kind": KIND_NO_CREDENTIAL, "message": "OPENAI_API_KEY is not set"}

    url = "https://api.openai.com/v1/audio/transcriptions"
    files = {
        "file": (_make_filename(mime_type), bytes(audio_bytes), mime_type),
    }
    data: dict[str, str] = {
        "model": model,
        "response_format": "json",
    }
    if language:
        data["language"] = language
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        resp = requests.post(
            url,
            headers=headers,
            files=files,
            data=data,
            timeout=timeout_sec,
        )
    except requests.RequestException as exc:
        return {
            "ok": "0",
            "kind": KIND_TRANSIENT,
            "message": f"{type(exc).__name__}",
        }
    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            return {"ok": "0", "kind": KIND_TRANSIENT, "message": "non-json 200"}
        transcript = (payload or {}).get("text", "")
        if not transcript:
            return {"ok": "0", "kind": KIND_TRANSIENT, "message": "empty transcript"}
        return {"ok": "1", "transcript": transcript}
    if resp.status_code in (401, 403):
        return {"ok": "0", "kind": KIND_NO_CREDENTIAL, "message": f"http {resp.status_code}"}
    if resp.status_code == 429:
        return {"ok": "0", "kind": KIND_QUOTA, "message": "rate limited"}
    if 500 <= resp.status_code <= 599:
        return {"ok": "0", "kind": KIND_TRANSIENT, "message": f"http {resp.status_code}"}
    return {"ok": "0", "kind": KIND_BAD_AUDIO, "message": f"http {resp.status_code}"}


# Providers recognized in `transcription_provider` for /report + voice columns.
PROVIDER_TEXT = "text"
PROVIDER_UNAVAILABLE = "unavailable"


def _default_gigachat_call(
    *,
    audio_bytes: bytes,
    mime_type: str,
    language: Optional[str],
    timeout_sec: float,
    credentials: Optional[str] = None,
) -> dict[str, str]:
    """GigaChat SaluteSpeech STT fallback.

    Strategy:
      1. Resolve credentials (env or settings.json, masked).
      2. Best-effort POST to SaluteSpeech REST API.
      3. On missing creds → return KIND_NO_CREDENTIAL.
      4. On network / HTTP errors → return KIND_TRANSIENT (or KIND_QUOTA on 429).
      5. On 4xx payloads (e.g. 413 OversizedAudio) → return KIND_BAD_AUDIO.

    SaluteSpeech is the only well-known Russian STT that ships with `gigachat`
    credentials owners already keep in settings.json. We DO NOT import the
    heavy `gigachat` library (which has OAuth refresh + model routing we don't
    need for plain STT); the REST call below is the documented minimum and is
    encapsulated so a future `gigachat-sdk` swap stays inside this function.

    Pattern ibl-e342914ba22d: credentials are NEVER logged.
    """
    if not credentials:
        return {
            "ok": "0",
            "kind": KIND_NO_CREDENTIAL,
            "message": "GIGACHAT_CREDENTIALS is not set",
        }
    if not audio_bytes:
        return {"ok": "0", "kind": KIND_EMPTY_AUDIO, "message": "empty"}
    if len(audio_bytes) > MAX_AUDIO_BYTES:
        return {"ok": "0", "kind": KIND_TOO_LARGE, "message": "too_large"}

    try:
        import requests  # local import for testability
    except ImportError:
        return {
            "ok": "0",
            "kind": KIND_TRANSIENT,
            "message": "requests not available",
        }

    # SaluteSpeech REST STT endpoint (the canonical Russian STT paired with
    # gigachat credentials). The endpoint accepts raw OGG/Opus bytes via
    # multipart/form-data; we tag the language in a query string.
    url = "https://smartspeech.sber.ru/rest/v1/speech:recognize"
    params = {
        "format": "opus",
        "model": "general",
        "sampleRate": "48000",
    }
    if language:
        params["language"] = language
    headers = {"Authorization": f"Basic {credentials}"}
    try:
        resp = requests.post(
            url,
            params=params,
            headers=headers,
            data=bytes(audio_bytes),
            timeout=timeout_sec,
        )
    except requests.RequestException as exc:
        return {
            "ok": "0",
            "kind": KIND_TRANSIENT,
            "message": f"{type(exc).__name__}",
        }
    if resp.status_code == 200:
        try:
            payload = resp.json()
        except ValueError:
            # Some SaluteSpeech responses are plain text when format=plain.
            text = (resp.text or "").strip()
            if text:
                return {"ok": "1", "transcript": text}
            return {"ok": "0", "kind": KIND_TRANSIENT, "message": "non-json 200"}
        # SaluteSpeech returns {"result": [..., {"text": "..."}, ...]} for
        # the recognize endpoint; tolerate the bare "text" key too.
        transcript = ""
        if isinstance(payload, dict):
            if isinstance(payload.get("result"), list):
                transcript = " ".join(
                    str(chunk.get("text", ""))
                    for chunk in payload["result"]
                    if isinstance(chunk, dict)
                ).strip()
            elif isinstance(payload.get("text"), str):
                transcript = payload["text"].strip()
        if not transcript:
            return {
                "ok": "0",
                "kind": KIND_TRANSIENT,
                "message": "empty transcript",
            }
        return {"ok": "1", "transcript": transcript}
    if resp.status_code in (401, 403):
        return {"ok": "0", "kind": KIND_NO_CREDENTIAL, "message": f"http {resp.status_code}"}
    if resp.status_code == 413:
        return {"ok": "0", "kind": KIND_BAD_AUDIO, "message": "oversized"}
    if resp.status_code == 429:
        return {"ok": "0", "kind": KIND_QUOTA, "message": "rate limited"}
    if 500 <= resp.status_code <= 599:
        return {"ok": "0", "kind": KIND_TRANSIENT, "message": f"http {resp.status_code}"}
    return {"ok": "0", "kind": KIND_BAD_AUDIO, "message": f"http {resp.status_code}"}


def _make_filename(mime_type: str) -> str:
    """Map mime_type to a sensible extension for the OpenAI multipart file part."""
    return {
        "audio/ogg": "voice.ogg",
        "audio/opus": "voice.opus",
        "audio/mp4": "voice.mp4",
        "audio/mpeg": "voice.mp3",
        "audio/mp3": "voice.mp3",
        "audio/wav": "voice.wav",
        "audio/x-wav": "voice.wav",
        "audio/webm": "voice.webm",
        "audio/flac": "voice.flac",
        "audio/m4a": "voice.m4a",
    }.get(mime_type, "voice.bin")


def _flag_summary(compliance: dict[str, Any]) -> tuple[str, list[str]]:
    """Reduce compliance_check.check_text() result to (level, flag_ids).

    check_text returns:
        {level, flags: [{id, category, level, ...}, ...], suggestions, ...}

    We keep only the flag ids — the full flag rows belong in audit_log.
    """
    level = str(compliance.get("level", "error"))
    flag_rows = compliance.get("flags") or []
    flag_ids = [str(row.get("id")) for row in flag_rows if isinstance(row, dict) and row.get("id")]
    return level, flag_ids


def transcribe_voice(
    audio_bytes: bytes,
    *,
    mime_type: str = "audio/ogg",
    language: str = "ru",
    business_id: str = "default",
    timeout_sec: float = 60.0,
    openai_call: Optional[Callable[..., dict[str, str]]] = None,
    gigachat_call: Optional[Callable[..., dict[str, str]]] = None,
    compliance_check: Optional[Callable[..., dict[str, Any]]] = None,
    gigachat_credentials: Optional[str] = None,
) -> dict[str, Any]:
    """Transcribe a voice message with structured error envelope.

    Parameters
    ----------
    audio_bytes : raw audio (typically .ogg Opus from Telegram)
    mime_type   : one of ACCEPTED_MIME_TYPES
    language    : BCP-47 hint (default 'ru' — Russian primary audience)
    business_id : radar business domain tag (informational; threaded into
                  audit_log via the caller; NOT used to change compliance)
    timeout_sec : per-provider HTTP timeout (clamped to >=1.0, <=600.0)
    openai_call : testable injection seam (model, audio_bytes, mime_type,
                  language, timeout_sec) -> {"ok": "1"|"0", "transcript"|...}
    gigachat_call : testable injection seam for the SaluteSpeech GigaChat
                  fallback (audio_bytes, mime_type, language, timeout_sec,
                  credentials) -> {"ok": "1"|"0", ...}
    compliance_check : testable injection seam (text) -> compliance dict
    gigachat_credentials : optional override for GIGACHAT_CREDENTIALS
                  (test-only seam — production callers pass None and let the
                  module resolve env / settings.json).

    Returns
    -------
    dict with keys: transcript, engine_used, latency_ms, compliance_status,
                     compliance_flags, error.
    On failure `transcript` is empty, `engine_used` is "" and `error.kind`
    is one of KIND_*.
    """
    # Input gate (cheap, runs first).
    err = _validate_inputs(audio_bytes, mime_type)
    if err is not None:
        return VoiceTranscriptionResult(
            transcript="",
            engine_used="",
            latency_ms=0,
            compliance_level="error",
            compliance_flags=[],
            error=err,
        ).as_dict()

    bounded_timeout = max(1.0, min(float(timeout_sec), 600.0))
    actual_openai_call = openai_call or (
        lambda **kw: _default_openai_call(**kw)
    )

    chain = [
        (PRIMARY_MODEL, ENGINE_OPENAI_PRIMARY),
        (SECONDARY_MODEL, ENGINE_OPENAI_SECONDARY),
        (ENGINE_GIGACHAT_STT, ENGINE_GIGACHAT_STT),
    ]
    last_error: dict[str, str] = {
        "kind": KIND_PROVIDER_UNAVAILABLE,
        "message": "no provider attempted",
    }
    started = time.monotonic()
    gigachat_credentials = gigachat_credentials or _read_gigachat_credentials()

    for model, engine_label in chain:
        if engine_label == ENGINE_GIGACHAT_STT:
            # GigaChat step: local credential resolution keeps the chain
            # honest. We always pass the resolved credentials through
            # `gigachat_call` so the chain-level call stays uniform.
            result = (
                gigachat_call(
                    audio_bytes=audio_bytes,
                    mime_type=mime_type,
                    language=language,
                    timeout_sec=bounded_timeout,
                    credentials=gigachat_credentials,
                )
                if gigachat_call is not None
                else _default_gigachat_call(
                    audio_bytes=audio_bytes,
                    mime_type=mime_type,
                    language=language,
                    timeout_sec=bounded_timeout,
                    credentials=gigachat_credentials,
                )
            )
        else:
            result = actual_openai_call(
                model=model,
                audio_bytes=audio_bytes,
                mime_type=mime_type,
                language=language,
                timeout_sec=bounded_timeout,
            )
        ok = result.get("ok") == "1"
        if ok:
            transcript = str(result.get("transcript", "")).strip()
            latency_ms = int((time.monotonic() - started) * 1000)
            if not transcript:
                last_error = {
                    "kind": KIND_TRANSIENT,
                    "message": f"{engine_label}: empty transcript",
                }
                continue  # try the next engine rather than fail
            compliance = _run_compliance(
                transcript,
                check_fn=compliance_check,
            )
            level, flags = _flag_summary(compliance)
            LOG.info(
                "voice_transcription ok engine=%s len=%d latency_ms=%d compliance=%s",
                engine_label,
                len(transcript),
                latency_ms,
                level,
            )
            return VoiceTranscriptionResult(
                transcript=transcript,
                engine_used=engine_label,
                latency_ms=latency_ms,
                compliance_level=level,
                compliance_flags=flags,
            ).as_dict()
        # Provider failed — record and try the next one.
        last_error = {
            "kind": str(result.get("kind", KIND_TRANSIENT)),
            "message": str(result.get("message", "unknown")),
        }
        # Sprint 42: do NOT fail-fast on NO_CREDENTIAL or QUOTA — fall through
        # so GigaChat SaluteSpeech can pick up when OpenAI is unavailable.
        # Bad_audio and invalid_mime still fail-fast (every provider would
        # refuse the same payload).
        if last_error["kind"] in (
            KIND_BAD_AUDIO,
            KIND_INVALID_MIME,
        ):
            break

    latency_ms = int((time.monotonic() - started) * 1000)
    LOG.warning(
        "voice_transcription failed kind=%s message=%s",
        last_error["kind"],
        last_error["message"],
    )
    return VoiceTranscriptionResult(
        transcript="",
        engine_used="",
        latency_ms=latency_ms,
        compliance_level="error",
        compliance_flags=[],
        error=last_error,
    ).as_dict()


def _run_compliance(
    transcript: str,
    *,
    check_fn: Optional[Callable[..., dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Run compliance_check on the transcript. Pure (no I/O)."""
    if check_fn is None:
        from app.services.compliance_check import check_text as _check_text

        check_fn = _check_text
    try:
        return check_fn(transcript)
    except Exception as exc:  # noqa: BLE001 — compliance failure is non-fatal
        LOG.warning("compliance_check failed: %s", type(exc).__name__)
        return {
            "level": "skipped",
            "flags": [],
            "error": type(exc).__name__,
        }


def persist_transcription(
    *,
    db_path: str,
    telegram_id: int,
    chat_id: int,
    message_id: Optional[int],
    update_id: Optional[int],
    voice_file_id: str,
    voice_duration: Optional[int],
    voice_mime: str,
    language: Optional[str],
    result: dict[str, Any],
) -> dict[str, Any]:
    """Insert a voice_transcriptions row. Idempotent on (telegram_id, message_id).

    Returns the persisted row as a dict; existing rows return the previous
    one with `created=False`.
    """
    import sqlite3

    conn = sqlite3.connect(db_path)
    try:
        existing = conn.execute(
            """SELECT * FROM voice_transcriptions
                WHERE telegram_id = ? AND message_id IS ?
                  AND message_id IS NOT NULL""",
            (int(telegram_id), int(message_id) if message_id is not None else None),
        ).fetchone() if message_id is not None else None
        if existing is not None:
            cols = [d[0] for d in conn.execute("SELECT * FROM voice_transcriptions LIMIT 0").description]
            return {"created": False, "row": dict(zip(cols, existing))}

        cur = conn.execute(
            """INSERT INTO voice_transcriptions
               (telegram_id, chat_id, message_id, update_id, voice_file_id,
                voice_duration, voice_mime, language, transcript, engine_used,
                latency_ms, compliance_level, compliance_flags_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                int(telegram_id),
                int(chat_id),
                int(message_id) if message_id is not None else None,
                int(update_id) if update_id is not None else None,
                voice_file_id,
                int(voice_duration) if voice_duration is not None else None,
                voice_mime,
                language,
                str(result.get("transcript", "")),
                str(result.get("engine_used", "")),
                int(result.get("latency_ms", 0)),
                str(result.get("compliance_status", "error")),
                json.dumps(result.get("compliance_flags", []), ensure_ascii=False),
            ),
        )
        conn.commit()
        row_id = int(cur.lastrowid)
        cols = [d[0] for d in conn.execute("SELECT * FROM voice_transcriptions LIMIT 0").description]
        row = conn.execute(
            "SELECT * FROM voice_transcriptions WHERE id=?", (row_id,)
        ).fetchone()
        return {"created": True, "row": dict(zip(cols, row)) if row else None}
    finally:
        conn.close()


def record_audit_log_entry(
    *,
    db_path: str,
    actor_telegram_id: int,
    actor_role: str,
    action: str,
    payload: dict[str, Any],
) -> Optional[int]:
    """Insert into audit_log. Token-safety: never log the payload dict directly.

    The Marketing Radar audit_log schema carries `details` (TEXT) and
    `entity_id` (INTEGER). We pass entity_id via payload['message_id'] so the
    audit row is keyed to the original Telegram message.
    """
    import sqlite3

    safe_payload = dict(payload)
    safe_payload.pop("api_key", None)
    safe_payload.pop("authorization", None)
    message_id = safe_payload.get("message_id")
    try:
        entity_id = int(message_id) if message_id is not None else None
    except (TypeError, ValueError):
        entity_id = None
    safe_payload.pop("message_id", None)
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            """INSERT INTO audit_log
               (user_id, action, entity_type, entity_id, details, created_at)
               VALUES (?, ?, ?, ?, ?, datetime('now'))""",
            (
                int(actor_telegram_id),
                action,
                "voice_transcription",
                entity_id,
                json.dumps(safe_payload, ensure_ascii=False),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    except sqlite3.OperationalError as exc:
        # Tolerate a missing audit_log table — audit is observational, not
        # the system-of-record. Crash-free production behavior matters more
        # than guaranteed audit rows when the schema is incomplete (test
        # fixtures, fresh migrations, env-specific rebuilds).
        if "no such table: audit_log" in str(exc):
            import logging
            logging.getLogger(__name__).debug(
                "audit_log table missing; skipping voice_transcription audit entry"
            )
            return None
        raise
    finally:
        conn.close()


# Whitelist of public names — anything else is module-private.
__all__ = [
    "ACCEPTED_MIME_TYPES",
    "ENGINE_GIGACHAT_STT",
    "ENGINE_OPENAI_PRIMARY",
    "ENGINE_OPENAI_SECONDARY",
    "KIND_BAD_AUDIO",
    "KIND_EMPTY_AUDIO",
    "KIND_INVALID_MIME",
    "KIND_NO_CREDENTIAL",
    "KIND_OK",
    "KIND_PROVIDER_UNAVAILABLE",
    "KIND_QUOTA",
    "KIND_TOO_LARGE",
    "KIND_TRANSIENT",
    "MAX_AUDIO_BYTES",
    "PRIMARY_MODEL",
    "SECONDARY_MODEL",
    "VoiceTranscriptionResult",
    "persist_transcription",
    "record_audit_log_entry",
    "transcribe_voice",
]
