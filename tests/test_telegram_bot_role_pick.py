"""Regression tests for handle_role_pick in telegram_bot.py.

Sprint 39 hardening:
- ack_callback runs in finally so Telegram spinner stops on any path.
- If register() fails because the user is already registered, fall back
  to switch_role() instead of returning a confusing error.
- Admin picker continues to prompt for invite code (no auto-register).

Each test:
- Sets up a tmpfile DB with the Phase 6 schema applied.
- Builds a fake Update with callback_data="PICK:<role>".
- Mocks BotCtx.send() and ctx.ack_callback() to capture calls.
- Calls handle_role_pick() directly and asserts the captured behavior.

Production DB (``data/marketing_radar.db``) is NEVER touched.
"""
from __future__ import annotations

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
from app.services.telegram_transport import Update  # noqa: E402
from data._migrate_phase6_telegram_bot import ensure_phase6_schema  # noqa: E402


PICKER_PREFIX = "PICK:"


class _CapturingCtx:
    """Minimal BotCtx replacement that captures send() and ack_callback() calls."""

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
    # Phase 6 migration expects a sqlite3.Connection, not a path.
    conn = sqlite3.connect(str(db_path))
    try:
        ensure_phase6_schema(conn)
    finally:
        conn.close()
    return db_path


def _make_pick_update(role: str, telegram_id: int, chat_id: int) -> Update:
    payload = {
        "update_id": 1000 + telegram_id,
        "callback_query": {
            "id": f"cb_{telegram_id}_{role}",
            "from": {
                "id": telegram_id,
                "first_name": "Test",
                "username": f"user_{telegram_id}",
            },
            "data": f"{PICKER_PREFIX}{role}",
            "message": {
                "chat": {"id": chat_id},
                "message_id": 1,
            },
        },
    }
    return Update.from_payload(payload)


class TestFreshRegistration(unittest.TestCase):
    """A brand-new chat_id picking a non-admin role → register + whoami + ack."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = _setup_db(self.tmp)
        self.ctx = _CapturingCtx(self.db)
        self.telegram_id = 900001
        self.chat_id = 900001

    def _assert_registered(self, role: str, telegram_id: int):
        # DB has the user
        u = ta.resolve(telegram_id, db_path=self.db)
        self.assertIsNotNone(u, f"user not registered after picking {role}")
        self.assertEqual(u.role, role)
        # ctx.send called once with whoami_card
        self.assertEqual(len(self.ctx.sent), 1, f"send() called {len(self.ctx.sent)} times")
        chat_id_sent, body = self.ctx.sent[0]
        self.assertEqual(chat_id_sent, telegram_id)
        self.assertIn(role, body)
        self.assertIn("Готово", body)  # _whoami_card just_registered prefix
        # ack_callback called exactly once
        self.assertEqual(self.ctx.acks, [f"cb_{telegram_id}_{role}"])

    def test_pick_sales_registers(self):
        update = _make_pick_update("sales", self.telegram_id, self.chat_id)
        tb.handle_role_pick(update, self.ctx)
        self._assert_registered("sales", self.telegram_id)

    def test_pick_product_registers(self):
        tid = self.telegram_id + 1
        update = _make_pick_update("product", tid, self.chat_id + 1)
        tb.handle_role_pick(update, self.ctx)
        self._assert_registered("product", tid)

    def test_pick_marketing_registers(self):
        tid = self.telegram_id + 2
        update = _make_pick_update("marketing", tid, self.chat_id + 2)
        tb.handle_role_pick(update, self.ctx)
        self._assert_registered("marketing", tid)


class TestAdminPicker(unittest.TestCase):
    """PICK:admin must NOT auto-register — it sends an invite-code prompt."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = _setup_db(self.tmp)
        self.ctx = _CapturingCtx(self.db)
        self.telegram_id = 910001
        self.chat_id = 910001

    def test_pick_admin_prompts_invite(self):
        update = _make_pick_update("admin", self.telegram_id, self.chat_id)
        tb.handle_role_pick(update, self.ctx)
        # No row created yet (admin needs invite code).
        self.assertIsNone(ta.resolve(self.telegram_id, db_path=self.db))
        # ctx.send called once with WELCOME_ADMIN_HINT
        self.assertEqual(len(self.ctx.sent), 1)
        _chat, body = self.ctx.sent[0]
        self.assertIn("admin", body.lower())
        self.assertIn("invite", body.lower())
        # Ack still fires (in finally).
        self.assertEqual(self.ctx.acks, [f"cb_{self.telegram_id}_admin"])


