"""Sprint 47 #1 — ЕОБ (Енисейский объединённый банк) cards / credits / mortgage
seed tests.

Verifies ``data._seed_eod_cards_credits_mortgage`` against the structural
contract the task brief specifies:

1. **Re-verified live URLs** — the three pages the bank actually publishes
   on ``united.ru`` (the Sprint 39 ``eod_parser.DEAD_URLS`` use the old
   ``/personal/<x>/`` prefix that Bitrix dropped). Live HTTP 200 + HTML
   payload is the structural guarantee.
2. **Idempotency** — re-running the seed produces ``inserted=0, skipped=N``
   thanks to the natural-key UNIQUE INDEX
   ``idx_products_natural_key(bank_name, category, product_name, segment)``.
3. **Source URL integrity** — no synthetic URLs; every row points to a real
   ``united.ru`` landing page.
4. **Category assignment** — exactly one row per category
   (``cards``/``credits``/``mortgage``) on first run.
5. **Schema invariants** — segment='retail', source='manual', rate=NULL
   (landing pages don't surface concrete rates), category_ru matches
   ``matrix_view.CATEGORY_LABELS_RU``.

Tests run against a tmp SQLite DB (built from the production schema
introspection) so they never touch the live ``marketing_radar.db``.

NOTE: live HTTP probes inside the tests are skipped by default (the
``probe_live_urls`` test is opt-in via the ``EOD_LIVE_PROBE`` env var)
because the CI lane should not depend on united.ru being reachable.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlparse

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app.config import BASE_DIR  # noqa: E402

EOD_BANK = "Енисейский объединённый банк"

EXPECTED_CATEGORIES = ("cards", "credits", "mortgage")

EXPECTED_URLS = {
    "cards":   "https://www.united.ru/cards/",
    "credits": "https://www.united.ru/credits/",
    "mortgage":"https://www.united.ru/ipoteka/",
}


def _build_tmp_db(tmp: Path) -> Path:
    """Create a tmp SQLite DB mirroring the products schema the seed touches.

    We mirror only the columns the seed writes plus the natural_key UNIQUE
    INDEX that backs idempotency. No ALTER TABLE on live DB — tests stay
    isolated.
    """
    db_path = tmp / "eod_cards_credits_mortgage.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("""
        CREATE TABLE products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_name TEXT NOT NULL,
            category TEXT NOT NULL,
            product_name TEXT NOT NULL,
            rate REAL,
            conditions TEXT,
            segment TEXT CHECK(segment IN ('retail','smb')),
            source TEXT CHECK(source IN ('parsed','manual','llm')),
            external_url TEXT,
            parsed_at TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            category_ru TEXT,
            valid_from DATE,
            valid_until DATE,
            promo_text TEXT,
            last_seen_at TIMESTAMP
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX idx_products_natural_key "
        "ON products(bank_name, category, product_name, segment)"
    )
    conn.commit()
    conn.close()
    return db_path


class TestSeedImports(unittest.TestCase):
    """The seed module is importable, exposes the expected public surface,
    and ships a static LIVE_CATEGORY_LANDINGS list that matches the brief."""

    def test_seed_module_imports(self):
        from data import _seed_eod_cards_credits_mortgage as seed_mod
        self.assertTrue(hasattr(seed_mod, "LIVE_CATEGORY_LANDINGS"))
        self.assertTrue(callable(getattr(seed_mod, "seed", None)))
        self.assertTrue(callable(getattr(seed_mod, "probe_url", None)))

    def test_seed_covers_required_three_categories(self):
        from data._seed_eod_cards_credits_mortgage import LIVE_CATEGORY_LANDINGS
        categories = {item["category"] for item in LIVE_CATEGORY_LANDINGS}
        for cat in EXPECTED_CATEGORIES:
            self.assertIn(
                cat, categories,
                f"LIVE_CATEGORY_LANDINGS must cover category={cat!r}; "
                f"got {sorted(categories)}",
            )

    def test_seed_russian_labels_match_matrix_view(self):
        """matrix_view.CATEGORY_LABELS_RU is the matrix UI's category naming
        SSOT. The seed's category_ru values must match it for the three
        new categories so the matrix renders the right label."""
        from data._seed_eod_cards_credits_mortgage import LIVE_CATEGORY_LANDINGS
        from app.services.matrix_view import CATEGORY_LABELS_RU
        for item in LIVE_CATEGORY_LANDINGS:
            cat = item["category"]
            self.assertIn(
                cat, CATEGORY_LABELS_RU,
                f"category {cat!r} has no CATEGORY_LABELS_RU entry",
            )
            self.assertEqual(
                item["category_ru"], CATEGORY_LABELS_RU[cat],
                f"category_ru mismatch for {cat}: "
                f"seed={item['category_ru']!r}, matrix={CATEGORY_LABELS_RU[cat]!r}",
            )


