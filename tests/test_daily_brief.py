"""Tests for app/services/daily_brief.py.

Pure-func tests with an in-memory SQLite database:
- product filter correctness (5 products + exclusions)
- event grouping by bank
- message builders (changes, reviews, opportunities, scripts)
- empty-state honesty (when nothing to show)
- compliance gate on script proposals
"""
import datetime
import json
import os
import sqlite3
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from app.services.daily_brief import (
    EXCLUDED_CATEGORIES,
    PRODUCT_FILTERS,
    _action_hint_from_complaint,
    _extract_review_themes,
    build_daily_brief,
    build_message1_changes,
    build_message2_reviews,
    build_message3_opportunities,
    build_message4_script_proposals,
    filter_events_to_target_products,
    group_events_by_bank,
    group_reviews_by_bank,
    load_events_24h,
    load_opportunities_now,
    load_reviews_24h,
    product_matches_filter,
)


def _in_memory_db(tables_sql: str = "") -> str:
    """Create an in-memory SQLite DB with common tables and return ':memory:'.

    We pass a callable that writes the schema rather than the db_path since
    our module uses _connect(db_path) internally — we create a real temp file
    so both test and module code share it.
    """
    import tempfile
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.executescript(tables_sql)
    conn.commit()
    conn.close()
    return path


_PRODUCT_SCHEMA = """\
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_name TEXT NOT NULL,
    category TEXT NOT NULL,
    product_name TEXT NOT NULL,
    rate REAL,
    conditions TEXT,
    segment TEXT CHECK(segment IN ('retail', 'smb')),
    source TEXT CHECK(source IN ('parsed', 'manual', 'llm')),
    external_url TEXT,
    parsed_at TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    category_ru TEXT, valid_from DATE, valid_until DATE,
    promo_text TEXT, last_seen_at TIMESTAMP
);
"""

_EVENT_SCHEMA = """\
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    bank TEXT NOT NULL,
    category TEXT,
    product_name TEXT,
    anchor_kind TEXT NOT NULL DEFAULT 'product',
    anchor_key TEXT NOT NULL DEFAULT '',
    anchor_date TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL,
    payload_json TEXT,
    source_change_id INTEGER,
    source_promo_id INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP
);
"""

_REVIEW_SCHEMA = """\
CREATE TABLE IF NOT EXISTS competitor_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    bank_name TEXT NOT NULL,
    product_tag TEXT,
    title TEXT,
    review_text TEXT NOT NULL,
    rating REAL,
    author_name TEXT,
    published_at TEXT,
    sentiment_score REAL NOT NULL,
    sentiment_label TEXT NOT NULL,
    sentiment_confidence REAL NOT NULL,
    problem_solved INTEGER DEFAULT 0,
    location TEXT,
    source_url TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
"""

_PROMO_SCHEMA = """\
CREATE TABLE IF NOT EXISTS promo_campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    competitor_bank TEXT NOT NULL,
    product_type TEXT,
    product_name TEXT,
    start_date TEXT,
    end_date TEXT,
    stage TEXT,
    status TEXT DEFAULT 'active'
);
"""

_SCRIPT_SCHEMA = """\
CREATE TABLE IF NOT EXISTS scripts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    version INTEGER DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'draft',
    created_by INTEGER,
    approved_by INTEGER,
    trigger_event TEXT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    variant TEXT, tone TEXT, bank TEXT, product_id INTEGER,
    event_id INTEGER, html_body TEXT,
    compliance_level TEXT, compliance_flags TEXT,
    compliance_suggestions TEXT,
    created_by_telegram_id INTEGER,
    approved_at TIMESTAMP, approval_note TEXT,
    reviewed_by INTEGER
);
"""

_COMPLIANCE_SCHEMA = """\
CREATE TABLE IF NOT EXISTS compliance_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_text TEXT NOT NULL,
    category TEXT,
    source TEXT,
    active INTEGER DEFAULT 1
);
"""

_ALL_SCHEMAS = (
    _PRODUCT_SCHEMA + _EVENT_SCHEMA + _REVIEW_SCHEMA
    + _PROMO_SCHEMA + _SCRIPT_SCHEMA + _COMPLIANCE_SCHEMA
)


