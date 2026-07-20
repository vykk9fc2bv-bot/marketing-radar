#!/usr/bin/env python3
"""Sanitized verifier for one real Telegram voice round-trip.

This script never contacts Telegram and never reads a token.  It proves that an
actual incoming voice update already handled by the supervised poller reached the
four durable seams: update ledger, field report, transcription row, and audit.
Exit codes: 0=verified, 2=no real voice input yet, 3=incomplete/failed pipeline.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "marketing_radar.db"


def _voice_updates(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        """SELECT update_id, payload, processed_at, result, error
             FROM telegram_updates ORDER BY update_id DESC"""
    ).fetchall()
    found = []
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        message = payload.get("message") or payload.get("edited_message") or {}
        voice = message.get("voice") or message.get("audio")
        if not isinstance(voice, dict) or not voice.get("file_id"):
            continue
        found.append(
            {
                "update_id": int(row["update_id"]),
                "message_id": message.get("message_id"),
                "processed": bool(row["processed_at"]),
                "transport_result": row["result"] or "",
                "transport_error_present": bool(row["error"]),
            }
        )
    return found


def verify(db_path: Path = DB_PATH) -> tuple[int, dict]:
    if not db_path.exists():
        return 3, {"status": "blocked_with_evidence", "blocker": "database_missing"}
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        updates = _voice_updates(conn)
        if not updates:
            return 2, {
                "status": "blocked_with_evidence",
                "blocker": "no_incoming_telegram_voice_update",
                "next_action": "Configure an approved STT credential and send one short voice note to the bot.",
                "counts": {
                    "voice_updates": 0,
                    "voice_transcriptions": conn.execute(
                        "SELECT COUNT(*) FROM voice_transcriptions"
                    ).fetchone()[0],
                },
            }
        latest = updates[0]
        update_id = latest["update_id"]
        message_id = latest["message_id"]
        transcription = conn.execute(
            """SELECT id, transcript, engine_used, latency_ms,
                      compliance_level, created_at
                 FROM voice_transcriptions
                WHERE update_id = ? OR message_id IS ?
                ORDER BY id DESC LIMIT 1""",
            (update_id, message_id),
        ).fetchone()
        report = conn.execute(
            """SELECT id, status, report_type, transcription_provider, created_at
                 FROM field_reports
                WHERE source_update_id = ? OR message_id IS ?
                ORDER BY id DESC LIMIT 1""",
            (update_id, message_id),
        ).fetchone()
        audit = conn.execute(
            """SELECT id, action, created_at FROM audit_log
                WHERE entity_type = 'voice_transcription' AND entity_id IS ?
                ORDER BY id DESC LIMIT 1""",
            (message_id,),
        ).fetchone()

        transcript_len = len((transcription["transcript"] or "")) if transcription else 0
        checks = {
            "incoming_update_processed": latest["processed"] and not latest["transport_error_present"],
            "field_report_present": bool(report),
            "transcription_present": bool(transcription),
            "transcript_nonempty": transcript_len > 0,
            "engine_recorded": bool(transcription and transcription["engine_used"]),
            "audit_present": bool(audit),
            "audit_succeeded": bool(audit and audit["action"] == "voice_transcription_succeeded"),
        }
        solved = all(checks.values())
        payload = {
            "status": "solved" if solved else "best_effort",
            "update_id": update_id,
            "message_id": message_id,
            "checks": checks,
            "transcription": {
                "transcript_length": transcript_len,
                "engine": transcription["engine_used"] if transcription else "",
                "latency_ms": transcription["latency_ms"] if transcription else None,
                "compliance": transcription["compliance_level"] if transcription else "",
            },
            "field_report": {
                "status": report["status"] if report else "missing",
                "provider": report["transcription_provider"] if report else "",
            },
            "audit_action": audit["action"] if audit else "missing",
        }
        if not solved:
            payload["blocker"] = "voice_update_exists_but_pipeline_is_incomplete"
        return (0 if solved else 3), payload
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    code, payload = verify(args.db)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
