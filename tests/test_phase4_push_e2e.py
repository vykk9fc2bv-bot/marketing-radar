"""Sprint 35 D4 — Phase 4 push end-to-end test.

Validates the live contract of ``telegram_notifications.dispatch()``:
  * Inserts an active telegram_users row (admin role).
  * Inserts a fresh events row (rate_hike, today).
  * Calls dispatch() with a simulated transport sender.
  * Asserts:
      - ``telegram_event_notifications`` has exactly one row with the
        right (event_id, notification_kind, telegram_id) tuple.
      - The row's status is 'simulated' (we used the simulated sender).
      - The transport sender was invoked with the rendered HTML text
        + the recipient's chat_id.
      - A second dispatch with the same (event_id, kind, telegram_id)
        triple does NOT re-send — the UNIQUE index short-circuits.

Boundary note: ``telegram_delivery_log`` is written by
``telegram_transport.log_delivery`` when the REAL transport layer calls
the Telegram Bot API. ``dispatch()`` itself only writes to
``telegram_event_notifications`` (the outbox). The simulated sender in
this test does not hit the network, so telegram_delivery_log stays
untouched — verifying the boundary between dispatch and the transport
layer, not duplicating the transport-layer log_delivery test.

Uses an isolated temp DB so the live marketing_radar.db is untouched.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path("/Users/dimabragin/Desktop/marketing-radar").resolve()
sys.path.insert(0, str(PROJECT_ROOT))

from app.services import telegram_notifications  # noqa: E402


def _setup_temp_db(db_path: Path) -> None:
    """Create the minimum schema dispatch() needs in a fresh temp DB."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript("""
            CREATE TABLE telegram_users (
                telegram_id            INTEGER PRIMARY KEY,
                username               TEXT,
                full_name              TEXT,
                role                   TEXT NOT NULL
                                        CHECK (role IN ('admin', 'product', 'sales', 'marketing')),
                admin_invite_code_used TEXT,
                is_active              INTEGER NOT NULL DEFAULT 1
                                        CHECK (is_active IN (0, 1)),
                created_at             TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at             TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX idx_telegram_users_role
                ON telegram_users(role) WHERE is_active = 1;

            CREATE TABLE IF NOT EXISTS events (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type      TEXT NOT NULL,
                bank            TEXT,
                category        TEXT,
                product_name    TEXT,
                anchor_kind     TEXT,
                anchor_key      TEXT,
                anchor_date     TEXT,
                severity        TEXT NOT NULL DEFAULT 'info',
                message         TEXT,
                payload_json    TEXT,
                source_change_id INTEGER,
                source_promo_id INTEGER,
                status          TEXT NOT NULL DEFAULT 'open'
                                CHECK (status IN ('open', 'closed', 'superseded')),
                detected_at     TEXT NOT NULL DEFAULT (datetime('now'))
            );

            -- Outbox table pre-created so unknown-kind tests can assert
            -- the table stays empty (dispatch() early-returns before
            -- calling _ensure_notifications_table()).
            CREATE TABLE IF NOT EXISTS telegram_event_notifications (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id            INTEGER NOT NULL,
                notification_kind   TEXT NOT NULL,
                telegram_id         INTEGER NOT NULL,
                message_id          INTEGER,
                role                TEXT,
                sent_at             TEXT DEFAULT (datetime('now')),
                status              TEXT DEFAULT 'pending',
                error               TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_event_notif_dedup
                ON telegram_event_notifications(event_id, notification_kind, telegram_id);
            CREATE INDEX IF NOT EXISTS idx_event_notif_kind_time
                ON telegram_event_notifications(notification_kind, sent_at DESC);
        """)
        conn.commit()
    finally:
        conn.close()


class _RecorderTransport:
    """Simulated sender — records every call without touching the network."""
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, *, chat_id: int, text: str, **_kwargs) -> dict:
        self.calls.append({"chat_id": int(chat_id), "text": text, "kwargs": dict(_kwargs)})
        return {
            "ok": True,
            "result": {"chat_id": int(chat_id), "message_id": 1, "text": text[:50]},
        }

    # dispatch() reads delivery_mode via getattr; 'simulated' triggers the
    # outbox claim path that records status='simulated' instead of
    # status='pending'+live send.
    delivery_mode = "simulated"


class Phase4PushEndToEnd(unittest.TestCase):
    """End-to-end test: INSERT event + INSERT user → dispatch() → outbox row."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="phase4_push_e2e_")
        self.db_path = Path(self.tmpdir) / "test.db"
        _setup_temp_db(self.db_path)

        # Patch DB_PATH so dispatch() targets our temp DB.
        self._original_db_path = telegram_notifications.DB_PATH
        telegram_notifications.DB_PATH = self.db_path

        # Insert an active admin user (admin is in every routing matrix row).
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                """INSERT INTO telegram_users
                       (telegram_id, username, full_name, role, is_active)
                   VALUES (?, ?, ?, ?, 1)""",
                (999001, "e2e_admin", "E2E Admin", "admin"),
            )
            conn.execute(
                """INSERT INTO telegram_users
                       (telegram_id, username, full_name, role, is_active)
                   VALUES (?, ?, ?, ?, 1)""",
                (999002, "e2e_marketing", "E2E Marketing", "marketing"),
            )
            # Insert the test event (rate_hike on СберБанк deposits).
            cur = conn.execute(
                """INSERT INTO events
                       (event_type, bank, category, product_name, severity,
                        message, status, anchor_date)
                   VALUES (?, ?, ?, ?, ?, ?, 'open', date('now'))""",
                (
                    "rate_hike", "СберБанк", "deposits",
                    "СберВклад", "warning",
                    "Ставка по вкладу СберБанк изменилась: 18.0% → 19.5%",
                ),
            )
            self.event_id = int(cur.lastrowid)
            conn.commit()
        finally:
            conn.close()

    def tearDown(self) -> None:
        telegram_notifications.DB_PATH = self._original_db_path
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _outbox_rows(self) -> list[sqlite3.Row]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(
                """SELECT event_id, notification_kind, telegram_id, status,
                          message_id, role, error
                     FROM telegram_event_notifications
                    ORDER BY id"""
            )
            return list(cur.fetchall())
        finally:
            conn.close()

    def test_dispatch_writes_outbox_row_with_correct_tuple(self):
        """dispatch() with simulated transport must claim an outbox row per
        recipient, deduped on (event_id, notification_kind, telegram_id)."""
        transport = _RecorderTransport()

        # rate_hike routes to (admin, product, marketing) per ROUTING_MATRIX.
        # We have 2 active users: admin(999001) and marketing(999002). Both
        # should receive a notification.
        result = telegram_notifications.dispatch(
            "rate_hike",
            self.event_id,
            {
                "bank": "СберБанк",
                "product_name": "СберВклад",
                "severity": "warning",
                "message": "Ставка изменилась 18.0% → 19.5%",
            },
            transport_send=transport,
            db_path=self.db_path,
        )

        # Recipient resolution: 2 active users, both in routing matrix.
        self.assertEqual(result["delivery_mode"], "simulated")
        self.assertEqual(result["recipients_total"], 2)
        self.assertEqual(sorted(result["simulated"]), [999001, 999002])
        self.assertEqual(result["skipped"], [])
        self.assertEqual(result["failed"], [])

        # Outbox rows: exactly 2, one per recipient, both status='simulated'.
        rows = self._outbox_rows()
        self.assertEqual(len(rows), 2)
        tuples = {(r["event_id"], r["notification_kind"], r["telegram_id"])
                  for r in rows}
        self.assertIn((self.event_id, "rate_hike", 999001), tuples)
        self.assertIn((self.event_id, "rate_hike", 999002), tuples)
        for r in rows:
            self.assertEqual(r["status"], "simulated")
            self.assertEqual(r["role"], "admin" if r["telegram_id"] == 999001 else "marketing")

        # Transport was invoked once per recipient with rendered HTML text.
        self.assertEqual(len(transport.calls), 2)
        called_chat_ids = sorted(c["chat_id"] for c in transport.calls)
        self.assertEqual(called_chat_ids, [999001, 999002])
        # Message includes the rate-hike title and bank/product.
        first_text = transport.calls[0]["text"]
        self.assertIn("СберБанк", first_text)
        self.assertIn("СберВклад", first_text)

    def test_dispatch_dedupes_on_repeat_call(self):
        """A second dispatch with the same (event_id, kind, telegram_id)
        MUST NOT re-send — the UNIQUE index on telegram_event_notifications
        short-circuits via _claim_delivery()."""
        transport = _RecorderTransport()
        item = {
            "bank": "СберБанк",
            "product_name": "СберВклад",
            "severity": "warning",
            "message": "Ставка изменилась",
        }
        first = telegram_notifications.dispatch(
            "rate_hike", self.event_id, item,
            transport_send=transport, db_path=self.db_path,
        )
        # Reset recorder to count second-run calls cleanly.
        transport.calls.clear()
        second = telegram_notifications.dispatch(
            "rate_hike", self.event_id, item,
            transport_send=transport, db_path=self.db_path,
        )

        # First run: both recipients simulated.
        self.assertEqual(len(first["simulated"]), 2)
        self.assertEqual(len(transport.calls), 0,
                         "second dispatch must NOT call transport again")

        # Second run: both recipients must be skipped (dedup short-circuit).
        self.assertEqual(len(second["simulated"]), 0)
        self.assertEqual(len(second["skipped"]), 2)
        self.assertEqual(sorted(second["skipped"]), [999001, 999002])

        # Outbox still has exactly 2 rows (the original claims).
        rows = self._outbox_rows()
        self.assertEqual(len(rows), 2)

    def test_dispatch_unknown_kind_returns_error(self):
        """Unknown kinds must NOT touch the outbox."""
        transport = _RecorderTransport()
        result = telegram_notifications.dispatch(
            "definitely_not_a_kind",
            self.event_id, {"bank": "X"},
            transport_send=transport, db_path=self.db_path,
        )
        self.assertEqual(result["kind"], "definitely_not_a_kind")
        self.assertEqual(result["error"], "unknown_kind")
        self.assertEqual(self._outbox_rows(), [])
        self.assertEqual(transport.calls, [])

    def test_dispatch_routes_by_role_matrix(self):
        """product_discontinued routes to (admin, product) — marketing user
        must NOT receive it even though they're active."""
        transport = _RecorderTransport()
        result = telegram_notifications.dispatch(
            "product_discontinued",
            self.event_id,
            {
                "bank": "Т-Банк",
                "product_name": "Tinkoff Black",
                "severity": "warning",
                "message": "Карта снята с продажи",
            },
            transport_send=transport, db_path=self.db_path,
        )
        # marketing user is active but NOT in the product_discontinued matrix.
        self.assertEqual(result["recipients_total"], 1)
        self.assertEqual(result["simulated"], [999001])  # admin only
        rows = self._outbox_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["telegram_id"], 999001)
        self.assertEqual(rows[0]["notification_kind"], "product_discontinued")


if __name__ == "__main__":
    unittest.main(verbosity=2)
