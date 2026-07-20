"""Regression tests for the four-message daily brief delivery contract."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from app.services.telegram_notifications import dispatch_daily_brief


BRIEF = {
    "msg1": {"text": "📊 changes", "summary": "changes_24h:banks=1:events=1"},
    "msg2": {"text": "💬 reviews", "summary": "reviews_24h:banks=1:total=1"},
    "msg3": {"text": "🎯 opportunities", "summary": "opps:1"},
    "msg4": {"text": "📝 scripts", "summary": "scripts:approved=1:blocked=0"},
}
RECIPIENT = {"telegram_id": 216719090, "role": "admin"}


class Recorder:
    delivery_mode = "simulated"

    def __init__(self, *, mode: str = "simulated", ok: bool = True):
        self.delivery_mode = mode
        self.ok = ok
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if not self.ok:
            return {"ok": False, "description": "test transport failure"}
        return {
            "ok": True,
            "result": {"message_id": len(self.calls), "chat_id": kwargs["chat_id"]},
        }


def _db_path() -> str:
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE telegram_delivery_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            delivery_kind TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            update_id INTEGER,
            status TEXT NOT NULL,
            error TEXT,
            sent_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.commit()
    conn.close()
    return path


class TestDailyBriefDelivery(unittest.TestCase):
    def setUp(self):
        self.db_path = _db_path()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_one_batch_is_four_messages_and_is_audited(self):
        sender = Recorder()
        result = dispatch_daily_brief(
            "2026-07-19",
            brief=BRIEF,
            transport_send=sender,
            db_path=self.db_path,
            recipients_override=[RECIPIENT],
        )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["message_count"], 4)
        self.assertEqual(len(sender.calls), 4)
        self.assertEqual(
            [call["text"] for call in sender.calls],
            [BRIEF[key]["text"] for key in ("msg1", "msg2", "msg3", "msg4")],
        )
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT brief_date, message_kind, status FROM telegram_daily_brief_deliveries ORDER BY id"
            ).fetchall()
            audit = conn.execute(
                "SELECT delivery_kind, status FROM telegram_delivery_log ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(
            [(row[0], row[1], row[2]) for row in rows],
            [("2026-07-19", kind, "simulated")
             for kind in ("changes", "reviews", "opportunities", "scripts")],
        )
        self.assertEqual(
            [row[0] for row in audit],
            ["send_message"] * 4,
        )
        self.assertEqual([row[1] for row in audit], ["simulated"] * 4)

    def test_same_date_and_payload_does_not_resend(self):
        sender = Recorder()
        kwargs = {
            "brief": BRIEF,
            "transport_send": sender,
            "db_path": self.db_path,
            "recipients_override": [RECIPIENT],
        }
        first = dispatch_daily_brief("2026-07-19", **kwargs)
        second = dispatch_daily_brief("2026-07-19", **kwargs)

        self.assertEqual(first["status_counts"]["simulated"], 4)
        self.assertEqual(second["status_counts"]["skipped"], 4)
        self.assertEqual(len(sender.calls), 4)
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM telegram_daily_brief_deliveries"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 4)

    def test_live_run_promotes_simulated_slots_without_new_rows(self):
        simulated = Recorder(mode="simulated")
        live = Recorder(mode="live")
        base = {
            "brief": BRIEF,
            "db_path": self.db_path,
            "recipients_override": [RECIPIENT],
        }
        dispatch_daily_brief("2026-07-19", transport_send=simulated, **base)
        result = dispatch_daily_brief("2026-07-19", transport_send=live, **base)

        self.assertEqual(result["status_counts"]["sent"], 4)
        self.assertEqual(len(live.calls), 4)
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT COUNT(*), MIN(status), MAX(status) FROM telegram_daily_brief_deliveries"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(rows, (4, "sent", "sent"))

    def test_failed_transport_is_visible_and_not_claimed_as_sent(self):
        sender = Recorder(ok=False)
        result = dispatch_daily_brief(
            "2026-07-19",
            brief=BRIEF,
            transport_send=sender,
            db_path=self.db_path,
            recipients_override=[RECIPIENT],
        )

        self.assertEqual(result["status"], "degraded")
        self.assertEqual(result["status_counts"]["failed"], 4)
        conn = sqlite3.connect(self.db_path)
        try:
            statuses = conn.execute(
                "SELECT DISTINCT status FROM telegram_daily_brief_deliveries"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(statuses, [("failed",)])
    def test_buttons_are_forwarded_to_transport(self):
        sender = Recorder()
        brief = dict(BRIEF)
        brief["msg1"] = {
            **BRIEF["msg1"],
            "buttons": [{"text": "📊 Открыть карточку", "callback_data": "RATE_PICK:86"}],
        }
        dispatch_daily_brief(
            "2026-07-20",
            brief=brief,
            transport_send=sender,
            db_path=self.db_path,
            recipients_override=[RECIPIENT],
        )
        self.assertEqual(
            sender.calls[0]["reply_markup"],
            {"inline_keyboard": [[brief["msg1"]["buttons"][0]]]},
        )


if __name__ == "__main__":
    unittest.main()
