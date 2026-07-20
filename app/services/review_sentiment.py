"""Source-attributed competitor review ingestion and deterministic sentiment.

The public Sravni JSON contract below was verified without authentication on
2026-07-15. Banki.ru is deliberately not used: its review pages return an
anti-bot challenge and it exposes no stable public JSON API.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import requests

from app.config import DATABASE_PATH

SRAVNI_REVIEWS_URL = "https://www.sravni.ru/proxy-reviews/reviews"
SRAVNI_BANKS: dict[str, dict[str, str]] = {
    "СберБанк": {
        "organization_id": "5bb4f767245bc22a520a609b",
        "slug": "sberbank-rossii",
    },
    "Альфа-Банк": {
        "organization_id": "5bb4f767245bc22a520a60fb",
        "slug": "alfa-bank",
    },
    "ВТБ": {
        "organization_id": "5bb4f767245bc22a520a6081",
        "slug": "vtb",
    },
    "Т-Банк": {
        "organization_id": "5bb4f769245bc22a520a6353",
        "slug": "t-bank",
    },
}

_POSITIVE_MARKERS = (
    "быстро", "удобно", "вежлив", "помог", "доволен", "рекоменд",
    "отлич", "приятн", "качествен", "оператив", "понятн", "выгодн",
    "решил", "спасибо", "профессионал",
)
_NEGATIVE_MARKERS = (
    "обман", "ужас", "проблем", "отказ", "жалоб", "блокир", "мошенн",
    "не работает", "не могу", "долго", "хам", "списал", "навяз",
    "ошибк", "потер", "бездейств", "некомпетент", "наруш", "хуже",
)


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_review_schema(conn: sqlite3.Connection) -> None:
    """Create the fresh-install and migrated review contract identically."""
    conn.executescript(
        """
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
            sentiment_label TEXT NOT NULL CHECK(
                sentiment_label IN ('positive', 'neutral', 'negative')
            ),
            sentiment_confidence REAL NOT NULL,
            problem_solved INTEGER DEFAULT 0,
            location TEXT,
            source_url TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(source, external_id)
        );
        CREATE INDEX IF NOT EXISTS idx_reviews_bank
            ON competitor_reviews(bank_name);
        CREATE INDEX IF NOT EXISTS idx_reviews_sentiment
            ON competitor_reviews(sentiment_label);
        CREATE INDEX IF NOT EXISTS idx_reviews_tag
            ON competitor_reviews(product_tag);
        CREATE INDEX IF NOT EXISTS idx_reviews_published
            ON competitor_reviews(published_at DESC);
        """
    )


def analyze_sentiment(text: str, rating: float | int | None = None) -> dict[str, Any]:
    """Return a transparent rating-first sentiment score in [-1, 1].

    Ratings are the strongest explicit signal. Russian lexical markers refine
    the score, especially when the provider has no rating. The algorithm is
    deliberately deterministic so dashboard values are reproducible.
    """
    lowered = (text or "").lower().replace("ё", "е")
    positive_hits = sum(lowered.count(marker.replace("ё", "е")) for marker in _POSITIVE_MARKERS)
    negative_hits = sum(lowered.count(marker.replace("ё", "е")) for marker in _NEGATIVE_MARKERS)
    evidence = positive_hits + negative_hits
    lexical = (positive_hits - negative_hits) / max(evidence, 3)
    lexical = max(-1.0, min(1.0, lexical))

    rating_value: float | None
    try:
        rating_value = float(rating) if rating is not None else None
    except (TypeError, ValueError):
        rating_value = None
    if rating_value is not None and not 1 <= rating_value <= 5:
        rating_value = None

    if rating_value is None:
        score = lexical
        confidence = 0.30
    else:
        rating_score = (rating_value - 3.0) / 2.0
        score = 0.78 * rating_score + 0.22 * lexical
        confidence = 0.62

    score = max(-1.0, min(1.0, score))
    confidence += min(0.20, evidence * 0.04) + min(0.18, abs(score) * 0.18)
    confidence = max(0.0, min(0.98, confidence))
    if score >= 0.20:
        label = "positive"
    elif score <= -0.20:
        label = "negative"
    else:
        label = "neutral"
    return {
        "score": round(score, 4),
        "label": label,
        "confidence": round(confidence, 4),
        "positive_hits": positive_hits,
        "negative_hits": negative_hits,
    }


def _stable_external_id(bank_name: str, item: dict[str, Any]) -> str:
    provider_id = item.get("id")
    if provider_id not in (None, ""):
        return str(provider_id)
    raw = "|".join(
        str(value or "")
        for value in (
            bank_name,
            item.get("date"),
            item.get("title"),
            item.get("text"),
            item.get("rating"),
        )
    )
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def normalize_sravni_review(
    bank_name: str,
    bank_config: dict[str, str],
    item: dict[str, Any],
    fetched_at: str | None = None,
) -> dict[str, Any] | None:
    """Normalize one public Sravni item; blocked/deleted/empty rows are skipped."""
    if item.get("deleted") or item.get("isBlocked"):
        return None
    title = str(item.get("title") or "").strip()
    review_text = str(item.get("text") or "").strip()
    if not title and not review_text:
        return None
    try:
        rating = float(item["rating"]) if item.get("rating") is not None else None
    except (TypeError, ValueError):
        rating = None
    sentiment = analyze_sentiment(f"{title}\n{review_text}", rating)
    location_data = item.get("locationGarData") or item.get("locationData") or {}
    source_url = f"https://www.sravni.ru/bank/{bank_config['slug']}/otzyvy/"
    return {
        "source": "sravni.ru",
        "external_id": _stable_external_id(bank_name, item),
        "bank_name": bank_name,
        "product_tag": str(item.get("reviewTag") or "").strip() or None,
        "title": title or None,
        "review_text": review_text or title,
        "rating": rating,
        # Keep only the public first name; the surname is not needed for analytics.
        "author_name": str(item.get("authorName") or "").strip() or None,
        "published_at": str(item.get("date") or "").strip() or None,
        "sentiment_score": sentiment["score"],
        "sentiment_label": sentiment["label"],
        "sentiment_confidence": sentiment["confidence"],
        "problem_solved": int(bool(item.get("problemSolved"))),
        "location": str(location_data.get("name") or "").strip() or None,
        "source_url": source_url,
        "fetched_at": fetched_at or datetime.now(timezone.utc).isoformat(),
    }


def fetch_sravni_reviews(
    page_size: int = 25,
    timeout: float = 20.0,
    get: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Fetch one bounded latest-review page for each configured bank."""
    page_size = max(1, min(int(page_size), 100))
    requester = get or requests.get
    fetched_at = datetime.now(timezone.utc).isoformat()
    records: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    headers = {
        "Accept": "application/json",
        "User-Agent": "MarketingRadar/3.0 (+local analytics; source-attributed)",
    }
    for index, (bank_name, bank_config) in enumerate(SRAVNI_BANKS.items()):
        params = {
            "FilterBy": "withRates",
            "NewIds": "true",
            "OrderBy": "byDate",
            "PageIndex": 0,
            "PageSize": page_size,
            "ReviewObjectId": bank_config["organization_id"],
            "ReviewObjectType": "banks",
            "WithVotes": "true",
        }
        try:
            response = requester(
                SRAVNI_REVIEWS_URL,
                params=params,
                headers=headers,
                timeout=timeout,
            )
            response.raise_for_status()
            payload = response.json()
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise ValueError("response does not contain items[]")
            for item in items:
                if not isinstance(item, dict):
                    continue
                normalized = normalize_sravni_review(
                    bank_name, bank_config, item, fetched_at=fetched_at
                )
                if normalized:
                    records.append(normalized)
        except Exception as exc:  # one bank must not erase the others
            errors.append({"bank": bank_name, "error": f"{type(exc).__name__}: {exc}"})
        if index < len(SRAVNI_BANKS) - 1:
            time.sleep(0.20)
    return {"records": records, "errors": errors, "fetched_at": fetched_at}


