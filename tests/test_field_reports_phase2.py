"""Phase 2 text-only Telegram field-report tests."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import app.services.telegram_auth as ta  # noqa: E402
import app.services.telegram_bot as tb  # noqa: E402
import app.services.telegram_transport as tt  # noqa: E402
from data._migrate_phase6_telegram_bot import ensure_phase6_schema  # noqa: E402
from data._migrate_phase7_field_reports import ensure_phase7_schema  # noqa: E402


FAKE_TOKEN = "000000000:FAKE-PHASE2-TOKEN"


def _setup_db(tmpdir: Path) -> Path:
    db_path = tmpdir / "phase2.db"
    conn = sqlite3.connect(db_path)
    ensure_phase6_schema(conn)
    ensure_phase7_schema(conn)
    conn.commit()
    conn.close()
    return db_path


def _seed_invite(db_path: Path, code: str = "PHASE2_ADMIN_INVITE") -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT OR REPLACE INTO telegram_invite_codes
           (code, role, created_by, notes) VALUES (?, 'admin', 'test', 'test')""",
        (code,),
    )
    conn.commit()
    conn.close()


def _session() -> MagicMock:
    session = MagicMock()
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"ok": True, "result": {}}
    response.text = "{}"
    session.post.return_value = response
    return session


class Phase2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = _setup_db(Path(self.tmp.name))
        _seed_invite(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def ctx(self):
        transport = tt.TelegramTransport(
            token=FAKE_TOKEN,
            requests_session=_session(),
        )
        ctx = tb.BotCtx(transport=transport, db_path=self.db)
        ctx.outbound = []
        ctx.acks = []

        def send(chat_id, text, **kwargs):
            ctx.outbound.append({"chat_id": chat_id, "text": text, **kwargs})
            return [{"ok": True, "result": {"message_id": len(ctx.outbound)}}]

        def ack(callback_id):
            ctx.acks.append(callback_id)

        ctx.send = send
        ctx.ack_callback = ack
        return ctx

    @staticmethod
    def message(update_id, telegram_id, text, message_id):
        return tt.Update.from_payload({
            "update_id": update_id,
            "message": {
                "message_id": message_id,
                "from": {"id": telegram_id, "username": "field_user", "first_name": "Field"},
                "chat": {"id": telegram_id},
                "text": text,
            },
        })

    def test_migration_is_idempotent(self):
        conn = sqlite3.connect(self.db)
        first = ensure_phase7_schema(conn)
        second = ensure_phase7_schema(conn)
        self.assertEqual(first["status"], "ok")
        self.assertEqual(second["field_reports"], 0)
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='field_reports'"
        ).fetchall()
        self.assertEqual(len(tables), 1)
        conn.close()

    def test_text_creates_report_and_category_callback_updates_same_row(self):
        ta.register(telegram_id=101, role="sales", db_path=self.db)
        ctx = self.ctx()
        first = self.message(10, 101, "ВТБ поднял ставку по вкладу", 77)
        tb.dispatch(first, ctx)
        self.assertEqual(len(ctx.outbound), 1)
        self.assertIn("field report", ctx.outbound[0]["text"])
        markup = ctx.outbound[0]["reply_markup"]
        callback_data = markup["inline_keyboard"][0][1]["callback_data"]
        report_id = int(callback_data.split(":", 2)[1])

        callback = tt.Update.from_payload({
            "update_id": 11,
            "callback_query": {
                "id": "cb-report-1",
                "from": {"id": 101},
                "data": callback_data,
                "message": {"message_id": 77, "chat": {"id": 101}},
            },
        })
        tb.dispatch(callback, ctx)
        row = sqlite3.connect(self.db).execute(
            "SELECT id, status, category, source_update_id FROM field_reports"
        ).fetchone()
        self.assertEqual(row[0], report_id)
        self.assertEqual(row[1], "pending_review")
        self.assertEqual(row[2], "rate_change")
        self.assertEqual(row[3], 10)
        self.assertEqual(ctx.acks, ["cb-report-1"])
        self.assertIn("сохранён", ctx.outbound[-1]["text"])

    def test_duplicate_message_identity_does_not_create_second_report(self):
        ta.register(telegram_id=102, role="product", db_path=self.db)
        ctx = self.ctx()
        tb.dispatch(self.message(20, 102, "Сигнал", 88), ctx)
        tb.dispatch(self.message(21, 102, "Сигнал повторно", 88), ctx)
        conn = sqlite3.connect(self.db)
        count = conn.execute("SELECT COUNT(*) FROM field_reports").fetchone()[0]
        row = conn.execute(
            "SELECT source_update_id, content_text FROM field_reports"
        ).fetchone()
        conn.close()
        self.assertEqual(count, 1)
        self.assertEqual(row[0], 20)
        self.assertEqual(row[1], "Сигнал")
        self.assertIn("уже принят", ctx.outbound[-1]["text"])

    def test_callback_cannot_change_another_users_report(self):
        ta.register(telegram_id=103, role="sales", db_path=self.db)
        ta.register(telegram_id=104, role="marketing", db_path=self.db)
        ctx = self.ctx()
        tb.dispatch(self.message(30, 103, "Чужой сигнал", 99), ctx)
        callback_data = ctx.outbound[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        callback = tt.Update.from_payload({
            "update_id": 31,
            "callback_query": {
                "id": "cb-unauthorized",
                "from": {"id": 104},
                "data": callback_data,
                "message": {"message_id": 99, "chat": {"id": 104}},
            },
        })
        tb.dispatch(callback, ctx)
        status = sqlite3.connect(self.db).execute(
            "SELECT status FROM field_reports"
        ).fetchone()[0]
        self.assertEqual(status, "awaiting_category")
        self.assertEqual(ctx.acks, ["cb-unauthorized"])
        self.assertIn("another Telegram", ctx.outbound[-1]["text"])

    def test_voice_is_logged_without_transcription(self):
        ta.register(telegram_id=105, role="marketing", db_path=self.db)
        ctx = self.ctx()
        update = tt.Update.from_payload({
            "update_id": 40,
            "message": {
                "message_id": 123,
                "from": {"id": 105},
                "chat": {"id": 105},
                "voice": {"file_id": "voice-file-1", "duration": 8},
            },
        })
        self.assertEqual(update.voice_file_id, "voice-file-1")
        self.assertEqual(update.voice_duration, 8)
        tb.dispatch(update, ctx)
        row = sqlite3.connect(self.db).execute(
            "SELECT report_type, status, voice_file_id, content_text FROM field_reports"
        ).fetchone()
        self.assertEqual(tuple(row), ("voice", "voice_logged", "voice-file-1", None))
        self.assertIn("скачать файл не удалось", ctx.outbound[-1]["text"])

    def test_unknown_user_voice_is_not_stored(self):
        ctx = self.ctx()
        update = tt.Update.from_payload({
            "update_id": 41,
            "message": {
                "message_id": 124,
                "from": {"id": 106},
                "chat": {"id": 106},
                "voice": {"file_id": "voice-file-2"},
            },
        })
        tb.dispatch(update, ctx)
        count = sqlite3.connect(self.db).execute(
            "SELECT COUNT(*) FROM field_reports"
        ).fetchone()[0]
        self.assertEqual(count, 0)
        self.assertIn("/start", ctx.outbound[-1]["text"])

    def test_reports_is_admin_only_and_bounded(self):
        ta.register(telegram_id=107, role="sales", db_path=self.db)
        ta.register(
            telegram_id=108,
            role="admin",
            invite_code="PHASE2_ADMIN_INVITE",
            db_path=self.db,
        )
        ctx = self.ctx()
        tb.dispatch(self.message(50, 107, "Продайте новую ставку", 125), ctx)
        non_admin = self.message(51, 107, "/reports", 126)
        tb.dispatch(non_admin, ctx)
        self.assertIn("только admin", ctx.outbound[-1]["text"])

        admin_ctx = self.ctx()
        tb.dispatch(self.message(52, 108, "/reports awaiting_category 999", 127), admin_ctx)
        self.assertIn("Field reports: 1", admin_ctx.outbound[-1]["text"])
        self.assertNotIn("999", admin_ctx.outbound[-1]["text"])
        self.assertIn("Продайте", admin_ctx.outbound[-1]["text"])

    def test_daily_summary_is_read_only_and_date_scoped(self):
        ta.register(telegram_id=109, role="product", db_path=self.db)
        ctx = self.ctx()
        tb.dispatch(self.message(60, 109, "Сегодняшний сигнал", 130), ctx)
        from app.services.field_reports import summary_for_date
        today = summary_for_date("date(created_at)", db_path=self.db)
        self.assertEqual(today["total"], 0)
        actual_date = sqlite3.connect(self.db).execute(
            "SELECT date(created_at) FROM field_reports"
        ).fetchone()[0]
        summary = summary_for_date(actual_date, db_path=self.db)
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["by_status"]["awaiting_category"], 1)


if __name__ == "__main__":
    unittest.main()
