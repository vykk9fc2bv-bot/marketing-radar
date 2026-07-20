import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.services.opportunity_windows import (
    ensure_opportunity_schema,
    list_opportunities,
    stage_for_end_date,
    upsert_campaign,
)
from app.services.review_sentiment import ensure_review_schema


class OpportunityWindowTests(unittest.TestCase):
    def test_all_stage_boundaries(self):
        as_of = "2026-07-15"
        cases = {
            "2026-08-15": "monitoring",
            "2026-08-14": "t30",
            "2026-07-30": "t30",
            "2026-07-29": "t14",
            "2026-07-23": "t14",
            "2026-07-22": "t7",
            "2026-07-16": "t7",
            "2026-07-15": "ending_today",
            "2026-07-14": "win_back",
            "2026-06-15": "win_back",
            "2026-06-14": "closed",
        }
        for end_date, expected in cases.items():
            with self.subTest(end_date=end_date):
                self.assertEqual(stage_for_end_date(end_date, as_of)["stage"], expected)
        self.assertEqual(stage_for_end_date(None, as_of)["stage"], "unknown")

    def test_unverifiable_campaign_source_is_rejected(self):
        with self.assertRaises(ValueError):
            upsert_campaign({
                "competitor_bank": "Тест Банк",
                "product_type": "deposits",
                "source_url": "javascript:alert(1)",
            })
        with self.assertRaises(ValueError):
            upsert_campaign({
                "competitor_bank": "Тест Банк",
                "product_type": "deposits",
            })

    def test_negative_sentiment_increases_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "opportunities.db"
            conn = sqlite3.connect(db_path)
            ensure_review_schema(conn)
            ensure_opportunity_schema(conn)
            conn.execute(
                """INSERT INTO competitor_reviews (
                    source, external_id, bank_name, review_text, rating,
                    published_at, sentiment_score, sentiment_label,
                    sentiment_confidence, source_url, fetched_at
                ) VALUES ('test','1','Тест Банк','плохо',1,'2026-07-10',
                          -0.8,'negative',0.9,'https://example.test','2026-07-15')"""
            )
            conn.execute(
                """INSERT INTO promo_campaigns (
                    competitor_bank, product_type, product_name, description,
                    start_date, end_date, source_url
                ) VALUES ('Тест Банк','deposits','Вклад','Акция',
                          '2026-06-01','2026-07-20','https://example.test/promo')"""
            )
            conn.commit()
            conn.close()
            result = list_opportunities(db_path, as_of="2026-07-15")
            self.assertEqual(result["items"][0]["stage"], "t7")
            self.assertGreater(result["items"][0]["priority_score"], 78)


if __name__ == "__main__":
    unittest.main()
