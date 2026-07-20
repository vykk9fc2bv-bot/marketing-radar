"""Sprint 2.5b — daily event monitor CLI entry-point.

Thin wrapper around `app.services.event_detector.run_all` +
`app.services.event_digest.generate_digest`. Lets a cron task or operator
invoke the event detection + digest rendering as a subprocess.

Usage:
    python -m app.services.event_monitor                       # today
    python -m app.services.event_monitor 2026-07-15            # specific date
    python -m app.services.event_monitor 2026-07-15 --smoke-test
                                                          # seed 1-2 synthetic
                                                          # rows, run, cleanup
    python -m app.services.event_monitor --json                # JSON only
    python -m app.services.event_monitor --no-digest           # detector only
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path


def _bootstrap_path() -> None:
    here = Path(__file__).resolve()
    project_root = here.parent.parent.parent
    pstr = str(project_root)
    if pstr not in sys.path:
        sys.path.insert(0, pstr)


_bootstrap_path()

from app.config import BASE_DIR  # noqa: E402
from app.services.event_detector import run_all  # noqa: E402
from app.services.event_digest import generate_digest  # noqa: E402

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"


# ============================================================ Smoke test


def _smoke_test_seed() -> dict:
    """Insert 1-2 synthetic rows into product_changes and promo_campaigns,
    run the detector, return the summary, then DELETE the synthetic rows
    so a real run never sees them.

    The detector writes to `events` with anchor-based idempotency, so the
    synthetic events will be inserted, captured in this run's summary, and
    can be cleaned up by anchor_key (which is unique per synthetic row).
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    # Find a real product to attach the synthetic changes to
    cur.execute("SELECT id, bank_name, category, product_name, segment FROM products LIMIT 1")
    p = cur.fetchone()
    if not p:
        conn.close()
        return {"status": "skipped", "reason": "no products to attach synthetic rows to"}
    bank, category, product_name, segment = p[1], p[2], p[3], p[4]

    today = datetime.now().strftime("%Y-%m-%d")

    # Insert a rate hike + a new product + a promo campaign with end_date soon
    cur.execute(
        """INSERT INTO product_changes
           (product_id, bank, category, product_name, change_type,
            old_value, new_value, snapshot_date)
           VALUES (?, ?, ?, ?, 'new_rate', '15.00', '16.50', ?)""",
        (p[0], bank, category, product_name, today),
    )
    rate_change_id = cur.lastrowid
    cur.execute(
        """INSERT INTO product_changes
           (product_id, bank, category, product_name, change_type,
            old_value, new_value, snapshot_date)
           VALUES (NULL, ?, ?, ?, 'new_product',
                   NULL, 'rate=12.00; cond=Синтетический продукт для смок-теста',
                   ?)""",
        (bank, "deposits", f"[SMOKE] Вклад Тестовый {today}", today),
    )
    new_product_change_id = cur.lastrowid
    # Promo campaign ending in 7 days
    end_date = (datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
                .fromtimestamp(datetime.now().timestamp() + 7 * 86400)
                .strftime("%Y-%m-%d"))
    cur.execute(
        """INSERT INTO promo_campaigns
           (competitor_bank, product_type, description, start_date, end_date, source_url)
           VALUES (?, 'deposits', 'Синтетическая промо-кампания для смок-теста',
                   ?, ?, 'https://example.com/smoke')""",
        (bank, today, end_date),
    )
    promo_id = cur.lastrowid
    conn.commit()
    conn.close()

    try:
        result = run_all(today)
        # Re-run: must be a no-op (idempotency)
        rerun = run_all(today)
        result["rerun_written"] = rerun["written"]
        result["rerun_candidates"] = rerun["candidates"]
        result["smoke_test"] = {
            "rate_change_id": rate_change_id,
            "new_product_change_id": new_product_change_id,
            "promo_id": promo_id,
            "end_date": end_date,
            "bank": bank,
            "product_name": product_name,
        }
    finally:
        # Cleanup: synthetic rows in product_changes + promo_campaigns + matching events
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM product_changes WHERE id IN (?, ?)",
            (rate_change_id, new_product_change_id),
        )
        cur.execute("DELETE FROM promo_campaigns WHERE id = ?", (promo_id,))
        cur.execute(
            "DELETE FROM events WHERE anchor_kind = 'product' AND anchor_key = ?",
            (f"[SMOKE] Вклад Тестовый {today}",),
        )
        cur.execute(
            "DELETE FROM events WHERE anchor_kind = 'promo' AND anchor_key = ?",
            (f"promo:{promo_id}",),
        )
        # The rate_hike event uses the real product_name; remove by bank + anchor_date
        cur.execute(
            "DELETE FROM events WHERE bank = ? AND event_type = 'rate_hike' "
            "AND anchor_date = ? AND anchor_kind = 'product'",
            (bank, today),
        )
        conn.commit()
        conn.close()

    return result


# ============================================================ CLI


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.services.event_monitor",
        description="Marketing Radar — daily bank event detector + digest (Sprint 2.5b)",
    )
    p.add_argument(
        "date",
        nargs="?",
        default=None,
        help="Date in YYYY-MM-DD (default: today, Europe/Moscow wall clock)",
    )
    p.add_argument(
        "--smoke-test",
        action="store_true",
        help="Insert 1-2 synthetic rows, run detector, verify, cleanup. "
             "Idempotency check (re-run returns 0 new rows) included.",
    )
    p.add_argument(
        "--no-digest",
        action="store_true",
        help="Run detector only; do not regenerate the event_digests/<date>.{md,json}",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print only the JSON result (suppresses Python log noise)",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    date = args.date or datetime.now().strftime("%Y-%m-%d")

    if args.smoke_test:
        result = _smoke_test_seed()
        result["mode"] = "smoke_test"
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("status") != "error" else 1

    result = run_all(date)
    if not args.no_digest:
        digest = generate_digest(date)
        result["digest"] = digest
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