class TestURLIntegrity(unittest.TestCase):
    """Every LIVE_CATEGORY_LANDINGS URL must be real united.ru HTTPS — the
    task contract forbids synthetic URLs (pattern ibl-52944fc6ccf0 / Sprint 44 #1).
    """

    def test_all_urls_are_real_united_ru_https(self):
        from data._seed_eod_cards_credits_mortgage import LIVE_CATEGORY_LANDINGS
        for item in LIVE_CATEGORY_LANDINGS:
            url = item["url"]
            parsed = urlparse(url)
            self.assertEqual(
                parsed.scheme, "https",
                f"category={item['category']} url={url!r} is not https",
            )
            self.assertIn(
                "united.ru", parsed.netloc,
                f"category={item['category']} url={url!r} is not under united.ru",
            )
            # No synthetic-prefix markers (Sprint 44 #1 lesson).
            self.assertNotIn(
                "synthetic", url.lower(),
                f"category={item['category']} url={url!r} uses synthetic prefix",
            )

    def test_urls_match_expected_categories(self):
        from data._seed_eod_cards_credits_mortgage import LIVE_CATEGORY_LANDINGS
        url_by_cat = {item["category"]: item["url"] for item in LIVE_CATEGORY_LANDINGS}
        for cat, url in EXPECTED_URLS.items():
            self.assertEqual(
                url_by_cat[cat], url,
                f"category {cat!r} URL drifted from expected {url!r}",
            )


class TestIdempotency(unittest.TestCase):
    """Running the seed twice on a tmp DB: first run inserts, second run
    skips everything. Backed by idx_products_natural_key UNIQUE INDEX."""

    def test_first_run_inserts_three_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            from data._seed_eod_cards_credits_mortgage import seed, _now_iso
            db = _build_tmp_db(Path(tmp))
            products = [
                {
                    "bank_name": EOD_BANK,
                    "category": cat,
                    "category_ru": cat.capitalize(),
                    "product_name": f"Test {cat}",
                    "rate": None,
                    "conditions": f"url_state:LIVE / probed test",
                    "segment": "retail",
                    "source": "manual",
                    "external_url": url,
                }
                for cat, url in EXPECTED_URLS.items()
            ]
            stats = seed(products, db, parsed_at=_now_iso())
            self.assertEqual(
                stats["inserted"], 3,
                f"first run must insert 3 rows, got {stats}",
            )
            self.assertEqual(
                stats["skipped"], 0,
                f"first run must skip 0 rows, got {stats}",
            )
            self.assertEqual(
                stats["errors"], [],
                f"first run must have no errors, got {stats['errors']}",
            )

    def test_second_run_skips_everything(self):
        with tempfile.TemporaryDirectory() as tmp:
            from data._seed_eod_cards_credits_mortgage import seed, _now_iso
            db = _build_tmp_db(Path(tmp))
            products = [
                {
                    "bank_name": EOD_BANK,
                    "category": cat,
                    "category_ru": cat.capitalize(),
                    "product_name": f"Test {cat}",
                    "rate": None,
                    "conditions": f"url_state:LIVE / probed test",
                    "segment": "retail",
                    "source": "manual",
                    "external_url": url,
                }
                for cat, url in EXPECTED_URLS.items()
            ]
            seed(products, db, parsed_at=_now_iso())
            stats2 = seed(products, db, parsed_at=_now_iso())
            self.assertEqual(
                stats2["inserted"], 0,
                f"second run must insert 0 rows (idempotency), got {stats2}",
            )
            self.assertEqual(
                stats2["skipped"], 3,
                f"second run must skip 3 rows, got {stats2}",
            )

    def test_total_rows_after_two_runs_is_three_not_six(self):
        """Explicit row-count assertion: idempotency prevents duplicates."""
        with tempfile.TemporaryDirectory() as tmp:
            from data._seed_eod_cards_credits_mortgage import seed, _now_iso
            db = _build_tmp_db(Path(tmp))
            products = [
                {
                    "bank_name": EOD_BANK,
                    "category": cat,
                    "category_ru": cat.capitalize(),
                    "product_name": f"Test {cat}",
                    "rate": None,
                    "conditions": f"url_state:LIVE / probed test",
                    "segment": "retail",
                    "source": "manual",
                    "external_url": url,
                }
                for cat, url in EXPECTED_URLS.items()
            ]
            seed(products, db, parsed_at=_now_iso())
            seed(products, db, parsed_at=_now_iso())
            conn = sqlite3.connect(db)
            n = conn.execute(
                "SELECT COUNT(*) FROM products WHERE bank_name=?",
                (EOD_BANK,),
            ).fetchone()[0]
            conn.close()
            self.assertEqual(
                n, 3,
                f"two seed runs must produce exactly 3 rows (idempotency); got {n}",
            )


