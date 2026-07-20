"""Bounded RSS/review ingestion into deterministic sentiment signals.

The monitor deliberately uses a fixed source registry. Banki.ru is recorded as
unavailable because its public pages currently return an anti-bot challenge;
it is never scraped through an unreviewed workaround.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import DATABASE_PATH
from app.services.regulatory_rss import RSS_FEEDS, fetch_feed
from app.services.review_sentiment import fetch_sravni_reviews, analyze_sentiment


BANKI_SOURCE = {
    "name": "banki.ru",
    "url": "https://www.banki.ru/products/deposits/",
    "status": "blocked",
    "reason": "public pages return an anti-bot challenge; no stable public RSS/API verified",
}


def _connect(db_path: str | Path = DATABASE_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_sentiment_signal_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS sentiment_signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            external_id TEXT NOT NULL,
            bank_name TEXT,
            signal_type TEXT NOT NULL DEFAULT 'review',
            title TEXT,
            signal_text TEXT NOT NULL,
            sentiment_score REAL NOT NULL,
            sentiment_label TEXT NOT NULL CHECK(
                sentiment_label IN ('positive', 'neutral', 'negative')
            ),
            sentiment_confidence REAL NOT NULL,
            published_at TEXT,
            source_url TEXT,
            fetched_at TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(source, external_id)
        );
        CREATE INDEX IF NOT EXISTS idx_sentiment_signals_bank
            ON sentiment_signals(bank_name);
        CREATE INDEX IF NOT EXISTS idx_sentiment_signals_label
            ON sentiment_signals(sentiment_label);
        CREATE INDEX IF NOT EXISTS idx_sentiment_signals_published
            ON sentiment_signals(published_at DESC);
        """
    )


def _signal_from_rss(item: dict[str, Any], fetched_at: str) -> dict[str, Any] | None:
    if "error" in item:
        return None
    text = "\n".join(filter(None, [item.get("title"), item.get("summary")])).strip()
    if not text:
        return None
    sentiment = analyze_sentiment(text)
    guid = str(item.get("guid") or item.get("url") or text)
    return {
        "source": item.get("agency") or "rss",
        "external_id": guid,
        "bank_name": item.get("agency_name") or item.get("agency"),
        "signal_type": "regulatory",
        "title": item.get("title") or None,
        "signal_text": text,
        "sentiment_score": sentiment["score"],
        "sentiment_label": sentiment["label"],
        "sentiment_confidence": sentiment["confidence"],
        "published_at": item.get("published_at") or None,
        "source_url": item.get("url") or item.get("source_feed"),
        "fetched_at": fetched_at,
    }


def _signal_from_review(record: dict[str, Any], fetched_at: str) -> dict[str, Any]:
    text = "\n".join(filter(None, [record.get("title"), record.get("review_text")])).strip()
    return {
        "source": record["source"],
        "external_id": record["external_id"],
        "bank_name": record.get("bank_name"),
        "signal_type": "review",
        "title": record.get("title"),
        "signal_text": text,
        "sentiment_score": record["sentiment_score"],
        "sentiment_label": record["sentiment_label"],
        "sentiment_confidence": record["sentiment_confidence"],
        "published_at": record.get("published_at"),
        "source_url": record.get("source_url"),
        "fetched_at": fetched_at,
    }


