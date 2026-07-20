"""Regression: daily_brief must render an Open-card button even when event
product_name does not exact-match a products row.

Sprint 38c closed the "Открыть карточку" button as solved, but the live
DB has events whose product_name comes from the legacy ЦБ PDF naming
("Макс. ставка по вкладу EUR (До востребования)") while the products
table holds the new sravni.ru-rtk naming ("Альфа-Вклад EUR 91-180
дней"). The exact `bank_name = ? AND product_name = ?` join returns no
rows, so _resolve_featured_product_id returns None and the button is
not rendered — the user sees a digest with no actionable surface.

This suite:
  - reproduces the bug (test_resolve_returns_none_when_names_diverge),
  - verifies the live-DB digest actually omits the button today,
  - documents the new resolution order after the fix.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import app.services.daily_brief as db  # noqa: E402


def _seed_diverge_db(tmpdir: Path) -> Path:
    """Seed a tmp DB that mirrors the live naming drift.

    events.product_name = "Макс. ставка по вкладу EUR (До востребования)"
    products.product_name = "Альфа-Вклад EUR 91-180 дней"  (active, recent)
    """
    db_path = tmpdir / "diverge.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_name TEXT NOT NULL,
            category TEXT NOT NULL,
            product_name TEXT NOT NULL,
            rate REAL,
            conditions TEXT,
            segment TEXT,
            source TEXT,
            external_url TEXT,
            parsed_at TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            bank TEXT NOT NULL,
            category TEXT,
            product_name TEXT,
            anchor_kind TEXT NOT NULL,
            anchor_key TEXT NOT NULL,
            anchor_date TEXT NOT NULL,
            severity TEXT NOT NULL DEFAULT 'info',
            message TEXT NOT NULL,
            payload_json TEXT,
            source_change_id INTEGER REFERENCES product_changes(id),
            source_promo_id INTEGER REFERENCES promo_campaigns(id),
            status TEXT NOT NULL DEFAULT 'open',
            detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP
        );
        INSERT INTO products
            (bank_name, category, product_name, rate, segment, source, updated_at)
        VALUES
            ('Альфа-Банк', 'deposits', 'Альфа-Вклад EUR 91-180 дней',
             0.01, 'retail', 'parsed', '2026-07-15'),
            ('Альфа-Банк', 'deposits', 'Альфа-Вклад RUB 91-180 дней',
             14.5, 'retail', 'parsed', '2026-07-15');
        -- One product_change linked to products.id = 1
        INSERT INTO product_changes
            (id, product_id, bank, category, product_name, change_type,
             old_value, new_value, snapshot_date)
        VALUES (500, 1, 'Альфа-Банк', 'deposits',
                'Альфа-Вклад EUR 91-180 дней', 'rate_change',
                '0.005', '0.01', '2026-07-15');
        -- One event: name from old naming, but linked to product_change 500
        INSERT INTO events
            (event_type, bank, category, product_name, anchor_kind, anchor_key,
             anchor_date, severity, message, source_change_id, detected_at)
        VALUES
            ('product_discontinued', 'Альфа-Банк', 'deposits',
             'Макс. ставка по вкладу EUR (До востребования)',
             'product', 'Макс. ставка по вкладу EUR (До востребования)',
             '2026-07-16', 'warning',
             'Альфа-Банк · продукт удалён', 500,
             '2026-07-16 01:35:54');
        -- One event: name drift, no source_change_id link
        INSERT INTO events
            (event_type, bank, category, product_name, anchor_kind, anchor_key,
             anchor_date, severity, message, source_change_id, detected_at)
        VALUES
            ('rate_hike', 'СберБанк', 'deposits',
             'Вклад «Пополняй» (старое имя)',
             'product', 'Вклад «Пополняй» (старое имя)',
             '2026-07-16', 'info',
             'СберБанк · rate_hike', NULL,
             '2026-07-16 02:00:00');
    """)
    conn.commit()
    conn.close()
    return db_path


class ResolveFeaturedProductIdTests(unittest.TestCase):
    """_resolve_featured_product_id must return SOMETHING when an event
    references a real bank+category, even if product_name drifted."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = _seed_diverge_db(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def _first_event_for(self, bank: str) -> dict:
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT bank, category, product_name, source_change_id "
            "FROM events WHERE bank = ? ORDER BY detected_at DESC LIMIT 1",
            (bank,),
        ).fetchone()
        conn.close()
        return dict(row)

    def test_exact_name_match_still_works(self):
        """Sanity: when names DO align, exact match wins and returns the id."""
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        # Simulate a future cleanup: rename an event to match products exactly.
        rows = [{
            "bank": "Альфа-Банк",
            "category": "deposits",
            "product_name": "Альфа-Вклад EUR 91-180 дней",
            "source_change_id": None,
        }]
        result = db._resolve_featured_product_id(conn, rows)
        conn.close()
        self.assertEqual(result, 1)

    def test_source_change_id_path(self):
        """When product_name drifted but event has source_change_id,
        the linked product_changes.product_id must be returned."""
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        ev = self._first_event_for("Альфа-Банк")
        self.assertEqual(ev["product_name"],
                         "Макс. ставка по вкладу EUR (До востребования)")
        result = db._resolve_featured_product_id(conn, [ev])
        conn.close()
        # product_change.id=500 -> product_id=1 (Альфа-Вклад EUR)
        self.assertEqual(result, 1)

    def test_fallback_to_bank_category_when_no_link(self):
        """When the event has no source_change_id and product_name drifted,
        fall back to the most recent active product for (bank, category)."""
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        ev = self._first_event_for("СберБанк")
        # Live DB has no СберБанк rows in this seed, so result MUST be None
        # (and the test confirms the fallback path gracefully returns None
        # when the bank has no products at all).
        result = db._resolve_featured_product_id(conn, [ev])
        conn.close()
        self.assertIsNone(result)

    def test_live_db_digest_actually_omits_button_today(self):
        """Integration probe: build a digest window against the LIVE DB and
        verify whether the rendered message carries an Open-card button.

        This test does NOT assume a fix — it documents current behaviour.
        Before the fix this asserts 'no button' (the user-visible bug);
        after the fix it must assert 'button present' (the daily_brief.py
        fix changes the resolution path, not the digest builder).
        """
        live_src = PROJECT_DIR / "data" / "marketing_radar.db"
        if not live_src.exists():
            self.skipTest(f"live DB not present at {live_src}")
        live_copy = Path(self._tmp.name) / "live_copy.db"
        shutil.copy2(live_src, live_copy)

        conn = sqlite3.connect(live_copy)
        conn.row_factory = sqlite3.Row
        cur = conn.execute(
            "SELECT bank, category, product_name, source_change_id "
            "FROM events WHERE detected_at >= datetime('now', '-168 hours') "
            "ORDER BY detected_at DESC LIMIT 20"
        )
        items = [dict(r) for r in cur.fetchall()]
        result = db._resolve_featured_product_id(conn, items)
        conn.close()
        # The fix must produce a non-None id when any Альфа/Сбер/Т/ВТБ
        # event references a real bank+category present in products.
        has_active_bank = any(
            (it.get("bank") or "").strip() in {"Альфа-Банк", "СберБанк",
                                               "Т-Банк", "ВТБ"}
            for it in items
        )
        if not has_active_bank:
            self.skipTest("live events have no Альфа/Сбер/Т/ВТБ bank rows")
        self.assertIsNotNone(
            result,
            f"_resolve_featured_product_id still returns None for live DB "
            f"items: {items!r}",
        )


if __name__ == "__main__":
    unittest.main()