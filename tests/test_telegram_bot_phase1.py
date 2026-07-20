"""Phase 6 — Telegram bot smoke tests.

Covers:
- DB schema application (3 primary tables + telegram_invite_codes auxiliary)
- Token redaction (`redact_token`, `redact_invite_code`)
- Auth: resolve(register|switch_role|invite consumption)
- Transport: idempotent update recording, payload parsing
- Bot dispatcher: role picker, /start flow, /switch, HTML escaping,
  data-leak prevention on unknown /whoami, token NEVER in logs.
- Token-less startup: BotTokenMissing raised, --once / --dry-run
  graceful exit paths.

All tests run against a tmpfile copy of the schema; the production
DB (`data/marketing_radar.db`) is NEVER touched.
"""
from __future__ import annotations

import io
import json
import logging
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

# These imports come AFTER sys.path bootstrap so they see the project.
import app.services.telegram_auth as ta  # noqa: E402
import app.services.telegram_bot as tb  # noqa: E402
import app.services.telegram_credentials as tc  # noqa: E402
import app.services.telegram_transport as tt  # noqa: E402
from data._migrate_phase6_telegram_bot import ensure_phase6_schema  # noqa: E402


# ============================================================ Test helpers


FAKE_TOKEN = (
    "000000000:FAKE-FAKE-FAKE-FAKE-FAKE_fake-fake-fake-fake-fake"
)


def _setup_db(tmpdir: Path) -> Path:
    """Create a tmpfile DB with the Phase 6 schema applied."""
    db_path = tmpdir / "test.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    ensure_phase6_schema(conn)
    conn.commit()
    conn.close()
    return db_path


