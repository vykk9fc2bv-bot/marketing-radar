"""Phase 9 Telegram bot tests — role-targeted push notifications.

Covers:
- classify_event_to_kind matrix (event_type → notification_kind)
- recipients_for: full 4 × 11 = 44-case routing matrix
- build_message: HTML escaping, length, button structure
- should_digest / format_digest: threshold, top-3, +N other
- dispatch: dedup check, INSERT success, transport failure → status='failed'
- dispatch_digest: one sendMessage per role, dedup via (kind, date, role)
- cumulative_for_date: end-to-end integration with multi-kind items
- DB integrity: UNIQUE (event_id, notification_kind, telegram_id)
- pseudo-id stability (digest_id, promo_event_id, etc.)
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

import app.services.telegram_auth as ta  # noqa: E402
import app.services.telegram_notifications as tn  # noqa: E402
from app.services.telegram_notifications import (  # noqa: E402
    EVENT_TYPE_TO_KIND,
    NEG_DIGEST_BASE,
    NEG_PROMO,
    NEG_SCRIPT,
    NEG_WINBACK,
    NOTIFICATION_KINDS,
    ROUTING_MATRIX,
    _digest_event_id,
    _promo_event_id,
    _script_event_id,
    _winback_event_id,
    build_message,
    classify_event_to_kind,
    format_digest,
    recipients_for,
    should_digest,
)
from data._migrate_phase6_telegram_bot import ensure_phase6_schema  # noqa: E402
from data._migrate_phase9_event_notifications import ensure_phase9_schema  # noqa: E402
from app.database import SCHEMA_SQL  # noqa: E402


# ============================================================ Fixtures


class _RecordingTransport:
    """In-memory transport that records every send.

    Configurable success/failure modes; the default succeeds every call.
    """

    def __init__(self, *, fail: bool = False, fail_message: str = "chat not found"):
        self.calls: list[dict] = []
        self._fail = fail
        self._fail_message = fail_message
        self._next_id = 100

    def __call__(self, *, chat_id, text, parse_mode=None, reply_markup=None, **_kwargs):
        self.calls.append({
            "chat_id": int(chat_id),
            "text": text,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
        })
        if self._fail:
            return {"ok": False, "error": "transport_error",
                    "description": self._fail_message}
        self._next_id += 1
        return {
            "ok": True,
            "result": {
                "chat_id": int(chat_id),
                "message_id": self._next_id,
                "text": text[:50],
            },
        }


def _setup_db(tmpdir: Path) -> Path:
    """Fresh DB with Phase 6 + Phase 9 schemas + a 4-role user roster."""
    db_path = tmpdir / "phase9.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA_SQL)
    # The events table is created by Sprint 2.5b migration; the production
    # SCHEMA_SQL predates that migration. Create a minimal version here so
    # cumulative_for_date tests can seed events without importing the
    # Sprint 2.5b migration (which is out of Phase 9 scope).
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS events (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type          TEXT NOT NULL,
            bank                TEXT,
            category            TEXT,
            product_name        TEXT,
            anchor_kind         TEXT,
            anchor_key          TEXT,
            anchor_date         TEXT,
            severity            TEXT,
            message             TEXT,
            payload_json        TEXT,
            source_change_id    INTEGER,
            source_promo_id     INTEGER,
            status              TEXT DEFAULT 'open',
            detected_at         TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS promo_campaigns (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            competitor_bank     TEXT NOT NULL,
            product_type        TEXT NOT NULL,
            description         TEXT,
            start_date          DATE,
            end_date            DATE,
            source_url          TEXT,
            product_name        TEXT,
            stage               TEXT DEFAULT 'unknown',
            status              TEXT DEFAULT 'active'
        );
    """)
    ensure_phase6_schema(conn)
    ensure_phase9_schema(conn)
    conn.executescript("""
        INSERT INTO users (id, username, password_hash, role, full_name, created_at)
        VALUES
            (1, 'admin', 'fake_hash', 'admin', 'Admin User', '2026-01-01'),
            (2, 'product', 'fake_hash', 'product', 'Product User', '2026-01-01'),
            (3, 'sales', 'fake_hash', 'sales', 'Sales User', '2026-01-01'),
            (4, 'marketing', 'fake_hash', 'marketing', 'Marketing User', '2026-01-01');

        INSERT INTO telegram_users
            (telegram_id, username, full_name, role,
             admin_invite_code_used, is_active, created_at, updated_at)
        VALUES
            (101, 'admin', 'A', 'admin', NULL, 1, '2026-07-01', '2026-07-01'),
            (102, 'product', 'P', 'product', NULL, 1, '2026-07-01', '2026-07-01'),
            (103, 'sales', 'S', 'sales', NULL, 1, '2026-07-01', '2026-07-01'),
            (104, 'marketing', 'M', 'marketing', NULL, 1, '2026-07-01', '2026-07-01'),
            (105, 'inactive', 'X', 'product', NULL, 0, '2026-07-01', '2026-07-01');
    """)
    conn.commit()
    conn.close()
    return db_path