class TestProductFilter(unittest.TestCase):
    def test_salary_card_filter(self):
        self.assertEqual(product_matches_filter("cards", "Зарплатная карта ВТБ"), "salary_card")
        self.assertEqual(product_matches_filter("cards", "зарплатная карта сбер"), "salary_card")
        # Generic card without salary marker → excluded (not in PRODUCT_FILTERS)
        self.assertIsNone(product_matches_filter("cards", "Дебетовая карта"))

    def test_deposit_filter(self):
        self.assertEqual(product_matches_filter("deposits", "СмартВклад"), "deposit")
        self.assertEqual(product_matches_filter("deposits", "Вклад 12 мес"), "deposit")

    def test_consumer_loan_filter(self):
        self.assertEqual(product_matches_filter("credits", "Потребкредит"), "consumer_loan")
        self.assertEqual(product_matches_filter("credits", "Кредит наличными"), "consumer_loan")

    def test_mortgage_filter(self):
        self.assertEqual(product_matches_filter("mortgage", "Ипотека молодая"), "mortgage")

    def test_acquiring_filter(self):
        self.assertEqual(product_matches_filter("acquiring", "Торговый эквайринг"), "acquiring")

    def test_excluded_categories(self):
        for cat in EXCLUDED_CATEGORIES:
            self.assertIsNone(product_matches_filter(cat, "Любой продукт"),
                             f"category '{cat}' should be excluded")

    def test_none_category_returns_none(self):
        self.assertIsNone(product_matches_filter(None, "Любой продукт"))
        self.assertIsNone(product_matches_filter("", "Любой продукт"))


class TestGroupers(unittest.TestCase):
    def test_group_events_by_bank(self):
        rows = [
            {"bank": "Сбер", "event_type": "rate_hike", "category": "deposits", "product_name": "Вклад"},
            {"bank": "ВТБ", "event_type": "rate_cut", "category": "credits", "product_name": "Кредит"},
            {"bank": "Сбер", "event_type": "new_product_launched", "category": "cards", "product_name": "Зарплатная карта"},
        ]
        grouped = group_events_by_bank(rows)
        self.assertEqual(set(grouped.keys()), {"Сбер", "ВТБ"})
        self.assertEqual(len(grouped["Сбер"]), 2)

    def test_group_reviews_by_bank(self):
        rows = [
            {"bank_name": "Т-Банк", "review_text": "хорошо", "sentiment_label": "positive"},
            {"bank_name": "Альфа", "review_text": "плохо", "sentiment_label": "negative"},
        ]
        grouped = group_reviews_by_bank(rows)
        self.assertEqual(set(grouped.keys()), {"Т-Банк", "Альфа"})


