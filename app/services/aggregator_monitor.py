"""Sprint 2.8 — Aggregator monitor (diff + ingest).

Compares today's sravni.ru snapshot against yesterday's and emits
`product_changes` rows with `source='sravni.ru'`. The event_detector
(Sprint 2.5b) reads product_changes by `change_type` only, so the
existing rate_hike / rate_cut / new_product_launched / product_discontinued
/ cashback_changed events fire identically for aggregator-sourced rows.

Forward-only contract: the snapshot is the union of sravni's current
top-20 products per category. There is no historical archive on the
aggregator side. Diff = today vs yesterday (or any two consecutive
days) — each new `product_changes` row carries `snapshot_date` (the
detect-for date) and the existing UNIQUE INDEX on
`(bank, product_name, change_type, snapshot_date)` keeps re-runs idempotent.

Snapshot files: `data/aggregator_snapshots/<bank>_<category>.json`
  shape: list of {bank, category, product_name, rate, ext_id, source_url, scraped_at}
  One file per (bank, category). Re-snapshot overwrites; diff engine
  reads the previous file via timestamped dir if needed.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from app.config import BASE_DIR
from app.services.aggregator_parser import (
    RawProduct,
    SRAVNI_CATEGORY_URLS,
    SRAVNI_CATEGORY_TO_PRODUCTS_CATEGORY,
    canonicalize_bank,
    fetch_and_parse_category,
)
from app.services.alert_ingest import ingest_changes as alert_ingest_changes

DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "marketing_radar.db"
AGG_SNAPSHOTS_DIR = DATA_DIR / "aggregator_snapshots"
AGG_SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)


# ============================================================ Data classes

@dataclass
class AggregatorChange:
    """Mirrors monitor.py.Change — same shape so the existing
    product_changes UNIQUE INDEX accepts it (bank, product_name,
    change_type, snapshot_date)."""
    bank: str
    category: str
    product_name: str
    change_type: str  # new_rate | new_product | removed | fee_change | promo
    old_value: str | None
    new_value: str | None
    snapshot_date: str
    ext_id: str | None = None
    source: str = "sravni.ru"

    def to_row(self) -> tuple:
        return (
            self.bank, self.category, self.product_name,
            self.change_type, self.old_value, self.new_value,
            self.snapshot_date, self.source, self.ext_id,
        )


# ============================================================ Snapshotting

def _snapshot_path(bank: str, category: str, date: str) -> Path:
    safe_bank = bank.replace(" ", "_").replace("/", "_")
    return AGG_SNAPSHOTS_DIR / f"{safe_bank}_{category}_{date}.json"


def write_snapshot(bank: str, category: str, date: str, products: list[RawProduct]) -> Path:
    """Write the snapshot for (bank, category) on `date`. Overwrites
    any existing file at the same path."""
    p = _snapshot_path(bank, category, date)
    payload = {
        "bank": bank,
        "category": category,
        "date": date,
        "scraped_at": datetime.now().isoformat(timespec="seconds"),
        "products": [asdict(x) for x in products],
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def load_snapshot(bank: str, category: str, date: str) -> list[dict] | None:
    p = _snapshot_path(bank, category, date)
    if not p.exists():
        return None
    raw = json.loads(p.read_text(encoding="utf-8"))
    return raw.get("products", [])


# ============================================================ Diff engine

def _make_anchor_key(p: dict) -> str:
    """Natural key for an aggregator product in memory. We use
    (product_name) — ext_id is a tie-breaker, not a key. category
    comes from the snapshot metadata."""
    return p.get("product_name") or p.get("name") or ""


def diff_snapshots(
    prev: list[dict] | None,
    curr: list[RawProduct],
    date: str,
    category: str,
) -> list[AggregatorChange]:
    """Compare yesterday's snapshot (list of dicts) against today's
    (list of RawProduct) and emit change rows.

    The natural key for an aggregator product is `(bank, category,
    product_name)` — ext_id is metadata. The existing UNIQUE INDEX on
    `(bank, product_name, change_type, snapshot_date)` is the dedup
    contract; re-running for the same date is a no-op."""
    changes: list[AggregatorChange] = []
    prev_dicts = prev or []
    prev_keys: set[str] = {_make_anchor_key(p) for p in prev_dicts if _make_anchor_key(p)}
    curr_keys: set[str] = {_make_anchor_key(asdict(p)) for p in curr if _make_anchor_key(asdict(p))}

    prev_by_key = {_make_anchor_key(p): p for p in prev_dicts if _make_anchor_key(p)}
    curr_by_key = {_make_anchor_key(asdict(p)): p for p in curr if _make_anchor_key(asdict(p))}

    # New products
    for k in curr_keys - prev_keys:
        p = curr_by_key[k]
        new_v = f"rate={p.rate}; cond=aggregator"
        if p.min_amount is not None or p.max_amount is not None:
            new_v += f"; amount={p.min_amount}-{p.max_amount}"
        if p.period_from is not None:
            new_v += f"; period={p.period_from}d"
        changes.append(AggregatorChange(
            bank=p.bank, category=category, product_name=p.product_name,
            change_type="new_product",
            old_value=None, new_value=new_v,
            snapshot_date=date, ext_id=p.ext_id,
        ))

    # Removed products
    for k in prev_keys - curr_keys:
        p = prev_by_key[k]
        old_v = f"rate={p.get('rate')}; cond=aggregator"
        changes.append(AggregatorChange(
            bank=p["bank"], category=category, product_name=p["product_name"],
            change_type="removed",
            old_value=old_v, new_value=None,
            snapshot_date=date, ext_id=p.get("ext_id"),
        ))

    # Modified products (rate change only for the v1 scope)
    for k in curr_keys & prev_keys:
        old = prev_by_key[k]
        new = curr_by_key[k]
        if old.get("rate") != new.rate and new.rate is not None:
            changes.append(AggregatorChange(
                bank=new.bank, category=category, product_name=new.product_name,
                change_type="new_rate",
                old_value=str(old.get("rate")) if old.get("rate") is not None else None,
                new_value=str(new.rate),
                snapshot_date=date, ext_id=new.ext_id,
            ))
    return changes


# ============================================================ Persistence

def insert_changes(changes: Iterable[AggregatorChange]) -> tuple[list[int], int]:
    """INSERT OR IGNORE aggregator changes into product_changes. Returns
    (inserted_change_ids, skipped). The UNIQUE INDEX on (bank, product_name,
    change_type, snapshot_date) makes the second run for the same date
    a no-op. The returned inserted_change_ids are passed to alert_ingest
    so each new change generates one alert row."""
    rows = [c.to_row() for c in changes]
    if not rows:
        return [], 0
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    inserted_ids: list[int] = []
    for r in rows:
        try:
            cur.execute(
                """INSERT OR IGNORE INTO product_changes
                       (bank, category, product_name, change_type,
                        old_value, new_value, snapshot_date, source, ext_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                r,
            )
            if cur.rowcount > 0:
                inserted_ids.append(cur.lastrowid)
        except sqlite3.IntegrityError:
            continue
    conn.commit()
    conn.close()
    return inserted_ids, len(rows) - len(inserted_ids)


