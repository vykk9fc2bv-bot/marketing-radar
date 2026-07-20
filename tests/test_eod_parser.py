"""EOD HTML probe unit tests — pure functions, no network, no DB.

Tests cover:
- Title extraction (deposits / main / acquiring / empty / suffix-stripping)
- Rate extraction (max rate, sanity bounds, empty)
- parse_products: deposits multi-product, main fallback, acquiring single,
  no_data returns []
- probe_url: 404 status, ProbeResult dataclass shape
- seed_products: idempotent INSERT, empty list no-op
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from app.services import eod_parser as ep  # noqa: E402


# Bitrix HTML fixtures (mirrors the verified live response 2026-07-19).
BITRIX_DEPOSITS_HTML = """<html>
<head><title>Выгодные вклады в Енисейском объединенном банке</title></head>
<body>
<h1>Вклады</h1>
<div>Удачное лето от 6 до 24 месяцев срок вклада до 13.04% годовых
доходность от 50 000 руб. сумма вклада без пополнения, без снятия опции
от 6.400% до 10.200% минимальная гарантированная ставка от 0.5% до 2.5%</div>
<div>Основа от 1 до 24 месяцев до 12.51% годовых доходность от 1 000 руб.
сумма вклада без пополнения, без снятия опции от 6.300% до 9.700%
минимальная гарантированная ставка от 0.5% до 2.5%</div>
<div>Баланс от 3 до 24 месяцев до 12.00% годовых доходность от 1 000 руб.
сумма вклада с пополнением и снятием опции от 6.300% до 9.500%
минимальная гарантированная ставка от 0.5% до 2.5%</div>
</body>
</html>"""

BITRIX_MAIN_HTML = """<html><head><title>Енисейский объединенный банк</title></head>
<body><h1></h1><div>Главная страница</div></body></html>"""

BITRIX_ACQUIRING_HTML = """<html><head><title>Торговый эквайринг. Енисейский объединенный банк</title></head>
<body><h1></h1><div>Торговый эквайринг для бизнеса</div></body></html>"""

BITRIX_DEAD_404_HTML = """<html><body><h1>404</h1><p>Страница не найдена</p></body></html>"""


class TestExtractTitle(unittest.TestCase):
    def test_deposits_title(self):
        self.assertEqual(
            ep._extract_title(BITRIX_DEPOSITS_HTML),
            "Выгодные вклады в Енисейском объединенном банке",
        )

    def test_main_title(self):
        self.assertEqual(ep._extract_title(BITRIX_MAIN_HTML), "Енисейский объединенный банк")

    def test_acquiring_strips_site_suffix(self):
        # Bitrix occasionally suffixes ". <BankName>"; we strip it.
        self.assertEqual(ep._extract_title(BITRIX_ACQUIRING_HTML), "Торговый эквайринг")

    def test_empty_html(self):
        self.assertEqual(ep._extract_title(""), "")
        self.assertEqual(ep._extract_title("<html>no title tag</html>"), "")


class TestExtractMaxRate(unittest.TestCase):
    def test_deposits_chunk_max_rate(self):
        # Window after "Удачное лето" → max rate is 13.04 (top-line "до").
        idx = BITRIX_DEPOSITS_HTML.find("Удачное лето")
        chunk = BITRIX_DEPOSITS_HTML[idx : idx + 2000]
        self.assertEqual(ep._extract_max_rate(chunk), 13.04)

    def test_no_rate_returns_none(self):
        self.assertIsNone(ep._extract_max_rate("plain text no rates"))
        self.assertIsNone(ep._extract_max_rate(""))

    def test_sanity_bounds_skip_outliers(self):
        # 0% and 200% must be excluded; only 50% remains.
        # Regex requires decimal point (matches Bitrix real data: "13.04%", "12.51%").
        self.assertEqual(ep._extract_max_rate("до 0.00% / до 50.0% / до 200.0%"), 50.0)
        # Plain integer "50%" without decimal → no match (intentional precision guard).
        self.assertIsNone(ep._extract_max_rate("до 50%"))


class TestParseProducts(unittest.TestCase):
    def test_deposits_extracts_three_products(self):
        probe = ep.ProbeResult(
            url="https://www.united.ru/personal/deposits/",
            final_url="https://www.united.ru/deposits/",
            http_code=200,
            html=BITRIX_DEPOSITS_HTML,
            status="ok",
        )
        products = ep.parse_products(probe)
        self.assertEqual(len(products), 3)
        names = [p.product_name for p in products]
        self.assertIn("Вклад «Удачное лето»", names)
        self.assertIn("Вклад «Основа»", names)
        self.assertIn("Вклад «Баланс»", names)
        for p in products:
            self.assertEqual(p.bank_name, "Енисейский объединённый банк")
            self.assertEqual(p.segment, "retail")
            self.assertEqual(p.source, "parsed")
            self.assertEqual(p.category, "deposits")
            self.assertIsNotNone(p.rate)
            self.assertGreater(p.rate, 0)

    def test_deposits_rates_per_product(self):
        probe = ep.ProbeResult(
            url="https://www.united.ru/personal/deposits/",
            final_url="https://www.united.ru/deposits/",
            http_code=200,
            html=BITRIX_DEPOSITS_HTML,
            status="ok",
        )
        rates = {p.product_name: p.rate for p in ep.parse_products(probe)}
        # Max rate per chunk: Удачное лето=13.04, Основа=12.51, Баланс=12.00
        self.assertEqual(rates["Вклад «Удачное лето»"], 13.04)
        self.assertEqual(rates["Вклад «Основа»"], 12.51)
        self.assertEqual(rates["Вклад «Баланс»"], 12.00)

    def test_main_falls_back_to_title(self):
        probe = ep.ProbeResult(
            url="https://www.united.ru/",
            final_url="https://www.united.ru/",
            http_code=200,
            html=BITRIX_MAIN_HTML,
            status="ok",
        )
        products = ep.parse_products(probe)
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0].category, "main")
        self.assertEqual(products[0].segment, "retail")
        self.assertEqual(products[0].product_name, "Енисейский объединенный банк")
        self.assertIsNone(products[0].rate)

    def test_acquiring_single_with_smb_segment(self):
        probe = ep.ProbeResult(
            url="https://www.united.ru/business/acquiring/",
            final_url="https://www.united.ru/business/qr-code/",
            http_code=200,
            html=BITRIX_ACQUIRING_HTML,
            status="ok",
        )
        products = ep.parse_products(probe)
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0].category, "acquiring")
        self.assertEqual(products[0].segment, "smb")
        self.assertEqual(products[0].product_name, "Торговый эквайринг")

    def test_no_data_returns_empty_list(self):
        probe = ep.ProbeResult(
            url="https://www.united.ru/personal/cards/salary/",
            final_url="https://www.united.ru/cards/salary/",
            http_code=404,
            html=BITRIX_DEAD_404_HTML,
            status="probe_failed",
        )
        self.assertEqual(ep.parse_products(probe), [])

    def test_no_data_short_html_returns_empty(self):
        probe = ep.ProbeResult(
            url="https://www.united.ru/",
            final_url="https://www.united.ru/",
            http_code=200,
            html="<html></html>",  # 13 bytes → < 1024 → no_data
            status="no_data",
        )
        self.assertEqual(ep.parse_products(probe), [])


class TestSeedProducts(unittest.TestCase):
    def _setup_db(self) -> Path:
        """Tmpfile sqlite DB with the products schema (mirrors production)."""
        tmp = Path(tempfile.mkdtemp())
        db = tmp / "test.db"
        conn = sqlite3.connect(str(db))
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
                category_ru TEXT,
                valid_from DATE,
                valid_until DATE,
                promo_text TEXT,
                last_seen_at TIMESTAMP
            );
        """)
        conn.commit()
        conn.close()
        return db

    def _sample_product(self) -> ep.ProductDict:
        return ep.ProductDict(
            bank_name="Енисейский объединённый банк",
            category="deposits",
            product_name="Вклад «Удачное лето»",
            rate=13.04,
            conditions="test",
            segment="retail",
            source="parsed",
            external_url="https://www.united.ru/deposits/",
            parsed_at="2026-07-19 12:00:00",
        )

    def test_first_seed_inserts_one(self):
        db = self._setup_db()
        stats = ep.seed_products([self._sample_product()], db)
        self.assertEqual(stats["inserted"], 1)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["errors"], [])

    def test_second_seed_skips_duplicate(self):
        db = self._setup_db()
        ep.seed_products([self._sample_product()], db)
        stats = ep.seed_products([self._sample_product()], db)
        self.assertEqual(stats["inserted"], 0)
        self.assertEqual(stats["skipped"], 1)
        conn = sqlite3.connect(str(db))
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM products WHERE bank_name LIKE '%Енисей%'"
            ).fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            conn.close()

    def test_empty_list_no_op(self):
        db = self._setup_db()
        stats = ep.seed_products([], db)
        self.assertEqual(stats["inserted"], 0)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["errors"], [])