class TestMessage1Changes(unittest.TestCase):
    def setUp(self):
        self.db_path = _in_memory_db(_ALL_SCHEMAS)
        conn = sqlite3.connect(self.db_path)
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        conn.executemany(
            "INSERT INTO events (event_type, bank, category, product_name, anchor_kind, anchor_key, anchor_date, severity, message, detected_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                ("rate_hike", "Сбер", "deposits", "Вклад 12 мес", "product", "", now[:10], "warning", "Ставка 12→14%", now),
                ("new_product_launched", "Сбер", "cards", "Зарплатная карта МИР", "product", "", now[:10], "info", "Новая карта", now),
                ("product_discontinued", "ВТБ", "credits", "Кредит наличными", "product", "", now[:10], "warning", "Снят", now),
                # Excluded: business_credits
                ("rate_hike", "Т-Банк", "business_credits", "Кредит для бизнеса", "product", "", now[:10], "info", "Бизнес-кредит ставка ↑", now),
            ],
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        os.unlink(self.db_path)

    def test_excludes_non_target_products(self):
        events = load_events_24h(self.db_path)
        filtered = filter_events_to_target_products(events)
        categories = [dict(e)["category"] for e in filtered]
        self.assertNotIn("business_credits", categories)

    def test_groups_by_bank_and_targets_five(self):
        events = load_events_24h(self.db_path)
        msg = build_message1_changes(events, "2026-07-19")
        self.assertIn("Сбер", msg["text"])
        self.assertIn("ВТБ", msg["text"])
        # Business credits excluded → Т-Банк absent
        self.assertNotIn("Т-Банк", msg["text"])
        self.assertIn("changes_24h:banks=", msg["summary"])

    def test_empty_events_returns_no_changes_message(self):
        msg = build_message1_changes([], "2026-07-19")
        self.assertIn("не зафиксировано", msg["text"])
        self.assertEqual(msg["summary"], "no_changes_24h")

    def test_collapses_repeat_events_into_type_groups(self):
        """Sprint 38d: msg1 must aggregate same event_type under one bank.

        Many similar events from one bank (e.g. 12 discontinued products)
        used to expand to one line per event, hiding the dominant signal.
        The new layout groups by (bank, event_type) and shows a
        representative subset with a "+N ещё" overflow tag.
        """
        bank_name = "АльфаБанк"
        repeated = [
            {
                "id": i,
                "event_type": "product_discontinued",
                "bank": bank_name,
                "category": "deposits",
                "product_name": f"Вклад-{i:02d}",
                "severity": "warning",
                "message": "",
                "anchor_date": "2026-07-19",
            }
            for i in range(12)
        ]
        msg = build_message1_changes(repeated, "2026-07-19")
        # Only one "<b>АльфаБанк</b>" header (per-bank grouping holds).
        self.assertEqual(msg["text"].count(f"<b>{bank_name}</b>"), 1)
        # Aggregation marker: count + "×" + EVENT_TYPE_LABEL["product_discontinued"].
        self.assertRegex(msg["text"], r"12 × снят")
        # "+9 ещё" — 12 events, 3 representatives shown.
        self.assertIn("+9 ещё", msg["text"])

    def test_banks_sorted_by_event_count_desc(self):
        """Sprint 38d: hottest bank goes first; alphabetic tiebreaker."""
        hot = "ВТБ"
        cool = "Альфа"
        events = (
            [{"id": i, "event_type": "rate_hike", "bank": hot,
              "category": "deposits", "product_name": f"Вклад-{i}",
              "severity": "info", "message": "", "anchor_date": "2026-07-19"}
             for i in range(8)]
            + [{"id": 99, "event_type": "rate_hike", "bank": cool,
                "category": "deposits", "product_name": "Альфа-Вклад",
                "severity": "info", "message": "", "anchor_date": "2026-07-19"}]
        )
        msg = build_message1_changes(events, "2026-07-19")
        hot_pos = msg["text"].index(f"<b>{hot}</b>")
        cool_pos = msg["text"].index(f"<b>{cool}</b>")
        self.assertLess(hot_pos, cool_pos, "Hotter bank must be first")


class TestMessage2Reviews(unittest.TestCase):
    def test_with_reviews_groups_by_bank(self):
        reviews = [
            {"bank_name": "Альфа", "review_text": "Ужасный сервис", "sentiment_label": "negative",
             "published_at": "2026-07-19", "product_tag": "вклад", "sentiment_score": -0.8,
             "title": "", "rating": 2, "author_name": "", "source_url": ""},
            {"bank_name": "Альфа", "review_text": "Всё отлично", "sentiment_label": "positive",
             "published_at": "2026-07-19", "product_tag": "", "sentiment_score": 0.9,
             "title": "", "rating": 5, "author_name": "", "source_url": ""},
        ]
        msg = build_message2_reviews(reviews, "2026-07-19")
        self.assertIn("Альфа", msg["text"])
        # Sprint 38c follow-up: counter format replaced by themed lines.
        self.assertIn("🔴 Жалобы:", msg["text"])
        self.assertIn("🟢 Сильные:", msg["text"])
        self.assertIn("вклад", msg["text"])
        self.assertNotIn("1 негативных", msg["text"])
        # Summary key switched from counters to themes_complaints/actions.
        self.assertIn("reviews_24h:", msg["summary"])
        self.assertIn("themes_complaints=1", msg["summary"])
        self.assertIn("actions=1", msg["summary"])

    def test_empty_reviews_mentions_no_reviews(self):
        msg = build_message2_reviews([], "2026-07-19")
        self.assertIn("не поступило", msg["text"])
        self.assertEqual(msg["summary"], "no_reviews_24h")