def upsert_signals(records: list[dict[str, Any]], db_path: str | Path = DATABASE_PATH) -> dict[str, int]:
    conn = _connect(db_path)
    ensure_sentiment_signal_schema(conn)
    inserted = 0
    updated = 0
    for record in records:
        exists = conn.execute(
            "SELECT 1 FROM sentiment_signals WHERE source=? AND external_id=?",
            (record["source"], record["external_id"]),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO sentiment_signals (
                source, external_id, bank_name, signal_type, title, signal_text,
                sentiment_score, sentiment_label, sentiment_confidence,
                published_at, source_url, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, external_id) DO UPDATE SET
                bank_name=excluded.bank_name,
                signal_type=excluded.signal_type,
                title=excluded.title,
                signal_text=excluded.signal_text,
                sentiment_score=excluded.sentiment_score,
                sentiment_label=excluded.sentiment_label,
                sentiment_confidence=excluded.sentiment_confidence,
                published_at=excluded.published_at,
                source_url=excluded.source_url,
                fetched_at=excluded.fetched_at,
                updated_at=CURRENT_TIMESTAMP
            """,
            tuple(record[key] for key in (
                "source", "external_id", "bank_name", "signal_type", "title",
                "signal_text", "sentiment_score", "sentiment_label",
                "sentiment_confidence", "published_at", "source_url", "fetched_at",
            )),
        )
        if exists:
            updated += 1
        else:
            inserted += 1
    conn.commit()
    conn.close()
    return {"inserted": inserted, "updated": updated, "total": len(records)}


def refresh_signals(
    db_path: str | Path = DATABASE_PATH,
    page_size: int = 25,
    include_reviews: bool = True,
) -> dict[str, Any]:
    """Fetch fixed RSS sources plus the bounded Sravni review page."""
    fetched_at = datetime.now(timezone.utc).isoformat()
    records: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    for feed in RSS_FEEDS:
        agency = feed["agency"]
        feed_url = feed["url"]
        meta = dict(feed)
        try:
            items = fetch_feed(meta)
            source_records = [r for item in items if (r := _signal_from_rss(item, fetched_at))]
            records.extend(source_records)
            sources.append({"source": agency, "fetched": len(items), "signals": len(source_records)})
        except Exception as exc:
            sources.append({"source": agency, "error": f"{type(exc).__name__}: {exc}"})
    if include_reviews:
        try:
            review_result = fetch_sravni_reviews(page_size=page_size)
            review_records = [_signal_from_review(r, fetched_at) for r in review_result["records"]]
            records.extend(review_records)
            sources.append({
                "source": "sravni.ru",
                "fetched": len(review_result["records"]),
                "signals": len(review_records),
                "errors": review_result["errors"],
            })
        except Exception as exc:
            sources.append({"source": "sravni.ru", "error": f"{type(exc).__name__}: {exc}"})
    sources.append(BANKI_SOURCE.copy())
    counts = upsert_signals(records, db_path=db_path)
    return {"sources": sources, "counts": counts, "fetched_at": fetched_at}


def list_signals(
    db_path: str | Path = DATABASE_PATH,
    bank: str | None = None,
    sentiment: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    conn = _connect(db_path)
    ensure_sentiment_signal_schema(conn)
    where: list[str] = []
    params: list[Any] = []
    if bank:
        where.append("bank_name = ?")
        params.append(bank)
    if sentiment in {"positive", "neutral", "negative"}:
        where.append("sentiment_label = ?")
        params.append(sentiment)
    clause = " WHERE " + " AND ".join(where) if where else ""
    count = conn.execute("SELECT COUNT(*) FROM sentiment_signals" + clause, params).fetchone()[0]
    params += [max(1, min(int(limit), 200)), max(0, int(offset))]
    rows = conn.execute(
        """
        SELECT id, source, external_id, bank_name, signal_type, title,
               signal_text, sentiment_score, sentiment_label,
               sentiment_confidence, published_at, source_url, fetched_at
        FROM sentiment_signals
        """ + clause + " ORDER BY COALESCE(published_at, fetched_at) DESC, id DESC LIMIT ? OFFSET ?",
        params,
    ).fetchall()
    conn.close()
    return {"total": count, "items": [dict(row) for row in rows], "limit": params[-2], "offset": params[-1]}


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Marketing Radar — RSS sentiment monitor")
    parser.add_argument("--once", action="store_true", help="fetch the bounded source set")
    parser.add_argument("--list", action="store_true", help="list stored signals")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = refresh_signals() if args.once else list_signals() if args.list else {"error": "use --once or --list"}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if "error" not in result else 1


if __name__ == "__main__":
    raise SystemExit(main())