# ============================================================ Phase9A — classify_event_to_kind


class Phase9AClassifyEvent(unittest.TestCase):
    """event_type → notification_kind mapping, including unknown fallback."""

    def test_rate_hike_maps_to_itself(self):
        self.assertEqual(classify_event_to_kind({"event_type": "rate_hike"}), "rate_hike")

    def test_rate_cut_maps_to_itself(self):
        self.assertEqual(classify_event_to_kind({"event_type": "rate_cut"}), "rate_cut")

    def test_new_product_launched_becomes_new_product(self):
        self.assertEqual(
            classify_event_to_kind({"event_type": "new_product_launched"}),
            "new_product",
        )

    def test_product_discontinued_maps_to_itself(self):
        self.assertEqual(
            classify_event_to_kind({"event_type": "product_discontinued"}),
            "product_discontinued",
        )

    def test_promo_ending_soon_becomes_promo_ending(self):
        self.assertEqual(
            classify_event_to_kind({"event_type": "promo_ending_soon"}),
            "promo_ending",
        )

    def test_negative_sentiment_spike_maps_to_itself(self):
        self.assertEqual(
            classify_event_to_kind({"event_type": "negative_sentiment_spike"}),
            "negative_sentiment_spike",
        )

    def test_unknown_event_type_returns_empty(self):
        """Unknown event_types must NOT raise — the daily chain must keep going."""
        self.assertEqual(classify_event_to_kind({"event_type": "future_event_type"}), "")

    def test_cashback_changed_routes_to_new_product(self):
        """cashback_changed is not in the canonical matrix; the dispatcher's
        pipeline groups it with new_product tax."""
        self.assertEqual(
            classify_event_to_kind({"event_type": "cashback_changed"}),
            "new_product",
        )

    def test_accepts_sqlite_row(self):
        """Caller may pass a sqlite3.Row (Phase 9 reads from the events table)."""
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row  # ensure fetchone returns Row, not tuple
        conn.execute(
            "CREATE TABLE x (event_type TEXT, severity TEXT, message TEXT)"
        )
        conn.execute(
            "INSERT INTO x VALUES ('rate_hike', 'warning', 'ВТБ: 10→12')"
        )
        row = conn.execute("SELECT * FROM x").fetchone()
        self.assertEqual(classify_event_to_kind(row), "rate_hike")
        conn.close()

    def test_all_event_types_in_matrix(self):
        """Reverse guard: every event_type in EVENT_TYPE_TO_KIND must map to a kind."""
        for et in EVENT_TYPE_TO_KIND:
            self.assertIn(EVENT_TYPE_TO_KIND[et], NOTIFICATION_KINDS)


# ============================================================ Phase9B — recipients routing matrix


