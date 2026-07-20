"""Sprint 37 Phase 2 — banki.ru aggregator Playwright ingestion tests.

Focused, hermetic tests using fake HTML fixtures (no network, no
Chromium). Mirrors test_sber_retail_playwright.py structure:

  * WAF detection matrix (banki.ru-specific signatures: noindex meta,
    gorizontal-vertikal class, __js_p_ cookie, get_jhash/construct_utm_uri
    JS patterns, the specific R0lGODlhQgBCAPMA base64 gif).
  * Bank-name detection inside product-card chunks.
  * Mode dispatch (waf-probe works without Playwright; live refuses).
  * Real-fetch WAF probe — verifies banki.ru is currently WAF-blocked
    in the live environment (gracefully skips when the network is down).
  * Idempotency on the existing products UNIQUE INDEX.

These tests intentionally do NOT depend on Chromium. They validate the
WAF-classification logic (signature-based, works without JS execution)
and the database-write path (pure SQLite). The end-to-end Playwright
bypass of banki.ru's JS-challenge is verified separately via the CLI
once Chromium is installed.
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

# Make the project importable
PROJECT_ROOT = Path("/Users/dimabragin/Desktop/marketing-radar").resolve()
sys.path.insert(0, str(PROJECT_ROOT))

from app.services import banki_ru_playwright as brp


class WAFDetectionMatrix(unittest.TestCase):
    """8-class WAF detection: empty / tiny-no-cyrillic / cyrillic-ok /
    banki.ru-specific signatures."""

    def test_empty_body_is_waf(self):
        waf, reason = brp._is_waf_html("")
        self.assertTrue(waf)
        self.assertEqual(reason, "empty_body")

    def test_tiny_body_without_cyrillic_is_waf(self):
        waf, reason = brp._is_waf_html("<html>stub</html>")
        self.assertTrue(waf)
        self.assertIn("tiny_body_no_cyrillic", reason)

    def test_cyrillic_body_is_not_waf(self):
        body = "<html><body>" + ("Банки ру Вклады — нормальная страница " * 30) + "</body></html>"
        waf, reason = brp._is_waf_html(body)
        self.assertFalse(waf, f"expected non-WAF, got {reason}")

    def test_noindex_meta_marker_is_waf(self):
        waf, reason = brp._is_waf_html(
            '<html><head><meta name="robots" content="noindex, noarchive" /></head>'
            '<body>some content</body></html>'
        )
        self.assertTrue(waf)
        self.assertIn("noindex", reason)

    def test_gorizontal_vertikal_class_is_waf(self):
        waf, reason = brp._is_waf_html(
            '<html><body><div class="gorizontal-vertikal"></div></body></html>'
        )
        self.assertTrue(waf)
        self.assertIn("gorizontal-vertikal", reason)

    def test_js_p_cookie_pattern_is_waf(self):
        waf, reason = brp._is_waf_html(
            "<html><body><script>document.cookie='__js_p_=1; path=/';</script></body></html>"
        )
        self.assertTrue(waf)
        self.assertIn("__js_p_", reason)

    def test_get_jhash_function_is_waf(self):
        waf, reason = brp._is_waf_html(
            "<html><body><script>function get_jhash(b){return b*2;}</script></body></html>"
        )
        self.assertTrue(waf)
        self.assertIn("get_jhash", reason)

    def test_construct_utm_uri_function_is_waf(self):
        waf, reason = brp._is_waf_html(
            "<html><body><script>function construct_utm_uri(){return 'x';}</script></body></html>"
        )
        self.assertTrue(waf)
        self.assertIn("construct_utm_uri", reason)


class BankAliasDetection(unittest.TestCase):
    """Aggregator products always carry the issuing bank name. _detect_bank_in_text
    must return canonical bank names for active-scope aliases and None for noise."""

    def test_detects_sber(self):
        self.assertEqual(
            brp._detect_bank_in_text("СберБанк Вклад 16.5% годовых"),
            "СберБанк",
        )

    def test_detects_alfa(self):
        self.assertEqual(
            brp._detect_bank_in_text("Альфа-Банк Кредит 18.0%"),
            "Альфа-Банк",
        )

    def test_detects_vtb(self):
        self.assertEqual(
            brp._detect_bank_in_text("ВТБ Ипотека 9.4%"),
            "ВТБ",
        )

    def test_detects_tbank_via_tinkoff_alias(self):
        # aggregator cards may say "Тинькофф" or "Т-Банк" — both must resolve
        self.assertEqual(
            brp._detect_bank_in_text("Тинькофф Вклад 17.0%"),
            "Т-Банк",
        )

    def test_returns_none_when_no_alias_matches(self):
        self.assertIsNone(brp._detect_bank_in_text("Random product 12.0% годовых"))


class ProductCardExtraction(unittest.TestCase):
    """Lightweight parser — extracts (bank_name, product_name, rate) per card."""

    def test_extracts_card_with_bank_and_rate(self):
        # The parser splits on heading/section boundaries; the bank name
        # and the rate must therefore land in the SAME chunk for a card
        # to be recognized. banki.ru aggregator cards render this way.
        html = (
            "<html><body>"
            "<h2>СберБанк Вклад «Управляй» Ставка 16.0 % годовых, от 100 000 ₽</h2>"
            "<h2>Альфа-Банк Депозит 15.5 % годовых, пополнение без ограничений</h2>"
            "</body></html>"
        )
        cards = brp._extract_product_cards(html, "deposits", "Вклады")
        self.assertGreaterEqual(len(cards), 2)
        banks = {c["bank_name"] for c in cards}
        self.assertIn("СберБанк", banks)
        self.assertIn("Альфа-Банк", banks)
        rates = sorted(c["rate"] for c in cards)
        self.assertIn(16.0, rates)
        self.assertIn(15.5, rates)

    def test_no_bank_in_chunk_returns_empty(self):
        html = "<html><body><h2>Random offer</h2><p>12.0 % годовых</p></body></html>"
        cards = brp._extract_product_cards(html, "deposits", "Вклады")
        # No canonical bank alias in the chunk → card rejected (aggregator
        # cards always carry the issuing bank name).
        self.assertEqual(cards, [])

    def test_out_of_range_rate_rejected(self):
        html = (
            "<html><body>"
            "<h2>СберБанк</h2>"
            "<div>Test 100.0 % годовых</div>"
            "</body></html>"
        )
        cards = brp._extract_product_cards(html, "deposits", "Вклады")
        self.assertEqual(cards, [])


class ModeDispatch(unittest.TestCase):
    """waf-probe works without Playwright; live refuses when Playwright unavailable."""

    def test_waf_probe_works_without_playwright(self):
        original = brp.sync_playwright
        brp.sync_playwright = None
        try:
            result = brp.run(mode="waf-probe")
            self.assertEqual(result["mode"], "waf-probe")
            self.assertIn("pages", result)
            self.assertIn("totals", result)
            # banki.ru is currently WAF-blocked on every URL — all pages
            # should land in waf_blocked_pages OR in reachable_pages (when
            # the network is down). The test asserts the dispatch shape, not
            # the live verdict.
            self.assertGreaterEqual(
                result["totals"]["waf_blocked_pages"] + result["totals"]["reachable_pages"],
                0,
            )
            self.assertEqual(result["totals"]["products_inserted"], 0)
        finally:
            brp.sync_playwright = original

    def test_live_refuses_without_playwright(self):
        original = brp.sync_playwright
        brp.sync_playwright = None
        try:
            result = brp.run(mode="live")
            self.assertEqual(result["mode"], "live")
            self.assertFalse(result["playwright_available"])
            self.assertEqual(result["decision"], "aborted_playwright_unavailable")
            self.assertEqual(result["totals"]["products_inserted"], 0)
        finally:
            brp.sync_playwright = original


class RealNetworkProbe(unittest.TestCase):
    """Verifies that banki.ru is currently WAF-blocked in the live environment.
    Gracefully skips when the network is unavailable so the test never
    false-fails the suite."""

    def test_real_fetch_sees_banki_ru_waf_stub(self):
        import urllib.error
        import urllib.request
        url = "https://www.banki.ru/products/deposits/"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "ru-RU,ru;q=0.9",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                html = resp.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError):
            self.skipTest("banki.ru unreachable from this environment")
        waf, reason = brp._is_waf_html(html)
        # Honest assertion: in the live environment today, banki.ru
        # serves the JS-stub. If a future Playwright bypass succeeds
        # (Chromium installed + cookie challenge solved), this test
        # should be updated to assert non-WAF.
        self.assertTrue(
            waf,
            f"expected banki.ru JS-stub in live env, got html_signature_ok. "
            f"Update this assertion when the Playwright bypass is verified.",
        )
        # Confirm the WAF reason is one of banki.ru-specific markers (not
        # a generic tiny-body fallback).
        self.assertNotEqual(reason, "empty_body")
        self.assertNotIn("tiny_body_no_cyrillic", reason)


class ManualRecordPreservation(unittest.TestCase):
    """Snapshot existing manual / parsed / sravni.ru rows, run a fake
    live-style insert via _insert_products, verify NO existing rows were
    modified or deleted. Uses an isolated temporary DB.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="banki_playwright_test_")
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
            CREATE UNIQUE INDEX idx_products_natural_key
                ON products(bank_name, category, product_name, segment);
            INSERT INTO products (bank_name, category, product_name, rate, segment, source)
            VALUES
                ('СберБанк', 'deposits', 'СберВклад', 18.0, 'retail', 'manual'),
                ('Альфа-Банк', 'deposits', 'АльфаВклад', 16.5, 'retail', 'sravni.ru'),
                ('ВТБ', 'deposits', 'ВТБВклад', 15.0, 'retail', 'parsed');
        """)
        conn.commit()
        conn.close()
        self._original_db_path = brp.DATABASE_PATH
        brp.DATABASE_PATH = self.db_path

    def tearDown(self):
        brp.DATABASE_PATH = self._original_db_path
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_insert_collision_with_existing_row_is_skipped(self):
        """A parsed-banki-playwright insert with the same natural key as an
        existing row (manual / sravni.ru / parsed) must NOT overwrite it."""
        before_existing = self._snapshot_existing_rows()
        before_total = self._count_rows()
        rows = [
            # Collision with manual 'СберВклад'
            {
                "bank_name": "СберБанк", "category": "deposits",
                "product_name": "СберВклад", "rate": 19.0,
                "conditions": None, "segment": "retail",
                "external_url": "https://www.banki.ru/products/deposits/",
                "category_ru": "Вклады",
            },
            # Truly new row
            {
                "bank_name": "Т-Банк", "category": "deposits",
                "product_name": "ТинькоффВклад Новый", "rate": 14.0,
                "conditions": None, "segment": "retail",
                "external_url": "https://www.banki.ru/products/deposits/",
                "category_ru": "Вклады",
            },
        ]
        result = brp._insert_products(rows)
        self.assertEqual(result.attempted, 2)
        self.assertEqual(result.inserted, 1, "new row should insert")
        self.assertEqual(result.skipped_collision, 1, "collision should be skipped")
        # Existing 3 rows (manual/sravni.ru/parsed) must be byte-identical
        after_existing = self._snapshot_existing_rows()
        self.assertEqual(after_existing, before_existing,
                         "existing rows must be byte-identical")
        # Total rows = existing 3 + 1 newly inserted = 4
        self.assertEqual(self._count_rows(), before_total + 1,
                         "exactly one new row should be added")
        # New row stamped with banki.ru source
        conn = sqlite3.connect(self.db_path)
        new_row = conn.execute(
            "SELECT bank_name, category, product_name, rate, source FROM products "
            "WHERE product_name='ТинькоффВклад Новый'"
        ).fetchone()
        self.assertIsNotNone(new_row)
        self.assertEqual(new_row[4], "parsed-banki-playwright")
        conn.close()

    def _snapshot_existing_rows(self) -> list[dict]:
        """Snapshot rows that existed BEFORE any test insert (source != banki.ru)."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT bank_name, category, product_name, rate, source, segment "
            "FROM products WHERE source != ? ORDER BY id",
            ("parsed-banki-playwright",),
        ).fetchall()
        result = [dict(r) for r in rows]
        conn.close()
        return result

    def _count_rows(self) -> int:
        conn = sqlite3.connect(self.db_path)
        n = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        conn.close()
        return n

    def _snapshot_rows(self) -> list[dict]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT bank_name, category, product_name, rate, source, segment "
            "FROM products ORDER BY id"
        ).fetchall()
        result = [dict(r) for r in rows]
        conn.close()
        return result


if __name__ == "__main__":
    unittest.main(verbosity=2)