"""Feedback log and weekly grooming summary for agent-generated actions."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import BASE_DIR, DATABASE_PATH


def _connect(db_path: str | Path = DATABASE_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def ensure_feedback_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS feedback_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action_id TEXT NOT NULL,
            action_type TEXT,
            score INTEGER NOT NULL CHECK(score BETWEEN 1 AND 5),
            comment TEXT,
            user_id INTEGER REFERENCES users(id),
            metadata_json TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_feedback_action ON feedback_log(action_id);
        CREATE INDEX IF NOT EXISTS idx_feedback_type ON feedback_log(action_type);
        CREATE INDEX IF NOT EXISTS idx_feedback_created ON feedback_log(created_at DESC);
        """
    )


def record_feedback(
    action_id: str | int,
    score: int,
    comment: str | None = None,
    action_type: str | None = None,
    user_id: int | None = None,
    metadata: dict[str, Any] | None = None,
    db_path: str | Path = DATABASE_PATH,
) -> dict[str, Any]:
    try:
        score = int(score)
    except (TypeError, ValueError) as exc:
        raise ValueError("score must be an integer from 1 to 5") from exc
    if score < 1 or score > 5:
        raise ValueError("score must be an integer from 1 to 5")
    if action_id is None:
        raise ValueError("action_id is required and must be at most 200 characters")
    action = str(action_id).strip()
    if not action or len(action) > 200:
        raise ValueError("action_id is required and must be at most 200 characters")
    if comment is not None and len(str(comment)) > 5000:
        raise ValueError("comment must be at most 5000 characters")
    conn = _connect(db_path)
    ensure_feedback_schema(conn)
    cursor = conn.execute(
        """
        INSERT INTO feedback_log
            (action_id, action_type, score, comment, user_id, metadata_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (action, str(action_type).strip()[:100] if action_type else None, score,
         str(comment).strip() if comment else None, user_id,
         json.dumps(metadata or {}, ensure_ascii=False)),
    )
    conn.commit()
    feedback_id = cursor.lastrowid
    conn.close()
    return {"status": "ok", "id": feedback_id, "action_id": action, "score": score}


def feedback_summary(
    db_path: str | Path = DATABASE_PATH,
    action_type: str | None = None,
    days: int = 90,
) -> dict[str, Any]:
    days = max(1, min(int(days), 3650))
    conn = _connect(db_path)
    ensure_feedback_schema(conn)
    clause = " AND action_type = ?" if action_type else ""
    params: list[Any] = [f"-{days} days"]
    if action_type:
        params.append(action_type)
    total = conn.execute(
        "SELECT COUNT(*) FROM feedback_log WHERE created_at >= datetime('now', ?)" + clause,
        params,
    ).fetchone()[0]
    rows = conn.execute(
        """
        SELECT COALESCE(action_type, 'unknown') AS action_type,
               COUNT(*) AS count, ROUND(AVG(score), 2) AS avg_score,
               SUM(CASE WHEN score <= 2 THEN 1 ELSE 0 END) AS low_scores
        FROM feedback_log
        WHERE created_at >= datetime('now', ?)
        """ + clause + " GROUP BY COALESCE(action_type, 'unknown') ORDER BY count DESC",
        params,
    ).fetchall()
    distribution = conn.execute(
        "SELECT score, COUNT(*) AS count FROM feedback_log WHERE created_at >= datetime('now', ?)" + clause + " GROUP BY score ORDER BY score",
        params,
    ).fetchall()
    recent = conn.execute(
        """
        SELECT id, action_id, action_type, score, comment, created_at
        FROM feedback_log
        WHERE created_at >= datetime('now', ?)
        """ + clause + " ORDER BY created_at DESC, id DESC LIMIT 20",
        params,
    ).fetchall()
    conn.close()
    return {
        "days": days,
        "total": total,
        "by_action_type": [dict(row) for row in rows],
        "distribution": [dict(row) for row in distribution],
        "recent": [dict(row) for row in recent],
    }


def groom_feedback(
    db_path: str | Path = DATABASE_PATH,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Produce a compact manual weekly review artifact; no automatic policy changes."""
    summary = feedback_summary(db_path=db_path, days=7)
    low = [row for row in summary["by_action_type"] if (row.get("avg_score") or 0) <= 2.5]
    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "review_queue": low,
        "note": "Manual review required; this command does not rewrite rules or approve actions.",
    }
    destination = Path(output_dir) if output_dir else BASE_DIR / "data"
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / "feedback_groom_latest.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    result["path"] = str(path)
    return result


if __name__ == "__main__":
    print(json.dumps(groom_feedback(), ensure_ascii=False, indent=2))
