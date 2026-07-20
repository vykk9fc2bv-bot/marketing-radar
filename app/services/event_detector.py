"""Sprint 2.5b + Sprint 3.1 — event detector over product, promo, and sentiment data.

Reads `data/event_rules.json` for thresholds/lookbacks/keywords. Falls back to
hard-coded defaults if the file is missing or a key is absent.

Event types:
  - rate_hike              : `product_changes` row with change_type='new_rate' AND
                              (new - old) > +threshold_pp, within lookback_days.
  - rate_cut               : same, (new - old) < -threshold_pp.
  - new_product_launched   : change_type='new_product' within lookback_days.
  - product_discontinued   : change_type='removed'     within lookback_days.
  - cashback_changed       : change_type IN ('promo','fee_change') AND conditions
                              contain any of the configured cashback keywords.
  - promo_ending_soon      : `promo_campaigns` row with end_date within
                              (now, now + window_days].

Idempotency: every event INSERT OR IGNOREs on
  UNIQUE(bank, event_type, anchor_kind, anchor_key, anchor_date)
so re-running for the same date or after a crash is a no-op.

This module is import-safe (no FastAPI dependency, no LLM calls).
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, asdict, field
from datetime import date as _date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from app.config import BASE_DIR

DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "marketing_radar.db"
RULES_PATH = DATA_DIR / "event_rules.json"


# ============================================================ Defaults

DEFAULT_RULES: dict[str, dict] = {
    "rate_hike": {
        "enabled": True, "threshold_pp": 0.5, "lookback_days": 7, "severity": "warning",
    },
    "rate_cut": {
        "enabled": True, "threshold_pp": 0.5, "lookback_days": 7, "severity": "info",
    },
    "new_product_launched": {
        "enabled": True, "lookback_days": 7, "severity": "info",
    },
    "product_discontinued": {
        "enabled": True, "lookback_days": 7, "severity": "warning",
    },
    "cashback_changed": {
        "enabled": True, "lookback_days": 7, "severity": "info",
        "keywords": ["кешбэк", "кэшбэк", "cashback", "возврат"],
    },
    "promo_ending_soon": {
        "enabled": True, "window_days": 14, "min_window_days": 0, "severity": "warning",
    },
    "negative_sentiment_spike": {
        "enabled": True, "lookback_days": 7, "min_negative_count": 3,
        "avg_score_threshold": -0.35, "severity": "warning",
    },
}


def load_rules() -> dict[str, dict]:
    """Merge `data/event_rules.json` over DEFAULT_RULES. Missing file = defaults."""
    if not RULES_PATH.exists():
        return {k: dict(v) for k, v in DEFAULT_RULES.items()}
    try:
        user_rules = json.loads(RULES_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print(f"[event_detector] WARNING: invalid JSON in event_rules.json: {e}; using defaults")
        return {k: dict(v) for k, v in DEFAULT_RULES.items()}
    merged = {k: dict(v) for k, v in DEFAULT_RULES.items()}
    for k, v in user_rules.items():
        if k.startswith("_"):
            continue
        if k not in merged:
            continue
        if isinstance(v, dict):
            merged[k].update({kk: vv for kk, vv in v.items() if kk != "_comment"})
    return merged


def save_rules(candidate: dict[str, Any]) -> dict[str, dict]:
    """Validate and persist editable event rules, returning the merged result.

    The JSON file remains the single source of truth. Unknown rule names and
    invalid values are rejected so the admin UI cannot silently disable a
    detector through a malformed payload.
    """
    if not isinstance(candidate, dict):
        raise ValueError("rules must be a JSON object")
    merged = {k: dict(v) for k, v in DEFAULT_RULES.items()}
    errors: list[str] = []
    for key, raw in candidate.items():
        if key.startswith("_"):
            continue
        if key not in DEFAULT_RULES:
            errors.append(f"unknown rule: {key}")
            continue
        if not isinstance(raw, dict):
            errors.append(f"{key}: expected object")
            continue
        value = dict(raw)
        if "enabled" in value and not isinstance(value["enabled"], bool):
            errors.append(f"{key}.enabled must be boolean")
        for numeric in ("threshold_pp", "lookback_days", "window_days", "min_window_days", "min_negative_count"):
            if numeric in value:
                try:
                    parsed = float(value[numeric]) if numeric == "threshold_pp" else int(value[numeric])
                    if parsed < 0:
                        raise ValueError
                    value[numeric] = parsed
                except (TypeError, ValueError):
                    errors.append(f"{key}.{numeric} must be a non-negative number")
        if "avg_score_threshold" in value:
            try:
                value["avg_score_threshold"] = float(value["avg_score_threshold"])
                if not -1 <= value["avg_score_threshold"] <= 1:
                    raise ValueError
            except (TypeError, ValueError):
                errors.append(f"{key}.avg_score_threshold must be between -1 and 1")
        if "severity" in value and value["severity"] not in {"info", "warning", "critical"}:
            errors.append(f"{key}.severity must be info, warning, or critical")
        if "keywords" in value:
            if not isinstance(value["keywords"], list) or not all(isinstance(x, str) and x.strip() for x in value["keywords"]):
                errors.append(f"{key}.keywords must be a non-empty string list")
            else:
                value["keywords"] = [x.strip() for x in value["keywords"][:50]]
        merged[key].update(value)
    if errors:
        raise ValueError("; ".join(errors))
    RULES_PATH.write_text(
        json.dumps({"_comment": "Editable event detector thresholds", **merged}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return merged


# ============================================================ Data classes


@dataclass
class DetectedEvent:
    event_type: str
    bank: str
    category: str | None
    product_name: str | None
    anchor_kind: str  # 'product' | 'promo'
    anchor_key: str
    anchor_date: str
    severity: str
    message: str
    payload: dict[str, Any] = field(default_factory=dict)
    source_change_id: int | None = None
    source_promo_id: int | None = None


# ============================================================ Detectors


def _parse_rate(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def detect_rate_changes(target_date: str, rules: dict) -> list[DetectedEvent]:
    """rate_hike / rate_cut from product_changes where change_type='new_rate'.

    The sign of (new_rate - old_rate) splits into the two event types.
    Threshold (default 0.5 percentage points) suppresses noise from sub-pp
    rounding/refresh.
    """
    events: list[DetectedEvent] = []
    target = datetime.strptime(target_date, "%Y-%m-%d").date()

    hike_cfg = rules.get("rate_hike", {})
    cut_cfg = rules.get("rate_cut", {})
    if not (hike_cfg.get("enabled") or cut_cfg.get("enabled")):
        return events
    lookback = max(
        int(hike_cfg.get("lookback_days", 7)),
        int(cut_cfg.get("lookback_days", 7)),
    )
    threshold = max(
        float(hike_cfg.get("threshold_pp", 0.5)),
        float(cut_cfg.get("threshold_pp", 0.5)),
    )
    cutoff = (target - timedelta(days=lookback)).isoformat()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """SELECT id, bank, category, product_name, old_value, new_value, snapshot_date
           FROM product_changes
           WHERE change_type = 'new_rate'
             AND snapshot_date IS NOT NULL
             AND snapshot_date >= ? AND snapshot_date <= ?
           ORDER BY snapshot_date DESC, id DESC""",
        (cutoff, target_date),
    )
    rows = cur.fetchall()
    conn.close()

    for r in rows:
        old_rate = _parse_rate(r["old_value"])
        new_rate = _parse_rate(r["new_value"])
        if old_rate is None or new_rate is None:
            continue
        delta = new_rate - old_rate
        if abs(delta) < threshold:
            continue
        if delta > 0 and hike_cfg.get("enabled"):
            et = "rate_hike"
            sev = hike_cfg.get("severity", "warning")
            arrow = "↑"
        elif delta < 0 and cut_cfg.get("enabled"):
            et = "rate_cut"
            sev = cut_cfg.get("severity", "info")
            arrow = "↓"
        else:
            continue
        msg = (
            f"{r['bank']} · {r['product_name']} ({r['category']}): "
            f"ставка {old_rate:.2f}% {arrow} {new_rate:.2f}% "
            f"(Δ {delta:+.2f} пп)"
        )
        events.append(DetectedEvent(
            event_type=et,
            bank=r["bank"],
            category=r["category"],
            product_name=r["product_name"],
            anchor_kind="product",
            anchor_key=r["product_name"],
            anchor_date=r["snapshot_date"],
            severity=sev,
            message=msg,
            payload={
                "old_rate": old_rate,
                "new_rate": new_rate,
                "delta_pp": round(delta, 4),
                "threshold_pp": threshold,
                "source_date": r["snapshot_date"],
            },
            source_change_id=r["id"],
        ))
    return events


def detect_product_lifecycle(
    target_date: str, rules: dict, change_type: str, event_type: str
) -> list[DetectedEvent]:
    """new_product_launched / product_discontinued from product_changes.

    `change_type` is the source label ('new_product' | 'removed'),
    `event_type` is the events-table label.
    """
    cfg = rules.get(event_type, {})
    if not cfg.get("enabled"):
        return []
    lookback = int(cfg.get("lookback_days", 7))
    target = datetime.strptime(target_date, "%Y-%m-%d").date()
    cutoff = (target - timedelta(days=lookback)).isoformat()
    sev = cfg.get("severity", "info")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """SELECT id, bank, category, product_name, old_value, new_value, snapshot_date
           FROM product_changes
           WHERE change_type = ?
             AND snapshot_date IS NOT NULL
             AND snapshot_date >= ? AND snapshot_date <= ?
           ORDER BY snapshot_date DESC, id DESC""",
        (change_type, cutoff, target_date),
    )
    rows = cur.fetchall()
    conn.close()

    events: list[DetectedEvent] = []
    for r in rows:
        if event_type == "new_product_launched":
            msg = (
                f"{r['bank']} · новый продукт: {r['product_name']} ({r['category']})"
            )
            if r["new_value"]:
                msg += f" — {r['new_value'][:120]}"
        else:  # product_discontinued
            msg = (
                f"{r['bank']} · продукт удалён: {r['product_name']} ({r['category']})"
            )
            if r["old_value"]:
                msg += f" — был: {r['old_value'][:120]}"
        events.append(DetectedEvent(
            event_type=event_type,
            bank=r["bank"],
            category=r["category"],
            product_name=r["product_name"],
            anchor_kind="product",
            anchor_key=r["product_name"],
            anchor_date=r["snapshot_date"],
            severity=sev,
            message=msg,
            payload={
                "source_date": r["snapshot_date"],
                "old_value": r["old_value"],
                "new_value": r["new_value"],
            },
            source_change_id=r["id"],
        ))
    return events


def detect_cashback_changed(target_date: str, rules: dict) -> list[DetectedEvent]:
    """Conditions changed AND the new text contains a cashback keyword."""
    cfg = rules.get("cashback_changed", {})
    if not cfg.get("enabled"):
        return []
    lookback = int(cfg.get("lookback_days", 7))
    keywords: list[str] = cfg.get("keywords") or DEFAULT_RULES["cashback_changed"]["keywords"]
    if not keywords:
        return []
    kw_re = re.compile("|".join(re.escape(k) for k in keywords), re.IGNORECASE)
    target = datetime.strptime(target_date, "%Y-%m-%d").date()
    cutoff = (target - timedelta(days=lookback)).isoformat()
    sev = cfg.get("severity", "info")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """SELECT id, bank, category, product_name, old_value, new_value, snapshot_date
           FROM product_changes
           WHERE change_type IN ('promo', 'fee_change')
             AND new_value IS NOT NULL
             AND snapshot_date IS NOT NULL
             AND snapshot_date >= ? AND snapshot_date <= ?
           ORDER BY snapshot_date DESC, id DESC""",
        (cutoff, target_date),
    )
    rows = cur.fetchall()
    conn.close()

    events: list[DetectedEvent] = []
    for r in rows:
        if not kw_re.search(r["new_value"] or ""):
            continue
        msg = (
            f"{r['bank']} · {r['product_name']} ({r['category']}): "
            f"изменены условия кешбэка"
        )
        events.append(DetectedEvent(
            event_type="cashback_changed",
            bank=r["bank"],
            category=r["category"],
            product_name=r["product_name"],
            anchor_kind="product",
            anchor_key=r["product_name"],
            anchor_date=r["snapshot_date"],
            severity=sev,
            message=msg,
            payload={
                "old_value": r["old_value"],
                "new_value": r["new_value"],
                "matched_keywords": [
                    k for k in keywords if re.search(re.escape(k), r["new_value"] or "", re.IGNORECASE)
                ],
                "source_date": r["snapshot_date"],
            },
            source_change_id=r["id"],
        ))
    return events


def detect_promo_ending_soon(target_date: str, rules: dict) -> list[DetectedEvent]:
    """promo_campaigns rows with end_date within (target, target + window_days]."""
    cfg = rules.get("promo_ending_soon", {})
    if not cfg.get("enabled"):
        return []
    window = int(cfg.get("window_days", 14))
    min_window = int(cfg.get("min_window_days", 0))
    target = datetime.strptime(target_date, "%Y-%m-%d").date()
    earliest = (target + timedelta(days=min_window)).isoformat()
    latest = (target + timedelta(days=window)).isoformat()
    sev = cfg.get("severity", "warning")

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """SELECT id, competitor_bank, product_type, description,
                  start_date, end_date, source_url, detected_at
           FROM promo_campaigns
           WHERE end_date IS NOT NULL
             AND end_date >= ? AND end_date <= ?
           ORDER BY end_date ASC, id ASC""",
        (earliest, latest),
    )
    rows = cur.fetchall()
    conn.close()

    events: list[DetectedEvent] = []
    for r in rows:
        days_left = (datetime.strptime(r["end_date"], "%Y-%m-%d").date() - target).days
        msg = (
            f"{r['competitor_bank']} · акция заканчивается через {days_left} дн.: "
            f"{r['product_type']}"
        )
        if r["description"]:
            msg += f" — {r['description'][:120]}"
        msg += f" (до {r['end_date']})"
        events.append(DetectedEvent(
            event_type="promo_ending_soon",
            bank=r["competitor_bank"],
            category=None,
            product_name=None,
            anchor_kind="promo",
            anchor_key=f"promo:{r['id']}",
            anchor_date=r["end_date"],
            severity=sev,
            message=msg,
            payload={
                "end_date": r["end_date"],
                "days_left": days_left,
                "product_type": r["product_type"],
                "description": r["description"],
                "start_date": r["start_date"],
                "source_url": r["source_url"],
            },
            source_promo_id=r["id"],
        ))
    return events


def detect_negative_sentiment_spike(target_date: str, rules: dict) -> list[DetectedEvent]:
    """Create one event when recent review signals show material friction."""
    cfg = rules.get("negative_sentiment_spike", {})
    if not cfg.get("enabled"):
        return []
    lookback = max(1, int(cfg.get("lookback_days", 7)))
    minimum = max(1, int(cfg.get("min_negative_count", 3)))
    threshold = float(cfg.get("avg_score_threshold", -0.35))
    target = datetime.strptime(target_date, "%Y-%m-%d").date()
    cutoff = (target - timedelta(days=lookback)).isoformat()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT bank_name, COUNT(*) AS negative_count,
                   AVG(sentiment_score) AS avg_score
            FROM sentiment_signals
            WHERE signal_type = 'review'
              AND sentiment_label = 'negative'
              AND bank_name IS NOT NULL
              AND COALESCE(published_at, fetched_at) >= ?
              AND COALESCE(published_at, fetched_at) <= ?
            GROUP BY bank_name
            HAVING COUNT(*) >= ? AND AVG(sentiment_score) <= ?
            ORDER BY negative_count DESC, bank_name
            """,
            (cutoff, f"{target_date}T23:59:59", minimum, threshold),
        ).fetchall()
    except sqlite3.OperationalError:
        # Older installations can run the detector before Phase 3 migration.
        rows = []
    finally:
        conn.close()
    events: list[DetectedEvent] = []
    severity = cfg.get("severity", "warning")
    for row in rows:
        bank = row["bank_name"]
        count = int(row["negative_count"])
        avg_score = round(float(row["avg_score"]), 4)
        events.append(DetectedEvent(
            event_type="negative_sentiment_spike",
            bank=bank,
            category=None,
            product_name=None,
            anchor_kind="sentiment",
            anchor_key=f"{bank}:{target_date}",
            anchor_date=target_date,
            severity=severity,
            message=(
                f"{bank} · всплеск негативных отзывов: {count} за {lookback} дн. "
                f"(средний sentiment {avg_score:+.2f})"
            ),
            payload={
                "negative_count": count,
                "avg_score": avg_score,
                "lookback_days": lookback,
                "threshold": threshold,
            },
        ))
    return events