class Phase9BRecipients(unittest.TestCase):
    """Full 4 × 11 = 44-case routing matrix check."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_routing_matrix(self):
        """For every (kind, role) tuple, decide: should this user receive?"""
        for kind in NOTIFICATION_KINDS:
            allowed = set(ROUTING_MATRIX[kind])
            for role in ("admin", "product", "sales", "marketing"):
                expected = role in allowed
                rows = recipients_for(kind, db_path=self.db_path,
                                     roles_override=[role])
                got = any(int(r["telegram_id"]) != 0 for r in rows)
                if expected:
                    self.assertEqual(
                        len(rows), 1,
                        f"{kind}/{role}: expected 1 recipient, got {len(rows)}",
                    )
                    self.assertEqual(rows[0]["role"], role)
                else:
                    self.assertEqual(
                        len(rows), 0,
                        f"{kind}/{role}: expected 0 recipients, got {len(rows)}",
                    )

    def test_inactive_users_excluded(self):
        """``is_active=0`` users must not receive anything."""
        for kind in NOTIFICATION_KINDS:
            rows = recipients_for(kind, db_path=self.db_path)
            for r in rows:
                self.assertNotEqual(int(r["telegram_id"]), 105,
                                   "inactive user 105 leaked into recipients")

    def test_admin_always_in_matrix_somewhere(self):
        """Admin is the oversight role and lives in every routing row."""
        for kind in NOTIFICATION_KINDS:
            self.assertIn(
                "admin", ROUTING_MATRIX[kind],
                f"admin missing from ROUTING_MATRIX[{kind!r}]",
            )

    def test_routing_matrix_shape(self):
        """11 kinds × at least 1 role each = at least 11 entries."""
        self.assertEqual(len(ROUTING_MATRIX), len(NOTIFICATION_KINDS))
        for kind, roles in ROUTING_MATRIX.items():
            self.assertGreaterEqual(len(roles), 1)
            for r in roles:
                self.assertIn(r, ("admin", "product", "sales", "marketing"))

    def test_unknown_kind_returns_empty(self):
        rows = recipients_for("definitely_not_a_kind", db_path=self.db_path)
        self.assertEqual(rows, [])

    def test_roles_override_intersects_with_matrix(self):
        """Override is an intersection filter, not a bypass.

        compliance_block → {admin} only; override=(marketing,) yields the
        empty intersection. This is the production semantics for the
        dispatch_digest per-role loop and prevents accidental widenings.
        """
        rows = recipients_for(
            "compliance_block",
            db_path=self.db_path,
            roles_override=("marketing",),
        )
        self.assertEqual(rows, [])


# ============================================================ Phase9C — build_message


class Phase9CBuildMessage(unittest.TestCase):

    def test_includes_bank_and_severity_icon(self):
        out = build_message(
            "rate_hike",
            {
                "bank": "ВТБ",
                "product_name": "Максимальный доход",
                "severity": "warning",
                "message": "ставка 10→12",
            },
        )
        self.assertIn("ВТБ", out["text"])
        self.assertIn("Максимальный доход", out["text"])
        self.assertIn("ставка 10→12", out["text"])
        self.assertIn("Повышение ставки", out["text"])

    def test_html_escapes_specials(self):
        """User-supplied text must not break HTML parse_mode."""
        out = build_message(
            "new_product",
            {
                "bank": "Альфа&Co",
                "product_name": "<script>alert(1)</script>",
                "severity": "info",
                "message": "5 < 10",
            },
        )
        self.assertIn("Альфа&amp;Co", out["text"])
        self.assertIn("&lt;script&gt;", out["text"])
        self.assertIn("5 &lt; 10", out["text"])
        self.assertNotIn("<script>", out["text"])

    def test_opportunity_T7_marked_urgent(self):
        out = build_message("opportunity_T7", {"bank": "ВТБ", "message": "test"})
        self.assertIn("срочно", out["text"].lower())

    def test_compliance_block_has_critical_icon(self):
        out = build_message("compliance_block", {"bank": "Альфа", "message": "ok"})
        self.assertIn("🚫", out["text"])

    def test_buttons_present_for_actionable_kinds(self):
        for kind in ("opportunity_T30", "opportunity_T14", "opportunity_T7",
                     "rate_hike", "rate_cut", "new_product",
                     "product_discontinued", "promo_ending", "compliance_block"):
            with self.subTest(kind=kind):
                out = build_message(kind, {"bank": "ВТБ"})
                self.assertIsInstance(out["buttons"], list)

    def test_text_length_under_telegram_limit(self):
        """Even with absurdly long message, text stays under 4096."""
        out = build_message("rate_hike", {
            "bank": "X" * 5000,
            "message": "Y" * 5000,
        })
        self.assertLessEqual(len(out["text"]), 4096)


# ============================================================ Phase9C.2 — negative_sentiment_spike themes

class Phase9CSpikeThemes(unittest.TestCase):
    """Sprint 45 #2: build_message for negative_sentiment_spike must surface
    the actual review themes + snippets so the recipient sees WHAT
    customers wrote, not only the metric line."""

    def setUp(self):
        tmpdir = Path(tempfile.mkdtemp(prefix="phase9-spike-"))
        self.db_path = _setup_db(tmpdir)
        conn = sqlite3.connect(self.db_path)
        # Seed 3 negative СберБанк reviews inside the 7-day window, plus
        # 1 OLD review outside it to verify the window filter, plus 1
        # negative review for a DIFFERENT bank to verify the bank filter.
        now_iso = "2026-07-20T12:00:00"
        rows = [
            # (source, ext_id, bank, score, published, title, text)
            ("sravni.ru", "ext_izs", "СберБанк", -1.00, "2026-07-19T15:38:08",
             "Сбербанк цинично обманул по ИЖС",
             "Являюсь заемщиком Сбербанка по ИЖС: сначала одобрили транш, "
             "потом в офисе заблокировали выдачу. Подробности изложу позже."),
            ("sravni.ru", "ext_hudshiy", "СберБанк", -0.93, "2026-07-17T13:39:20",
             "Худший банк",
             "Мало того что год назад не дали внятного объяснения по поводу "
             "ограничения в их банке, хотя делал запросы ЦБ. Сейчас снова "
             "отказывают по 115-ФЗ без объяснений причин."),
            ("sravni.ru", "ext_blk_karta", "СберБанк", -0.89, "2026-07-15T04:19:11",
             "Как Сбербанк не закрывает забл. Карты",
             "При возникновении просрочки списали за сопровождение неактивного "
             "счета ежегодно по 300р. Не закрывают заблокированные карты уже "
             "больше года, отказывают в расторжении."),
            # OLD review (outside 7-day window from 2026-07-20)
            ("sravni.ru", "ext_old", "СберБанк", -0.99, "2026-06-01T12:00:00",
             "СТАРЫЙ ОТЗЫВ НЕ В ОКНЕ",
             "Этот отзыв был оставлен 50 дней назад и не должен попасть в "
             "новый 7-дневный алерт."),
            # Different bank: should NOT appear when querying СберБанк
            ("sravni.ru", "ext_alfa", "Альфа-Банк", -0.85, "2026-07-18T08:00:00",
             "Жалоба на Альфа-Банк",
             "Эта жалоба принадлежит другому банку и не должна попасть в "
             "сообщение про СберБанк."),
        ]
        for source, ext_id, bank, score, published, title, text in rows:
            conn.execute(
                """INSERT INTO sentiment_signals
                   (source, external_id, bank_name, signal_type, title,
                    signal_text, sentiment_score, sentiment_label,
                    sentiment_confidence, published_at, fetched_at)
                   VALUES (?, ?, ?, 'review', ?, ?, ?, 'negative',
                           0.95, ?, ?)""",
                (source, ext_id, bank, title, text, score,
                 f"{published}", now_iso),
            )
        conn.commit()
        conn.close()

    def _spike_event(self, bank: str = "СберБанк",
                     anchor_date: str = "2026-07-20",
                     lookback_days: int = 7) -> dict:
        return {
            "bank": bank,
            "anchor_date": anchor_date,
            "payload_json": json.dumps({
                "negative_count": 3,
                "avg_score": -0.94,
                "lookback_days": lookback_days,
                "threshold": -0.35,
            }),
            "message": (
                f"{bank} · всплеск негативных отзывов: 3 за {lookback_days} дн. "
                f"(средний sentiment -0.94)"
            ),
        }

    def test_themes_section_appears_with_top_titles(self):
        out = build_message(
            "negative_sentiment_spike",
            self._spike_event(),
            db_path=self.db_path,
        )
        text = out["text"]
        # Metric line stays intact
        self.assertIn("всплеск негативных отзывов", text)
        self.assertIn("СберБанк", text)
        # New themes + snippets tail
        self.assertIn("Темы жалоб:", text)
        self.assertIn("Что пишут:", text)
        # Top-3 most-negative titles appear
        self.assertIn("ИЖС", text)
        self.assertIn("Худший банк", text)
        self.assertIn("забл. Карты", text)

    def test_window_excludes_signals_outside_lookback(self):
        out = build_message(
            "negative_sentiment_spike",
            self._spike_event(),
            db_path=self.db_path,
        )
        self.assertNotIn("СТАРЫЙ ОТЗЫВ", out["text"])

    def test_different_bank_signals_not_bleed_in(self):
        out = build_message(
            "negative_sentiment_spike",
            self._spike_event(),
            db_path=self.db_path,
        )
        self.assertNotIn("Жалоба на Альфа-Банк", out["text"])

    def test_no_matching_signals_returns_metric_only(self):
        """Bank without signals in window → metric line stays, themes
        section is omitted (graceful degradation, not a crash)."""
        out = build_message(
            "negative_sentiment_spike",
            self._spike_event(bank="Тинькофф"),
            db_path=self.db_path,
        )
        text = out["text"]
        self.assertIn("всплеск", text.lower())
        self.assertIn("Тинькофф", text)
        self.assertNotIn("Темы жалоб:", text)
        self.assertNotIn("Что пишут:", text)

    def test_snippet_format_includes_score(self):
        out = build_message(
            "negative_sentiment_spike",
            self._spike_event(),
            db_path=self.db_path,
        )
        # Each snippet line: «…» (sentiment -1.00)
        import re as _re
        self.assertRegex(
            out["text"],
            _re.compile(r"«[^»]+»\s*\(sentiment\s+-?\d+\.\d{2}\)"),
        )

    def test_total_length_under_telegram_limit(self):
        """Even with full themes + snippets, total stays under 4096."""
        out = build_message(
            "negative_sentiment_spike",
            self._spike_event(),
            db_path=self.db_path,
        )
        self.assertLessEqual(len(out["text"]), 4096)

    def test_unknown_bank_degrades_without_db_error(self):
        """A bank name that doesn't exist in sentiment_signals must
        silently yield the metric-only message — no exception, no crash."""
        out = build_message(
            "negative_sentiment_spike",
            self._spike_event(bank="НесуществующийБанк"),
            db_path=self.db_path,
        )
        self.assertIn("НесуществующийБанк", out["text"])
        self.assertNotIn("Темы жалоб:", out["text"])


# ============================================================ Phase9D — should_digest / format_digest


class Phase9DShouldDigest(unittest.TestCase):

    def test_under_threshold_does_not_digest(self):
        self.assertFalse(should_digest([{} for _ in range(10)]))
        self.assertFalse(should_digest([{}]))
        self.assertFalse(should_digest([]))

    def test_over_threshold_digests(self):
        self.assertTrue(should_digest([{} for _ in range(11)]))
        self.assertTrue(should_digest([{} for _ in range(50)]))

    def test_threshold_is_a_kwarg(self):
        self.assertTrue(should_digest([{}] * 6, threshold=5))
        self.assertFalse(should_digest([{}] * 6, threshold=10))


class Phase9EFormatDigest(unittest.TestCase):

    def test_top_three_items_rendered(self):
        items = [
            {"bank": "ВТБ", "product_name": f"P{i}", "message": f"m{i}"}
            for i in range(15)
        ]
        out = format_digest("rate_hike", items, "2026-07-16", "admin")
        self.assertIn("1.", out["text"])
        self.assertIn("2.", out["text"])
        self.assertIn("3.", out["text"])
        self.assertIn("+12", out["text"])

    def test_exact_threshold_no_digest_marker(self):
        items = [{"bank": "X"} for _ in range(10)]
        out = format_digest("new_product", items, "2026-07-16", "product")
        self.assertNotIn("+0", out["text"])

    def test_summary_includes_role_and_date(self):
        items = [{"bank": "ВТБ", "message": "x"}]
        out = format_digest("rate_hike", items, "2026-07-16", "admin")
        self.assertIn("2026-07-16", out["text"])
        self.assertIn("admin", out["text"])

    def test_empty_items_returns_empty_text(self):
        out = format_digest("rate_hike", [], "2026-07-16", "admin")
        self.assertEqual(out["text"], "")
        self.assertEqual(out["buttons"], [])

    def test_each_kind_has_a_title(self):
        for kind in NOTIFICATION_KINDS:
            with self.subTest(kind=kind):
                out = format_digest(kind, [{"bank": "ВТБ"}], "2026-07-16", "admin")
                self.assertNotEqual(out["text"], "")

    def test_featured_product_id_renders_working_callback(self):
        """Sprint 38c: button opens real product card via RATE_PICK:<id>."""
        out = format_digest(
            "rate_hike",
            [{"bank": "ВТБ", "product_name": "Вклад Премиум"}],
            "2026-07-16", "admin",
            featured_product_id=42,
        )
        self.assertEqual(len(out["buttons"]), 1)
        self.assertEqual(out["buttons"][0]["text"], "📊 Открыть карточку")
        self.assertEqual(out["buttons"][0]["callback_data"], "RATE_PICK:42")

    def test_no_featured_product_omits_button(self):
        """Empty/missing featured_product_id -> honest no-button (no misleading CTA)."""
        out = format_digest(
            "rate_hike",
            [{"bank": "ВТБ"}], "2026-07-16", "admin",
        )
        self.assertEqual(out["buttons"], [])
        # Same when explicitly None
        out2 = format_digest(
            "rate_hike",
            [{"bank": "ВТБ"}], "2026-07-16", "admin",
            featured_product_id=None,
        )
        self.assertEqual(out2["buttons"], [])


# ============================================================ Phase9F — dispatch


class Phase9FDispatch(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_dispatch_sends_to_all_matching_roles(self):
        """rate_hike → admin + product + marketing (3 active users)."""
        transport = _RecordingTransport()
        item = {"bank": "ВТБ", "product_name": "X", "severity": "warning",
                "message": "10→12"}
        res = tn.dispatch("rate_hike", 100, item, transport_send=transport,
                          db_path=self.db_path)
        # admin (101), product (102), marketing (104) → 3 recipients.
        self.assertEqual(res["recipients_total"], 3)
        self.assertEqual(len(res["sent"]), 3)
        self.assertEqual(len(res["skipped"]), 0)
        self.assertEqual(len(res["failed"]), 0)
        self.assertEqual(len(transport.calls), 3)

    def test_dispatch_records_row_per_recipient(self):
        transport = _RecordingTransport()
        item = {"bank": "ВТБ", "message": "m"}
        tn.dispatch("rate_hike", 200, item, transport_send=transport,
                    db_path=self.db_path)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT telegram_id, status FROM telegram_event_notifications
               WHERE event_id = 200 AND notification_kind = 'rate_hike'
               ORDER BY telegram_id""",
        ).fetchall()
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertEqual(r["status"], "sent")
        conn.close()

    def test_dispatch_dedup_skips_second_send(self):
        """Re-dispatching same (event_id, kind) → all recipients 'skipped'."""
        transport = _RecordingTransport()
        item = {"bank": "ВТБ", "message": "m"}
        tn.dispatch("rate_hike", 300, item, transport_send=transport,
                    db_path=self.db_path)
        first_calls = len(transport.calls)
        res2 = tn.dispatch("rate_hike", 300, item, transport_send=transport,
                           db_path=self.db_path)
        self.assertEqual(len(transport.calls), first_calls,
                         "second dispatch must not re-send")
        self.assertEqual(len(res2["skipped"]), 3)
        self.assertEqual(len(res2["sent"]), 0)

    def test_dispatch_records_failed_status_on_transport_error(self):
        transport = _RecordingTransport(fail=True)
        item = {"bank": "ВТБ", "message": "m"}
        res = tn.dispatch("rate_hike", 400, item, transport_send=transport,
                          db_path=self.db_path)
        # Each recipient fails once → status='failed' row recorded.
        self.assertEqual(len(res["failed"]), 3)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT status, error FROM telegram_event_notifications
               WHERE event_id = 400 AND notification_kind = 'rate_hike'"""
        ).fetchall()
        self.assertEqual(len(rows), 3)
        for r in rows:
            self.assertEqual(r["status"], "failed")
            self.assertIsNotNone(r["error"])
        conn.close()

    def test_dispatch_unique_constraint_violation_blocks_duplicate_row(self):
        """Direct INSERT with the same triple raises IntegrityError."""
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """INSERT INTO telegram_event_notifications
                   (event_id, notification_kind, telegram_id, role, status)
               VALUES (500, 'rate_hike', 101, 'admin', 'sent')"""
        )
        conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO telegram_event_notifications
                       (event_id, notification_kind, telegram_id, role, status)
                   VALUES (500, 'rate_hike', 101, 'admin', 'sent')"""
            )
            conn.commit()
        conn.close()

    def test_dispatch_passes_inline_keyboard_when_buttons_present(self):
        transport = _RecordingTransport()
        item = {"bank": "ВТБ", "product_name": "X", "severity": "warning",
                "message": "m"}
        tn.dispatch("opportunity_T7", 600, item, transport_send=transport,
                    db_path=self.db_path)
        self.assertEqual(len(transport.calls), 4)  # admin/product/sales/marketing
        for call in transport.calls:
            self.assertIsNotNone(call["reply_markup"])
            self.assertIn("inline_keyboard", call["reply_markup"])


