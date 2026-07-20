"""Sprint 34 regression tests: live Telegram delivery and poller ownership."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from app.services import daily_chain
from app.services import telegram_notifications as tn
from app.services.telegram_runtime import (
    LIVE_PUSH_SETTINGS_KEY,
    PollerAlreadyRunning,
    PollerLease,
    read_live_push_enabled,
)
from app.services.telegram_transport import TelegramTransport, Update
from data._migrate_sprint34_telegram_live import ensure_sprint34_schema
from test_telegram_bot_phase4 import _RecordingTransport, _setup_db


class _SimulatedTransport(_RecordingTransport):
    delivery_mode = "simulated"


class DeliveryStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _status(self, event_id=900):
        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            """SELECT status, message_id FROM telegram_event_notifications
                 WHERE event_id=? AND notification_kind='rate_hike'
                   AND telegram_id=101""",
            (event_id,),
        ).fetchone()
        conn.close()
        return row

    def test_simulation_is_truthful_then_upgrades_once(self):
        simulated = _SimulatedTransport()
        first = tn.dispatch(
            "rate_hike",
            900,
            {"bank": "ВТБ", "message": "canary"},
            transport_send=simulated,
            db_path=self.db_path,
            roles_override=["admin"],
        )
        self.assertEqual(first["sent"], [])
        self.assertEqual(first["simulated"], [101])
        self.assertEqual(self._status(), ("simulated", None))

        live = _RecordingTransport()
        second = tn.dispatch(
            "rate_hike",
            900,
            {"bank": "ВТБ", "message": "canary"},
            transport_send=live,
            db_path=self.db_path,
            roles_override=["admin"],
        )
        self.assertEqual(second["sent"], [101])
        self.assertEqual(len(live.calls), 1)
        self.assertEqual(self._status()[0], "sent")
        calls_after_success = len(live.calls)

        third = tn.dispatch(
            "rate_hike",
            900,
            {"bank": "ВТБ", "message": "canary"},
            transport_send=live,
            db_path=self.db_path,
            roles_override=["admin"],
        )
        self.assertEqual(third["skipped"], [101])
        self.assertEqual(len(live.calls), calls_after_success)

    def test_live_reserves_pending_before_network_call(self):
        observed = []

        def sender(**_kwargs):
            conn = sqlite3.connect(self.db_path)
            observed.append(conn.execute(
                """SELECT status FROM telegram_event_notifications
                     WHERE event_id=901 AND notification_kind='rate_hike'
                       AND telegram_id=101"""
            ).fetchone()[0])
            conn.close()
            return {"ok": True, "result": {"message_id": 77}}

        result = tn.dispatch(
            "rate_hike",
            901,
            {"bank": "ВТБ"},
            transport_send=sender,
            db_path=self.db_path,
            roles_override=["admin"],
        )
        self.assertEqual(observed, ["pending"])
        self.assertEqual(result["sent"], [101])

    def test_transport_exception_becomes_send_unknown_and_never_auto_retries(self):
        calls = []

        def uncertain(**_kwargs):
            calls.append(1)
            raise TimeoutError("outcome unknown")

        first = tn.dispatch(
            "rate_hike",
            902,
            {"bank": "ВТБ"},
            transport_send=uncertain,
            db_path=self.db_path,
            roles_override=["admin"],
        )
        self.assertEqual(first["send_unknown"], [101])
        second = tn.dispatch(
            "rate_hike",
            902,
            {"bank": "ВТБ"},
            transport_send=uncertain,
            db_path=self.db_path,
            roles_override=["admin"],
        )
        self.assertEqual(second["skipped"], [101])
        self.assertEqual(len(calls), 1)


class PollerLeaseTests(unittest.TestCase):
    def test_second_owner_is_rejected_and_release_allows_next(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "poller.lock"
            first = PollerLease(path).acquire()
            with self.assertRaises(PollerAlreadyRunning):
                PollerLease(path).acquire()
            first.release()
            second = PollerLease(path).acquire()
            second.release()

    def test_stale_pid_file_is_reclaimed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "poller.lock"
            path.write_text(json.dumps({"pid": 99999999}), encoding="utf-8")
            lease = PollerLease(path).acquire()
            self.assertTrue(lease.acquired)
            lease.release()


class SettingsAndSelectionTests(unittest.TestCase):
    def test_live_setting_defaults_false_and_parses_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            self.assertFalse(read_live_push_enabled(path))
            path.write_text(json.dumps({LIVE_PUSH_SETTINGS_KEY: True}), encoding="utf-8")
            self.assertTrue(read_live_push_enabled(path))
            path.write_text(json.dumps({LIVE_PUSH_SETTINGS_KEY: "off"}), encoding="utf-8")
            self.assertFalse(read_live_push_enabled(path))

    def test_daily_chain_dry_sender_is_marked_simulated(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text("{}", encoding="utf-8")
            with patch.object(daily_chain, "SETTINGS_PATH", path):
                sender = daily_chain._resolve_notification_sender(None)
            self.assertEqual(getattr(sender, "delivery_mode", None), "simulated")

    def test_daily_chain_live_override_uses_real_transport(self):
        class DummyTransport:
            def send_message(self, **_kwargs):
                return {"ok": True, "result": {"message_id": 12}}

        with patch.object(daily_chain, "TelegramTransport", return_value=DummyTransport()):
            sender = daily_chain._resolve_notification_sender(True)
        self.assertEqual(getattr(sender, "delivery_mode", "live"), "live")
        self.assertTrue(sender(chat_id=1, text="x")["ok"])


class CallbackContractTests(unittest.TestCase):
    def test_notification_callbacks_never_exceed_telegram_limit(self):
        for kind in tn.NOTIFICATION_KINDS:
            message = tn.build_message(kind, {
                "bank": "Очень-Длинный-Банк-" * 20,
                "product_name": "Продукт-" * 50,
            })
            for button in message["buttons"]:
                self.assertLessEqual(len(button["callback_data"].encode("utf-8")), 64)

    def test_callback_actor_is_human_not_bot_message_author(self):
        update = Update.from_payload({
            "update_id": 1,
            "callback_query": {
                "id": "cb",
                "from": {"id": 123, "username": "owner"},
                "data": "CMD:RATE:ВТБ",
                "message": {
                    "message_id": 7,
                    "from": {"id": 999, "is_bot": True},
                    "chat": {"id": 123},
                },
            },
        })
        self.assertEqual(update.telegram_id, 123)
        self.assertEqual(update.chat_id, 123)


class WebhookPreflightTests(unittest.TestCase):
    class Response:
        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    class Session:
        def __init__(self):
            self.posts = []

        def get(self, _url, **_kwargs):
            return WebhookPreflightTests.Response({
                "ok": True,
                "result": {"url": "https://example.invalid/hook", "pending_update_count": 2},
            })

        def post(self, _url, **kwargs):
            self.posts.append(kwargs)
            return WebhookPreflightTests.Response({"ok": True, "result": True})

    def test_configured_webhook_is_removed_without_dropping_updates(self):
        session = self.Session()
        transport = TelegramTransport(token="1234567890:fake", requests_session=session)
        result = transport.ensure_polling_mode()
        self.assertTrue(result["ok"])
        self.assertTrue(result["webhook_was_configured"])
        self.assertEqual(session.posts[0]["json"]["drop_pending_updates"], False)


class MigrationTests(unittest.TestCase):
    def test_exact_six_row_legacy_cohort_becomes_simulated(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(db)
            conn.executescript("""
                CREATE TABLE telegram_event_notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER NOT NULL,
                    notification_kind TEXT NOT NULL,
                    telegram_id INTEGER NOT NULL,
                    message_id INTEGER,
                    role TEXT,
                    sent_at TEXT,
                    status TEXT CHECK(status IN ('sent','skipped','failed','digest')),
                    error TEXT
                );
                CREATE UNIQUE INDEX idx_event_notif_dedup
                  ON telegram_event_notifications(event_id,notification_kind,telegram_id);
                CREATE INDEX idx_event_notif_kind_time
                  ON telegram_event_notifications(notification_kind,sent_at DESC);
            """)
            for row_id in range(1, 7):
                status = "digest" if row_id in (2, 3) else "sent"
                conn.execute(
                    """INSERT INTO telegram_event_notifications
                           (id,event_id,notification_kind,telegram_id,message_id,role,sent_at,status)
                       VALUES (?,?,?,?,1,'admin','2026-07-16 13:12:17',?)""",
                    (row_id, row_id, "rate_hike", 100 + row_id, status),
                )
            result = ensure_sprint34_schema(conn)
            conn.commit()
            statuses = conn.execute(
                "SELECT DISTINCT status FROM telegram_event_notifications"
            ).fetchall()
            conn.close()
            self.assertTrue(result["legacy_cohort_matched"])
            self.assertEqual(statuses, [("simulated",)])


if __name__ == "__main__":
    unittest.main()
