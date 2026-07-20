"""Opportunity-window computation over source-attributed promo campaigns."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import DATABASE_PATH

STAGE_META: dict[str, dict[str, Any]] = {
    "monitoring": {
        "label": "Наблюдение",
        "action": "Следить за условиями и готовить гипотезу",
        "base_priority": 25,
        "actionable": False,
    },
    "t30": {
        "label": "T-30",
        "action": "Собрать сегмент и подготовить контрпредложение",
        "base_priority": 45,
        "actionable": True,
    },
    "t14": {
        "label": "T-14",
        "action": "Согласовать оффер, скрипт и канал коммуникации",
        "base_priority": 62,
        "actionable": True,
    },
    "t7": {
        "label": "T-7",
        "action": "Запустить адресную кампанию до окончания акции",
        "base_priority": 78,
        "actionable": True,
    },
    "ending_today": {
        "label": "Завершается сегодня",
        "action": "Перевести готовую кампанию в активный режим",
        "base_priority": 95,
        "actionable": True,
    },
    "win_back": {
        "label": "Win-back окно",
        "action": "Предложить клиентам более выгодную альтернативу",
        "base_priority": 88,
        "actionable": True,
    },
    "closed": {
        "label": "Закрыто",
        "action": "Архивировать результат и зафиксировать эффект",
        "base_priority": 10,
        "actionable": False,
    },
    "unknown": {
        "label": "Дата неизвестна",
        "action": "Уточнить срок действия акции у источника",
        "base_priority": 15,
        "actionable": False,
    },
}


def _connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_opportunity_schema(conn: sqlite3.Connection) -> None:
    """Create/upgrade promo_campaigns without destroying existing rows."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS promo_campaigns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            competitor_bank TEXT NOT NULL,
            product_type TEXT NOT NULL,
            description TEXT,
            start_date DATE,
            end_date DATE,
            detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            source_url TEXT,
            product_name TEXT,
            source_product_id INTEGER REFERENCES products(id),
            status TEXT DEFAULT 'active',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(promo_campaigns)").fetchall()
    }
    additions = {
        "product_name": "TEXT",
        "source_product_id": "INTEGER REFERENCES products(id)",
        "status": "TEXT DEFAULT 'active'",
        "stage": "TEXT DEFAULT 'unknown'",
        "stage_updated_at": "TIMESTAMP",
        "updated_at": "TIMESTAMP DEFAULT CURRENT_TIMESTAMP",
    }
    for name, definition in additions.items():
        if name not in columns:
            conn.execute(
                f"ALTER TABLE promo_campaigns ADD COLUMN {name} {definition}"
            )
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_promo_end_date
            ON promo_campaigns(end_date);
        CREATE INDEX IF NOT EXISTS idx_promo_bank
            ON promo_campaigns(competitor_bank);
        CREATE INDEX IF NOT EXISTS idx_promo_status
            ON promo_campaigns(status);
        CREATE INDEX IF NOT EXISTS idx_promo_stage
            ON promo_campaigns(stage);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_promo_source_product
            ON promo_campaigns(source_product_id)
            WHERE source_product_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_promo_natural_key
            ON promo_campaigns(
                competitor_bank,
                product_type,
                IFNULL(product_name, ''),
                IFNULL(end_date, ''),
                IFNULL(source_url, '')
            );
        """
    )


def _date_value(value: str | date | None) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def stage_for_end_date(
    end_date: str | date | None, as_of: str | date | None = None
) -> dict[str, Any]:
    """Classify every day relative to promo end without boundary gaps."""
    observed = _date_value(as_of) or date.today()
    end = _date_value(end_date)
    if end is None:
        stage = "unknown"
        days_left = None
    else:
        days_left = (end - observed).days
        if days_left > 30:
            stage = "monitoring"
        elif days_left >= 15:
            stage = "t30"
        elif days_left >= 8:
            stage = "t14"
        elif days_left >= 1:
            stage = "t7"
        elif days_left == 0:
            stage = "ending_today"
        elif days_left >= -30:
            stage = "win_back"
        else:
            stage = "closed"
    meta = STAGE_META[stage]
    return {
        "stage": stage,
        "stage_label": meta["label"],
        "recommended_action": meta["action"],
        "base_priority": meta["base_priority"],
        "actionable": meta["actionable"],
        "days_left": days_left,
        "window_start": end.isoformat() if end else None,
        "window_end": (end + timedelta(days=30)).isoformat() if end else None,
    }


def _sentiment_by_bank(
    conn: sqlite3.Connection, as_of: date
) -> dict[str, dict[str, Any]]:
    cutoff = (as_of - timedelta(days=90)).isoformat()
    try:
        rows = conn.execute(
            """
            SELECT bank_name, COUNT(*) review_count,
                   AVG(sentiment_score) avg_sentiment,
                   AVG(rating) avg_rating
            FROM competitor_reviews
            WHERE published_at IS NULL OR published_at >= ?
            GROUP BY bank_name
            """,
            (cutoff,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {
        row["bank_name"]: {
            "review_count": row["review_count"],
            "avg_sentiment": round(row["avg_sentiment"], 3)
            if row["avg_sentiment"] is not None else None,
            "avg_rating": round(row["avg_rating"], 2)
            if row["avg_rating"] is not None else None,
        }
        for row in rows
    }


def _priority(stage: dict[str, Any], sentiment: dict[str, Any] | None) -> int:
    priority = int(stage["base_priority"])
    avg = (sentiment or {}).get("avg_sentiment")
    if avg is not None:
        # Competitor friction strengthens a win-back hypothesis; high loyalty
        # weakens it. Sentiment remains an adjustment, never the sole trigger.
        priority += round(-float(avg) * 14)
    return max(0, min(100, priority))


def list_opportunities(
    db_path: str | Path = DATABASE_PATH,
    as_of: str | date | None = None,
    bank: str | None = None,
    stage: str | None = None,
    actionable: bool | None = None,
) -> dict[str, Any]:
    observed = _date_value(as_of) or date.today()
    # Persist the same stage that the API returns so scheduled consumers can
    # query lifecycle state without reimplementing date arithmetic.
    from app.services.lifecycle_engine import transition_campaigns
    transition_campaigns(as_of=observed, db_path=db_path)
    conn = _connect(db_path)
    ensure_opportunity_schema(conn)
    where: list[str] = []
    params: list[Any] = []
    if bank:
        where.append("competitor_bank = ?")
        params.append(bank)
    clause = " WHERE " + " AND ".join(where) if where else ""
    rows = conn.execute(
        """
        SELECT id, competitor_bank, product_type, product_name, description,
               start_date, end_date, detected_at, source_url,
               source_product_id, status, updated_at
        FROM promo_campaigns
        """ + clause,
        params,
    ).fetchall()
    sentiments = _sentiment_by_bank(conn, observed)
    conn.close()

    items: list[dict[str, Any]] = []
    summary = {key: 0 for key in STAGE_META}
    for row in rows:
        item = dict(row)
        stage_data = stage_for_end_date(item.get("end_date"), observed)
        if stage and stage_data["stage"] != stage:
            continue
        if actionable is not None and stage_data["actionable"] != actionable:
            continue
        sentiment_data = sentiments.get(item["competitor_bank"])
        item.update(stage_data)
        item["sentiment"] = sentiment_data
        item["priority_score"] = _priority(stage_data, sentiment_data)
        summary[stage_data["stage"]] += 1
        items.append(item)
    items.sort(
        key=lambda item: (
            not item["actionable"],
            -item["priority_score"],
            item.get("end_date") or "9999-12-31",
        )
    )
    return {
        "as_of": observed.isoformat(),
        "total": len(items),
        "actionable_total": sum(1 for item in items if item["actionable"]),
        "summary": summary,
        "items": items,
    }


def upsert_campaign(
    payload: dict[str, Any], db_path: str | Path = DATABASE_PATH
) -> dict[str, Any]:
    """Create/update one source-attributed campaign by its natural key."""
    bank = str(payload.get("competitor_bank") or "").strip()
    product_type = str(payload.get("product_type") or "").strip()
    if not bank or not product_type:
        raise ValueError("competitor_bank and product_type are required")
    start_date = payload.get("start_date") or None
    end_date = payload.get("end_date") or None
    if start_date:
        _date_value(start_date)
    if end_date:
        _date_value(end_date)
    if start_date and end_date and _date_value(start_date) > _date_value(end_date):
        raise ValueError("start_date must not be after end_date")
    product_name = str(payload.get("product_name") or "").strip() or None
    description = str(payload.get("description") or "").strip() or None
    source_url = str(payload.get("source_url") or "").strip() or None
    if not source_url:
        raise ValueError("source_url is required for a verifiable campaign")
    from urllib.parse import urlparse
    parsed_source = urlparse(source_url)
    if parsed_source.scheme not in {"http", "https"} or not parsed_source.netloc:
        raise ValueError("source_url must be an absolute http(s) URL")
    status = str(payload.get("status") or "active").strip()
    if status not in {"active", "planned", "expired", "archived"}:
        raise ValueError("status must be active, planned, expired, or archived")

    conn = _connect(db_path)
    ensure_opportunity_schema(conn)
    existing = conn.execute(
        """
        SELECT id FROM promo_campaigns
        WHERE competitor_bank=? AND product_type=?
          AND IFNULL(product_name,'')=IFNULL(?, '')
          AND IFNULL(end_date,'')=IFNULL(?, '')
          AND IFNULL(source_url,'')=IFNULL(?, '')
        """,
        (bank, product_type, product_name, end_date, source_url),
    ).fetchone()
    if existing:
        campaign_id = existing["id"]
        conn.execute(
            """
            UPDATE promo_campaigns
            SET description=?, start_date=?, status=?, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (description, start_date, status, campaign_id),
        )
        created = False
    else:
        cursor = conn.execute(
            """
            INSERT INTO promo_campaigns (
                competitor_bank, product_type, product_name, description,
                start_date, end_date, source_url, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bank, product_type, product_name, description,
                start_date, end_date, source_url, status,
            ),
        )
        campaign_id = cursor.lastrowid
        created = True
    conn.commit()
    conn.close()
    return {"status": "ok", "id": campaign_id, "created": created}


def sync_campaigns_from_products(
    db_path: str | Path = DATABASE_PATH,
) -> dict[str, int]:
    """Sync products with explicit promo_text+valid_until into the registry."""
    conn = _connect(db_path)
    ensure_opportunity_schema(conn)
    products = conn.execute(
        """
        SELECT id, bank_name, category, product_name, promo_text,
               valid_from, valid_until, external_url
        FROM products
        WHERE promo_text IS NOT NULL AND TRIM(promo_text) != ''
          AND valid_until IS NOT NULL
        """
    ).fetchall()
    inserted = 0
    updated = 0
    for product in products:
        existing = conn.execute(
            "SELECT id FROM promo_campaigns WHERE source_product_id=?",
            (product["id"],),
        ).fetchone()
        values = (
            product["bank_name"], product["category"], product["product_name"],
            product["promo_text"], product["valid_from"], product["valid_until"],
            product["external_url"], product["id"],
        )
        if existing:
            conn.execute(
                """
                UPDATE promo_campaigns
                SET competitor_bank=?, product_type=?, product_name=?,
                    description=?, start_date=?, end_date=?, source_url=?,
                    status='active', updated_at=CURRENT_TIMESTAMP
                WHERE source_product_id=?
                """,
                values,
            )
            updated += 1
        else:
            conn.execute(
                """
                INSERT INTO promo_campaigns (
                    competitor_bank, product_type, product_name, description,
                    start_date, end_date, source_url, source_product_id, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')
                """,
                values,
            )
            inserted += 1
    conn.commit()
    conn.close()
    return {"inserted": inserted, "updated": updated, "total": len(products)}