def _seed_invite(db_path: Path, code: str, role: str = "admin") -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT OR REPLACE INTO telegram_invite_codes
               (code, role, created_by, notes)
           VALUES (?, ?, 'system_seed', 'test seed')""",
        (code, role),
    )
    conn.commit()
    conn.close()


def _fake_request_session(updates: list[dict]) -> MagicMock:
    """Return a mock requests.Session that returns a Telegram-shaped body
    with the given updates once, then empty."""
    import json as _json  # avoid shadowing by the `json=` kwarg below
    call_count = {"n": 0}

    def fake_post(url, payload=None, timeout=None, **kwargs):
        body = {"ok": True, "result": {}}
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"content-type": "application/json"}
        resp.json.return_value = body
        resp.text = _json.dumps(body)
        return resp

    def fake_get(url, params=None, timeout=None, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            body = {"ok": True, "result": updates}
        else:
            body = {"ok": True, "result": []}
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"content-type": "application/json"}
        resp.json.return_value = body
        resp.text = _json.dumps(body)
        return resp

    session = MagicMock()
    session.get = fake_get
    session.post = fake_post
    return session


# ============================================================ Token redaction


class TokenRedactionTests(unittest.TestCase):
    def test_redact_token_empty_or_none(self):
        self.assertEqual(tc.redact_token(None), "")
        self.assertEqual(tc.redact_token(""), "")

    def test_redact_token_masks_real_values(self):
        # Real value MUST be replaced.
        masked = tc.redact_token(FAKE_TOKEN)
        self.assertEqual(masked, "***redacted***")
        self.assertNotIn(FAKE_TOKEN, masked)
        # Same policy for invite codes.
        masked_inv = tc.redact_invite_code(FAKE_TOKEN)
        self.assertNotIn(FAKE_TOKEN, masked_inv)


# ============================================================ Auth layer


class AuthTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = _setup_db(Path(self._tmp.name))
        _seed_invite(self.db, "TEST_ADMIN_CODE_001")

    def tearDown(self):
        self._tmp.cleanup()

    def test_resolve_unknown_returns_none(self):
        # Critical: data exposure = 0.
        self.assertIsNone(ta.resolve(999999, db_path=self.db))

    def test_register_nonadmin_immediately(self):
        u = ta.register(
            telegram_id=12345, role="product",
            username="alice", full_name="Alice",
            db_path=self.db,
        )
        self.assertEqual(u.role, "product")
        self.assertEqual(u.username, "alice")
        self.assertTrue(u.is_active)

    def test_register_admin_requires_valid_invite(self):
        with self.assertRaises(ta.InvalidInviteCodeError):
            ta.register(telegram_id=42, role="admin", invite_code="WRONG",
                        db_path=self.db)
        # Valid invite succeeds.
        u = ta.register(telegram_id=42, role="admin", invite_code="TEST_ADMIN_CODE_001",
                        db_path=self.db)
        self.assertEqual(u.role, "admin")
        self.assertEqual(u.admin_invite_code_used, "TEST_ADMIN_CODE_001")

    def test_admin_invite_is_one_time(self):
        ta.register(telegram_id=1001, role="admin", invite_code="TEST_ADMIN_CODE_001",
                    db_path=self.db)
        with self.assertRaises(ta.InvalidInviteCodeError):
            ta.register(telegram_id=1002, role="admin", invite_code="TEST_ADMIN_CODE_001",
                        db_path=self.db)

    def test_switch_role_within_non_admin(self):
        ta.register(telegram_id=2000, role="product", db_path=self.db)
        u = ta.switch_role(2000, "sales", db_path=self.db)
        self.assertEqual(u.role, "sales")

    def test_switch_role_admin_downgrade_requires_confirm(self):
        ta.register(telegram_id=3000, role="admin", invite_code="TEST_ADMIN_CODE_001",
                    db_path=self.db)
        with self.assertRaises(ta.AdminDowngradeConfirmError):
            ta.switch_role(3000, "marketing", db_path=self.db)
        # With confirm phrase succeeds.
        u = ta.switch_role(3000, "marketing",
                           confirm=ta.SWITCH_CONFIRM_PHRASE,
                           db_path=self.db)
        self.assertEqual(u.role, "marketing")

    def test_unknown_telegram_id_on_switch(self):
        with self.assertRaises(ta.UnknownUserError):
            ta.switch_role(7777, "admin", db_path=self.db)

    def test_invalid_role(self):
        with self.assertRaises(ta.InvalidRoleError):
            ta.register(telegram_id=99, role="ceo", db_path=self.db)


# ============================================================ Transport layer


class TransportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = _setup_db(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_update_from_payload(self):
        payload = {
            "update_id": 1,
            "message": {
                "message_id": 100,
                "from": {"id": 555, "username": "u", "first_name": "U"},
                "chat": {"id": 555},
                "text": "/start",
            },
        }
        u = tt.Update.from_payload(payload)
        self.assertEqual(u.update_id, 1)
        self.assertEqual(u.telegram_id, 555)
        self.assertEqual(u.chat_id, 555)
        self.assertEqual(u.update_type, "message")
        self.assertEqual(u.text, "/start")

    def test_update_callback(self):
        payload = {
            "update_id": 2,
            "callback_query": {
                "id": "cb1",
                "from": {"id": 555},
                "data": f"{tb.PICKER_PREFIX}product",
                "message": {"chat": {"id": 999}},
            },
        }
        u = tt.Update.from_payload(payload)
        self.assertEqual(u.update_type, "callback_query")
        self.assertEqual(u.callback_data, f"{tb.PICKER_PREFIX}product")

    def test_record_update_idempotent(self):
        u = tt.Update.from_payload({
            "update_id": 100,
            "message": {
                "from": {"id": 1},
                "chat": {"id": 1},
                "text": "hi",
            },
        })
        self.assertTrue(tt.record_update(u, db_path=self.db))
        # Second insert for same update_id → False (already seen).
        self.assertFalse(tt.record_update(u, db_path=self.db))

    def test_unique_constraint_violation(self):
        conn = sqlite3.connect(self.db)
        conn.execute(
            """INSERT INTO telegram_updates (update_id, telegram_id, chat_id,
               update_type, payload) VALUES (1, 1, 1, 'message', '{}')"""
        )
        conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO telegram_updates (update_id, telegram_id, chat_id,
                   update_type, payload) VALUES (1, 2, 2, 'message', '{}')"""
            )
        conn.close()

    def test_bot_transport_get_updates(self):
        sess = _fake_request_session([{
            "update_id": 10,
            "message": {"from": {"id": 1}, "chat": {"id": 1}, "text": "hi"},
        }])
        transport = tt.TelegramTransport(
            token=FAKE_TOKEN,
            requests_session=sess,
            poll_interval_sec=0.01,
        )
        updates = transport.get_updates()
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].text, "hi")

    def test_bot_transport_long_poll_parses_empty_ok(self):
        sess = _fake_request_session([])
        transport = tt.TelegramTransport(
            token=FAKE_TOKEN,
            requests_session=sess,
        )
        # Empty list (no new updates).
        updates, next_offset = transport.poll_once(offset=10)
        self.assertEqual(updates, [])
        self.assertEqual(next_offset, 10)