def upsert_reviews(
    records: list[dict[str, Any]], db_path: str | Path = DATABASE_PATH
) -> dict[str, int]:
    """Idempotently upsert normalized records by required source/external_id."""
    conn = _connect(db_path)
    ensure_review_schema(conn)
    inserted = 0
    updated = 0
    sql = """
        INSERT INTO competitor_reviews (
            source, external_id, bank_name, product_tag, title, review_text,
            rating, author_name, published_at, sentiment_score,
            sentiment_label, sentiment_confidence, problem_solved, location,
            source_url, fetched_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, external_id) DO UPDATE SET
            bank_name=excluded.bank_name,
            product_tag=excluded.product_tag,
            title=excluded.title,
            review_text=excluded.review_text,
            rating=excluded.rating,
            author_name=excluded.author_name,
            published_at=excluded.published_at,
            sentiment_score=excluded.sentiment_score,
            sentiment_label=excluded.sentiment_label,
            sentiment_confidence=excluded.sentiment_confidence,
            problem_solved=excluded.problem_solved,
            location=excluded.location,
            source_url=excluded.source_url,
            fetched_at=excluded.fetched_at,
            updated_at=CURRENT_TIMESTAMP
    """
    for record in records:
        key = (record["source"], record["external_id"])
        exists = conn.execute(
            "SELECT 1 FROM competitor_reviews WHERE source=? AND external_id=?",
            key,
        ).fetchone()
        conn.execute(
            sql,
            (
                record["source"], record["external_id"], record["bank_name"],
                record.get("product_tag"), record.get("title"), record["review_text"],
                record.get("rating"), record.get("author_name"),
                record.get("published_at"), record["sentiment_score"],
                record["sentiment_label"], record["sentiment_confidence"],
                int(bool(record.get("problem_solved"))), record.get("location"),
                record["source_url"], record["fetched_at"],
            ),
        )
        if exists:
            updated += 1
        else:
            inserted += 1
    conn.commit()
    conn.close()
    return {"inserted": inserted, "updated": updated, "total": len(records)}


