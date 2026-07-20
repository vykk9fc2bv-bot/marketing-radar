"""Domain service for Marketing Radar Telegram field reports.

This module owns persistence and query rules for Phase 2.  Telegram handlers
remain a thin interface: they authenticate with telegram_auth, call this
service, and render the returned facts.  No report automatically changes the
product catalogue; every text report ends in pending_review after the user
chooses a category.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Optional

from app.config import DATABASE_PATH
from app.services.telegram_auth import User
from app.services.telegram_transport import Update

DB_PATH = DATABASE_PATH

CATEGORIES = (
    "competitor_signal",
    "rate_change",
    "promotion",
    "script_issue",
)
CATEGORY_LABELS = {
    "competitor_signal": "конкурентный сигнал",
    "rate_change": "изменение ставки",
    "promotion": "промо",
    "script_issue": "проблема со скриптом",
}
# Sprint 42: 'text_logged' is the terminal status for `/report <text>`
# submissions — they do NOT go through the awaiting_category flow because
# they are direct, free-form comments from field employees.
REPORT_STATUSES = (
    "awaiting_category",
    "pending_review",
    "voice_logged",
    "text_logged",
)
# Allowed transcription_provider values (Sprint 42) — informational only.
# The schema does not enforce a CHECK so future engines can be added without
# a migration; this tuple is used by /report and voice handlers to write
# canonical tokens.
TRANSCRIPTION_PROVIDERS = (
    "text",
    "openai:gpt-4o-transcribe",
    "openai:whisper-1",
    "gigachat:salute-speech",
    "unavailable",
)


class FieldReportError(Exception):
    """Base class for report-domain validation errors."""


class ReportNotFoundError(FieldReportError):
    """The requested report does not exist."""


class ReportAccessError(FieldReportError):
    """The callback sender does not own the report."""


class InvalidCategoryError(FieldReportError):
    """The category is outside the fixed Phase 2 contract."""


def _conn(db_path: Optional[Path] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _row_dict(row: Optional[sqlite3.Row]) -> Optional[dict]:
    return dict(row) if row is not None else None


def _require_user(user: User) -> None:
    if user is None or not user.is_active:
        raise ReportAccessError("active Telegram role required")


def _sender_fields(user: User) -> tuple:
    return (
        user.username,
        user.full_name,
        user.role,
    )


def _find_report(conn: sqlite3.Connection, report_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM field_reports WHERE id = ?", (int(report_id),)
    ).fetchone()


def _find_existing(
    conn: sqlite3.Connection,
    update: Update,
    telegram_id: int,
) -> Optional[sqlite3.Row]:
    if update.message_id is not None:
        row = conn.execute(
            """SELECT * FROM field_reports
               WHERE telegram_id = ? AND chat_id = ? AND message_id = ?""",
            (int(telegram_id), int(update.chat_id), int(update.message_id)),
        ).fetchone()
        if row is not None:
            return row
    return conn.execute(
        "SELECT * FROM field_reports WHERE source_update_id = ?",
        (int(update.update_id),),
    ).fetchone()


def create_text_report(
    update: Update,
    user: User,
    *,
    db_path: Optional[Path] = None,
) -> tuple[dict, bool]:
    """Create or return an awaiting-category text report.

    The originating message identity is the domain idempotency anchor.  A
    callback update never calls this function, so it cannot create a second
    report for category selection.
    """
    _require_user(user)
    text = (update.text or "").strip()
    if not text:
        raise FieldReportError("text report cannot be empty")
    if update.chat_id is None:
        raise FieldReportError("chat_id is required")

    conn = _conn(db_path)
    try:
        existing = _find_existing(conn, update, user.telegram_id)
        if existing is not None:
            return dict(existing), False
        username, full_name, role = _sender_fields(user)
        cur = conn.execute(
            """INSERT OR IGNORE INTO field_reports
               (source_update_id, telegram_id, chat_id, message_id,
                report_type, status, content_text,
                author_username, author_name, author_role)
               VALUES (?, ?, ?, ?, 'text', 'awaiting_category', ?, ?, ?, ?)""",
            (
                int(update.update_id),
                int(user.telegram_id),
                int(update.chat_id),
                update.message_id,
                text,
                username,
                full_name,
                role,
            ),
        )
        conn.commit()
        row = _find_existing(conn, update, user.telegram_id)
        if row is None:
            raise FieldReportError("text report was not persisted")
        return dict(row), cur.rowcount == 1
    finally:
        conn.close()


def create_voice_report(
    update: Update,
    user: User,
    *,
    db_path: Optional[Path] = None,
) -> tuple[dict, bool]:
    _require_user(user)
    if update.chat_id is None or not update.voice_file_id:
        raise FieldReportError("voice file_id and chat_id are required")
    conn = _conn(db_path)
    try:
        existing = _find_existing(conn, update, user.telegram_id)
        if existing is not None:
            return dict(existing), False
        username, full_name, role = _sender_fields(user)
        cur = conn.execute(
            """INSERT OR IGNORE INTO field_reports
               (source_update_id, telegram_id, chat_id, message_id,
                report_type, status, voice_file_id, voice_duration,
                author_username, author_name, author_role)
               VALUES (?, ?, ?, ?, 'voice', 'voice_logged', ?, ?, ?, ?, ?)""",
            (
                int(update.update_id),
                int(user.telegram_id),
                int(update.chat_id),
                update.message_id,
                update.voice_file_id,
                update.voice_duration,
                username,
                full_name,
                role,
            ),
        )
        conn.commit()
        row = _find_existing(conn, update, user.telegram_id)
        if row is None:
            raise FieldReportError("voice report was not persisted")
        return dict(row), cur.rowcount == 1
    finally:
        conn.close()


def create_text_logged_report(
    update: Update,
    user: User,
    body: str,
    *,
    compliance: Optional[dict] = None,
    transcription_provider: str = "text",
    db_path: Optional[Path] = None,
) -> tuple[dict, bool]:
    """Sprint 42 — Persist a `/report <text>` submission in a single terminal step.

    Unlike `create_text_report` (which keeps the row at status='awaiting_category'
    and waits for the user to pick a category callback), this function writes
    the row directly with status='text_logged' and stamps the compliance
    verdict onto the same row so the audit trail is complete in one DB
    write-cycle.

    The originating Telegram message identity is the idempotency anchor.
    """
    _require_user(user)
    text = (body or "").strip()
    if not text:
        raise FieldReportError("text report cannot be empty")
    if update.chat_id is None:
        raise FieldReportError("chat_id is required")
    if transcription_provider not in TRANSCRIPTION_PROVIDERS:
        transcription_provider = "text"

    # Compliance verdict is optional but strongly recommended. When absent
    # we mark the row 'skipped' so downstream audit can distinguish "not
    # checked" from "checked and clean".
    compliance_level = None
    compliance_flags_json = None
    compliance_suggestions_json = None
    if isinstance(compliance, dict):
        level_value = str(compliance.get("level") or "skipped").strip().lower()
        if level_value not in ("ok", "warn", "block", "error", "skipped"):
            level_value = "skipped"
        compliance_level = level_value
        flag_rows = compliance.get("flags") or []
        flag_ids = [
            str(row.get("id"))
            for row in flag_rows
            if isinstance(row, dict) and row.get("id")
        ]
        compliance_flags_json = json.dumps(flag_ids, ensure_ascii=False)
        suggestions_raw = compliance.get("suggestions") or []
        if isinstance(suggestions_raw, list):
            compliance_suggestions_json = json.dumps(
                [str(s) for s in suggestions_raw], ensure_ascii=False,
            )
    else:
        compliance_level = "skipped"

    conn = _conn(db_path)
    try:
        existing = _find_existing(conn, update, user.telegram_id)
        if existing is not None:
            return dict(existing), False
        username, full_name, role = _sender_fields(user)
        cur = conn.execute(
            """INSERT OR IGNORE INTO field_reports
               (source_update_id, telegram_id, chat_id, message_id,
                report_type, status, content_text,
                author_username, author_name, author_role,
                compliance_level, compliance_flags_json,
                compliance_suggestions_json, transcription_provider)
               VALUES (?, ?, ?, ?, 'text', 'text_logged', ?, ?, ?, ?,
                       ?, ?, ?, ?)""",
            (
                int(update.update_id),
                int(user.telegram_id),
                int(update.chat_id),
                update.message_id,
                text,
                username,
                full_name,
                role,
                compliance_level,
                compliance_flags_json,
                compliance_suggestions_json,
                transcription_provider,
            ),
        )
        conn.commit()
        row = _find_existing(conn, update, user.telegram_id)
        if row is None:
            raise FieldReportError("text_logged report was not persisted")
        return dict(row), cur.rowcount == 1
    finally:
        conn.close()


def categorize_report(
    report_id: int,
    telegram_id: int,
    category: str,
    *,
    db_path: Optional[Path] = None,
) -> dict:
    """Assign a category to the report owner’s pending text report."""
    if category not in CATEGORIES:
        raise InvalidCategoryError("unknown field-report category")
    conn = _conn(db_path)
    try:
        row = _find_report(conn, report_id)
        if row is None:
            raise ReportNotFoundError("field report not found")
        if int(row["telegram_id"]) != int(telegram_id):
            raise ReportAccessError("report belongs to another Telegram user")
        if row["report_type"] != "text":
            raise FieldReportError("voice reports do not have text categories")
        if row["status"] == "pending_review":
            if row["category"] == category:
                return dict(row)
            raise FieldReportError("field report category is already selected")
        if row["status"] != "awaiting_category":
            raise FieldReportError("field report is not awaiting a category")
        conn.execute(
            """UPDATE field_reports
                  SET category = ?, status = 'pending_review',
                      updated_at = datetime('now')
                WHERE id = ? AND telegram_id = ?
                  AND status = 'awaiting_category'""",
            (category, int(report_id), int(telegram_id)),
        )
        conn.commit()
        updated = _find_report(conn, report_id)
        if updated is None:
            raise FieldReportError("field report disappeared after update")
        return dict(updated)
    finally:
        conn.close()


def list_reports(
    *,
    status: Optional[str] = None,
    category: Optional[str] = None,
    telegram_id: Optional[int] = None,
    limit: int = 20,
    offset: int = 0,
    db_path: Optional[Path] = None,
) -> dict:
    """Return bounded report rows for the admin Telegram command."""
    if status is not None and status not in REPORT_STATUSES:
        raise FieldReportError("unknown field-report status")
    if category is not None and category not in CATEGORIES:
        raise InvalidCategoryError("unknown field-report category")
    bounded_limit = max(1, min(int(limit), 20))
    bounded_offset = max(0, int(offset))
    clauses = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if category is not None:
        clauses.append("category = ?")
        params.append(category)
    if telegram_id is not None:
        clauses.append("telegram_id = ?")
        params.append(int(telegram_id))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    conn = _conn(db_path)
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM field_reports" + where, params
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM field_reports" + where
            + " ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [bounded_limit, bounded_offset],
        ).fetchall()
        return {
            "total": int(total),
            "limit": bounded_limit,
            "offset": bounded_offset,
            "items": [dict(row) for row in rows],
        }
    finally:
        conn.close()


def summary_for_date(
    date: str,
    *,
    db_path: Optional[Path] = None,
) -> dict:
    """Return a read-only compact metric for the daily chain."""
    conn = _conn(db_path)
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM field_reports WHERE date(created_at) = ?",
            (date,),
        ).fetchone()[0]
        by_status = {
            row["status"]: int(row["count"])
            for row in conn.execute(
                """SELECT status, COUNT(*) AS count
                     FROM field_reports WHERE date(created_at) = ?
                    GROUP BY status""",
                (date,),
            ).fetchall()
        }
        by_category = {
            row["category"]: int(row["count"])
            for row in conn.execute(
                """SELECT category, COUNT(*) AS count
                     FROM field_reports
                    WHERE date(created_at) = ? AND category IS NOT NULL
                    GROUP BY category""",
                (date,),
            ).fetchall()
        }
        return {
            "date": date,
            "total": int(total),
            "by_status": by_status,
            "by_category": by_category,
        }
    finally:
        conn.close()