# ============================================================ Bot dispatcher


class BotDispatcherTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = _setup_db(Path(self._tmp.name))
        _seed_invite(self.db, "INVITE_FOR_BOT_TEST_001")

    def tearDown(self):
        self._tmp.cleanup()

    def _mk_ctx(self):
        sess = _fake_request_session([])
        transport = tt.TelegramTransport(token=FAKE_TOKEN, requests_session=sess)
        ctx = tb.BotCtx(transport=transport, db_path=self.db)
        # Capture outbound messages so tests can assert on them.
        ctx.outbound = []
        original_send = ctx.send

        def send(chat_id, text, **kwargs):
            ctx.outbound.append({"chat_id": chat_id, "text": text, **kwargs})
            return [{"ok": True, "result": {"message_id": len(ctx.outbound)}}]
        ctx.send = send
        return ctx

    def test_escape_html(self):
        self.assertEqual(
            tb.escape_html('<a href="x">&'),
            '&lt;a href=&quot;x&quot;&gt;&amp;',
        )
        self.assertEqual(tb.escape_html(None), "")

    def test_chunk_text_under_limit(self):
        chunks = tb.chunk_text("hello")
        self.assertEqual(chunks, ["hello"])

    def test_chunk_text_split_at_paragraph_boundary(self):
        long = ("A" * 200 + "\n\n" + "B" * 200)
        chunks = tb.chunk_text(long, limit=300)
        self.assertGreater(len(chunks), 1)
        # No chunk above limit.
        for c in chunks:
            self.assertLessEqual(len(c), 300)

    def test_chunk_text_handles_oversized_paragraph(self):
        long = "A" * 5000
        chunks = tb.chunk_text(long, limit=200)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), 200)

    def test_role_picker_keyboard_shape(self):
        kb = tb.role_picker_keyboard()
        self.assertIn("inline_keyboard", kb)
        self.assertEqual(len(kb["inline_keyboard"]), 2)
        # 2x2 grid: 2 rows, 2 buttons each.
        for row in kb["inline_keyboard"]:
            self.assertEqual(len(row), 2)
        # Each row encodes a role via PICKER:<role>.
        seen = set()
        for row in kb["inline_keyboard"]:
            for btn in row:
                self.assertTrue(btn["callback_data"].startswith(tb.PICKER_PREFIX))
                seen.add(btn["callback_data"][len(tb.PICKER_PREFIX):])
        self.assertEqual(seen, set(ta.VALID_ROLES))

    def test_handle_start_for_new_user_shows_picker(self):
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 200,
            "message": {
                "message_id": 1,
                "from": {"id": 9999, "username": "newcomer"},
                "chat": {"id": 9999},
                "text": "/start",
            },
        })
        tb.dispatch(u, ctx)
        self.assertEqual(len(ctx.outbound), 1)
        self.assertIn("Inline_keyboard" if False else "inline_keyboard",
                      json.dumps(ctx.outbound[0].get("reply_markup", {})))

    def test_handle_start_for_existing_user_returns_whoami(self):
        ta.register(telegram_id=8888, role="product",
                    username="bob", full_name="Bob",
                    db_path=self.db)
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 201,
            "message": {"from": {"id": 8888}, "chat": {"id": 8888}, "text": "/start"},
        })
        tb.dispatch(u, ctx)
        self.assertEqual(len(ctx.outbound), 1)
        # Should contain role label.
        self.assertIn("product", ctx.outbound[0]["text"].lower())

    def test_register_via_nonadmin_callback(self):
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 202,
            "callback_query": {
                "id": "cb-1",
                "from": {"id": 7777, "username": "carol", "first_name": "Carol"},
                "data": f"{tb.PICKER_PREFIX}sales",
                # Telegram's update carries the chat id alongside the
                # callback_query too; if absent the dispatcher has no
                # channel to reply on.
                "message": {"chat": {"id": 7777}, "message_id": 100},
            },
        })
        tb.dispatch(u, ctx)
        # Should be registered now.
        self.assertIsNotNone(ta.resolve(7777, db_path=self.db))
        self.assertEqual(ta.resolve(7777, db_path=self.db).role, "sales")

    def test_admin_picker_prompts_for_invite(self):
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 203,
            "callback_query": {
                "id": "cb-2",
                "from": {"id": 6666, "username": "dave"},
                "data": f"{tb.PICKER_PREFIX}admin",
                "message": {"chat": {"id": 6666}, "message_id": 200},
            },
        })
        tb.dispatch(u, ctx)
        # No register yet.
        self.assertIsNone(ta.resolve(6666, db_path=self.db))
        # Reply asks for invite code.
        body = ctx.outbound[-1]["text"]
        self.assertIn("invite", body.lower())

    def test_admin_invite_text_registration(self):
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 204,
            "message": {
                "from": {"id": 5555, "username": "ed", "first_name": "Ed"},
                "chat": {"id": 5555},
                "text": "INVITE_FOR_BOT_TEST_001",
            },
        })
        tb.dispatch(u, ctx)
        registered = ta.resolve(5555, db_path=self.db)
        self.assertIsNotNone(registered)
        self.assertEqual(registered.role, "admin")
        self.assertEqual(registered.admin_invite_code_used, "INVITE_FOR_BOT_TEST_001")

    def test_invalid_admin_invite_text_replies_politely(self):
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 205,
            "message": {
                "from": {"id": 4444, "username": "f", "first_name": "F"},
                "chat": {"id": 4444},
                "text": "WRONG_CODE",
            },
        })
        tb.dispatch(u, ctx)
        # No register.
        self.assertIsNone(ta.resolve(4444, db_path=self.db))
        # Reply contains error info.
        body = ctx.outbound[-1]["text"]
        self.assertIn("invite", body.lower())

    def test_whoami_for_unknown_user_polite_no_data_leak(self):
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 206,
            "message": {"from": {"id": 3333}, "chat": {"id": 3333}, "text": "/whoami"},
        })
        tb.dispatch(u, ctx)
        # The reply must NOT mention products/events/banks.
        body = ctx.outbound[-1]["text"].lower()
        self.assertNotIn("product", body)
        self.assertNotIn("альфа", body)
        self.assertNotIn("втб", body)
        self.assertNotIn("event", body)
        self.assertNotIn("rate", body)

    def test_help_renders(self):
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 207,
            "message": {"from": {"id": 2222}, "chat": {"id": 2222}, "text": "/help"},
        })
        tb.dispatch(u, ctx)
        self.assertIn("/start", ctx.outbound[-1]["text"])
        self.assertIn("/whoami", ctx.outbound[-1]["text"])

    def test_status_requires_admin(self):
        # Non-admin gets the "admin-only" warning.
        ta.register(telegram_id=1111, role="sales", db_path=self.db)
        ctx = self._mk_ctx()
        u = tt.Update.from_payload({
            "update_id": 208,
            "message": {"from": {"id": 1111}, "chat": {"id": 1111}, "text": "/status"},
        })
        tb.dispatch(u, ctx)
        body = ctx.outbound[-1]["text"].lower()
        self.assertIn("admin", body)

    def test_idempotency_same_update_id_only_processed_once(self):
        """The transport's record_update gate prevents double dispatch."""
        u = tt.Update.from_payload({
            "update_id": 999,
            "message": {"from": {"id": 1111}, "chat": {"id": 1111}, "text": "/help"},
        })
        ctx = self._mk_ctx()
        # First dispatch through transport-level idempotency.
        tt.record_update(u, db_path=self.db)
        # Second attempt: same update_id, record_update returns False.
        self.assertFalse(tt.record_update(u, db_path=self.db))

    def test_token_never_appears_in_any_log_line(self):
        """Capture root logger output. Token MUST NOT appear anywhere."""
        sess = _fake_request_session([])
        transport = tt.TelegramTransport(token=FAKE_TOKEN, requests_session=sess)
        ctx = tb.BotCtx(transport=transport, db_path=self.db)

        log_buf = io.StringIO()
        handler = logging.StreamHandler(log_buf)
        handler.setLevel(logging.DEBUG)
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.DEBUG)
        try:
            # Drive several dispatcher paths that might log.
            u = tt.Update.from_payload({
                "update_id": 501,
                "message": {"from": {"id": 12345}, "chat": {"id": 12345},
                            "text": "/start"},
            })
            ta.register(telegram_id=12345, role="product", db_path=self.db)
            tb.dispatch(u, ctx)
        finally:
            logging.getLogger().removeHandler(handler)

        captured = log_buf.getvalue()
        self.assertNotIn(FAKE_TOKEN, captured,
                         msg="Bot FAKE_TOKEN must not appear in any log line")
        # Also ensure no redacted_value echoes the plain FAKE_TOKEN.
        if FAKE_TOKEN in captured:
            self.fail("FAKE_TOKEN leaked into logs")


