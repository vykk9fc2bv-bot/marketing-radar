"""Phase 3A Telegram bot command tests — /rate /alert /compliance."""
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
from app.services import compliance_check as cc  # noqa: E402
from data._migrate_phase6_telegram_bot import ensure_phase6_schema  # noqa: E402
from app.database import SCHEMA_SQL  # noqa: E402


FAKE_TOKEN = "000000000:FAKE-PHASE3A-TOKEN"


def _setup_db(tmpdir: Path) -> Path:
    """Stand up a fresh schema matching live + minimal seed data for tests."""
    db_path = tmpdir / "phase3a.db"
    conn = sqlite3.connect(db_path)
    # Phase 6 telegram_* + field_reports + role_history + invite codes
    ensure_phase6_schema(conn)
    # Full schema (products, product_changes, alerts, scripts, ...) — the
    # SCHEMA_SQL is async-tagged but is a plain string; safe to executescript.
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    conn.close()

    # Seed minimal data so /rate, /alert, /compliance have something to chew on.
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript("""
        INSERT OR REPLACE INTO products
            (id, bank_name, category, product_name, rate, conditions,
             segment, source, updated_at)
        VALUES
            (1, 'ВТБ', 'deposits', 'Максимальный доход', 14.5,
             'мин. 50 000 ₽, срок 6 мес.', 'retail', 'parsed', '2026-07-15'),
            (2, 'ВТБ', 'deposits', 'СмартВклад Плюс', 12.0,
             'пополняемый, без частичного снятия', 'retail', 'parsed',
             '2026-07-15'),
            (3, 'СберБанк', 'deposits', 'Лучший %', 13.5,
             'срок 122 дня', 'retail', 'parsed', '2026-07-14'),
            (4, 'Альфа-Банк', 'credits', 'Альфа-Бизнес Кредит VISA', NULL,
             'овердрафт 7%', 'smb', 'parsed', '2026-07-15'),
            (5, 'Т-Банк', 'deposits', 'СмартВклад', 12.12,
             'срок 60 дней', 'retail', 'parsed', '2026-07-15');

        INSERT OR REPLACE INTO product_changes
            (id, product_id, bank, category, product_name, change_type,
             old_value, new_value, snapshot_date, detected_at, source)
        VALUES
            (10, 1, 'ВТБ', 'deposits', 'Максимальный доход', 'new_rate',
             '14.0', '14.5', '2026-07-14', '2026-07-14 04:00:00', 'bank-direct'),
            (11, 1, 'ВТБ', 'deposits', 'Максимальный доход', 'new_rate',
             '13.5', '14.0', '2026-07-13', '2026-07-13 04:00:00', 'bank-direct'),
            (12, 2, 'ВТБ', 'deposits', 'СмартВклад Плюс', 'fee_change',
             'комиссия 0.5%', 'комиссия 0.3%', '2026-07-12',
             '2026-07-12 04:00:00', 'bank-direct'),
            (13, 5, 'Т-Банк', 'deposits', 'СмартВклад', 'new_rate',
             '10.5', '12.12', '2026-07-15', '2026-07-15 04:00:00',
             'sravni.ru');

        INSERT OR REPLACE INTO alerts
            (id, change_id, severity, message, acknowledged, created_at)
        VALUES
            (1, 13, 'warning', '💱 Т-Банк · СмартВклад: ставка 10.5 → 12.12',
             0, '2026-07-15 04:00:01'),
            (2, 12, 'warning',
             '📝 ВТБ · СмартВклад Плюс: условия изменились', 0,
             '2026-07-12 04:00:01'),
            (3, 10, 'warning', '💱 ВТБ · Максимальный доход: ставка 14.0 → 14.5',
             1, '2026-07-14 04:00:01');
    """)
    conn.commit()
    conn.close()

    # Seed admin invite so role='admin' tests can register without a
    # separate /start-with-code path (mirrors the Phase 2 fixture).
    conn = sqlite3.connect(db_path)
    conn.execute(
        """INSERT OR REPLACE INTO telegram_invite_codes
           (code, role, created_by, notes) VALUES (?, 'admin', 'test', 'phase3a')""",
        ("PHASE3A_ADMIN_INVITE",),
    )
    conn.commit()
    conn.close()
    return db_path


def _session() -> MagicMock:
    s = MagicMock()
    r = MagicMock()
    r.status_code = 200
    r.json.return_value = {"ok": True, "result": {}}
    r.text = "{}"
    s.post.return_value = r
    return s


