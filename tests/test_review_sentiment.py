import tempfile
import unittest
from pathlib import Path

from app.services.review_sentiment import (
    ensure_review_schema,
    normalize_sravni_review,
    upsert_reviews,
    analyze_sentiment,
)


class ReviewSentimentTests(unittest.TestCase):
    def test_rating_first_labels(self):
        self.assertEqual(analyze_sentiment("Ужасная проблема", 1)["label"], "negative")
        self.assertEqual(analyze_sentiment("Отлично и удобно", 5)["label"], "positive")
        self.assertEqual(analyze_sentiment("Обычное обслуживание", 3)["label"], "neutral")

    def test_fallback_external_id_is_stable_and_upsert_is_idempotent(self):
        config = {"slug": "test-bank", "organization_id": "org"}
        item = {
            "date": "2026-07-10T10:00:00Z",
            "title": "Быстро помогли",
            "text": "Удобно, спасибо",
            "rating": 5,
            "reviewTag": "serviceLevel",
        }
        first = normalize_sravni_review("Тест Банк", config, item, "2026-07-15T00:00:00Z")
        second = normalize_sravni_review("Тест Банк", config, item, "2026-07-16T00:00:00Z")
        self.assertEqual(first["external_id"], second["external_id"])
        self.assertTrue(first["external_id"].startswith("sha256:"))
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "reviews.db"
            result1 = upsert_reviews([first], db_path)
            result2 = upsert_reviews([second], db_path)
            self.assertEqual(result1, {"inserted": 1, "updated": 0, "total": 1})
            self.assertEqual(result2, {"inserted": 0, "updated": 1, "total": 1})


if __name__ == "__main__":
    unittest.main()