class TestSchemaInvariants(unittest.TestCase):
    """Every seeded row has segment='retail', source='manual', rate=NULL
    (the landing pages don't surface concrete rates), valid_from set."""

    def test_segment_and_source_match_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            from data._seed_eod_cards_credits_mortgage import seed, _now_iso
            db = _build_tmp_db(Path(tmp))
            products = [
                {
                    "bank_name": EOD_BANK,
                    "category": cat,
                    "category_ru": cat.capitalize(),
                    "product_name": f"Test {cat}",
                    "rate": None,
                    "conditions": f"url_state:LIVE / probed test",
                    "segment": "retail",
                    "source": "manual",
                    "external_url": url,
                }
                for cat, url in EXPECTED_URLS.items()
            ]
            seed(products, db, parsed_at=_now_iso())
            conn = sqlite3.connect(db)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT category, segment, source, rate, valid_from, "
                "external_url, category_ru FROM products WHERE bank_name=?",
                (EOD_BANK,),
            ).fetchall()
            conn.close()
            self.assertEqual(len(rows), 3)
            for row in rows:
                self.assertEqual(
                    row["segment"], "retail",
                    f"category={row['category']} segment must be 'retail'",
                )
                self.assertEqual(
                    row["source"], "manual",
                    f"category={row['category']} source must be 'manual'",
                )
                self.assertIsNone(
                    row["rate"],
                    f"category={row['category']} rate must be NULL "
                    "(landing pages don't surface concrete rates)",
                )
                self.assertIsNotNone(
                    row["valid_from"],
                    f"category={row['category']} valid_from must be set",
                )
                self.assertIn(
                    "united.ru", row["external_url"],
                    f"category={row['category']} external_url must point at united.ru",
                )

    def test_exactly_one_row_per_category(self):
        with tempfile.TemporaryDirectory() as tmp:
            from data._seed_eod_cards_credits_mortgage import seed, _now_iso
            db = _build_tmp_db(Path(tmp))
            products = [
                {
                    "bank_name": EOD_BANK,
                    "category": cat,
                    "category_ru": cat.capitalize(),
                    "product_name": f"Test {cat}",
                    "rate": None,
                    "conditions": f"url_state:LIVE / probed test",
                    "segment": "retail",
                    "source": "manual",
                    "external_url": url,
                }
                for cat, url in EXPECTED_URLS.items()
            ]
            seed(products, db, parsed_at=_now_iso())
            conn = sqlite3.connect(db)
            counts = dict(conn.execute(
                "SELECT category, COUNT(*) FROM products WHERE bank_name=? "
                "GROUP BY category",
                (EOD_BANK,),
            ).fetchall())
            conn.close()
            for cat in EXPECTED_CATEGORIES:
                self.assertEqual(
                    counts.get(cat), 1,
                    f"category={cat} must have exactly 1 row; got {counts.get(cat)}",
                )


@unittest.skipUnless(
    os.environ.get("EOD_LIVE_PROBE") == "1",
    "Live HTTP probe of united.ru is opt-in (set EOD_LIVE_PROBE=1 to enable).",
)
class TestLiveURLProbe(unittest.TestCase):
    """Opt-in: verify the three URLs return HTTP 200 + HTML payload. Skipped
    by default so CI doesn't depend on united.ru reachability.
    """

    def test_all_three_urls_return_200(self):
        from data._seed_eod_cards_credits_mortgage import probe_all
        verdicts = probe_all()
        self.assertEqual(len(verdicts), 3)
        for v in verdicts:
            self.assertTrue(
                v.is_live,
                f"URL {v.url} returned http_code={v.http_code} "
                f"size={v.size_bytes} error={v.error!r}",
            )
            self.assertGreater(
                v.size_bytes, 1024,
                f"URL {v.url} returned < 1KB HTML — likely anti-bot stub",
            )


if __name__ == "__main__":
    unittest.main()
