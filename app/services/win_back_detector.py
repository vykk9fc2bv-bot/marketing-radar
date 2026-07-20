"""Deterministic win-back actions for expiring competitor promotions."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.config import DATABASE_PATH
from app.services.opportunity_windows import ensure_opportunity_schema, stage_for_end_date


ACTION_META = {
    "t7": {
        "action_type": "counter_offer_template",
        "label": "Подготовить контрпредложение",
    },
    "ending_today": {
        "action_type": "counter_offer_template",
        "label": "Запустить срочное контрпредложение",
    },
    "win_back": {
        "action_type": "retention_call_list",
        "label": "Собрать список для win-back звонка",
    },
}


def _connect(db_path: str | Path = DATABASE_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_win_back_schema(conn: sqlite3.Connection) -> None:
    """Create the action table for databases created before Phase 2."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS win_back_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL REFERENCES promo_campaigns(id),
            action_type TEXT NOT NULL,
            action_date DATE NOT NULL,
            status TEXT NOT NULL DEFAULT 'proposed'
                CHECK(status IN ('proposed', 'accepted', 'rejected', 'done')),
            payload_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(campaign_id, action_type, action_date)
        );
        CREATE INDEX IF NOT EXISTS idx_win_back_campaign
            ON win_back_actions(campaign_id);
        CREATE INDEX IF NOT EXISTS idx_win_back_status
            ON win_back_actions(status);
        """
    )


def _as_date(value: str | date | None) -> date:
    if value is None:
        return date.today()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def generate_actions(
    as_of: str | date | None = None,
    db_path: str | Path = DATABASE_PATH,
    require_event: bool = False,
) -> dict[str, Any]:
    """Create idempotent actions for actionable expiry stages.

    When ``require_event`` is true, a matching ``promo_ending_soon`` event is
    required. The normal monitor path leaves it false because lifecycle state
    is itself durable and the event monitor may be run as a separate cron
    step; the payload still records whether the event was present.
    """
    observed = _as_date(as_of)
    conn = _connect(db_path)
    ensure_opportunity_schema(conn)
    ensure_win_back_schema(conn)
    rows = conn.execute(
        """
        SELECT id, competitor_bank, product_type, product_name, description,
               start_date, end_date, source_url, stage, status
        FROM promo_campaigns
        WHERE end_date IS NOT NULL
          AND COALESCE(status, 'active') != 'archived'
        ORDER BY end_date, id
        """
    ).fetchall()
    created = 0
    skipped = 0
    items: list[dict[str, Any]] = []
    for row in rows:
        stage_data = stage_for_end_date(row["end_date"], observed)
        meta = ACTION_META.get(stage_data["stage"])
        if not meta:
            continue
        try:
            event = conn.execute(
                """
                SELECT id FROM events
                WHERE event_type = 'promo_ending_soon'
                  AND source_promo_id = ?
                  AND anchor_date = ?
                ORDER BY id DESC LIMIT 1
                """,
                (row["id"], row["end_date"]),
            ).fetchone()
        except sqlite3.OperationalError:
            event = None
        event_present = event is not None
        if require_event and not event_present:
            continue
        payload = {
            "campaign_id": row["id"],
            "bank": row["competitor_bank"],
            "product_type": row["product_type"],
            "product_name": row["product_name"],
            "end_date": row["end_date"],
            "days_left": stage_data["days_left"],
            "stage": stage_data["stage"],
            "event_type": "promo_ending_soon",
            "event_present": event_present,
            "recommended_action": meta["label"],
            "source_url": row["source_url"],
        }
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO win_back_actions
                (campaign_id, action_type, action_date, payload_json)
            VALUES (?, ?, ?, ?)
            """,
            (row["id"], meta["action_type"], observed.isoformat(),
             json.dumps(payload, ensure_ascii=False)),
        )
        if cursor.rowcount > 0:
            created += 1
        else:
            skipped += 1
        items.append({"campaign_id": row["id"], "action_type": meta["action_type"], **payload})
    conn.commit()
    conn.close()
    return {
        "as_of": observed.isoformat(),
        "created": created,
        "skipped_idempotent": skipped,
        "items": items,
    }


def list_actions(
    db_path: str | Path = DATABASE_PATH,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    conn = _connect(db_path)
    ensure_win_back_schema(conn)
    params: list[Any] = []
    clause = ""
    if status:
        clause = " WHERE w.status = ?"
        params.append(status)
    params.append(max(1, min(int(limit), 500)))
    rows = conn.execute(
        """
        SELECT w.id, w.campaign_id, w.action_type, w.action_date,
               w.status, w.payload_json, w.created_at, w.updated_at,
               p.competitor_bank, p.product_type, p.product_name, p.end_date
        FROM win_back_actions w
        JOIN promo_campaigns p ON p.id = w.campaign_id
        """ + clause + " ORDER BY w.action_date DESC, w.id DESC LIMIT ?",
        params,
    ).fetchall()
    conn.close()
    result = []
    for row in rows:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        result.append(item)
    return result


def run_cycle(as_of: str | date | None = None, db_path: str | Path = DATABASE_PATH) -> dict[str, Any]:
    """Transition campaigns then create win-back actions."""
    from app.services.lifecycle_engine import transition_campaigns
    lifecycle = transition_campaigns(as_of=as_of, db_path=db_path)
    actions = generate_actions(as_of=as_of, db_path=db_path)
    return {"lifecycle": lifecycle, "actions": actions}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Marketing Radar — win-back action generator")
    parser.add_argument("--date", default=None)
    args = parser.parse_args()
    print(json.dumps(run_cycle(args.date), ensure_ascii=False, indent=2))