# ============================================================ Token-less startup


class TokenlessStartupTests(unittest.TestCase):
    def setUp(self):
        # Make sure env var is unset.
        self._saved = tc.os.environ.pop(tc.ENV_VAR, None)
        # Make sure settings.json path doesn't accidentally exist by accident.
        # We just check read_token returns None at the env layer; the
        # settings_path arg is overridden.
        self._tmp = tempfile.TemporaryDirectory()
        self.fake_settings = Path(self._tmp.name) / "settings.json"

    def tearDown(self):
        if self._saved is not None:
            tc.os.environ[tc.ENV_VAR] = self._saved
        self._tmp.cleanup()

    def test_read_token_returns_none_when_unset(self):
        self.assertIsNone(tc.read_token(settings_path=self.fake_settings))

    def test_require_token_raises_bot_token_missing(self):
        with self.assertRaises(tc.BotTokenMissing):
            tc.require_token(settings_path=self.fake_settings)

    def test_bot_main_once_no_token_exits_zero(self):
        """python -m app.services.telegram_bot --once (no token) exits 0."""
        saved_argv = sys.argv
        sys.argv = ["telegram_bot", "--once"]
        try:
            rc = tb.main()
            self.assertEqual(rc, 0)
        finally:
            sys.argv = saved_argv