class TestMessage2Themes(unittest.TestCase):
    """Sprint 38c follow-up: themes + action hints replace the counter layout."""

    def test_themes_extraction_groups_by_tag_and_sentiment(self):
        # Bank A: 2 ипотека-negs (different ABS scores), 1 карта-pos.
        # Bank B: 3 кредит-negs (different ABS scores).
        banks = {
            "BankA": [
                {"bank_name": "BankA", "sentiment_label": "negative", "product_tag": "ипотека",
                 "sentiment_score": -0.5, "review_text": "a1"},
                {"bank_name": "BankA", "sentiment_label": "negative", "product_tag": "ипотека",
                 "sentiment_score": -0.9, "review_text": "a2-stronger"},
                {"bank_name": "BankA", "sentiment_label": "positive", "product_tag": "карта",
                 "sentiment_score": 0.7, "review_text": "p1"},
            ],
            "BankB": [
                {"bank_name": "BankB", "sentiment_label": "negative", "product_tag": "кредит",
                 "sentiment_score": -0.3, "review_text": "b1"},
                {"bank_name": "BankB", "sentiment_label": "negative", "product_tag": "кредит",
                 "sentiment_score": -0.6, "review_text": "b2"},
                {"bank_name": "BankB", "sentiment_label": "negative", "product_tag": "кредит",
                 "sentiment_score": -0.4, "review_text": "b3"},
            ],
        }
        themes = _extract_review_themes(banks)
        # BankA: top complaint = ипотека with count=2; sample = strongest ABS (a2-stronger).
        self.assertEqual(themes["BankA"]["top_complaint"], ("ипотека", 2))
        self.assertEqual(themes["BankA"]["negative"][0][2], "a2-stronger")
        # BankB: top complaint = кредит with count=3; sample = strongest ABS (-0.6 → b2).
        self.assertEqual(themes["BankB"]["top_complaint"], ("кредит", 3))
        self.assertEqual(themes["BankB"]["negative"][0][2], "b2")

    def test_action_hint_mapping_known_tags(self):
        # All 5 known mappings.
        self.assertIn("скорость", _action_hint_from_complaint("Ипотека молодая", 2))
        self.assertNotIn("тренд", _action_hint_from_complaint("Ипотека молодая", 2))

        for tag in ("Карта с кэшбэком", "Дебетовая карта", "Кредитная карта Gold"):
            self.assertIn("кэшбэк", _action_hint_from_complaint(tag, 1))

        self.assertIn("пополнения", _action_hint_from_complaint("Срочный вклад", 2))
        self.assertIn("пополнения", _action_hint_from_complaint("Накопительный счёт", 1))

        self.assertIn("одобрение", _action_hint_from_complaint("Потребительский кредит", 2))
        # «кредит» alone (no «кредитн» present) → consumer-loan branch, not card branch.
        self.assertIn("одобрение", _action_hint_from_complaint("Кредит наличными", 1))

        self.assertIn("тариф", _action_hint_from_complaint("Торговый эквайринг", 1))

        # default fallback.
        self.assertIn("общее слабое место", _action_hint_from_complaint("Что-то неведомое", 1))

        # count>=3 → trend suffix on EVERY branch incl. default.
        self.assertIn("тренд", _action_hint_from_complaint("Карта", 4))
        self.assertIn("4", _action_hint_from_complaint("Карта", 4))
        self.assertIn("тренд", _action_hint_from_complaint("непонятно что", 5))

    def test_message2_summary_with_mixed_polarities(self):
        # One bank: 3 negative ипотека (count>=3 → trend) + 2 positive карта.
        reviews = [
            {"bank_name": "Альфа", "sentiment_label": "negative", "product_tag": "ипотека",
             "sentiment_score": -0.7, "review_text": "Долго рассматривают",
             "published_at": "2026-07-19", "title": "", "rating": 2, "author_name": "",
             "source_url": ""},
            {"bank_name": "Альфа", "sentiment_label": "negative", "product_tag": "ипотека",
             "sentiment_score": -0.5, "review_text": "Отказали",
             "published_at": "2026-07-19", "title": "", "rating": 2, "author_name": "",
             "source_url": ""},
            {"bank_name": "Альфа", "sentiment_label": "negative", "product_tag": "ипотека",
             "sentiment_score": -0.9, "review_text": "Очень долго",
             "published_at": "2026-07-19", "title": "", "rating": 1, "author_name": "",
             "source_url": ""},
            {"bank_name": "Альфа", "sentiment_label": "positive", "product_tag": "карта",
             "sentiment_score": 0.8, "review_text": "Удобное приложение",
             "published_at": "2026-07-19", "title": "", "rating": 5, "author_name": "",
             "source_url": ""},
            {"bank_name": "Альфа", "sentiment_label": "positive", "product_tag": "карта",
             "sentiment_score": 0.6, "review_text": "Кэшбэк хороший",
             "published_at": "2026-07-19", "title": "", "rating": 4, "author_name": "",
             "source_url": ""},
        ]
        msg = build_message2_reviews(reviews, "2026-07-19")
        self.assertIn("🔴 Жалобы:", msg["text"])
        self.assertIn("🟢 Сильные:", msg["text"])
        self.assertIn("Как использовать:", msg["text"])
        self.assertIn("ипотек", msg["text"])  # action hint echoes the topic tag
        self.assertIn("скорость", msg["text"])  # ипотек branch hint body
        self.assertIn("(3 жалоб — это уже тренд)", msg["text"])  # count>=3 trend suffix
        self.assertIn("themes_complaints=1", msg["summary"])
        self.assertIn("actions=1", msg["summary"])


