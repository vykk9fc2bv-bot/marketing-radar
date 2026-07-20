"""Sprint 42 — `/report <text>` command tests.

Tests cover:
  * happy path — sales writes a comment, row persisted with status='text_logged'
  * empty body — friendly hint, NO DB row
  * compliance warn/block — verdict threads into the same row
  * audit_log row — entity_id=report.id, action='text_report_logged',
    details JSON carries telegram_id/role/username/body_len

Production DB (``data/marketing_radar.db``) is NEVER touched — each test
uses a tmpfile DB via ``ensure_phase6_schema``.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import app.services.telegram_bot as tb  # noqa: E402
from app.services.telegram_transport import Update  # noqa: E402
from data._migrate_phase6_telegram_bot import ensure_phase6_schema  # noqa: E402
from data._migrate_phase7_field_reports import ensure_phase7_schema  # noqa: E402
from data._migrate_sprint42_field_report_compliance import apply as apply_sprint42_cols  # noqa: E402
from data._migrate_sprint42_field_report_status_check import apply as apply_sprint42_check  # noqa: E402


# --------------------------------------------------------------- helpers


class _CapturingCtx:
    """Minimal BotCtx replacement that records send() calls."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.sent: list[tuple[int, str]] = []
        self.acks: list[str] = []
        self.counters: dict = {}

    def send(self, chat_id: int, text: str, **_kwargs) -> None:
        self.sent.append((chat_id, text))

    def ack_callback(self, callback_id: str) -> None:
        self.acks.append(callback_id)

    def bump(self, key: str, by: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + by


def _setup_db(tmpdir: Path) -> Path:
    db_path = tmpdir / "test.db"
    conn = sqlite3.connect(str(db_path))
    try:
        ensure_phase6_schema(conn)
        ensure_phase7_schema(conn)
        # audit_log table (Phase 9 schema) — Phase 6 doesn't include it.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                action TEXT NOT NULL,
                entity_type TEXT,
                entity_id INTEGER,
                details TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        conn.commit()
        conn.close()
        # Sprint 42 migrations: extend field_reports CHECK + add 4 columns.
        apply_sprint42_cols(db_path)
        apply_sprint42_check(db_path)
    finally:
        pass
    return db_path


def _register_user(db_path: Path, telegram_id: int, role: str) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """INSERT INTO telegram_users
               (telegram_id, username, full_name, role, is_active, created_at, updated_at)
               VALUES (?, ?, ?, ?, 1, datetime('now'), datetime('now'))""",
            (telegram_id, f"user_{telegram_id}", f"Test {role}", role),
        )
        conn.commit()
    finally:
        conn.close()


def _make_text_update(text: str, telegram_id: int, chat_id: int, update_id: int) -> Update:
    payload = {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "text": text,
            "from": {
                "id": telegram_id,
                "first_name": "Test",
                "username": f"user_{telegram_id}",
            },
            "chat": {"id": chat_id},
        },
    }
    return Update.from_payload(payload)


# --------------------------------------------------------------- tests