class Phase3ACommandHelpers(unittest.TestCase):
    """Pure-function tests for telegram_commands module (no dispatcher)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = _setup_db(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_lookup_rate_by_bank_returns_all_matches_sorted(self):
        matches = tc.lookup_rate("ВТБ", db_path=self.db)
        self.assertGreaterEqual(len(matches), 2)
        banks = {m.bank for m in matches}
        self.assertTrue(all(b == "ВТБ" for b in banks))
        self.assertTrue(all(m.matched_on in ("bank", "both") for m in matches))

    def test_lookup_rate_by_product_name_is_case_insensitive(self):
        matches = tc.lookup_rate("смартвклад", db_path=self.db)
        self.assertGreaterEqual(len(matches), 1)
        names = [m.product_name for m in matches]
        self.assertTrue(any("мартВклад" in n for n in names))

    def test_lookup_rate_empty_query_returns_empty(self):
        self.assertEqual(tc.lookup_rate("", db_path=self.db), [])
        self.assertEqual(tc.lookup_rate("   ", db_path=self.db), [])

    def test_lookup_rate_no_match_returns_empty(self):
        self.assertEqual(tc.lookup_rate("нет-такого-банка-xyzabc", db_path=self.db), [])

    def test_format_rate_card_includes_history(self):
        matches = tc.lookup_rate("Максимальный доход", db_path=self.db)
        self.assertEqual(len(matches), 1)
        card = tc.format_rate_card(matches[0], db_path=self.db)
        self.assertIn("14.5", card)
        self.assertIn("ВТБ", card)
        self.assertIn("Максимальный доход", card)
        self.assertIn("new_rate", card)
        self.assertIn("Последние изменения", card)

    def test_format_rate_ambiguous_returns_keyboard(self):
        matches = tc.lookup_rate("ВТБ", db_path=self.db)
        body = tc.format_rate_ambiguous(matches)
        kb = tc.format_rate_ambiguous_keyboard(matches)
        self.assertIn("Найдено", body)
        self.assertGreater(len(kb["inline_keyboard"]), 0)
        first_cb = kb["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(first_cb.startswith(tc.RATE_PICK_PREFIX))

    def test_recent_alerts_with_no_filters_returns_descending(self):
        result = tc.recent_alerts(limit=10, db_path=self.db)
        self.assertEqual(result["total"], 3)
        self.assertEqual(len(result["items"]), 3)
        ids = [it["id"] for it in result["items"]]
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_recent_alerts_severity_filter(self):
        result = tc.recent_alerts(severity="warning", limit=10, db_path=self.db)
        self.assertEqual(result["total"], 3)
        result_info = tc.recent_alerts(severity="info", limit=10, db_path=self.db)
        self.assertEqual(result_info["total"], 0)

    def test_recent_alerts_bank_filter(self):
        result = tc.recent_alerts(bank="ВТБ", limit=10, db_path=self.db)
        banks = {it["bank"] for it in result["items"] if it["bank"]}
        self.assertTrue(banks)
        self.assertTrue(all("ВТБ" in b for b in banks))

    def test_recent_alerts_offset_pagination(self):
        page1 = tc.recent_alerts(limit=2, offset=0, db_path=self.db)
        page2 = tc.recent_alerts(limit=2, offset=2, db_path=self.db)
        self.assertEqual(page1["total"], 3)
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual(len(page2["items"]), 1)
        ids1 = [it["id"] for it in page1["items"]]
        ids2 = [it["id"] for it in page2["items"]]
        self.assertNotEqual(ids1, ids2)

    def test_compliance_ok_text(self):
        result = tc.compliance_check_text(
            "Сегодня мы открываем новый офис на Невском проспекте.",
            db_path=self.db,
        )
        self.assertEqual(result["level"], "ok")
        self.assertEqual(result["rule_count"], 54)

    def test_compliance_warn_text_for_block_pattern(self):
        # Compliance rules include a "block" regex (e.g. "гарантированная доходность")
        result = tc.compliance_check_text(
            "Гарантированная доходность 30% годовых без риска по вкладу",
            db_path=self.db,
        )
        self.assertIn(result["level"], ("warn", "block"))
        self.assertGreater(len(result.get("flags") or []), 0)

    def test_compliance_empty_text_returns_error_envelope(self):
        result = tc.compliance_check_text("", db_path=self.db)
        self.assertEqual(result["level"], "error")
        self.assertEqual(result["error"], "empty")

    def test_compliance_too_long_returns_error_envelope(self):
        result = tc.compliance_check_text("a" * 100_001, db_path=self.db)
        self.assertEqual(result["level"], "error")
        self.assertEqual(result["error"], "too_long")

    def test_compliance_card_renders_disclaimer_and_rule_count(self):
        result = tc.compliance_check_text(
            "Гарантированная доходность 30% годовых",
            db_path=self.db,
        )
        card = tc.format_compliance_card(result)
        self.assertIn("Compliance pre-check", card)
        self.assertIn("правил", card.lower())
        self.assertIn("не является юридическим заключением", card)


class Phase3ADispatcher(unittest.TestCase):
    """End-to-end dispatcher tests with fake Telegram updates."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = _setup_db(Path(self.tmp.name))
        self.user_id = 1001
        ta.register(telegram_id=self.user_id, role="sales", db_path=self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def ctx(self):
        transport = tt.TelegramTransport(
            token=FAKE_TOKEN,
            requests_session=_session(),
        )
        ctx = tb.BotCtx(transport=transport, db_path=self.db)
        ctx.outbound: list[dict] = []
        ctx.acks: list[str] = []

        def send(chat_id, text, **kwargs):
            ctx.outbound.append({"chat_id": chat_id, "text": text, **kwargs})
            return [{"ok": True, "result": {"message_id": len(ctx.outbound)}}]

        def ack(callback_id):
            ctx.acks.append(callback_id)

        ctx.send = send
        ctx.ack_callback = ack
        return ctx

    @staticmethod
    def msg(update_id, telegram_id, text):
        return tt.Update.from_payload({
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "from": {"id": telegram_id, "username": "tester",
                         "first_name": "Tester"},
                "chat": {"id": telegram_id},
                "text": text,
            },
        })

    @staticmethod
    def cb(update_id, telegram_id, callback_data):
        return tt.Update.from_payload({
            "update_id": update_id,
            "callback_query": {
                "id": f"cb-{update_id}",
                "from": {"id": telegram_id},
                "data": callback_data,
                "message": {"message_id": update_id, "chat": {"id": telegram_id}},
            },
        })

    def test_unregistered_user_gets_start_prompt(self):
        ctx = self.ctx()
        # fresh DB, no user
        new_tmp = tempfile.TemporaryDirectory()
        new_db = _setup_db(Path(new_tmp.name))
        ctx.db_path = new_db
        try:
            tb.dispatch(self.msg(1, 9999, "/rate ВТБ"), ctx)
            self.assertEqual(len(ctx.outbound), 1)
            self.assertIn("/start", ctx.outbound[0]["text"])
        finally:
            new_tmp.cleanup()

    def test_rate_with_no_arg_returns_usage_hint(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(2, self.user_id, "/rate"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        self.assertIn("Примеры", ctx.outbound[0]["text"])

    def test_rate_single_match_returns_card_with_history(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(3, self.user_id, "/rate Максимальный доход"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        body = ctx.outbound[0]["text"]
        self.assertIn("14.5", body)
        self.assertIn("ВТБ", body)
        self.assertIn("Максимальный доход", body)
        self.assertIn("Последние изменения", body)

    def test_rate_ambiguous_match_returns_keyboard(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(4, self.user_id, "/rate ВТБ"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        body = ctx.outbound[0]["text"]
        markup = ctx.outbound[0]["reply_markup"]
        self.assertIn("Найдено", body)
        self.assertIsNotNone(markup)
        self.assertGreater(len(markup["inline_keyboard"]), 0)
        cb = markup["inline_keyboard"][0][0]["callback_data"]
        self.assertTrue(cb.startswith(tc.RATE_PICK_PREFIX))

    def test_rate_pick_callback_renders_chosen_card(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(5, self.user_id, "/rate ВТБ"), ctx)
        cb_data = ctx.outbound[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        ctx.outbound.clear()
        tb.dispatch(self.cb(6, self.user_id, cb_data), ctx)
        self.assertGreater(len(ctx.outbound), 0)
        body = ctx.outbound[0]["text"]
        self.assertIn("ВТБ", body)
        # The callback ack must have been recorded for Telegram to
        # dismiss the button spinner.
        self.assertEqual(len(ctx.acks), 1)
        self.assertTrue(ctx.acks[0].startswith("cb-"))

    def test_rate_no_match_returns_polite_empty(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(7, self.user_id, "/rate нет-такого-банка-xyzabc"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        self.assertIn("ничего не нашёл", ctx.outbound[0]["text"])

    def test_alert_no_filters_returns_recent(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(8, self.user_id, "/alert"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        body = ctx.outbound[0]["text"]
        self.assertIn("Всего: 3", body)
        self.assertIn("warning", body)

    def test_alert_with_severity_filter(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(9, self.user_id, "/alert warning"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        body = ctx.outbound[0]["text"]
        self.assertIn("severity", body)
        self.assertIn("warning", body)

    def test_alert_with_bank_filter(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(10, self.user_id, "/alert ВТБ"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        body = ctx.outbound[0]["text"]
        self.assertIn("ВТБ", body)

    def test_alert_no_args_no_data_returns_empty_message(self):
        # Use a fresh DB without alerts to exercise the empty path.
        new_tmp = tempfile.TemporaryDirectory()
        new_db = _setup_db(Path(new_tmp.name))
        conn = sqlite3.connect(new_db)
        conn.execute("DELETE FROM alerts")
        conn.commit()
        conn.close()
        ctx = self.ctx()
        ctx.db_path = new_db
        ta.register(
            telegram_id=2002, role="admin",
            invite_code="PHASE3A_ADMIN_INVITE", db_path=new_db,
        )
        tb.dispatch(self.msg(11, 2002, "/alert"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        body = ctx.outbound[0]["text"]
        # Handler emits a "пока нет" preamble; either spelling is acceptable.
        self.assertTrue("пусто" in body or "пока нет" in body,
                        msg=f"unexpected empty body: {body!r}")
        new_tmp.cleanup()

    def test_alert_pagination_offset(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(12, self.user_id, "/alert 2"), ctx)
        body = ctx.outbound[0]["text"]
        self.assertIn("Всего: 3", body)
        # When offset > 0 lands on a partial tail page, the response
        # invites the next offset (= current_offset + len(items)).
        # We don't assert the literal "offset=2" string — the handler
        # does not echo the request offset back to the user.
        self.assertIn("Показать ещё", body)

    def test_compliance_no_arg_returns_usage(self):
        ctx = self.ctx()
        tb.dispatch(self.msg(13, self.user_id, "/compliance"), ctx)
        self.assertEqual(len(ctx.outbound), 1)
        self.assertIn("Пример", ctx.outbound[0]["text"])

    def test_compliance_clean_text_returns_ok(self):
        ctx = self.ctx()
        tb.dispatch(
            self.msg(14, self.user_id,
                     "/compliance Открытие нового офиса 1 сентября"),
            ctx,
        )
        self.assertEqual(len(ctx.outbound), 1)
        body = ctx.outbound[0]["text"]
        self.assertIn("Compliance pre-check", body)
        self.assertIn("ok", body)

    def test_compliance_block_pattern_triggers_flag(self):
        ctx = self.ctx()
        tb.dispatch(
            self.msg(15, self.user_id,
                     "/compliance Гарантированная доходность 30% годовых"),
            ctx,
        )
        self.assertEqual(len(ctx.outbound), 1)
        body = ctx.outbound[0]["text"]
        self.assertIn("Флаги", body)
        # Disclaimer must always be present for honesty
        self.assertIn("не является юридическим заключением", body)

    def test_role_admin_also_works(self):
        ta.register(
            telegram_id=3003, role="admin",
            invite_code="PHASE3A_ADMIN_INVITE", db_path=self.db,
        )
        ctx = self.ctx()
        tb.dispatch(self.msg(16, 3003, "/rate Альфа"), ctx)
        body = ctx.outbound[0]["text"]
        self.assertIn("Альфа-Банк", body)

    def test_role_product_also_works(self):
        ta.register(telegram_id=4004, role="product", db_path=self.db)
        ctx = self.ctx()
        tb.dispatch(self.msg(17, 4004, "/alert"), ctx)
        body = ctx.outbound[0]["text"]
        self.assertIn("Всего: 3", body)

    def test_dispatch_routes_rate_alert_compliance_via_bot_command(self):
        ctx = self.ctx()
        # /rate@BotName (group chat form) — make sure @bot routing works.
        tb.dispatch(self.msg(18, self.user_id, "/rate@SomeBot ВТБ"), ctx)
        self.assertIn("Найдено", ctx.outbound[0]["text"])


if __name__ == "__main__":
    unittest.main()