import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.services import event_detector
from app.services.compliance_check import check_text, load_compliance_rules
from app.services.feedback_groom import feedback_summary, record_feedback
from app.services.lifecycle_engine import transition_campaigns
from app.services.opportunity_windows import ensure_opportunity_schema
from app.services.rss_monitor import ensure_sentiment_signal_schema, upsert_signals
from app.services.win_back_detector import ensure_win_back_schema, generate_actions


class BackendAgentPhaseTests(unittest.TestCase):
    def test_rules_validation_persists_merged_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event_rules.json"
            with patch.object(event_detector, "RULES_PATH", path):
                rules = event_detector.save_rules({"rate_hike": {"threshold_pp": 1.25}})
                self.assertEqual(rules["rate_hike"]["threshold_pp"], 1.25)
                self.assertIn("negative_sentiment_spike", rules)
                self.assertEqual(event_detector.load_rules()["rate_hike"]["threshold_pp"], 1.25)
                with self.assertRaises(ValueError):
                    event_detector.save_rules({"rate_hike": {"severity": "unsafe"}})

    def test_lifecycle_and_win_back_are_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "phase2.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE products (id INTEGER PRIMARY KEY)")
            ensure_opportunity_schema(conn)
            ensure_win_back_schema(conn)
            conn.execute(
                """INSERT INTO promo_campaigns
                   (competitor_bank, product_type, product_name, end_date, source_url)
                   VALUES ('Тест Банк', 'deposits', 'Вклад', '2026-07-22', 'https://example.test')"""
            )
            conn.commit()
            conn.close()
            result = transition_campaigns("2026-07-15", db_path)
            self.assertEqual(result["summary"]["t7"], 1)
            first = generate_actions("2026-07-15", db_path)
            second = generate_actions("2026-07-15", db_path)
            self.assertEqual(first["created"], 1)
            self.assertEqual(second["created"], 0)
            row = sqlite3.connect(db_path).execute(
                "SELECT stage FROM promo_campaigns"
            ).fetchone()
            self.assertEqual(row[0], "t7")

    def test_sentiment_signal_upsert_and_spike_detector(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "phase3.db"
            conn = sqlite3.connect(db_path)
            ensure_sentiment_signal_schema(conn)
            conn.close()
            records = []
            for index in range(3):
                records.append({
                    "source": "sravni.ru",
                    "external_id": str(index),
                    "bank_name": "Тест Банк",
                    "signal_type": "review",
                    "title": "Проблема",
                    "signal_text": "долго и не работает",
                    "sentiment_score": -0.8,
                    "sentiment_label": "negative",
                    "sentiment_confidence": 0.8,
                    "published_at": "2026-07-14T12:00:00+00:00",
                    "source_url": "https://example.test/review",
                    "fetched_at": "2026-07-15T12:00:00+00:00",
                })
            self.assertEqual(upsert_signals(records, db_path)["inserted"], 3)
            with patch.object(event_detector, "DB_PATH", db_path):
                events = event_detector.detect_negative_sentiment_spike(
                    "2026-07-15",
                    {"negative_sentiment_spike": {
                        "enabled": True, "lookback_days": 7,
                        "min_negative_count": 3,
                        "avg_score_threshold": -0.35,
                        "severity": "warning",
                    }},
                )
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].event_type, "negative_sentiment_spike")

    def test_compliance_baseline_has_broad_rules_and_blocks_clear_risk(self):
        self.assertGreaterEqual(len(load_compliance_rules()), 50)
        result = check_text("Гарантированно одобрим всем без проверки и сообщите код из СМС")
        self.assertEqual(result["level"], "block")
        self.assertTrue(result["flags"])
        self.assertIn("legal", result["categories"])

    def test_feedback_record_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "feedback.db"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            conn.commit()
            conn.close()
            self.assertEqual(record_feedback("action-1", 5, "полезно", "counter_offer", db_path=db_path)["status"], "ok")
            record_feedback("action-2", 1, "не сработало", "counter_offer", db_path=db_path)
            summary = feedback_summary(db_path=db_path)
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["by_action_type"][0]["action_type"], "counter_offer")


if __name__ == "__main__":
    unittest.main()