# ============================================================ Phase9G — dispatch_digest


class Phase9GDispatchDigest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_message_per_role(self):
        """Digest path sends 1 message per (kind, date, role), NOT per item."""
        transport = _RecordingTransport()
        items = [{"bank": "ВТБ", "product_name": f"P{i}", "message": f"m{i}"}
                 for i in range(15)]
        res = tn.dispatch_digest(
            "rate_hike", items, "2026-07-16",
            transport_send=transport, db_path=self.db_path,
        )
        # rate_hike → admin + product + marketing → 3 digests
        self.assertEqual(len(res["digests"]), 3)
        # Total messages sent = 3 (not 15*3 = 45)
        self.assertEqual(len(transport.calls), 3)
        for d in res["digests"]:
            self.assertEqual(len(d["sent"]), 1)
            self.assertEqual(d["items_in_digest"], 15)

    def test_digest_dedup_repeat_run(self):
        transport = _RecordingTransport()
        items = [{"bank": "ВТБ", "message": "m"} for _ in range(12)]
        tn.dispatch_digest(
            "rate_hike", items, "2026-07-16",
            transport_send=transport, db_path=self.db_path,
        )
        first = len(transport.calls)
        res2 = tn.dispatch_digest(
            "rate_hike", items, "2026-07-16",
            transport_send=transport, db_path=self.db_path,
        )
        self.assertEqual(len(transport.calls), first)
        for d in res2["digests"]:
            self.assertEqual(len(d["sent"]), 0)
            self.assertEqual(len(d["skipped"]), 1)

    def test_digest_different_date_gets_separate_pseudo_id(self):
        """Same kind+items on different dates get distinct dedup rows."""
        transport = _RecordingTransport()
        items = [{"bank": "ВТБ", "message": "m"} for _ in range(12)]
        tn.dispatch_digest("rate_hike", items, "2026-07-15",
                          transport_send=transport, db_path=self.db_path)
        tn.dispatch_digest("rate_hike", items, "2026-07-16",
                          transport_send=transport, db_path=self.db_path)
        # 3 recipients × 2 dates = 6 messages
        self.assertEqual(len(transport.calls), 6)

    def test_digest_digest_pseudo_id_is_stable(self):
        """Same kind+date+role → same negative pseudo-id across calls."""
        id1 = _digest_event_id("rate_hike", "2026-07-16", "admin")
        id2 = _digest_event_id("rate_hike", "2026-07-16", "admin")
        self.assertEqual(id1, id2)
        self.assertLess(id1, 0)
        self.assertLess(id1, NEG_DIGEST_BASE)

    def test_digest_pseudo_ids_differ_across_kinds(self):
        id1 = _digest_event_id("rate_hike", "2026-07-16", "admin")
        id2 = _digest_event_id("rate_cut", "2026-07-16", "admin")
        self.assertNotEqual(id1, id2)