def refresh_reviews(
    page_size: int = 25,
    timeout: float = 20.0,
    db_path: str | Path = DATABASE_PATH,
    get: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    fetched = fetch_sravni_reviews(page_size=page_size, timeout=timeout, get=get)
    persisted = upsert_reviews(fetched["records"], db_path=db_path)
    return {
        "status": "ok" if not fetched["errors"] else "partial",
        "source": "sravni.ru",
        "fetched_at": fetched["fetched_at"],
        "errors": fetched["errors"],
        **persisted,
    }


def query_reviews(
    db_path: str | Path = DATABASE_PATH,
    bank: str | None = None,
    sentiment: str | None = None,
    product_tag: str | None = None,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """Return a filtered feed, transparent sentiment summary, and facets."""
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    conn = _connect(db_path)
    ensure_review_schema(conn)
    where: list[str] = []
    params: list[Any] = []
    if bank:
        where.append("bank_name = ?")
        params.append(bank)
    if sentiment in {"positive", "neutral", "negative"}:
        where.append("sentiment_label = ?")
        params.append(sentiment)
    if product_tag:
        where.append("product_tag = ?")
        params.append(product_tag)
    clause = " WHERE " + " AND ".join(where) if where else ""

    total = conn.execute(
        "SELECT COUNT(*) FROM competitor_reviews" + clause, params
    ).fetchone()[0]
    summary_row = conn.execute(
        """
        SELECT
            SUM(CASE WHEN sentiment_label='positive' THEN 1 ELSE 0 END) positive,
            SUM(CASE WHEN sentiment_label='neutral' THEN 1 ELSE 0 END) neutral,
            SUM(CASE WHEN sentiment_label='negative' THEN 1 ELSE 0 END) negative,
            AVG(rating) avg_rating,
            AVG(sentiment_score) avg_sentiment
        FROM competitor_reviews
        """ + clause,
        params,
    ).fetchone()
    rows = conn.execute(
        """
        SELECT id, source, external_id, bank_name, product_tag, title,
               review_text, rating, author_name, published_at,
               sentiment_score, sentiment_label, sentiment_confidence,
               problem_solved, location, source_url, fetched_at
        FROM competitor_reviews
        """ + clause + " ORDER BY published_at DESC, id DESC LIMIT ? OFFSET ?",
        params + [limit, offset],
    ).fetchall()
    by_bank = [
        dict(row)
        for row in conn.execute(
            """
            SELECT bank_name, COUNT(*) count, AVG(rating) avg_rating,
                   AVG(sentiment_score) avg_sentiment
            FROM competitor_reviews
            GROUP BY bank_name ORDER BY bank_name
            """
        ).fetchall()
    ]
    tags = [
        row[0]
        for row in conn.execute(
            """SELECT DISTINCT product_tag FROM competitor_reviews
               WHERE product_tag IS NOT NULL AND product_tag != ''
               ORDER BY product_tag"""
        ).fetchall()
    ]
    latest_sync = conn.execute(
        "SELECT MAX(fetched_at) FROM competitor_reviews"
    ).fetchone()[0]
    conn.close()
    summary = {
        "positive": summary_row["positive"] or 0,
        "neutral": summary_row["neutral"] or 0,
        "negative": summary_row["negative"] or 0,
        "avg_rating": round(summary_row["avg_rating"], 2)
        if summary_row["avg_rating"] is not None else None,
        "avg_sentiment": round(summary_row["avg_sentiment"], 3)
        if summary_row["avg_sentiment"] is not None else None,
    }
    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [dict(row) for row in rows],
        "summary": summary,
        "by_bank": by_bank,
        "tags": tags,
        "latest_sync": latest_sync,
    }
