"""Sprint 38c fix — end-to-end integration test for the daily_brief → RATE_PICK chain.

Sprint 38c closed the user-visible "Open card" button as solved based on
unit tests and a dry-run JSON, but the live tap in Telegram never produced
the rate card. This test simulates the FULL path Telegram takes:

    real Telegram Update
        -> Update.from_payload (parse, extract chat_id from callback_query.message)
        -> tb.dispatch (top-level dispatcher)
        -> _rate_pick_callback (handler)
        -> tc._product_by_id (lookup in products)
        -> tc.format_rate_card (render HTML)
        -> ctx.send -> transport.send_message (FakeTransport capture)

It does NOT call _rate_pick_callback directly, and it does NOT pre-build
the Update by hand — both shortcuts were exactly what masked the bug.
A green run here is the evidence that the handler chain actually works
end-to-end against a real products row.
"""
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
import app.services.telegram_commands as tc  # noqa: E402
import app.services.telegram_transport as tt  # noqa: E402
from data._migrate_phase6_telegram_bot import ensure_phase6_schema  # noqa: E402


FAKE_TOKEN = "000000000:FAKE-FAKE-FAKE-FAKE-FAKE_fake-fake-fake-fake-fake"

# A telegram_id chosen so it does not collide with other suite fixtures.
USER_TELEGRAM_ID = 555001
USER_CHAT_ID = 555001


def _setup_db(tmpdir: Path) -> Path:
    """Tmp DB with both the products table and the Phase 6 bot schema."""
    db_path = tmpdir / "callback_chain.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # Marketing domain tables — exact columns used by _product_by_id +
    # _rate_history_rows + format_rate_card.
    conn.executescript("""
        CREATE TABLE products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_name TEXT NOT NULL,
            category TEXT NOT NULL,
            product_name TEXT NOT NULL,
            rate REAL,
            conditions TEXT,
            segment TEXT CHECK(segment IN ('retail', 'smb')),
            source TEXT CHECK(source IN ('parsed', 'manual', 'llm')),
            external_url TEXT,
            parsed_at TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            category_ru TEXT,
            valid_from DATE,
            valid_until DATE,
            promo_text TEXT,
            last_seen_at TIMESTAMP
        );
        CREATE TABLE product_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER,
            bank TEXT,
            category TEXT,
            product_name TEXT,
            change_type TEXT,
            old_value TEXT,
            new_value TEXT,
            snapshot_date TEXT,
            detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            source TEXT DEFAULT 'bank-direct',
            ext_id TEXT
        );
    """)
    conn.commit()

    # Phase 6 Telegram bot tables (telegram_users, telegram_delivery_log,
    # telegram_invite_codes, ...).
    ensure_phase6_schema(conn)
    conn.commit()

    # Seed: a single Альфа-Вклад row. format_rate_card expects all
    # columns _product_by_id returns. id=1 to keep the test obvious.
    conn.execute(
        """INSERT INTO products
               (id, bank_name, category, product_name, rate, conditions,
                segment, source, updated_at)
           VALUES (1, 'Альфа-Банк', 'deposits', 'Альфа-Вклад',
                   17.0, 'Срочный вклад с капитализацией, минимальная сумма 50 000 ₽.',
                   'retail', 'parsed', '2026-07-15')"""
    )
    conn.commit()
    conn.close()

    # Register the user so resolve() returns a valid User (the handler
    # short-circuits to "Сначала /start" otherwise).
    ta.register(
        telegram_id=USER_TELEGRAM_ID,
        role="product",
        username="chain_user",
        full_name="Chain User",
        db_path=db_path,
    )
    return db_path


def _fake_request_session() -> MagicMock:
    """No-op session; BotCtx.send captures locally so transport isn't hit."""
    sess = MagicMock()
    sess.post.return_value.status_code = 200
    sess.post.return_value.json.return_value = {"ok": True, "result": {}}
    sess.post.return_value.text = json.dumps({"ok": True, "result": {}})
    sess.get.return_value.status_code = 200
    sess.get.return_value.json.return_value = {"ok": True, "result": []}
    sess.get.return_value.text = json.dumps({"ok": True, "result": []})
    return sess