class TestMessage3Opportunities(unittest.TestCase):
    def test_with_opps_sorted_by_urgency(self):
        opps = {
            "opportunity_T30": [
                {"bank": "Сбер", "product_type": "deposit", "product_name": "Вклад",
                 "end_date": "2026-08-18", "stage": "t30", "status": "active"}
            ],
            "opportunity_T14": [],
            "opportunity_T7": [
                {"bank": "Альфа", "product_type": "cards", "product_name": "Карта",
                 "end_date": "2026-07-26", "stage": "t7", "status": "active"}
            ],
        }
        msg = build_message3_opportunities(opps, "2026-07-19")
        self.assertIn("T-7", msg["text"])
        t7_pos = msg["text"].index("T-7")
        t30_pos = msg["text"].index("T-30")
        self.assertLess(t7_pos, t30_pos, "T-7 should appear before T-30 (urgency order)")

    def test_no_opps_message(self):
        msg = build_message3_opportunities({}, "2026-07-19")
        self.assertIn("нет", msg["text"])
        self.assertEqual(msg["summary"], "no_opportunities")


class TestMessage4ScriptProposals(unittest.TestCase):
    def test_with_valid_event_generates_proposal(self):
        evs = [
            {"id": 1, "event_type": "rate_hike", "bank": "Сбер",
             "category": "deposits", "product_name": "Вклад 12 мес",
             "severity": "warning", "message": "", "anchor_date": "2026-07-19"},
        ]
        msg = build_message4_script_proposals(evs, "2026-07-19")
        # Sprint 38d: bank-grouped layout. Assert the script's actual
        # content survives the new aggregation rather than a literal
        # "Скрипт:" prefix.
        self.assertIn("Сбер", msg["text"])
        self.assertIn("×", msg["text"])  # count-marker ("1 × ...")
        self.assertIn("повысил ставку", msg["text"])  # proposal body
        self.assertIn("скриптов прошли compliance", msg["text"])
        self.assertIn("scripts:", msg["summary"])
        self.assertIn("approved=", msg["summary"])

    def test_groups_proposals_by_bank_no_top5_cap(self):
        """Sprint 38d: msg4 groups by bank, no hard top-5 cap anymore.

        Previously a `[approved[:5]]` cap hid anything past the 5th
        proposal. With bank grouping the operator sees every bank that
        has proposals, with its type groups and "+N ещё" overflow.
        """
        bank_name = "АльфаБанк"
        # 7 proposals from one bank, one from another.
        evs = (
            [{"id": i, "event_type": "new_product_launched", "bank": bank_name,
              "category": "deposits", "product_name": f"Вклад-{i:02d}",
              "severity": "info", "message": "", "anchor_date": "2026-07-19"}
             for i in range(7)]
            + [{"id": 99, "event_type": "rate_hike", "bank": "ВТБ",
                "category": "deposits", "product_name": "ВТБ-Вклад",
                "severity": "warning", "message": "", "anchor_date": "2026-07-19"}]
        )
        msg = build_message4_script_proposals(evs, "2026-07-19")
        # Both banks surface — no top-5 cap.
        self.assertIn(bank_name, msg["text"])
        self.assertIn("ВТБ", msg["text"])
        # Hot bank (7 proposals) shown before cooler bank (1).
        hot_pos = msg["text"].index(f"<b>{bank_name}</b>")
        cool_pos = msg["text"].index("<b>ВТБ</b>")
        self.assertLess(hot_pos, cool_pos, "Bank with more proposals first")
        # Aggregation marker for the big bank.
        self.assertRegex(msg["text"], r"7 × новый продукт")
        # Overflow: 7 - 2 representatives = 5 more.
        self.assertIn("+5 ещё", msg["text"])
        # Approved count includes both banks.
        self.assertIn("approved=8", msg["summary"])
        self.assertIn("banks=2", msg["summary"])

    def test_excluded_category_events_produce_no_proposals(self):
        evs = [
            {"id": 99, "event_type": "rate_hike", "bank": "Т-Банк",
             "category": "business_credits", "product_name": "Кредит для бизнеса",
             "severity": "info", "message": "", "anchor_date": "2026-07-19"},
        ]
        msg = build_message4_script_proposals(evs, "2026-07-19")
        self.assertIn("нет", msg["text"])
        self.assertEqual(msg["summary"], "no_script_proposals")

    def test_empty_events_produces_no_proposals(self):
        msg = build_message4_script_proposals([], "2026-07-19")
        self.assertIn("нет", msg["text"])