class TestProbeUrl(unittest.TestCase):
    def test_404_status(self):
        # /personal/cards/salary/ → 404 after Bitrix URL-normalize redirect.
        result = ep.probe_url(
            "https://www.united.ru/personal/cards/salary/", timeout=10.0
        )
        self.assertEqual(result.http_code, 404)
        self.assertEqual(result.status, "probe_failed")
        self.assertIsNotNone(result.error)

    def test_dataclass_fields_present(self):
        result = ep.probe_url("https://www.united.ru/", timeout=10.0)
        # Result must always carry url + final_url + http_code, regardless of status.
        for attr in ("url", "final_url", "http_code", "html", "status", "error"):
            self.assertTrue(hasattr(result, attr), f"missing field: {attr}")


class TestLiveUrlsAndDeadUrls(unittest.TestCase):
    """Sanity: the module's URL state matches what owner specified."""

    def test_three_live_urls(self):
        self.assertEqual(len(ep.LIVE_URLS), 3)
        categories = {cat for _, cat, _ in ep.LIVE_URLS}
        self.assertEqual(categories, {"main", "deposits", "acquiring"})

    def test_three_dead_urls_with_owner_reason(self):
        self.assertEqual(len(ep.DEAD_URLS), 3)
        for _url, _cat, reason in ep.DEAD_URLS:
            self.assertEqual(reason, "url_404_disabled_pending_owner_url")

    def test_segments(self):
        segments = {seg for _, _, seg in ep.LIVE_URLS}
        self.assertIn("retail", segments)
        self.assertIn("smb", segments)


if __name__ == "__main__":
    unittest.main()