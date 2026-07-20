"""Tests for matrix_view service.

Pure-function tests over a fresh SQLite file matching the live
products/product_changes/alerts schema. No live DB touch, no pytest.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app.services.matrix_view import (  # noqa: E402
    BASELINE_BANK,
    _comparison_for_metric,
    _order_banks,
    _representative_product,
    _safe_avg,
    _safe_max,
    _severity_for_count,
    build_compare,
    build_matrix,
)


SCHEMA_SQL = """
CREATE TABLE products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_name TEXT NOT NULL,
    category TEXT NOT NULL,
    product_name TEXT NOT NULL,
    rate REAL,
    conditions TEXT,
    segment TEXT CHECK(segment IN ('retail', 'smb')),
    source TEXT,
    external_url TEXT,
    parsed_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    category_ru TEXT
);
CREATE TABLE product_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER REFERENCES products(id),
    bank TEXT,
    category TEXT,
    product_name TEXT,
    change_type TEXT,
    old_value TEXT,
    new_value TEXT,
    snapshot_date TEXT,
    detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    source TEXT,
    ext_id TEXT
);
CREATE TABLE alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    change_id INTEGER REFERENCES product_changes(id),
    severity TEXT CHECK(severity IN ('info','warning','critical')),
    message TEXT,
    acknowledged INTEGER DEFAULT 0,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


def _setup_db(tmpdir: Path) -> Path:
    """Stand up a fresh schema + synthetic 8-product dataset.

    Banks: A (3 deposits + 2 cards), B (2 deposits + 1 mortgage).
    4 recent changes on A-Dep-1, 0 on B; one unacknowledged critical
    alert on change_id=1.
    """
    db_path = tmpdir / "matrix_test.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_SQL)

    conn.executemany(
        "INSERT INTO products (bank_name, category, product_name, rate, segment) "
        "VALUES (?,?,?,?,?)",
        [
            ("A", "deposits", "A-Dep-1", 10.0, "retail"),
            ("A", "deposits", "A-Dep-2", 11.0, "retail"),
            ("A", "deposits", "A-Dep-3", 12.0, "smb"),
            ("A", "cards", "A-Card-1", None, "retail"),
            ("A", "cards", "A-Card-2", None, "retail"),
            ("B", "deposits", "B-Dep-1", 13.0, "retail"),
            ("B", "deposits", "B-Dep-2", 14.0, "retail"),
            ("B", "mortgage", "B-Mort-1", 8.0, "retail"),
        ],
    )

    for i in range(4):
        conn.execute(
            "INSERT INTO product_changes "
            "(product_id, bank, category, product_name, change_type, "
            " snapshot_date, detected_at) "
            "VALUES (?,?,?,?,?,?, datetime('now', ?))",
            (1, "A", "deposits", "A-Dep-1", "rate",
             "2026-07-15", f"-{i + 1} days"),
        )

    conn.execute(
        "INSERT INTO alerts (change_id, severity, message) VALUES (?,?,?)",
        (1, "critical", "rate hike by 2pp"),
    )
    conn.commit()
    conn.close()
    return db_path


