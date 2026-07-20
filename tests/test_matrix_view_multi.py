"""Tests for matrix_view build_compare_multi (Sprint 40a — multi-bank comparator).

Mirrors tests/test_matrix_view.py:
  - pure-function tests over a fresh SQLite file
  - No live DB touch, no pytest
  - Shared _setup_db_* helpers + unittest.TestCase fixtures

Dataset covers edge cases for 2..4 banks: A (retail+smb), B (retail), C
(retail+sber-retail playwright live), D (smb only). One bank with no products
in the selected category must NOT raise — it returns an empty `products`
list under `bank_data[<missing>]`.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app.services.matrix_view import (
    MAX_COMPARATOR_BANKS,
    MIN_COMPARATOR_BANKS,
    _safe_avg,
    build_compare,
    build_compare_multi,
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


def _setup_db_multi(tmpdir: Path) -> Path:
    """Four-bank synthetic dataset: A, B, C (live), D (smb only).

    Banks in 'deposits' category:
      A: 3 retail/smb products (A-Dep-1..3)
      B: 2 retail products (B-Dep-1, B-Dep-2)
      C: 1 retail product via parsed-sber-playwright source (live)
      D: 0 deposit products (smb only → drops out under category=deposits default)
    Plus 4 recent changes on A-Dep-1 and 1 critical alert.
    """
    db_path = tmpdir / "matrix_multi_test.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA_SQL)

    rows = [
        ("A", "deposits", "A-Dep-1", 10.0, "retail", "manual"),
        ("A", "deposits", "A-Dep-2", 11.0, "retail", "manual"),
        ("A", "deposits", "A-Dep-3", 12.0, "smb", "parsed-bank-direct"),
        ("A", "cards", "A-Card-1", None, "retail", "manual"),
        ("B", "deposits", "B-Dep-1", 13.0, "retail", "manual"),
        ("B", "deposits", "B-Dep-2", 14.0, "retail", "manual"),
        ("B", "mortgage", "B-Mort-1", 8.0, "retail", "manual"),
        ("C", "deposits", "C-Dep-Live", 9.5, "retail", "parsed-sber-playwright"),
        ("D", "savings", "D-Sav-1", 7.0, "smb", "manual"),
    ]
    conn.executemany(
        "INSERT INTO products (bank_name, category, product_name, rate, segment, source) "
        "VALUES (?,?,?,?,?,?)",
        rows,
    )
    for i in range(4):
        conn.execute(
            "INSERT INTO product_changes (product_id, bank, category, product_name, "
            "change_type, snapshot_date, detected_at) "
            "VALUES (?,?,?,?,?,?, datetime('now', ?))",
            (1, "A", "deposits", "A-Dep-1", "rate", "2026-07-15", f"-{i + 1} days"),
        )
    conn.execute(
        "INSERT INTO alerts (change_id, severity, message) VALUES (?,?,?)",
        (1, "critical", "rate hike by 2pp"),
    )
    conn.commit()
    conn.close()
    return db_path


class MatrixViewMultiFixture(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="matrix_view_multi_test_"))
        self.db_path = _setup_db_multi(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)


# ------------------- Constants -------------------


class TestComparatorBankConstants(unittest.TestCase):
    def test_min_is_two(self):
        self.assertEqual(MIN_COMPARATOR_BANKS, 2)

    def test_max_is_four(self):
        self.assertEqual(MAX_COMPARATOR_BANKS, 4)


# ------------------- Validation -------------------


class TestBuildCompareMultiValidation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="multi_validation_"))
        self.db_path = _setup_db_multi(self.tmpdir)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_zero_banks_rejected(self):
        with self.assertRaises(ValueError):
            build_compare_multi(str(self.db_path), [], "deposits")

    def test_one_bank_rejected(self):
        with self.assertRaises(ValueError):
            build_compare_multi(str(self.db_path), ["A"], "deposits")

    def test_five_banks_rejected(self):
        with self.assertRaises(ValueError):
            build_compare_multi(
                str(self.db_path),
                ["A", "B", "C", "D", "Несуществующий"],
                "deposits",
            )

    def test_empty_bank_name_rejected(self):
        with self.assertRaises(ValueError):
            build_compare_multi(
                str(self.db_path),
                ["A", "  "],
                "deposits",
            )

    def test_non_string_bank_rejected(self):
        with self.assertRaises(ValueError):
            build_compare_multi(
                str(self.db_path),
                ["A", 42],
                "deposits",
            )

    def test_duplicate_banks_rejected(self):
        with self.assertRaises(ValueError):
            build_compare_multi(
                str(self.db_path),
                ["Альфа-Банк", "Альфа-Банк"],
                "deposits",
            )

    def test_missing_category_rejected(self):
        with self.assertRaises(ValueError):
            build_compare_multi(
                str(self.db_path),
                ["A", "B"],
                "",
            )

    def test_banks_not_list_rejected(self):
        with self.assertRaises(ValueError):
            build_compare_multi(
                str(self.db_path),
                "AB",
                "deposits",
            )


# ------------------- Two-bank compatibility with build_compare -------------------


class TestTwoBankBackwardCompat(MatrixViewMultiFixture):
    def test_two_bank_matches_build_compare_shape(self):
        banks = ["A", "B"]
        multi = build_compare_multi(str(self.db_path), banks, "deposits")
        legacy = build_compare(str(self.db_path), "A", "B", "deposits")

        # Both should agree on counts + averages
        self.assertEqual(
            multi["bank_data"]["A"]["summary"]["product_count"],
            legacy["summary"]["left_product_count"],
        )
        self.assertEqual(
            multi["bank_data"]["B"]["summary"]["product_count"],
            legacy["summary"]["right_product_count"],
        )
        self.assertEqual(
            multi["bank_data"]["A"]["summary"]["avg_rate"],
            legacy["summary"]["left_avg_rate"],
        )
        self.assertEqual(
            multi["bank_data"]["B"]["summary"]["avg_rate"],
            legacy["summary"]["right_avg_rate"],
        )

    def test_two_bank_returns_both_with_same_rates(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "B"], "deposits",
        )
        self.assertEqual(result["banks"], ["A", "B"])
        a_rates = sorted(
            p["rate"] for p in result["bank_data"]["A"]["products"]
        )
        self.assertEqual(a_rates, [10.0, 11.0, 12.0])
        b_rates = sorted(
            p["rate"] for p in result["bank_data"]["B"]["products"]
        )
        self.assertEqual(b_rates, [13.0, 14.0])


# ------------------- Three- and four-bank happy paths -------------------


class TestMultiBankHappyPath(MatrixViewMultiFixture):
    def test_three_banks_with_live(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "B", "C"], "deposits",
        )
        self.assertEqual(result["banks"], ["A", "B", "C"])
        self.assertEqual(result["category"], "deposits")
        self.assertEqual(result["category_label"], "Вклады")
        self.assertEqual(
            result["bank_data"]["A"]["summary"]["product_count"], 3,
        )
        self.assertEqual(
            result["bank_data"]["B"]["summary"]["product_count"], 2,
        )
        self.assertEqual(
            result["bank_data"]["C"]["summary"]["product_count"], 1,
        )
        # Best max rate across banks
        self.assertEqual(result["matrix_summary"]["best_max_rate"]["bank"], "B")
        self.assertEqual(result["matrix_summary"]["best_max_rate"]["value"], 14.0)
        # Delta range = 14.0 (B max) - 10.0 (A min avg) ... no, that should be avg
        # avg: A=(10+11+12)/3=11, B=(13+14)/2=13.5, C=9.5
        self.assertEqual(result["matrix_summary"]["best_min_avg"]["bank"], "C")
        self.assertEqual(result["matrix_summary"]["best_min_avg"]["value"], 9.5)
        self.assertEqual(result["matrix_summary"]["worst_max_avg"]["bank"], "B")
        self.assertEqual(result["matrix_summary"]["worst_max_avg"]["value"], 13.5)
        # delta_avg_range_pct = 13.5 - 9.5 = 4.0
        self.assertEqual(result["matrix_summary"]["delta_avg_range_pct"], 4.0)
        # Total products across banks
        self.assertEqual(result["matrix_summary"]["total_product_count"], 6)
        self.assertEqual(result["matrix_summary"]["banks_with_products"], 3)

    def test_four_banks_one_with_no_products(self):
        """Bank D has 0 deposits → bank_data[D] exists with empty products."""
        result = build_compare_multi(
            str(self.db_path), ["A", "B", "C", "D"], "deposits",
        )
        self.assertEqual(result["banks"], ["A", "B", "C", "D"])
        self.assertEqual(len(result["bank_data"]), 4)
        self.assertEqual(
            result["bank_data"]["D"]["summary"]["product_count"], 0,
        )
        self.assertIsNone(result["bank_data"]["D"]["summary"]["avg_rate"])
        self.assertIsNone(result["bank_data"]["D"]["summary"]["max_rate"])
        # 3 banks have products, 4 submitted
        self.assertEqual(result["matrix_summary"]["banks_with_products"], 3)
        self.assertEqual(result["matrix_summary"]["total_product_count"], 6)
        # D missing → best_min_avg and best_max_rate should not include D
        for bank in result["matrix_summary"]["bank_avg_rates"]:
            self.assertNotEqual(bank, "D")
        self.assertNotIn("D", result["matrix_summary"]["bank_max_rates"])

    def test_unknown_bank_empty_products(self):
        result = build_compare_multi(
            str(self.db_path),
            ["A", "Несуществующий банк"],
            "deposits",
        )
        self.assertEqual(result["banks"], ["A", "Несуществующий банк"])
        self.assertEqual(
            result["bank_data"]["A"]["summary"]["product_count"], 3,
        )
        self.assertEqual(
            result["bank_data"]["Несуществующий банк"]["summary"]["product_count"],
            0,
        )

    def test_segment_filter_applied(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "B"], "deposits", segment="retail",
        )
        # A retail: 2 products (A-Dep-1, A-Dep-2); B retail: 2
        self.assertEqual(result["bank_data"]["A"]["summary"]["product_count"], 2)
        self.assertEqual(result["bank_data"]["B"]["summary"]["product_count"], 2)
        self.assertEqual(result["segment"], "retail")

    def test_empty_category_returns_empty_rows(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "B"], "nonexistent_category",
        )
        for bank in result["banks"]:
            self.assertEqual(
                result["bank_data"][bank]["summary"]["product_count"], 0,
            )
        self.assertEqual(result["matrix_summary"]["total_product_count"], 0)
        self.assertEqual(result["matrix_summary"]["banks_with_products"], 0)
        self.assertEqual(result["matrix_summary"]["delta_avg_range_pct"], None)


# ------------------- Per-bank summary correctness -------------------


class TestPerBankSummaryCalculations(MatrixViewMultiFixture):
    def test_avg_rates_correct(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "B", "C"], "deposits",
        )
        # A: 10+11+12 / 3 = 11.0
        self.assertEqual(result["bank_data"]["A"]["summary"]["avg_rate"], 11.0)
        # B: 13+14 / 2 = 13.5
        self.assertEqual(result["bank_data"]["B"]["summary"]["avg_rate"], 13.5)
        # C: single 9.5
        self.assertEqual(result["bank_data"]["C"]["summary"]["avg_rate"], 9.5)

    def test_max_rates_correct(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "B", "C"], "deposits",
        )
        self.assertEqual(result["bank_data"]["A"]["summary"]["max_rate"], 12.0)
        self.assertEqual(result["bank_data"]["B"]["summary"]["max_rate"], 14.0)
        self.assertEqual(result["bank_data"]["C"]["summary"]["max_rate"], 9.5)

    def test_change_counts_in_per_bank_summary(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "B", "C"], "deposits",
        )
        # 4 changes on A-Dep-1
        self.assertGreaterEqual(
            result["bank_data"]["A"]["summary"]["change_count_30d"], 4,
        )
        self.assertEqual(
            result["bank_data"]["B"]["summary"]["change_count_30d"], 0,
        )
        self.assertEqual(
            result["bank_data"]["C"]["summary"]["change_count_30d"], 0,
        )

    def test_products_sorted_rate_desc_nulls_last(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "B"], "deposits",
        )
        rates = [p["rate"] for p in result["bank_data"]["A"]["products"]]
        # 12, 11, 10 (high→low)
        self.assertEqual(rates, [12.0, 11.0, 10.0])

    def test_null_rates_in_cards_category(self):
        """A-Card-1 has NULL rate; per-bank avg/max must be None for cards row."""
        result = build_compare_multi(
            str(self.db_path), ["A", "B"], "cards",
        )
        self.assertEqual(result["bank_data"]["A"]["summary"]["product_count"], 1)
        self.assertIsNone(result["bank_data"]["A"]["summary"]["avg_rate"])
        self.assertIsNone(result["bank_data"]["A"]["summary"]["max_rate"])
        self.assertEqual(result["bank_data"]["B"]["summary"]["product_count"], 0)


# ------------------- Provenance decoration -------------------


class TestProvenanceMode(MatrixViewMultiFixture):
    def test_provenance_false_default(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "C"], "deposits",
        )
        self.assertNotIn("provenance", result)
        for bank in result["banks"]:
            for p in result["bank_data"][bank]["products"]:
                self.assertNotIn("provenance_chip", p)
                self.assertNotIn("is_live", p)

    def test_provenance_true_adds_chip_and_live(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "C"], "deposits", provenance=True,
        )
        self.assertIn("provenance", result)
        # C has live source
        c_products = result["bank_data"]["C"]["products"]
        self.assertEqual(len(c_products), 1)
        self.assertTrue(c_products[0]["is_live"])
        self.assertEqual(c_products[0]["provenance_chip"], "live-sber-playwright")
        # A has 3 products: A-Dep-1 (manual), A-Dep-2 (manual), A-Dep-3 (parsed-bank-direct).
        # Order is rate-desc with nulls last — assert the chip SET, not a single index.
        a_chips = {p["provenance_chip"] for p in result["bank_data"]["A"]["products"]}
        self.assertIn("manual", a_chips)
        self.assertIn("parsed-bank-direct", a_chips)
        # Cross-bank provenance counts
        self.assertEqual(result["provenance"]["is_live_count"], 1)
        self.assertEqual(result["provenance"]["manual_count"], 2)
        # source_breakdown should mention manual + parsed-bank-direct + live source
        src = result["provenance"]["source_breakdown"]
        self.assertIn("manual", src)
        self.assertIn("parsed-bank-direct", src)
        self.assertIn("parsed-sber-playwright", src)

    def test_provenance_per_bank_summary_includes_live_count(self):
        result = build_compare_multi(
            str(self.db_path), ["A", "C"], "deposits", provenance=True,
        )
        self.assertEqual(result["bank_data"]["C"]["is_live_count"], 1)
        self.assertEqual(result["bank_data"]["C"]["manual_count"], 0)


# ------------------- Math helpers (re-verify zero-all-null sentinel) -------------------


class TestSafeAvgMultiContext(unittest.TestCase):
    def test_safe_avg_with_all_none(self):
        self.assertIsNone(_safe_avg([None, None, None]))

    def test_safe_avg_rounds_to_two_dp(self):
        # Used for matrix_summary.category_avg
        self.assertEqual(_safe_avg([1.111, 2.222, 3.333]), 2.22)


if __name__ == "__main__":
    unittest.main()
