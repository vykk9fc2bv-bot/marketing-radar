"""Sprint 35 D2/D3 — sravni.ru RTK Query tests.

Hermetic tests using fake post-hydration HTML fixtures. Covers:
  * WAF detection (reused from sber_retail_playwright semantics)
  * RTK Query key discovery in __NEXT_DATA__
  * bestOffers / topOffers aggregation for mortgage
  * Bank canonicalization (Sber/Alfa/VTB/Tinkoff/T-Bank)
  * Mode dispatch (probe works without Playwright; live refuses)
"""
import json
import re
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path("/Users/dimabragin/Desktop/marketing-radar").resolve()
sys.path.insert(0, str(PROJECT_ROOT))

from app.services import sravni_rtk


def _wrap_next_data(query_dict: dict) -> str:
    """Wrap a dict of query_key -> data in a __NEXT_DATA__ script tag."""
    next_data = {
        "props": {
            "pageProps": {
                "initialReduxState": {
                    "api": {"queries": query_dict}
                }
            }
        }
    }
    payload = json.dumps(next_data, ensure_ascii=False)
    return f'<html><body><script id="__NEXT_DATA__" type="application/json">{payload}</script></body></html>'


class WAFDetection(unittest.TestCase):
    def test_empty_is_waf(self):
        waf, reason = sravni_rtk._is_waf_html("")
        self.assertTrue(waf)
        self.assertEqual(reason, "empty_body")

    def test_servicepipe_marker_is_waf(self):
        waf, _ = sravni_rtk._is_waf_html("<html>rotating gear ServicePipe challenge</html>")
        self.assertTrue(waf)


class RTKQueryExtraction(unittest.TestCase):
    def test_extracts_credits_dataset(self):
        html = _wrap_next_data({
            "getCreditsSearchResults({\"page\":0})": {
                "data": {
                    "data": [
                        {
                            "searchResultId": "cr-1",
                            "bankDetail": {"bankName": "СберБанк", "bankId": "sber"},
                            "product": {
                                "productName": "Кредит наличными",
                                "details": [{"type": "rate", "displayValue": "17.9 %"}],
                                "seedPeriodDays": 1825,
                            },
                        },
                        {
                            "searchResultId": "cr-2",
                            "bankDetail": {"bankName": "Альфа-Банк", "bankId": "alfa"},
                            "product": {
                                "productName": "Кредит Альфа-Деньги",
                                "details": [{"type": "rate", "displayValue": "15.5 %"}],
                            },
                        },
                        {
                            "searchResultId": "cr-3",
                            "bankDetail": {"bankName": "Тинькофф Банк", "bankId": "tinkoff"},
                            "product": {
                                "productName": "Тинькофф Кредит",
                                "details": [{"type": "rate", "displayValue": "12.0 %"}],
                            },
                        },
                    ]
                }
            }
        })
        products, meta = sravni_rtk._parse_html_to_products(html, "credits", "https://www.sravni.ru/kredity/")
        self.assertEqual(len(products), 3)
        self.assertEqual(products[0].bank, "СберБанк")
        self.assertEqual(products[0].rate, 17.9)
        self.assertEqual(products[0].category, "credits")
        self.assertIn("rtk_dataset", meta["query_origins_found"])

    def test_skips_unknown_bank(self):
        html = _wrap_next_data({
            "getCreditsSearchResults({})": {
                "data": {"data": [
                    {
                        "searchResultId": "x-1",
                        "bankDetail": {"bankName": "Райффайзен"},  # not in our 4-bank scope
                        "product": {"productName": "X"},
                    },
                ]}
            }
        })
        products, _ = sravni_rtk._parse_html_to_products(html, "credits", "x")
        self.assertEqual(products, [])

    def test_mortgage_extracts_best_offers_aggregation(self):
        html = _wrap_next_data({
            "getMortgageSearchResults({})": {
                "data": {"data": [
                    {
                        "searchResultId": "m-1",
                        "bankDetail": {"bankName": "СберБанк"},
                        "product": {"productName": "Ипотека готовое жильё", "details": [{"type": "rate", "displayValue": "21.4 %"}]},
                    },
                ]}
            },
            "getBestMortgageOffers({\"limit\":10})": {
                "data": {"bestOffers": {"data": [
                    {
                        "searchResultId": "m-2",
                        "bankDetail": {"bankName": "ВТБ"},
                        "product": {"productName": "ВТБ Ипотека Плюс", "details": [{"type": "rate", "displayValue": "19.9 %"}]},
                    },
                    {
                        "searchResultId": "m-3",
                        "bankDetail": {"bankName": "Альфа-Банк"},
                        "product": {"productName": "Альфа Ипотека", "details": [{"type": "rate", "displayValue": "20.5 %"}]},
                    },
                ]}}
            },
        })
        products, meta = sravni_rtk._parse_html_to_products(html, "mortgage", "x")
        # 1 from rtk_dataset + 2 from best_offers = 3 unique (assuming distinct searchResultId)
        self.assertEqual(len(products), 3)
        self.assertEqual(meta["best_offers_count"], 2)
        self.assertIn("rtk_dataset", meta["query_origins_found"])
        self.assertIn("best_offers", meta["query_origins_found"])

    def test_handles_no_next_data(self):
        products, meta = sravni_rtk._parse_html_to_products(
            "<html><body>no next data</body></html>", "credits", "x"
        )
        self.assertEqual(products, [])
        self.assertEqual(meta["raw_query_count"], 0)


class ModeDispatch(unittest.TestCase):
    def test_probe_works_without_playwright(self):
        original = sravni_rtk.sync_playwright
        sravni_rtk.sync_playwright = None
        try:
            result = sravni_rtk.run(mode="probe")
            self.assertEqual(result["mode"], "probe")
            self.assertFalse(result["playwright_available"])
            # Decision must reflect at least the WAF probe phase ran
            self.assertIn("waf_blocked", result["totals"])
        finally:
            sravni_rtk.sync_playwright = original

    def test_live_refuses_without_playwright(self):
        original = sravni_rtk.sync_playwright
        sravni_rtk.sync_playwright = None
        try:
            result = sravni_rtk.run(mode="live")
            self.assertEqual(result["decision"], "aborted_playwright_unavailable")
            self.assertEqual(result["totals"]["products_inserted"], 0)
        finally:
            sravni_rtk.sync_playwright = original


class BankCanonicalization(unittest.TestCase):
    def test_all_four_banks_normalize(self):
        # Re-use canonicalize_bank from aggregator_parser
        from app.services.aggregator_parser import canonicalize_bank
        self.assertEqual(canonicalize_bank("СберБанк России"), "СберБанк")
        self.assertEqual(canonicalize_bank("Альфа-Банк"), "Альфа-Банк")
        self.assertEqual(canonicalize_bank("ВТБ"), "ВТБ")
        self.assertEqual(canonicalize_bank("Тинькофф Банк"), "Т-Банк")
        self.assertEqual(canonicalize_bank("Т-Банк"), "Т-Банк")
        self.assertIsNone(canonicalize_bank("Райффайзен"))


if __name__ == "__main__":
    unittest.main(verbosity=2)