"""Persisted lifecycle transitions for competitor promotion windows."""
from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.config import DATABASE_PATH
from app.services.opportunity_windows import ensure_opportunity_schema, stage_for_end_date


def _connect(db_path: str | Path = DATABASE_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _as_date(value: str | date | None) -> date:
    if value is None:
        return date.today()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def transition_campaigns(
    as_of: str | date | None = None,
    db_path: str | Path = DATABASE_PATH,
) -> dict[str, Any]:
    """Recalculate and persist every campaign's lifecycle stage.

    ``archived`` is an operator decision and is never overwritten. Other
    statuses remain compatible with the existing API; expired campaigns are
    marked ``expired`` after the 30-day win-back window closes.
    """
    observed = _as_date(as_of)
    conn = _connect(db_path)
    ensure_opportunity_schema(conn)
    rows = conn.execute(
        """
        SELECT id, competitor_bank, product_type, product_name, end_date,
               status, stage
        FROM promo_campaigns
        ORDER BY id
        """
    ).fetchall()
    changed = 0
    summary: dict[str, int] = {}
    items: list[dict[str, Any]] = []
    for row in rows:
        data = stage_for_end_date(row["end_date"], observed)
        stage = data["stage"]
        status = row["status"] or "active"
        next_status = status
        if status != "archived":
            if stage == "closed":
                next_status = "expired"
            elif status == "expired" and stage != "closed":
                next_status = "active"
        if row["stage"] != stage or row["status"] != next_status:
            conn.execute(
                """
                UPDATE promo_campaigns
                SET stage = ?, status = ?, stage_updated_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (stage, next_status, row["id"]),
            )
            changed += 1
        summary[stage] = summary.get(stage, 0) + 1
        items.append({
            "id": row["id"],
            "competitor_bank": row["competitor_bank"],
            "product_type": row["product_type"],
            "product_name": row["product_name"],
            "stage": stage,
            "status": next_status,
            "days_left": data["days_left"],
        })
    conn.commit()
    conn.close()
    return {
        "as_of": observed.isoformat(),
        "changed": changed,
        "total": len(items),
        "summary": summary,
        "items": items,
    }


def run_cycle(as_of: str | date | None = None, db_path: str | Path = DATABASE_PATH) -> dict[str, Any]:
    """Run lifecycle transitions followed by idempotent win-back generation."""
    from app.services.win_back_detector import generate_actions
    lifecycle = transition_campaigns(as_of=as_of, db_path=db_path)
    actions = generate_actions(as_of=as_of, db_path=db_path)
    return {"lifecycle": lifecycle, "actions": actions}


if __name__ == "__main__":
    import argparse
    import json
    parser = argparse.ArgumentParser(description="Marketing Radar — lifecycle engine")
    parser.add_argument("--date", default=None)
    args = parser.parse_args()
    print(json.dumps(run_cycle(args.date), ensure_ascii=False, indent=2))