class MatrixViewFixture(unittest.TestCase):
    """Shared tmpdir lifecycle. Each test gets a fresh sqlite file."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="matrix_view_test_"))
        self.db_path = _setup_db(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)


# ------------------- Severity + safe-math helpers -------------------


class TestSeverityBuckets(unittest.TestCase):
    def test_stable_for_zero(self):
        self.assertEqual(_severity_for_count(0, False), "stable")

    def test_info_for_one_or_two(self):
        self.assertEqual(_severity_for_count(1, False), "info")
        self.assertEqual(_severity_for_count(2, False), "info")

    def test_warning_for_three_to_five(self):
        self.assertEqual(_severity_for_count(3, False), "warning")
        self.assertEqual(_severity_for_count(5, False), "warning")

    def test_critical_for_six_or_more(self):
        self.assertEqual(_severity_for_count(6, False), "critical")
        self.assertEqual(_severity_for_count(20, False), "critical")

    def test_critical_alert_overrides_count(self):
        self.assertEqual(_severity_for_count(0, True), "critical")
        self.assertEqual(_severity_for_count(2, True), "critical")
        self.assertEqual(_severity_for_count(5, True), "critical")


class TestSafeAvg(unittest.TestCase):
    def test_empty_returns_none(self):
        self.assertIsNone(_safe_avg([]))

    def test_skips_nones(self):
        self.assertIsNone(_safe_avg([None, None]))
        self.assertEqual(_safe_avg([1.0, None, 2.0]), 1.5)

    def test_rounds_to_two_dp(self):
        self.assertEqual(_safe_avg([1.0, 1.0, 1.0]), 1.0)
        self.assertEqual(_safe_avg([1.111, 1.112, 1.113]), 1.11)


class TestSafeMax(unittest.TestCase):
    def test_empty_returns_none(self):
        self.assertIsNone(_safe_max([]))

    def test_skips_nones(self):
        self.assertIsNone(_safe_max([None, None]))
        self.assertEqual(_safe_max([None, 5.0, 3.0]), 5.0)

    def test_negative_values_kept(self):
        self.assertEqual(_safe_max([-1.0, -2.0, -3.0]), -1.0)


class TestMatrixBaselinePolicy(unittest.TestCase):
    def test_sber_is_ordered_first_without_mutating_input(self):
        banks = ["ВТБ", "СберБанк", "Альфа-Банк"]
        ordered = _order_banks(banks)
        self.assertEqual(ordered, ["СберБанк", "Альфа-Банк", "ВТБ"])
        self.assertEqual(banks, ["ВТБ", "СберБанк", "Альфа-Банк"])

    def test_higher_deposit_rate_is_better(self):
        result = _comparison_for_metric("deposits", 18.5, 18.0)
        self.assertEqual(result["state"], "better")
        self.assertEqual(result["symbol"], "▲")

    def test_lower_credit_rate_is_better(self):
        result = _comparison_for_metric("credits", 15.5, 17.0)
        self.assertEqual(result["state"], "better")
        self.assertEqual(_comparison_for_metric("mortgage", 18.0, 17.0)["state"], "worse")

    def test_values_within_tolerance_are_equal(self):
        result = _comparison_for_metric("deposits", 18.04, 18.0)
        self.assertEqual(result["state"], "equal")
        self.assertEqual(result["symbol"], "≈")

    def test_missing_baseline_and_unsupported_category_are_neutral(self):
        missing = _comparison_for_metric("deposits", 18.0, None)
        unsupported = _comparison_for_metric("cards", 23.9, 20.0)
        mixed_units = _comparison_for_metric("business_credits", 299.0, 15.9)
        self.assertEqual(missing["state"], "neutral")
        self.assertEqual(missing["reason"], "missing_metric_or_baseline")
        self.assertEqual(unsupported["state"], "neutral")
        self.assertEqual(unsupported["reason"], "unsupported_category")
        self.assertEqual(mixed_units["state"], "neutral")
        self.assertEqual(mixed_units["reason"], "unsupported_category")

    def test_sber_always_gets_baseline_marker(self):
        result = _comparison_for_metric("cards", None, None, is_baseline=True)
        self.assertEqual(result["state"], "baseline")
        self.assertEqual(result["symbol"], "●")

    def test_representative_uses_same_metric_policy_as_comparison(self):
        rows = [
            {"id": 2, "product_name": "Вклад 16", "rate": 16.0},
            {"id": 1, "product_name": "Вклад 18", "rate": 18.0},
        ]
        product, value, reason = _representative_product(rows, "deposits")
        self.assertEqual(product["product_name"], "Вклад 18")
        self.assertEqual(value, 18.0)
        self.assertEqual(reason, "best_comparable_rate")

        product, value, reason = _representative_product(rows, "credits")
        self.assertEqual(product["product_name"], "Вклад 16")
        self.assertEqual(value, 16.0)
        self.assertEqual(reason, "best_comparable_rate")

    def test_ambiguous_category_keeps_product_but_not_metric(self):
        rows = [
            {"id": 2, "product_name": "Карта B", "rate": 5.0},
            {"id": 1, "product_name": "Карта A", "rate": None},
        ]
        product, value, reason = _representative_product(rows, "cards")
        self.assertEqual(product["product_name"], "Карта A")
        self.assertIsNone(value)
        self.assertEqual(reason, "no_comparable_metric")


# ------------------- build_matrix -------------------


class TestBuildMatrix(MatrixViewFixture):

    def test_returns_both_banks(self):
        result = build_matrix(str(self.db_path))
        self.assertIn("A", result["banks"])
        self.assertIn("B", result["banks"])
        self.assertEqual(result["totals"]["products"], 8)
        self.assertEqual(result["totals"]["banks_with_products"], 2)

    def test_category_display_order(self):
        result = build_matrix(str(self.db_path))
        self.assertEqual(result["categories"][0], "deposits")
        self.assertIn("cards", result["categories"])
        self.assertIn("mortgage", result["categories"])

    def test_critical_severity_with_alert(self):
        result = build_matrix(str(self.db_path))
        a_deposits = result["matrix"]["deposits"]["A"]
        self.assertGreaterEqual(a_deposits["change_count_30d"], 1)
        self.assertTrue(a_deposits["has_critical"])
        self.assertGreaterEqual(a_deposits["critical_alert_count"], 1)
        self.assertEqual(a_deposits["severity"], "critical")

    def test_stable_cell_for_unchanged(self):
        result = build_matrix(str(self.db_path))
        b_mortgage = result["matrix"]["mortgage"]["B"]
        self.assertEqual(b_mortgage["product_count"], 1)
        self.assertEqual(b_mortgage["change_count_30d"], 0)
        self.assertEqual(b_mortgage["severity"], "stable")
        self.assertIsNone(b_mortgage["latest_change_at"])

    def test_segment_filter(self):
        result = build_matrix(str(self.db_path), segment="retail")
        # A deposits retail: 2 (A-Dep-1, A-Dep-2); smb one filtered out
        self.assertEqual(result["matrix"]["deposits"]["A"]["product_count"], 2)

    def test_category_filter_collapses_categories(self):
        result = build_matrix(str(self.db_path), category="deposits")
        self.assertEqual(result["categories"], ["deposits"])
        for cat in ("cards", "mortgage"):
            self.assertNotIn(cat, result["matrix"])

    def test_avg_rate_calculation(self):
        result = build_matrix(str(self.db_path))
        a_dep = result["matrix"]["deposits"]["A"]
        # A deposits: rates 10, 11, 12 → avg 11.0
        self.assertEqual(a_dep["avg_rate"], 11.0)
        b_dep = result["matrix"]["deposits"]["B"]
        # B deposits: 13, 14 → avg 13.5
        self.assertEqual(b_dep["avg_rate"], 13.5)

    def test_avg_rate_none_when_all_null(self):
        result = build_matrix(str(self.db_path))
        a_cards = result["matrix"]["cards"]["A"]
        self.assertEqual(a_cards["product_count"], 2)
        self.assertIsNone(a_cards["avg_rate"])

    def test_empty_when_category_unknown(self):
        result = build_matrix(str(self.db_path), category="nonexistent")
        self.assertEqual(result["categories"], ["nonexistent"])
        self.assertEqual(result["matrix"]["nonexistent"], {})

    def test_sber_is_first_and_drives_deposit_comparisons(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "INSERT INTO products (bank_name, category, product_name, rate, segment) VALUES (?,?,?,?,?)",
            (BASELINE_BANK, "deposits", "СберВклад", 12.0, "retail"),
        )
        conn.commit()
        conn.close()

        result = build_matrix(str(self.db_path))
        self.assertEqual(result["baseline_bank"], BASELINE_BANK)
        self.assertEqual(result["banks"][0], BASELINE_BANK)
        sber = result["matrix"]["deposits"][BASELINE_BANK]
        self.assertEqual(sber["representative_product"]["product_name"], "СберВклад")
        self.assertEqual(sber["comparison"]["state"], "baseline")
        self.assertEqual(result["matrix"]["deposits"]["A"]["comparison"]["state"], "equal")
        self.assertEqual(result["matrix"]["deposits"]["B"]["comparison"]["state"], "better")

    def test_representative_product_replaces_count_as_primary_cell_data(self):
        result = build_matrix(str(self.db_path))
        cell = result["matrix"]["deposits"]["B"]
        self.assertEqual(cell["representative_product"]["product_name"], "B-Dep-2")
        self.assertEqual(cell["metric_value"], 14.0)
        self.assertEqual(cell["metric_label"], "Макс. ставка")
        # Legacy count remains available for totals/tooltips, not primary rendering.
        self.assertEqual(cell["product_count"], 2)

    def test_lower_mortgage_rate_compares_as_better(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.executemany(
            "INSERT INTO products (bank_name, category, product_name, rate, segment) VALUES (?,?,?,?,?)",
            [
                (BASELINE_BANK, "mortgage", "Сбер Ипотека", 10.0, "retail"),
                ("A", "mortgage", "A-Mort", 11.0, "retail"),
            ],
        )
        conn.commit()
        conn.close()

        result = build_matrix(str(self.db_path), category="mortgage")
        self.assertEqual(result["matrix"]["mortgage"]["B"]["comparison"]["state"], "better")
        self.assertEqual(result["matrix"]["mortgage"]["A"]["comparison"]["state"], "worse")

    def test_missing_sber_category_baseline_is_neutral(self):
        result = build_matrix(str(self.db_path), category="mortgage")
        comparison = result["matrix"]["mortgage"]["B"]["comparison"]
        self.assertEqual(comparison["state"], "neutral")
        self.assertEqual(comparison["reason"], "missing_metric_or_baseline")

    def test_ambiguous_cards_category_never_guesses(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            "INSERT INTO products (bank_name, category, product_name, rate, segment) VALUES (?,?,?,?,?)",
            (BASELINE_BANK, "cards", "СберКарта", 23.9, "retail"),
        )
        conn.commit()
        conn.close()

        result = build_matrix(str(self.db_path), category="cards")
        a_cell = result["matrix"]["cards"]["A"]
        self.assertIsNone(a_cell["metric_value"])
        self.assertEqual(a_cell["comparison"]["state"], "neutral")
        self.assertEqual(a_cell["comparison"]["reason"], "unsupported_category")

    def test_category_labels_present(self):
        result = build_matrix(str(self.db_path))
        self.assertEqual(result["category_labels"]["deposits"], "Вклады")
        self.assertEqual(result["category_labels"]["cards"], "Карты")

    def test_filters_echoed(self):
        result = build_matrix(str(self.db_path), segment="retail", category="cards")
        self.assertEqual(result["filters"]["segment"], "retail")
        self.assertEqual(result["filters"]["category"], "cards")


# ------------------- build_compare -------------------


class TestBuildCompare(MatrixViewFixture):

    def test_requires_both_banks(self):
        with self.assertRaises(ValueError):
            build_compare(str(self.db_path), "", "B", "deposits")
        with self.assertRaises(ValueError):
            build_compare(str(self.db_path), "A", "", "deposits")

    def test_requires_category(self):
        with self.assertRaises(ValueError):
            build_compare(str(self.db_path), "A", "B", "")

    def test_rejects_same_bank_on_both_sides(self):
        with self.assertRaises(ValueError):
            build_compare(str(self.db_path), "A", "A", "deposits")

    def test_basic_compare_returns_correct_counts(self):
        result = build_compare(str(self.db_path), "A", "B", "deposits")
        self.assertEqual(result["left_bank"], "A")
        self.assertEqual(result["right_bank"], "B")
        self.assertEqual(result["category"], "deposits")
        self.assertEqual(result["category_label"], "Вклады")
        self.assertEqual(result["summary"]["left_product_count"], 3)
        self.assertEqual(result["summary"]["right_product_count"], 2)

    def test_summary_avg_rate(self):
        result = build_compare(str(self.db_path), "A", "B", "deposits")
        # A: (10+11+12)/3 = 11.0
        self.assertEqual(result["summary"]["left_avg_rate"], 11.0)
        # B: (13+14)/2 = 13.5
        self.assertEqual(result["summary"]["right_avg_rate"], 13.5)
        # delta = right - left = 2.5
        self.assertEqual(result["summary"]["delta_avg_pct"], 2.5)

    def test_summary_max_rate(self):
        result = build_compare(str(self.db_path), "A", "B", "deposits")
        self.assertEqual(result["summary"]["left_max_rate"], 12.0)
        self.assertEqual(result["summary"]["right_max_rate"], 14.0)

    def test_segment_filter_applied(self):
        result = build_compare(str(self.db_path), "A", "B", "deposits", segment="retail")
        self.assertEqual(result["summary"]["left_product_count"], 2)
        self.assertEqual(result["summary"]["right_product_count"], 2)
        self.assertEqual(result["segment"], "retail")

    def test_null_rates_handled(self):
        # Cards have all-NULL rates
        result = build_compare(str(self.db_path), "A", "B", "cards")
        self.assertEqual(result["summary"]["left_product_count"], 2)
        self.assertEqual(result["summary"]["right_product_count"], 0)
        self.assertIsNone(result["summary"]["left_avg_rate"])
        self.assertIsNone(result["summary"]["left_max_rate"])
        self.assertIsNone(result["summary"]["delta_avg_pct"])

    def test_change_counts_in_summary(self):
        result = build_compare(str(self.db_path), "A", "B", "deposits")
        self.assertGreaterEqual(result["summary"]["left_change_count_30d"], 1)
        self.assertEqual(result["summary"]["right_change_count_30d"], 0)

    def test_products_sorted_by_rate_desc(self):
        result = build_compare(str(self.db_path), "A", "B", "deposits")
        left_rates = [p["rate"] for p in result["left_products"]]
        non_null = [r for r in left_rates if r is not None]
        self.assertEqual(non_null, sorted(non_null, reverse=True))

    def test_compare_with_unknown_category_returns_empty(self):
        result = build_compare(str(self.db_path), "A", "B", "unknown_category")
        self.assertEqual(result["left_products"], [])
        self.assertEqual(result["right_products"], [])
        self.assertIsNone(result["summary"]["left_avg_rate"])
        self.assertIsNone(result["summary"]["right_avg_rate"])
        self.assertIsNone(result["summary"]["delta_avg_pct"])


if __name__ == "__main__":
    unittest.main()