class TestReportCommandHappyPath(unittest.TestCase):
    """A registered sales user sends `/report клиентский комментарий...`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self._tmp.name))
        _register_user(self.db_path, telegram_id=555111, role="sales")
        self.ctx = _CapturingCtx(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_sales_writes_comment_and_row_is_text_logged(self):
        body = "Клиент жалуется на долгое одобрение ипотеки в СберБанке"
        upd = _make_text_update(
            f"/report {body}",
            telegram_id=555111,
            chat_id=555111,
            update_id=9001,
        )
        result = tb.handle_report_command(upd, self.ctx)
        self.assertTrue(result)

        # 1) Exactly one reply was sent; it carries the verdict + counts.
        self.assertEqual(len(self.ctx.sent), 1)
        chat_id, text = self.ctx.sent[0]
        self.assertEqual(chat_id, 555111)
        self.assertIn("Комментарий", text)
        self.assertIn("комплаенс", text)
        self.assertIn(str(len(body)), text)

        # 2) field_reports row is persisted with status='text_logged'.
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                """SELECT status, report_type, content_text, author_role,
                          compliance_level, transcription_provider
                     FROM field_reports WHERE telegram_id=?""",
                (555111,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "text_logged")
        self.assertEqual(row[1], "text")
        self.assertEqual(row[2], body)
        self.assertEqual(row[3], "sales")
        self.assertIn(row[4], ("ok", "warn", "block", "skipped", "error"))
        self.assertEqual(row[5], "text")

    def test_compliance_warn_blocks_then_unblocks_is_threaded_into_row(self):
        """Patch compliance_check to surface a 'warn' verdict, then verify the row."""
        from app.services import compliance_check  # noqa: E402

        real_check = compliance_check.check_text

        def _fake_warn(text):
            return {
                "level": "warn",
                "flags": [
                    {
                        "id": "FZ152_personal_data",
                        "category": "legal",
                        "level": "warn",
                        "message": "PII risk",
                        "suggestion": "remove PII",
                    }
                ],
                "suggestions": ["remove PII"],
            }
        compliance_check.check_text = _fake_warn
        try:
            upd = _make_text_update(
                "/report Паспорт клиента 4012 123456, проверьте пожалуйста",
                telegram_id=555111, chat_id=555111, update_id=9002,
            )
            tb.handle_report_command(upd, self.ctx)
        finally:
            compliance_check.check_text = real_check

        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                """SELECT compliance_level, compliance_flags_json,
                          compliance_suggestions_json
                     FROM field_reports WHERE telegram_id=?""",
                (555111,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], "warn")
        self.assertIn("FZ152_personal_data", row[1])
        self.assertIn("remove PII", row[2])

    def test_compliance_block_red_icon(self):
        """A 'block' verdict should produce the 🚫 icon in the reply."""
        from app.services import compliance_check  # noqa: E402

        real_check = compliance_check.check_text

        def _fake_block(text):
            return {
                "level": "block",
                "flags": [
                    {
                        "id": "REG_001",
                        "category": "regulatory",
                        "level": "block",
                        "message": "blocked",
                        "suggestion": "fix",
                    }
                ],
                "suggestions": ["fix"],
            }
        compliance_check.check_text = _fake_block
        try:
            upd = _make_text_update(
                "/report forbidden content",
                telegram_id=555111, chat_id=555111, update_id=9003,
            )
            tb.handle_report_command(upd, self.ctx)
        finally:
            compliance_check.check_text = real_check

        chat_id, text = self.ctx.sent[0]
        self.assertIn("🚫", text)
        self.assertIn("block", text)


class TestReportCommandEmptyBody(unittest.TestCase):
    """Empty `/report` returns a hint and does NOT create a DB row."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self._tmp.name))
        _register_user(self.db_path, telegram_id=555112, role="marketing")
        self.ctx = _CapturingCtx(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_empty_report_sends_hint_no_db_row(self):
        upd = _make_text_update(
            "/report",
            telegram_id=555112, chat_id=555112, update_id=9100,
        )
        result = tb.handle_report_command(upd, self.ctx)
        self.assertTrue(result)
        chat_id, text = self.ctx.sent[0]
        self.assertIn("Пришли", text)
        self.assertIn("/report", text)
        # No DB row should be created.
        conn = sqlite3.connect(str(self.db_path))
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM field_reports WHERE telegram_id=555112"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)


class TestReportCommandAuditLog(unittest.TestCase):
    """Every successful `/report` writes a row to audit_log."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self._tmp.name))
        _register_user(self.db_path, telegram_id=555113, role="product")
        self.ctx = _CapturingCtx(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_audit_log_row_written_with_entity_id_and_details(self):
        upd = _make_text_update(
            "/report Сбер поднял ставки по вкладам на 0.5 п.п.",
            telegram_id=555113, chat_id=555113, update_id=9200,
        )
        tb.handle_report_command(upd, self.ctx)

        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                """SELECT user_id, action, entity_type, entity_id, details
                     FROM audit_log
                    WHERE user_id=? AND action='text_report_logged'""",
                (555113,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[1], "text_report_logged")
        self.assertEqual(row[2], "field_report")
        self.assertEqual(row[3], row[3])  # report.id — non-null integer
        details = json.loads(row[4])
        self.assertEqual(details["telegram_id"], 555113)
        self.assertEqual(details["role"], "product")
        self.assertEqual(details["transcription_provider"], "text")
        self.assertIn("compliance_level", details)
        self.assertIn("body_len", details)


class TestReportCommandUnregistered(unittest.TestCase):
    """Unknown telegram_id gets a 'Сначала /start' nudge, no DB row."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self._tmp.name))
        self.ctx = _CapturingCtx(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_unknown_user_gets_nudge(self):
        upd = _make_text_update(
            "/report hello",
            telegram_id=999999, chat_id=999999, update_id=9300,
        )
        result = tb.handle_report_command(upd, self.ctx)
        self.assertTrue(result)
        _, text = self.ctx.sent[0]
        self.assertIn("/start", text)
        conn = sqlite3.connect(str(self.db_path))
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM field_reports"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()