# ============================================================ Persistence


def insert_events(events: Iterable[DetectedEvent]) -> int:
    """INSERT OR IGNORE the events. Returns the number of rows actually written.

    The unique index on (bank, event_type, anchor_kind, anchor_key, anchor_date)
    is the idempotency contract.
    """
    rows = [asdict(e) for e in events]
    if not rows:
        return 0
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    written = 0
    for e in rows:
        try:
            cur.execute(
                """INSERT OR IGNORE INTO events
                       (event_type, bank, category, product_name, anchor_kind,
                        anchor_key, anchor_date, severity, message, payload_json,
                        source_change_id, source_promo_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    e["event_type"], e["bank"], e["category"], e["product_name"],
                    e["anchor_kind"], e["anchor_key"], e["anchor_date"],
                    e["severity"], e["message"],
                    json.dumps(e["payload"], ensure_ascii=False),
                    e["source_change_id"], e["source_promo_id"],
                ),
            )
            if cur.rowcount > 0:
                written += 1
        except sqlite3.IntegrityError:
            continue
    conn.commit()
    conn.close()
    return written


def _update_meta(detect_for_date: str, count: int, status: str, error: str | None) -> None:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """UPDATE event_meta
           SET last_run_at = ?,
               last_detect_for_date = ?,
               last_event_count = ?,
               last_status = ?,
               last_error = ?""",
        (datetime.now().isoformat(timespec="seconds"), detect_for_date, count, status, error),
    )
    conn.commit()
    conn.close()


# ============================================================ Orchestrator


def run_all(target_date: str) -> dict:
    """Run all 5 detectors for `target_date`, write to events table, update meta.

    Returns a structured summary for the CLI / API.
    """
    rules = load_rules()
    all_events: list[DetectedEvent] = []
    error: str | None = None
    status = "ok"

    try:
        all_events.extend(detect_rate_changes(target_date, rules))
        all_events.extend(detect_product_lifecycle(
            target_date, rules, "new_product", "new_product_launched",
        ))
        all_events.extend(detect_product_lifecycle(
            target_date, rules, "removed", "product_discontinued",
        ))
        all_events.extend(detect_cashback_changed(target_date, rules))
        all_events.extend(detect_promo_ending_soon(target_date, rules))
        all_events.extend(detect_negative_sentiment_spike(target_date, rules))
    except Exception as e:  # pragma: no cover — defensive
        error = f"{type(e).__name__}: {e}"
        status = "error"

    written = insert_events(all_events)
    _update_meta(target_date, written, status, error)

    by_type: dict[str, int] = {}
    by_bank: dict[str, int] = {}
    for e in all_events:
        by_type[e.event_type] = by_type.get(e.event_type, 0) + 1
        by_bank[e.bank] = by_bank.get(e.bank, 0) + 1

    return {
        "detect_for_date": target_date,
        "status": status,
        "error": error,
        "rules": {k: {kk: vv for kk, vv in v.items() if kk != "keywords"} for k, v in rules.items()},
        "candidates": len(all_events),
        "written": written,
        "by_type": by_type,
        "by_bank": by_bank,
        "events": [
            {
                "event_type": e.event_type,
                "bank": e.bank,
                "product_name": e.product_name,
                "category": e.category,
                "anchor_date": e.anchor_date,
                "severity": e.severity,
                "message": e.message,
                "payload": e.payload,
            }
            for e in all_events
        ],
    }


# ============================================================ Listing helpers


def list_events(target_date: str | None = None, status: str | None = "open") -> list[dict]:
    """Read events for a date (default: all open events)."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    sql = (
        "SELECT id, event_type, bank, category, product_name, anchor_kind, "
        "anchor_key, anchor_date, severity, message, payload_json, status, "
        "detected_at FROM events WHERE 1=1"
    )
    params: list[Any] = []
    if status:
        sql += " AND status = ?"
        params.append(status)
    if target_date:
        sql += " AND anchor_date <= ?"
        params.append(target_date)
    sql += " ORDER BY detected_at DESC, id DESC"
    cur.execute(sql, params)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    for r in rows:
        if r.get("payload_json"):
            try:
                r["payload"] = json.loads(r["payload_json"])
            except json.JSONDecodeError:
                r["payload"] = None
    return rows
