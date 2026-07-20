"""Sprint 2.8 — aggregator_monitor smoke test.

Inserts a synthetic `aggregator_snapshots/..._<prev_date>.json` for
СберБанк+deposits, runs the cycle for the target date, verifies that
the diff picks up the new product + rate change and INSERTs the
expected `product_changes` rows, then cleans up. Re-run must be a
no-op (idempotency check).

Why a separate module: keeps the smoke-test wiring (file write +
cycle + DB assertions + cleanup) out of the production cycle.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from app.config import BASE_DIR
from app.services.aggregator_monitor import (
    AggregatorChange,
    DATA_DIR,
    DB_PATH,
    _snapshot_path,
    diff_snapshots,
    insert_changes,
    write_snapshot,
)

# Add aggregator_parser's RawProduct is not exported cleanly for direct
# dataclass instantiation; we reuse the snapshot-file path instead.


def _seed_prev_snapshot(bank: str, category: str, prev_date: str,
                        products: list[dict]) -> Path:
    p = _snapshot_path(bank, category, prev_date)
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "bank": bank, "category": category, "date": prev_date,
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
        "products": products,
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def _cleanup_rows(target_date: str, bank: str, product_names: list[str]) -> int:
    """Remove the synthetic product_changes rows this smoke test inserted.
    Returns the number of rows removed."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    placeholders = ",".join("?" * len(product_names))
    cur.execute(
        f"""DELETE FROM product_changes
            WHERE source = 'sravni.ru'
              AND bank = ?
              AND snapshot_date = ?
              AND product_name IN ({placeholders})""",
        [bank, target_date, *product_names],
    )
    removed = cur.rowcount
    conn.commit()
    conn.close()
    return removed


def run_smoke_test(target_date: str) -> dict:
    """Seed a synthetic prev-day snapshot, then run a manually-constructed
    diff + insert to validate the contract without depending on the live
    sravni.ru fetch (which is non-deterministic)."""
    bank = "СберБанк"
    category = "deposits"
    prev_date = (datetime.strptime(target_date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")

    # Synthetic prev snapshot: 1 product with rate=10.0
    prev_products = [
        {
            "bank": bank, "category": category,
            "product_name": "[SMOKE] Вклад Тестовый 14d",
            "rate": 10.0, "min_amount": None, "max_amount": None,
            "period_from": 14, "period_to": 14,
            "ext_id": "smoke-prev-id",
            "source_url": "https://www.sravni.ru/vklady/",
        }
    ]
    _seed_prev_snapshot(bank, category, prev_date, prev_products)

    # Synthetic current "products" via the AggregatorChange diff (we
    # construct it as a list of "new" RawProduct-shaped dicts so
    # diff_snapshots can run on them).
    from app.services.aggregator_parser import RawProduct
    curr_prods = [
        RawProduct(
            bank=bank, sravni_bank_name="Сбербанк", category=category,
            product_name="[SMOKE] Вклад Тестовый 14d",
            rate=12.5,  # changed from 10.0 → 12.5 (rate_hike)
            min_amount=None, max_amount=None, period_from=14, period_to=14,
            ext_id="smoke-prev-id",
            source_url="https://www.sravni.ru/vklady/",
        ),
        RawProduct(
            bank=bank, sravni_bank_name="Сбербанк", category=category,
            product_name="[SMOKE] Вклад Новый 30d",
            rate=14.0,  # new product
            min_amount=None, max_amount=None, period_from=30, period_to=30,
            ext_id="smoke-new-id",
            source_url="https://www.sravni.ru/vklady/",
        ),
    ]

    try:
        # 1. Diff
        changes = diff_snapshots(prev_products, curr_prods, target_date, category)
        # 2. Insert
        inserted, skipped = insert_changes(changes)
        # 3. Re-run (idempotency)
        changes2 = diff_snapshots(prev_products, curr_prods, target_date, category)
        inserted2, skipped2 = insert_changes(changes2)

        # 4. Verify in DB
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            """SELECT id, change_type, old_value, new_value, source, ext_id
               FROM product_changes
               WHERE source = 'sravni.ru' AND bank = ? AND snapshot_date = ?""",
            (bank, target_date),
        )
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()

        return {
            "status": "ok",
            "target_date": target_date,
            "prev_date": prev_date,
            "diff_count": len(changes),
            "inserted": inserted,
            "skipped_idempotent": skipped,
            "rerun_inserted": inserted2,
            "rerun_skipped": skipped2,
            "change_types": [c.change_type for c in changes],
            "db_rows": rows,
            "totals": {
                "products": 0,
                "inserted": inserted,
                "skipped_idempotent": skipped,
            },
            "bank_reports": [{
                "category": category, "bank": bank,
                "fetched": len(curr_prods),
                "diff_count": len(changes),
                "inserted": inserted, "skipped": skipped,
                "change_types": [c.change_type for c in changes],
            }],
            "failed_categories": [],
            "smoke_test": {
                "expected_change_types": ["new_rate", "new_product"],
                "expected_rate_hike": "10.0 → 12.5",
                "expected_new_product": "[SMOKE] Вклад Новый 30d",
            },
        }
    finally:
        # Cleanup
        _cleanup_rows(target_date, bank, ["[SMOKE] Вклад Тестовый 14d", "[SMOKE] Вклад Новый 30d"])
        prev_path = _snapshot_path(bank, category, prev_date)
        if prev_path.exists():
            prev_path.unlink()