class TestAlreadyRegisteredFallback(unittest.TestCase):
    """User already in DB picks a different role → switch_role fallback, NOT error."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = _setup_db(self.tmp)
        self.ctx = _CapturingCtx(self.db)
        self.telegram_id = 920001
        self.chat_id = 920001
        # Pre-register as sales
        ta.register(
            telegram_id=self.telegram_id,
            role="sales",
            username="pre",
            full_name="Pre",
            db_path=self.db,
        )
        self.ctx.sent.clear()
        self.ctx.acks.clear()

    def test_already_sales_picks_product_falls_back_to_switch(self):
        update = _make_pick_update("product", self.telegram_id, self.chat_id)
        tb.handle_role_pick(update, self.ctx)
        # User role is now product (switch_role fallback succeeded).
        u = ta.resolve(self.telegram_id, db_path=self.db)
        self.assertIsNotNone(u)
        self.assertEqual(u.role, "product")
        # ctx.send called with the role-switch confirmation (NOT an error).
        self.assertEqual(len(self.ctx.sent), 1)
        _chat, body = self.ctx.sent[0]
        self.assertIn("product", body)
        self.assertIn("переключил", body.lower())
        self.assertNotIn("Не получилось", body)
        # Ack still fires.
        self.assertEqual(self.ctx.acks, [f"cb_{self.telegram_id}_product"])

    def test_already_sales_picks_sales_is_noop_switch(self):
        # Same role → switch_role is a no-op that returns the user.
        update = _make_pick_update("sales", self.telegram_id, self.chat_id)
        tb.handle_role_pick(update, self.ctx)
        u = ta.resolve(self.telegram_id, db_path=self.db)
        self.assertEqual(u.role, "sales")
        # _whoami_card sent (not the "переключил" message, since same role).
        self.assertEqual(len(self.ctx.sent), 1)
        _chat, body = self.ctx.sent[0]
        self.assertIn("sales", body)
        self.assertEqual(self.ctx.acks, [f"cb_{self.telegram_id}_sales"])


class TestAckInFinally(unittest.TestCase):
    """ack_callback runs in finally — even when the role is invalid or bot errors."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = _setup_db(self.tmp)
        self.ctx = _CapturingCtx(self.db)
        self.telegram_id = 930001
        self.chat_id = 930001

    def test_invalid_role_acks(self):
        update = _make_pick_update("bogus", self.telegram_id, self.chat_id)
        tb.handle_role_pick(update, self.ctx)
        # "Unknown role." sent
        self.assertEqual(len(self.ctx.sent), 1)
        _chat, body = self.ctx.sent[0]
        self.assertIn("Unknown role", body)
        # Ack STILL fires (in finally).
        self.assertEqual(self.ctx.acks, [f"cb_{self.telegram_id}_bogus"])

    def test_missing_callback_data_acks(self):
        payload = {
            "update_id": 9999,
            "callback_query": {
                "id": "cb_nodata",
                "from": {"id": self.telegram_id, "first_name": "X"},
                "data": "OTHER_PREFIX:sales",  # not PICK:
                "message": {"chat": {"id": self.chat_id}, "message_id": 1},
            },
        }
        update = Update.from_payload(payload)
        tb.handle_role_pick(update, self.ctx)
        # No send (early return because prefix doesn't match)
        self.assertEqual(len(self.ctx.sent), 0)
        # Ack still fires via finally.
        self.assertEqual(self.ctx.acks, ["cb_nodata"])


if __name__ == "__main__":
    unittest.main()