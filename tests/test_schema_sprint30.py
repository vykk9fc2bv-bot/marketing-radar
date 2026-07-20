import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.database import SCHEMA_SQL
from app.services.opportunity_windows import ensure_opportunity_schema
from app.services.review_sentiment import ensure_review_schema


def contract(conn, table):
    columns = [(row[1], row[2], row[3], row[4]) for row in conn.execute(f"PRAGMA table_info({table})")]
    indexes = sorted(
        row[1] for row in conn.execute(f"PRAGMA index_list({table})")
        if row[1].startswith("idx_") or row[1].startswith("sqlite_autoindex")
    )
    return columns, indexes


class Sprint30SchemaParityTests(unittest.TestCase):
    def test_fresh_schema_matches_migrated_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            fresh = sqlite3.connect(Path(tmp) / "fresh.db")
            fresh.executescript(SCHEMA_SQL)
            migrated = sqlite3.connect(Path(tmp) / "migrated.db")
            migrated.executescript(
                """CREATE TABLE products (id INTEGER PRIMARY KEY);
                   CREATE TABLE promo_campaigns (
                       id INTEGER PRIMARY KEY AUTOINCREMENT,
                       competitor_bank TEXT NOT NULL,
                       product_type TEXT NOT NULL,
                       description TEXT,
                       start_date DATE,
                       end_date DATE,
                       detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                       source_url TEXT
                   );"""
            )
            ensure_review_schema(migrated)
            ensure_opportunity_schema(migrated)
            for table in ("competitor_reviews", "promo_campaigns"):
                self.assertEqual(contract(fresh, table), contract(migrated, table))
            fresh.close()
            migrated.close()


if __name__ == "__main__":
    unittest.main()