def _mk_ctx(db_path: Path) -> tb.BotCtx:
    """BotCtx that captures outbound messages locally — never touches network."""
    transport = tt.TelegramTransport(token=FAKE_TOKEN, requests_session=_fake_request_session())
    ctx = tb.BotCtx(transport=transport, db_path=db_path)
    ctx.outbound = []  # type: ignore[attr-defined]

    def _send(chat_id, text, **kwargs):
        ctx.outbound.append({"chat_id": chat_id, "text": text, **kwargs})  # type: ignore[attr-defined]
        return [{"ok": True, "result": {"message_id": len(ctx.outbound)}}]  # type: ignore[attr-defined]

    ctx.send = _send  # type: ignore[assignment]

    def _ack(callback_id):
        ctx.outbound.append({"ack_callback": callback_id})  # type: ignore[attr-defined]

    ctx.ack_callback = _ack  # type: ignore[assignment]
    return ctx


class RATE_PICKCallbackChainTests(unittest.TestCase):
    """End-to-end: daily_brief ships RATE_PICK:<id>; tap should yield the card."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = _setup_db(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    # --- Helpers ---------------------------------------------------------

    def _rate_pick_update(self, product_id: int) -> tt.Update:
        """Build a callback_query Update the way Telegram would send it."""
        payload = {
            "update_id": 90001,
            "callback_query": {
                "id": "cb-chain-1",
                "from": {"id": USER_TELEGRAM_ID, "username": "chain_user"},
                "data": f"{tc.RATE_PICK_PREFIX}{int(product_id)}",
                # Telegram includes the originating chat so we can reply.
                "message": {
                    "chat": {"id": USER_CHAT_ID},
                    "message_id": 4242,
                },
            },
        }
        return tt.Update.from_payload(payload)

    # --- Tests -----------------------------------------------------------

    def test_prefix_matches_what_daily_brief_sends(self):
        """Sanity: daily_brief's f'RATE_PICK:{id}' round-trips through dispatch."""
        self.assertEqual(tc.RATE_PICK_PREFIX, "RATE_PICK:")
        cb = f"{tc.RATE_PICK_PREFIX}{1}"
        self.assertTrue(cb.startswith(tc.RATE_PICK_PREFIX))
        # Hand-built Update should parse to update_type=callback_query with chat_id.
        u = self._rate_pick_update(1)
        self.assertEqual(u.update_type, "callback_query")
        self.assertEqual(u.chat_id, USER_CHAT_ID)
        self.assertEqual(u.telegram_id, USER_TELEGRAM_ID)
        self.assertEqual(u.callback_data, "RATE_PICK:1")

    def test_dispatch_sends_real_card_for_existing_product(self):
        """Full chain: tap RATE_PICK:1 -> ctx.send receives format_rate_card."""
        u = self._rate_pick_update(1)
        ctx = _mk_ctx(self.db)
        tb.dispatch(u, ctx)

        # At least one outbound message must contain the rendered card body.
        text_messages = [m for m in ctx.outbound if "text" in m]
        self.assertGreaterEqual(len(text_messages), 1, f"no text message sent: {ctx.outbound}")

        body = text_messages[0]["text"]
        # Card shape: bank · product line, then rate etc.
        self.assertIn("Альфа-Банк", body, f"card missing bank name: {body!r}")
        self.assertIn("Альфа-Вклад", body, f"card missing product name: {body!r}")
        self.assertIn("📊", body, f"card missing icon: {body!r}")
        self.assertIn("17%", body, f"card missing rate 17%: {body!r}")

        # Negative assertions: the failure modes Sprint 38c hit must NOT appear.
        for forbidden in (
            "Битый идентификатор",
            "больше не в каталоге",
            "Сначала /start",
        ):
            self.assertNotIn(forbidden, body, f"unexpected failure text {forbidden!r}: {body!r}")

        # Ack must have fired too (callback spinner disappears).
        ack_msgs = [m for m in ctx.outbound if "ack_callback" in m]
        self.assertEqual(len(ack_msgs), 1, f"expected exactly one ack, got {ack_msgs}")
        self.assertEqual(ack_msgs[0]["ack_callback"], "cb-chain-1")

    def test_dispatch_handles_missing_product_honestly(self):
        """If the product was deleted between match and tap: clear 'removed' message."""
        u = self._rate_pick_update(product_id=99999)
        ctx = _mk_ctx(self.db)
        tb.dispatch(u, ctx)
        text_messages = [m for m in ctx.outbound if "text" in m]
        self.assertEqual(len(text_messages), 1)
        self.assertIn("больше не в каталоге", text_messages[0]["text"])

    def test_dispatch_handles_garbage_callback_id(self):
        """Non-numeric payload falls into the 'bad id' branch."""
        payload = {
            "update_id": 90002,
            "callback_query": {
                "id": "cb-garbage",
                "from": {"id": USER_TELEGRAM_ID},
                "data": f"{tc.RATE_PICK_PREFIX}not_a_number",
                "message": {"chat": {"id": USER_CHAT_ID}, "message_id": 43},
            },
        }
        u = tt.Update.from_payload(payload)
        ctx = _mk_ctx(self.db)
        tb.dispatch(u, ctx)
        text_messages = [m for m in ctx.outbound if "text" in m]
        self.assertEqual(len(text_messages), 1)
        self.assertIn("Битый идентификатор", text_messages[0]["text"])

    def test_unregistered_user_gets_start_prompt(self):
        """resolve() == None short-circuits to 'Сначала /start.'."""
        unregistered_id = 777888
        payload = {
            "update_id": 90003,
            "callback_query": {
                "id": "cb-unreg",
                "from": {"id": unregistered_id},
                "data": f"{tc.RATE_PICK_PREFIX}{1}",
                "message": {"chat": {"id": unregistered_id}, "message_id": 44},
            },
        }
        u = tt.Update.from_payload(payload)
        ctx = _mk_ctx(self.db)
        tb.dispatch(u, ctx)
        text_messages = [m for m in ctx.outbound if "text" in m]
        self.assertEqual(len(text_messages), 1)
        self.assertIn("Сначала /start", text_messages[0]["text"])

    def test_dispatch_against_live_db_product_86(self):
        """End-to-end against a copy of the live marketing_radar.db.

        This is the test that catches the Sprint 38c class of bug: unit
        tests with a hand-rolled products row passed, but a real Telegram
        tap didn't. Here we copy the production DB into tmp, look up the
        exact product daily_brief.py currently resolves (Альфа-Вклад EUR
        id=86, rate=0.01), and run the FULL dispatch chain against it.

        If this test ever fails, the bug is in:
            - the daily_brief._resolve_featured_product_id path (wrong id),
            - the live products schema (column drift),
            - or a regression in the handler chain itself.
        """
        live_src = PROJECT_DIR / "data" / "marketing_radar.db"
        if not live_src.exists():
            self.skipTest(f"live DB not present at {live_src}")
        # Copy the live DB into tmp so we don't touch production.
        import shutil
        live_copy = Path(self._tmp.name) / "live_copy.db"
        shutil.copy2(live_src, live_copy)

        # Find the real Альфа-Вклад EUR row that daily_brief would pick.
        conn = sqlite3.connect(live_copy)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, bank_name, product_name, rate FROM products "
            "WHERE id = 86"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row, "product id=86 missing from live DB")
        self.assertEqual(row["bank_name"], "Альфа-Банк")
        self.assertEqual(row["product_name"], "Альфа-Вклад EUR 91-180 дней")

        # Register the user against the LIVE-COPY DB (Phase 6 schema).
        ta.register(
            telegram_id=USER_TELEGRAM_ID,
            role="product",
            username="chain_user_live",
            full_name="Chain User Live",
            db_path=live_copy,
        )

        # Build the exact same Update Telegram would send for that tap.
        payload = {
            "update_id": 91000,
            "callback_query": {
                "id": "cb-live-86",
                "from": {"id": USER_TELEGRAM_ID, "username": "chain_user_live"},
                "data": f"{tc.RATE_PICK_PREFIX}{int(row['id'])}",
                "message": {
                    "chat": {"id": USER_CHAT_ID},
                    "message_id": 8686,
                },
            },
        }
        u = tt.Update.from_payload(payload)
        ctx = _mk_ctx(live_copy)
        tb.dispatch(u, ctx)

        text_messages = [m for m in ctx.outbound if "text" in m]
        self.assertGreaterEqual(len(text_messages), 1,
                                f"no text message from live-DB dispatch: {ctx.outbound}")
        body = text_messages[0]["text"]

        # Card must carry the real Альфа-Вклад EUR product.
        self.assertIn("Альфа-Банк", body, f"missing bank: {body!r}")
        self.assertIn("Альфа-Вклад EUR", body, f"missing product: {body!r}")
        # Real rate is 0.01 → rendered as "0.01%" via f"{rate:g}%"
        self.assertIn("0.01%", body, f"missing live rate: {body!r}")

        # None of the failure markers.
        for forbidden in (
            "Битый идентификатор",
            "больше не в каталоге",
            "Сначала /start",
        ):
            self.assertNotIn(forbidden, body)

        # Ack happened.
        acks = [m for m in ctx.outbound if "ack_callback" in m]
        self.assertEqual(len(acks), 1)
        self.assertEqual(acks[0]["ack_callback"], "cb-live-86")


if __name__ == "__main__":
    unittest.main()