class TestDailyBriefOrchestrator(unittest.TestCase):
    def setUp(self):
        self.db_path = _in_memory_db(_ALL_SCHEMAS)

    def tearDown(self):
        os.unlink(self.db_path)

    def test_brief_returns_all_four_messages(self):
        brief = build_daily_brief("2026-07-19", self.db_path)
        self.assertIn("msg1", brief)
        self.assertIn("msg2", brief)
        self.assertIn("msg3", brief)
        self.assertIn("msg4", brief)
        self.assertEqual(brief["date"], "2026-07-19")
        self.assertIn("totals", brief)
        # window_hours is now part of the orchestrator contract (24h default)
        self.assertEqual(brief["window_hours"], 24)

    def test_window_hours_7d_expands_pull_and_labels(self):
        """A 7-day window labels text correctly and pulls >= the 24h count."""
        brief_24h = build_daily_brief("2026-07-19", self.db_path, hours=24)
        brief_7d = build_daily_brief("2026-07-19", self.db_path, hours=168)
        self.assertEqual(brief_7d["window_hours"], 168)
        self.assertIn("7 дней", brief_7d["msg1"]["text"])
        self.assertIn("7 дней", brief_7d["msg2"]["text"])
        self.assertGreaterEqual(
            brief_7d["totals"]["events_window_total"],
            brief_24h["totals"]["events_window_total"],
        )
        # And the empty-state message should use the same window label.
        self.assertIn("7 дней", brief_7d["msg4"]["text"])

    def test_brief_with_data_populates_messages(self):
        conn = sqlite3.connect(self.db_path)
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        conn.executemany(
            "INSERT INTO events (event_type, bank, category, product_name, anchor_kind, anchor_key, anchor_date, severity, message, detected_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                ("rate_hike", "Сбер", "deposits", "Вклад 12 мес", "product", "", now[:10], "warning", "Ставка ↑ 14%", now),
                ("new_product_launched", "ВТБ", "acquiring", "Эквайринг", "product", "", now[:10], "info", "Новый тариф", now),
            ],
        )
        conn.executemany(
            "INSERT INTO competitor_reviews (source, external_id, bank_name, product_tag, review_text, sentiment_score, sentiment_label, sentiment_confidence, source_url, fetched_at, published_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("sravni", "r1", "Альфа", "вклад", "Ужасно", -0.9, "negative", 0.85, "https://example.com", now, now),
            ],
        )
        conn.executemany(
            "INSERT INTO promo_campaigns (competitor_bank, product_type, product_name, start_date, end_date, stage, status) VALUES (?,?,?,?,?,?,?)",
            [
                ("Т-Банк", "deposit", "Вклад", "2026-06-20", "2026-07-20", "t7", "active"),
            ],
        )
        conn.commit()
        conn.close()

        brief = build_daily_brief("2026-07-19", self.db_path)
        self.assertGreater(brief["totals"]["events_window_total"], 0)
        self.assertIn("Сбер", brief["msg1"]["text"])
        self.assertIn("Альфа", brief["msg2"]["text"])
        self.assertIn("Т-Банк", brief["msg3"]["text"])

    def test_brief_with_data_wires_featured_product_id_into_msg1_button(self):
        """End-to-end: events + matching product row -> msg1 carries RATE_PICK:<id>."""
        conn = sqlite3.connect(self.db_path)
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        # Event AND a matching products row -> orchestrator must resolve featured_pid.
        conn.executemany(
            "INSERT INTO events (event_type, bank, category, product_name, anchor_kind, anchor_key, anchor_date, severity, message, detected_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                ("rate_hike", "СберБанк", "deposits", "СберВклад 12 мес", "product", "", now[:10], "warning", "Ставка ↑ 14%", now),
            ],
        )
        conn.execute(
            "INSERT INTO products (bank_name, category, product_name) VALUES (?,?,?)",
            ("СберБанк", "deposits", "СберВклад 12 мес"),
        )
        conn.commit()
        conn.close()

        brief = build_daily_brief("2026-07-19", self.db_path)
        self.assertEqual(len(brief["msg1"]["buttons"]), 1)
        self.assertEqual(brief["msg1"]["buttons"][0]["text"], "📊 Открыть карточку")
        import re
        self.assertRegex(
            brief["msg1"]["buttons"][0]["callback_data"], r"^RATE_PICK:\d+$"
        )