# ============================================================ Orchestrator

def run_cycle(target_date: str | None = None) -> dict:
    """Run the aggregator ingestion cycle.

    1. For each category in SRAVNI_CATEGORY_URLS:
       a. Fetch + parse the live page.
       b. Filter to our 4-bank scope (already done in parser).
       c. Group by bank.
       d. For each (bank, category) pair, write a snapshot file.
    2. Diff today's snapshot against yesterday's for each (bank, category).
    3. INSERT OR IGNORE resulting changes into product_changes.
    4. Return a structured summary for the CLI / API.

    Idempotency: re-running for the same date is a no-op (UNIQUE INDEX
    + snapshot file overwrites don't generate new diffs because the
    prev/cur diff is computed AFTER write — and since the write replaces
    the same file, a re-run computes the same diff but the INSERT
    OR IGNORE short-circuits.
    """
    if target_date is None:
        target_date = datetime.now().strftime("%Y-%m-%d")
    prev_date = (datetime.strptime(target_date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")

    bank_reports: list[dict] = []
    total_inserted = 0
    total_skipped = 0
    total_products = 0
    total_alerts_ingested = 0
    failed_categories: list[dict] = []

    for category, url in SRAVNI_CATEGORY_URLS.items():
        canonical_cat = SRAVNI_CATEGORY_TO_PRODUCTS_CATEGORY[category]
        try:
            code, products = fetch_and_parse_category(category)
        except Exception as e:  # defensive
            failed_categories.append({"category": category, "error": f"{type(e).__name__}: {e}"})
            continue
        if code != 200:
            failed_categories.append({"category": category, "http_code": code})
            continue
        if not products:
            # Either no data (data=None for some routes — see edge cases)
            # or the parser didn't recognize any bank.
            bank_reports.append({
                "category": category, "url": url,
                "fetched": 0, "parsed": 0,
                "skipped_reason": "no recognized banks in sravni top-20",
            })
            continue

        # Group by canonical bank
        by_bank: dict[str, list[RawProduct]] = {}
        for p in products:
            by_bank.setdefault(p.bank, []).append(p)

        for bank, prods in by_bank.items():
            write_snapshot(bank, canonical_cat, target_date, prods)
            prev = load_snapshot(bank, canonical_cat, prev_date)
            curr_dicts = [asdict(p) for p in prods]
            changes = diff_snapshots(prev, prods, target_date, canonical_cat)
            inserted_ids, skipped = insert_changes(changes)
            # After commit, route each newly inserted change_id to alert_ingest
            # (idempotent: alerts has UNIQUE INDEX on change_id).
            ingest_result = alert_ingest_changes(inserted_ids)
            total_inserted += len(inserted_ids)
            total_skipped += skipped
            total_alerts_ingested += ingest_result.get("ingested", 0)
            total_products += len(prods)
            bank_reports.append({
                "category": canonical_cat, "bank": bank,
                "fetched": len(prods),
                "prev_snapshot": prev is not None,
                "diff_count": len(changes),
                "inserted": len(inserted_ids), "skipped": skipped,
                "alerts_ingested": ingest_result.get("ingested", 0),
                "change_types": [c.change_type for c in changes],
            })

    return {
        "target_date": target_date,
        "prev_date": prev_date,
        "bank_reports": bank_reports,
        "failed_categories": failed_categories,
        "totals": {
            "products": total_products,
            "inserted": total_inserted,
            "skipped_idempotent": total_skipped,
            "alerts_ingested": total_alerts_ingested,
        },
    }


# ============================================================ CLI

def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(
        prog="python -m app.services.aggregator_monitor",
        description="Marketing Radar — aggregator cross-validation monitor (Sprint 2.8)",
    )
    p.add_argument("date", nargs="?", default=None,
                   help="Date in YYYY-MM-DD (default: today)")
    p.add_argument("--smoke-test", action="store_true",
                   help="Seed 1 synthetic snapshot, run cycle, verify diff row inserted, cleanup")
    p.add_argument("--json", action="store_true", help="JSON-only output")
    args = p.parse_args(argv)

    if args.smoke_test:
        from app.services.aggregator_monitor_smoke import run_smoke_test
        result = run_smoke_test(args.date or datetime.now().strftime("%Y-%m-%d"))
    else:
        result = run_cycle(args.date)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Aggregator cycle: target={result['target_date']} prev={result['prev_date']}")
        if result.get("failed_categories"):
            print(f"  failed categories: {result['failed_categories']}")
        for br in result.get("bank_reports", []):
            line = f"  {br.get('category','?'):<10} {br.get('bank',''):<12} fetched={br.get('fetched',0)}"
            if "diff_count" in br:
                line += f" diff={br['diff_count']} ins={br['inserted']} skip={br['skipped']}"
            if "skipped_reason" in br:
                line += f"  ({br['skipped_reason']})"
            print(line)
        t = result["totals"]
        print(f"  totals: products={t['products']} inserted={t['inserted']} skipped={t['skipped_idempotent']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