# ============================================================ Phase9H — cumulative_for_date


class Phase9HCumulative(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = _setup_db(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_cumulative_returns_orchestrator_summary(self):
        """Integration: empty date → empty but valid summary."""
        transport = _RecordingTransport()
        res = tn.cumulative_for_date("2026-07-16", transport_send=transport,
                                     db_path=self.db_path)
        self.assertIn("date", res)
        self.assertIn("status", res)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["total_items"], 0)
        self.assertEqual(res["total_sent"], 0)

    def test_cumulative_dispatches_real_events(self):
        """Seed an event row, run cumulative, verify dispatch hit it."""
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """INSERT INTO events
                   (event_type, bank, category, product_name, anchor_kind,
                    anchor_key, anchor_date, severity, message, payload_json,
                    source_change_id, status, detected_at)
               VALUES ('rate_hike', 'ВТБ', 'deposits', 'МаксДоход', 'product',
                       'МаксДоход', '2026-07-15', 'warning',
                       'ставка 10→12', '{}', NULL, 'open',
                       '2026-07-15 04:00:00')"""
        )
        conn.commit()
        conn.close()
        transport = _RecordingTransport()
        res = tn.cumulative_for_date("2026-07-16", transport_send=transport,
                                     db_path=self.db_path)
        # rate_hike → admin+product+marketing = 3 sent
        self.assertGreater(res["total_sent"], 0)
        self.assertIn("rate_hike", res["dispatch"])
        self.assertEqual(
            len(res["dispatch"]["rate_hike"]["sent"]), 3,
        )

    def test_cumulative_mass_event_triggers_digest(self):
        """11+ events of one kind → digest mode (1 message per role, not 11×n)."""
        conn = sqlite3.connect(self.db_path)
        rows = []
        for i in range(12):
            rows.append((
                "rate_hike", "ВТБ", "deposits", f"P{i}", "product",
                f"P{i}", "2026-07-15", "warning",
                f"ставка {10+i}→{12+i}", "{}", None, "open",
                "2026-07-15 04:00:00",
            ))
        conn.executemany(
            """INSERT INTO events
                   (event_type, bank, category, product_name, anchor_kind,
                    anchor_key, anchor_date, severity, message, payload_json,
                    source_change_id, status, detected_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
        conn.commit()
        conn.close()
        transport = _RecordingTransport()
        res = tn.cumulative_for_date("2026-07-16", transport_send=transport,
                                     db_path=self.db_path)
        self.assertEqual(res["items_by_kind"]["rate_hike"], 12)
        self.assertIn("digests", res["dispatch"]["rate_hike"])
        # rate_hike routing: admin + product + marketing → 3 digests
        self.assertEqual(len(res["dispatch"]["rate_hike"]["digests"]), 3)
        # One Telegram call per digest, not 12 × 3.
        self.assertEqual(len(transport.calls), 3)


# ============================================================ Phase9I — pseudo-id namespaces


class Phase9IPseudoIds(unittest.TestCase):

    def test_promo_event_id_is_negative_and_below_zero(self):
        self.assertEqual(_promo_event_id(1), NEG_PROMO - 1)
        self.assertEqual(_promo_event_id(42), NEG_PROMO - 42)
        self.assertLess(_promo_event_id(1), 0)

    def test_winback_event_id_namespace(self):
        self.assertEqual(_winback_event_id(1), NEG_WINBACK - 1)
        self.assertLess(_winback_event_id(1), NEG_PROMO)

    def test_script_event_id_namespace(self):
        self.assertEqual(_script_event_id(1), NEG_SCRIPT - 1)
        self.assertLess(_script_event_id(1), NEG_WINBACK)

    def test_namespaces_do_not_collide_with_real_events(self):
        """Real events have positive ids; pseudo-ids are always negative."""
        for kind in NOTIFICATION_KINDS:
            id_pos = 12345  # realistic positive event id
            id_neg = _digest_event_id(kind, "2026-07-16", "admin")
            self.assertGreater(id_pos, 0)
            self.assertLess(id_neg, 0)
            # The (event_id, kind, telegram_id) dedup triple is therefore
            # distinct between real and digest rows.
            self.assertNotEqual(id_pos, id_neg)


# ============================================================ Phase9J — bot identity


class Phase9JBotIdentity(unittest.TestCase):

    def test_returns_radar_constant(self):
        """One bot for the Radar today; kind-based sharding is future work."""
        for kind in NOTIFICATION_KINDS:
            with self.subTest(kind=kind):
                self.assertEqual(tn.telegram_bot_id_for_kind(kind), "radar")


if __name__ == "__main__":
    unittest.main()