class TestActionButton(unittest.TestCase):
    """Direct tests for the small _action_button helper."""

    def test_none_featured_returns_empty_list(self):
        from app.services.daily_brief import _action_button
        self.assertEqual(_action_button(None), [])

    def test_valid_featured_id_renders_rate_pick_callback(self):
        from app.services.daily_brief import _action_button
        out = _action_button(42)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["text"], "📊 Открыть карточку")
        self.assertEqual(out[0]["callback_data"], "RATE_PICK:42")

    def test_valid_featured_id_5_renders_rate_pick_5(self):
        from app.services.daily_brief import _action_button
        out = _action_button(5)
        self.assertEqual(out[0]["callback_data"], "RATE_PICK:5")


class TestMessage1ChangesButtonWiring(unittest.TestCase):
    """build_message1_changes must surface _action_button() when featured_product_id is given."""

    def test_with_featured_id_emits_button(self):
        msg = build_message1_changes(
            events=[
                {
                    "category": "deposits",
                    "product_name": "СберВклад",
                    "event_type": "rate_hike",
                    "bank": "СберБанк",
                }
            ],
            date="2026-07-19",
            featured_product_id=42,
        )
        self.assertEqual(len(msg["buttons"]), 1)
        self.assertEqual(msg["buttons"][0]["text"], "📊 Открыть карточку")
        self.assertEqual(msg["buttons"][0]["callback_data"], "RATE_PICK:42")

    def test_with_none_featured_id_emits_no_button(self):
        msg = build_message1_changes(
            events=[
                {
                    "category": "deposits",
                    "product_name": "СберВклад",
                    "event_type": "rate_hike",
                    "bank": "СберБанк",
                }
            ],
            date="2026-07-19",
            featured_product_id=None,
        )
        self.assertEqual(msg["buttons"], [])


if __name__ == "__main__":
    unittest.main()
