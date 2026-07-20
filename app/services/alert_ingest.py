"""Sprint 2.9 — Alert ingest service.

For each new `product_changes` row, writes one `alerts` row.
Severity map (covers both monitor.py and aggregator_monitor.py change_type values):
    new_rate / rate / fee_change / conditions → warning
    new_product / promo                         → info
    removed                                     → critical

Idempotency: alerts has UNIQUE INDEX on (change_id) (added by
_migrate_sprint29_alert_ingest.py). ingest_change uses INSERT OR IGNORE —
calling it twice for the same change_id is a no-op.

Independent connection: opens its own sync sqlite3 connection (the
project's other writers also use sync sqlite3 from `monitor.py` and
`aggregator_monitor.py`). The DB runs in WAL mode (per database.py
settings); sync and async connections coexist cleanly.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Optional

from app.config import BASE_DIR

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"


SEVERITY_BY_TYPE = {
    # monitor.py change_type values
    "new_rate": "warning",
    "new_product": "info",
    "removed": "critical",
    "fee_change": "warning",
    "promo": "info",
    # older schema (database.py originally)
    "rate": "warning",
    "conditions": "warning",
}


def _severity_for(change_type: str) -> str:
    return SEVERITY_BY_TYPE.get(change_type, "info")


def _build_message(change: dict) -> str:
    """Render a short human-readable message for a change row."""
    ct = change.get("change_type") or "?"
    bank = change.get("bank") or change.get("bank_name") or "?"
    name = change.get("product_name") or "?"
    old = (change.get("old_value") or "-")
    new = (change.get("new_value") or "-")
    if ct in ("new_rate", "rate"):
        return f"💱 {bank} · {name}: ставка {old} → {new}"
    if ct == "new_product":
        return f"🆕 {bank} · {name}: новый продукт ({new})"
    if ct == "removed":
        return f"🗑 {bank} · {name}: продукт удалён (было {old})"
    if ct in ("fee_change", "conditions", "promo"):
        old_short = (old[:80] + "…") if len(old) > 80 else old
        new_short = (new[:80] + "…") if len(new) > 80 else new
        return f"📝 {bank} · {name}: условия изменились ({old_short} → {new_short})"
    return f"📊 {bank} · {name}: {ct} ({old} → {new})"


def ingest_change(change_id: int) -> Optional[int]:
    """For a given product_changes.id, INSERT one alerts row.

    Returns the new alert.id, or None if already ingested (idempotent
    via UNIQUE INDEX (change_id)) or if the change_id does not exist.
    """
    if change_id is None:
        return None
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT id, bank, product_name, change_type, old_value, new_value
               FROM product_changes WHERE id = ?""",
            (change_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        d = dict(row)
        severity = _severity_for(d["change_type"])
        message = _build_message(d)
        cur.execute(
            """INSERT OR IGNORE INTO alerts (change_id, severity, message)
               VALUES (?, ?, ?)""",
            (change_id, severity, message),
        )
        if cur.rowcount > 0:
            alert_id = cur.lastrowid
            conn.commit()
            return alert_id
        conn.commit()
        return None
    finally:
        conn.close()


def ingest_changes(change_ids) -> dict:
    """Ingest alerts for a list of change_ids. Returns
    {"ingested": M, "already": K, "missing": 0}.
    """
    ingested = 0
    already = 0
    missing = 0
    for cid in change_ids:
        r = ingest_change(cid)
        if r is None:
            # could be "already ingested" or "change_id doesn't exist"
            conn = sqlite3.connect(DB_PATH)
            cur = conn.cursor()
            cur.execute("SELECT 1 FROM product_changes WHERE id = ?", (cid,))
            exists = cur.fetchone() is not None
            conn.close()
            if exists:
                already += 1
            else:
                missing += 1
        else:
            ingested += 1
    return {"ingested": ingested, "already": already, "missing": missing}


def ingest_all_pending() -> dict:
    """Backfill: ingest alerts for ALL product_changes rows. Idempotent.

    Returns: {"scanned": N, "ingested": M, "already": K}
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id FROM product_changes ORDER BY id")
    all_ids = [r[0] for r in cur.fetchall()]
    conn.close()
    ingested = 0
    already = 0
    for cid in all_ids:
        if ingest_change(cid) is not None:
            ingested += 1
        else:
            already += 1
    return {
        "scanned": len(all_ids),
        "ingested": ingested,
        "already": already,
    }


# ============================================================ CLI

def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="python -m app.services.alert_ingest",
                                description="Marketing Radar — alert ingest (Sprint 2.9)")
    p.add_argument("--backfill", action="store_true",
                   help="Ingest alerts for ALL product_changes rows (idempotent)")
    p.add_argument("--id", type=int, default=None,
                   help="Ingest a single change_id (debug)")
    p.add_argument("--json", action="store_true", help="JSON output")
    args = p.parse_args(argv)

    if args.id is not None:
        result = {"change_id": args.id, "alert_id": ingest_change(args.id)}
    elif args.backfill:
        result = ingest_all_pending()
    else:
        p.print_help()
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
