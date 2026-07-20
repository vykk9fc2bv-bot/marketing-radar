"""Hermetic regression tests for Sprint 41 source fallback and UI provenance.

The suite uses only temporary SQLite files and static project assets. It never
reads or mutates the live Marketing Radar database.
"""
from __future__ import annotations

import copy
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app.services.matrix_view import _representative_product  # noqa: E402
from app.services.source_chain import (  # noqa: E402
    LOW_CONFIDENCE_THRESHOLD,
    build_sqlite_coverage_provider,
    low_confidence_badge,
    normalize_sources_config,
    record_source_decision,
    select_source,
    source_ui_meta,
)


ALFA_CONFIG = {
    "active_banks": [
        {
            "bank_id": "alfa",
            "name": "Альфа-Банк",
            "chain": ["bank_website", "sravni_ru"],
            "sources": {
                "bank_website": {"confidence": 0.95, "min_coverage": 0.6},
                "sravni_ru": {"confidence": 0.7, "min_coverage": 0.6},
            },
        }
    ]
}


class SourceChainPolicyTests(unittest.TestCase):
    def test_legacy_config_gets_defaults_without_mutating_input(self):
        raw = {"active_banks": [{"name": "СберБанк"}]}
        before = copy.deepcopy(raw)

        normalized = normalize_sources_config(raw)
        bank = normalized["active_banks"][0]

        self.assertEqual(raw, before)
        self.assertEqual(bank["bank_id"], "sber")
        self.assertEqual(bank["chain"], ["bank_website"])
        self.assertEqual(bank["sources"]["bank_website"]["confidence"], 0.95)
        self.assertEqual(bank["sources"]["bank_website"]["min_coverage"], 0.6)

    def test_invalid_probabilities_fall_back_to_safe_defaults(self):
        raw = copy.deepcopy(ALFA_CONFIG)
        raw["active_banks"][0]["sources"]["bank_website"] = {
            "confidence": "not-a-number",
            "min_coverage": 2,
        }
        source = normalize_sources_config(raw)["active_banks"][0]["sources"]["bank_website"]
        self.assertEqual(source, {"confidence": 0.95, "min_coverage": 0.6})

    def test_primary_source_is_selected_when_coverage_meets_threshold(self):
        decision = select_source(
            "alfa",
            lambda _bank, source: {"bank_website": 0.6, "sravni_ru": 1.0}[source],
            config=ALFA_CONFIG,
        )
        self.assertEqual(decision["chosen"], "bank_website")
        self.assertFalse(decision["fallback_triggered"])
        self.assertFalse(decision["all_failed"])
        self.assertEqual(decision["attempted"], ["bank_website"])
        self.assertEqual(decision["confidence"], 0.95)

    def test_fallback_source_is_selected_below_primary_coverage(self):
        decision = select_source(
            "alfa",
            lambda _bank, source: {"bank_website": 0.4, "sravni_ru": 0.8}[source],
            config=ALFA_CONFIG,
        )
        self.assertEqual(decision["chosen"], "sravni_ru")
        self.assertTrue(decision["fallback_triggered"])
        self.assertFalse(decision["all_failed"])
        self.assertEqual(decision["attempted"], ["bank_website", "sravni_ru"])
        self.assertEqual(decision["confidence"], 0.7)

    def test_all_failed_returns_last_source_with_explicit_failure(self):
        decision = select_source(
            "alfa",
            lambda _bank, source: {"bank_website": 0.1, "sravni_ru": 0.2}[source],
            config=ALFA_CONFIG,
        )
        self.assertEqual(decision["chosen"], "sravni_ru")
        self.assertTrue(decision["fallback_triggered"])
        self.assertTrue(decision["all_failed"])
        self.assertEqual(decision["coverage"], 0.2)


class SourceChainIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix="source_chain_test_")
        self.db_path = Path(self.tempdir.name) / "source_chain.db"
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                bank_name TEXT NOT NULL,
                category TEXT,
                product_name TEXT,
                rate REAL,
                conditions TEXT,
                segment TEXT,
                source TEXT,
                external_url TEXT
            );
            CREATE TABLE product_changes (
                id INTEGER PRIMARY KEY,
                bank TEXT,
                category TEXT,
                product_name TEXT,
                new_value TEXT,
                ext_id TEXT,
                source TEXT
            );
            CREATE TABLE audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                action TEXT,
                entity_type TEXT,
                entity_id INTEGER,
                details TEXT
            );
            """
        )
        conn.executemany(
            """INSERT INTO products
                   (bank_name, category, product_name, rate, conditions, segment, source, external_url)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                ("Альфа-Банк", "deposits", "Полная строка", 18.0, "условия", "retail", "parsed", "https://alfabank.ru/a"),
                ("Альфа-Банк", "deposits", "Частичная строка", None, None, None, "parsed", "https://alfabank.ru/b"),
            ],
        )
        conn.execute(
            """INSERT INTO product_changes
                   (bank, category, product_name, new_value, ext_id, source)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ("Альфа-Банк", "deposits", "Агрегатор", "17.5", "sravni-1", "sravni.ru"),
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_sqlite_coverage_uses_row_provenance_and_completeness(self):
        provider = build_sqlite_coverage_provider(self.db_path, config=ALFA_CONFIG)
        self.assertEqual(provider("alfa", "bank_website"), 0.75)
        self.assertEqual(provider("alfa", "sravni_ru"), 1.0)

    def test_decision_is_persisted_as_structured_audit_details(self):
        decision = select_source(
            "alfa",
            lambda _bank, source: {"bank_website": 0.4, "sravni_ru": 0.8}[source],
            config=ALFA_CONFIG,
        )
        row_id = record_source_decision(decision, self.db_path)

        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            "SELECT action, entity_type, details FROM audit_log WHERE id = ?",
            (row_id,),
        ).fetchone()
        conn.close()

        details = json.loads(row[2])
        self.assertEqual(row[:2], ("source_chain_selection", "parsing_source"))
        self.assertEqual(details["chosen_source"], "sravni_ru")
        self.assertTrue(details["fallback_triggered"])
        self.assertEqual(details["attempted_chain"], ["bank_website", "sravni_ru"])


class SourceUiMetadataTests(unittest.TestCase):
    def test_actual_row_provenance_drives_label_and_confidence(self):
        direct = source_ui_meta("alfa", "parsed", "https://alfabank.ru", config=ALFA_CONFIG)
        fallback = source_ui_meta("alfa", "sravni.ru-rtk", "https://sravni.ru", config=ALFA_CONFIG)
        manual = source_ui_meta("alfa", "manual", None, config=ALFA_CONFIG)

        self.assertEqual(direct["source_label"], "Сайт банка")
        self.assertFalse(direct["low_confidence"])
        self.assertEqual(fallback["source_label"], "Сравни.ру")
        self.assertTrue(fallback["low_confidence"])
        self.assertEqual(fallback["confidence"], 0.7)
        self.assertEqual(manual["confidence"], 1.0)
        self.assertFalse(manual["low_confidence"])

    def test_low_confidence_threshold_is_strictly_less_than_point_nine(self):
        below = low_confidence_badge({"confidence": LOW_CONFIDENCE_THRESHOLD - 0.001})
        exact = low_confidence_badge({"confidence": LOW_CONFIDENCE_THRESHOLD})
        malformed = low_confidence_badge({"confidence": "unknown"})

        self.assertTrue(below["show"])
        self.assertEqual(below["class_name"], "source-confidence-warning")
        self.assertFalse(exact["show"])
        self.assertFalse(malformed["show"])

    def test_matrix_representative_product_keeps_same_data_source_contract(self):
        product, _value, _reason = _representative_product(
            [{
                "id": 1,
                "bank_name": "Альфа-Банк",
                "product_name": "Альфа-Вклад",
                "rate": 17.0,
                "source": "sravni.ru-rtk",
                "external_url": "https://sravni.ru/bank/alfabank/",
            }],
            "deposits",
            source_config=ALFA_CONFIG,
        )
        self.assertTrue(product["data_source"]["low_confidence"])
        self.assertEqual(product["data_source"]["source_label"], "Сравни.ру")


class SourceBadgeStaticContractTests(unittest.TestCase):
    def test_shared_renderer_is_defensive_escaped_and_backend_driven(self):
        app_js = (PROJECT_DIR / "static" / "js" / "app.js").read_text(encoding="utf-8")
        self.assertIn("function renderSourceConfidenceBadge(dataSource)", app_js)
        self.assertIn("dataSource.low_confidence !== true", app_js)
        self.assertIn("escapeHtml(title)", app_js)
        self.assertNotIn("dataSource.confidence <", app_js)

    def test_all_three_product_surfaces_render_shared_badge(self):
        expected_calls = {
            "products.html": "renderSourceConfidenceBadge(p.data_source)",
            "matrix.html": "renderSourceConfidenceBadge(product.data_source)",
            "product_history.html": "renderSourceConfidenceBadge(sourceMeta)",
        }
        for template_name, call in expected_calls.items():
            with self.subTest(template=template_name):
                text = (PROJECT_DIR / "templates" / template_name).read_text(encoding="utf-8")
                self.assertIn(call, text)

        css = (PROJECT_DIR / "static" / "css" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".source-confidence-warning {", css)


if __name__ == "__main__":
    unittest.main(verbosity=2)