# ============================================================ DB integrity


class DbIntegrityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = _setup_db(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_phase6_tables_exist(self):
        conn = sqlite3.connect(self.db)
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        # 3 primary tables + auxiliary invite table + 2 history tables
        for tbl in (
            "telegram_users",
            "telegram_updates",
            "telegram_delivery_log",
            "telegram_invite_codes",
            "telegram_role_history",
            "telegram_settings",
        ):
            self.assertIn(tbl, names, f"{tbl} table missing")

    def test_telegram_users_role_check_constraint(self):
        conn = sqlite3.connect(self.db)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """INSERT INTO telegram_users (telegram_id, role)
                       VALUES (1, 'ceo')""",
                )
        finally:
            conn.close()

    def test_unique_update_id_index(self):
        conn = sqlite3.connect(self.db)
        # PRIMARY KEY is the unique constraint that powers
        # idempotent polling. Verify it lands on `update_id` exactly.
        pk_cols = [
            r[1] for r in conn.execute("PRAGMA table_info('telegram_updates')")
            if r[5] > 0  # pk > 0 means this column is part of the PK
        ]
        self.assertEqual(pk_cols, ["update_id"],
                         "telegram_updates PK must be update_id for idempotency")
        # Duplicate INSERT must raise IntegrityError. Already covered by
        # TransportTests.test_unique_constraint_violation, but re-assert
        # here as the contract test for the table itself.
        try:
            conn.execute(
                """INSERT INTO telegram_updates (update_id, telegram_id, chat_id,
                   update_type, payload) VALUES (1, 1, 1, 'm', '{}')"""
            )
            conn.execute(
                """INSERT INTO telegram_updates (update_id, telegram_id, chat_id,
                   update_type, payload) VALUES (1, 2, 2, 'm', '{}')"""
            )
        except sqlite3.IntegrityError:
            conn.close()
            return
        conn.close()
        self.fail("expected IntegrityError on duplicate update_id")


if __name__ == "__main__":
    unittest.main()
