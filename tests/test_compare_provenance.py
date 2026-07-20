"""Sprint 35 D4 — side-by-side compare with provenance.

Hermetic tests for the build_compare(provenance=True) path. Covers:
  * Backward-compat: provenance=False returns the legacy shape unchanged.
  * Provenance=True adds per-row chip + is_live + source_label + provenance block.
  * No placeholder substitution: missing rows stay missing (no fake rates).
  * Manual records show source='manual' chip + is_live=False.
  * bank1=bank2 raises ValueError (unchanged).
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path("/Users/dimabragin/Desktop/marketing-radar").resolve()
sys.path.insert(0, str(PROJECT_ROOT))

from app.services.matrix_view import build_compare


class CompareProvenance(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="compare_prov_")
        self.db_path = Path(self.tmpdir) / "test.db"
        conn = sqlite3.connect(self.db_path)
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
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                category_ru TEXT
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
            INSERT INTO products (bank_name, category, product_name, rate, segment, source, updated_at)
            VALUES
                ('СберБанк', 'deposits', 'СберВклад', 18.0, 'retail', 'manual', '2026-07-15'),
                ('СберБанк', 'deposits', 'СберВклад Управляй', 16.5, 'retail', 'manual', '2026-07-15'),
                ('СберБанк', 'deposits', 'Вклад Новый Live', 14.0, 'retail', 'parsed-sber-playwright', '2026-07-16'),
                ('Альфа-Банк', 'deposits', 'Альфа-Вклад', 17.0, 'retail', 'parsed', '2026-07-15'),
                ('Альфа-Банк', 'deposits', 'Альфа-Вклад Плюс', 16.5, 'retail', 'sravni.ru-rtk', '2026-07-16'),
                ('Альфа-Банк', 'deposits', 'Альфа-Счёт', 14.0, 'retail', 'parsed', '2026-07-15');
        """)
        conn.commit()
        conn.close()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_legacy_shape_unchanged(self):
        result = build_compare(
            str(self.db_path), "СберБанк", "Альфа-Банк",
            "deposits", segment="retail",
        )
        # No provenance fields
        self.assertNotIn("our_bank", result)
        self.assertNotIn("competitor_bank", result)
        self.assertNotIn("provenance", result)
        # Products have no provenance_chip
        for p in result["left_products"] + result["right_products"]:
            self.assertNotIn("provenance_chip", p)
            self.assertNotIn("is_live", p)
        # Legacy shape intact
        self.assertEqual(result["category"], "deposits")
        self.assertEqual(result["left_bank"], "СберБанк")
        self.assertEqual(result["right_bank"], "Альфа-Банк")
        self.assertEqual(result["summary"]["left_product_count"], 3)
        self.assertEqual(result["summary"]["right_product_count"], 3)

    def test_provenance_shape_additive(self):
        result = build_compare(
            str(self.db_path), "СберБанк", "Альфа-Банк",
            "deposits", segment="retail",
            provenance=True,
        )
        # Top-level additions
        self.assertEqual(result["our_bank"], "СберБанк")
        self.assertEqual(result["competitor_bank"], "Альфа-Банк")
        self.assertIn("our_products", result)
        self.assertIn("competitor_products", result)
        self.assertIn("provenance", result)

        # Provenance block
        sber_prov = result["provenance"]["СберБанк"]
        self.assertEqual(sber_prov["manual_count"], 2)
        self.assertEqual(sber_prov["live_count"], 1)
        self.assertEqual(sber_prov["parsed_count"], 3)
        self.assertIn("source_breakdown", sber_prov)
        self.assertEqual(sber_prov["source_breakdown"]["manual"], 2)
        self.assertEqual(sber_prov["source_breakdown"]["parsed-sber-playwright"], 1)

        alfa_prov = result["provenance"]["Альфа-Банк"]
        self.assertEqual(alfa_prov["manual_count"], 0)
        self.assertEqual(alfa_prov["live_count"], 1)  # sravni.ru-rtk
        self.assertEqual(alfa_prov["source_breakdown"]["sravni.ru-rtk"], 1)

    def test_per_row_chip_and_is_live(self):
        result = build_compare(
            str(self.db_path), "СберБанк", "Альфа-Банк",
            "deposits", segment="retail",
            provenance=True,
        )
        sber_products = result["our_products"]
        manual = next(p for p in sber_products if p["source"] == "manual")
        live = next(p for p in sber_products if p["source"] == "parsed-sber-playwright")
        self.assertEqual(manual["provenance_chip"], "manual")
        self.assertFalse(manual["is_live"])
        self.assertEqual(live["provenance_chip"], "live-sber-playwright")
        self.assertTrue(live["is_live"])

    def test_no_placeholder_for_missing_bank(self):
        """A bank with no products in this category must NOT show synthetic rows."""
        result = build_compare(
            str(self.db_path), "ВТБ", "Альфа-Банк",  # ВТБ has no rows in this test DB
            "deposits", segment="retail",
            provenance=True,
        )
        self.assertEqual(result["summary"]["left_product_count"], 0)
        self.assertEqual(result["summary"]["left_avg_rate"], None)
        self.assertEqual(result["summary"]["delta_avg_pct"], None)
        vtb_prov = result["provenance"]["ВТБ"]
        self.assertEqual(vtb_prov["manual_count"], 0)
        self.assertEqual(vtb_prov["live_count"], 0)
        self.assertEqual(vtb_prov["source_breakdown"], {})

    def test_same_bank_raises(self):
        with self.assertRaises(ValueError):
            build_compare(str(self.db_path), "СберБанк", "СберБанк", "deposits")

    def test_avg_uses_real_rates_only(self):
        result = build_compare(
            str(self.db_path), "СберБанк", "Альфа-Банк",
            "deposits", segment="retail",
        )
        # Sber rates: 18.0, 16.5, 14.0 → avg = 16.17
        # Alfa rates: 17.0, 16.5, 14.0 → avg = 15.83
        self.assertAlmostEqual(result["summary"]["left_avg_rate"], 16.17, places=2)
        self.assertAlmostEqual(result["summary"]["right_avg_rate"], 15.83, places=2)
        self.assertAlmostEqual(result["summary"]["delta_avg_pct"], -0.34, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)