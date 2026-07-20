"""Bank Monitor — Sprint 2.5a MVP.

Watches competitor product catalogs and writes daily diffs into the
`product_changes` table. Generates human-readable digests per day.

Key design points:
  * Snapshots are JSON files under `data/bank_snapshots/<bank>/<YYYY-MM-DD>.json`.
    They are produced from the CURRENT `products` table state for a given bank.
    A snapshot is a `dict` keyed by natural product id
    `bank_name|category|product_name|segment` → product fields.
  * Diff is the comparison of two consecutive snapshots for the same bank.
  * Idempotency: a unique index on
    `(bank, product_name, change_type, snapshot_date)` (with NOT NULL snapshot_date)
    makes the `record_changes()` step safe to re-run on the same day.
  * No actual network calls in this MVP. Re-scrape is logged as a "source URL
    probe" with a sha256 placeholder; the next sprint can plug pdfplumber /
    openpyxl parsing here without changing the surrounding contract.

This module is import-safe (no FastAPI dependency). The FastAPI layer in
`app/main.py` calls into the orchestrator.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from .config import BASE_DIR

DATA_DIR = BASE_DIR / "data"
SNAPSHOTS_DIR = DATA_DIR / "bank_snapshots"
DIGESTS_DIR = DATA_DIR / "daily_digests"
SOURCES_PATH = DATA_DIR / "bank_sources.json"
DB_PATH = DATA_DIR / "marketing_radar.db"

# Ensure all dirs exist at import time so endpoints don't have to.
SNAPSHOTS_DIR.mkdir(parents=True, exist_ok=True)
DIGESTS_DIR.mkdir(parents=True, exist_ok=True)

PROMO_RE = re.compile(r"\b(акци[яи]|промо|до\s+\d{1,2}\.\d{1,2})\b", re.IGNORECASE)


# ============================================================ Data classes


@dataclass
class ProductSnapshot:
    bank: str
    category: str
    product_name: str
    rate: float | None
    conditions: str | None
    segment: str | None
    source: str | None
    external_url: str | None

    def natural_key(self) -> str:
        return f"{self.bank}|{self.category}|{self.product_name}|{self.segment or ''}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Change:
    bank: str
    category: str
    product_name: str
    change_type: str  # new_rate | new_product | removed | fee_change | promo
    old_value: str | None
    new_value: str | None
    snapshot_date: str


# ============================================================ Sources


def load_sources() -> dict:
    # Shared Sprint 41 normalizer preserves legacy fields while backfilling
    # bank_id/chain/source confidence defaults for every config reader.
    from .services.source_chain import load_sources_config
    return load_sources_config(SOURCES_PATH)


def list_active_banks() -> list[str]:
    src = load_sources()
    return [b["name"] for b in src.get("active_banks", [])]


def get_bank_source(bank_name: str) -> dict | None:
    src = load_sources()
    for b in src.get("active_banks", []):
        if b["name"] == bank_name:
            return b
    return None


# ============================================================ Snapshotting


def _product_row_to_snapshot(row: sqlite3.Row) -> ProductSnapshot:
    return ProductSnapshot(
        bank=row["bank_name"],
        category=row["category"],
        product_name=row["product_name"],
        rate=row["rate"],
        conditions=row["conditions"],
        segment=row["segment"],
        source=row["source"],
        external_url=row["external_url"],
    )


def snapshot_path(bank: str, date: str) -> Path:
    safe = bank.replace("/", "_").replace(" ", "_")
    return SNAPSHOTS_DIR / safe / f"{date}.json"


def meta_path(bank: str) -> Path:
    safe = bank.replace("/", "_").replace(" ", "_")
    return SNAPSHOTS_DIR / safe / "meta.json"


def _read_meta(bank: str) -> dict:
    p = meta_path(bank)
    if p.exists():
        return json.loads(p.read_text())
    return {"bank_name": bank, "last_scrape_at": None, "total_snapshots": 0}


def _write_meta(bank: str, meta: dict) -> None:
    p = meta_path(bank)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, ensure_ascii=False, indent=2))


def take_snapshot_from_db(bank: str, date: str) -> dict[str, ProductSnapshot]:
    """Build a snapshot of the current DB state for `bank` on `date`.

    Returns a dict keyed by ProductSnapshot.natural_key(). Also writes the
    snapshot to disk so subsequent runs can diff against it.
    """
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """SELECT bank_name, category, product_name, rate, conditions, segment,
                  source, external_url
           FROM products
           WHERE bank_name = ?""",
        (bank,),
    )
    rows = cur.fetchall()
    conn.close()

    snap: dict[str, ProductSnapshot] = {}
    for row in rows:
        ps = _product_row_to_snapshot(row)
        snap[ps.natural_key()] = ps

    out = {
        "date": date,
        "bank": bank,
        "product_count": len(snap),
        "products": {k: v.to_dict() for k, v in snap.items()},
    }
    p = snapshot_path(bank, date)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2))

    meta = _read_meta(bank)
    meta["last_scrape_at"] = date
    meta["total_snapshots"] = meta.get("total_snapshots", 0) + 1
    meta["last_status"] = "ok"
    meta["last_error"] = None
    _write_meta(bank, meta)

    return snap


def take_snapshot_from_sources(bank: str, date: str) -> dict:
    """Sprint 2.5c — build a snapshot by parsing the bank's PDF/XLSX sources
    directly (instead of reading the `products` DB table).

    Calls `parser_pdf.parse_bank(bank, DATA_DIR)`, merges the products across
    all sources for the same bank into a single snapshot dict, writes the
    snapshot to disk in the same shape as `take_snapshot_from_db`, and
    updates `meta.json` with `last_source="pdf"` and the source sha256s.

    Returns a probe record describing what was done (used by the endpoint
    to populate the `rescrape_probes` list in the cycle report).

    Snapshot shape is intentionally identical to the DB-snapshot so the diff
    engine doesn't care which path produced it. The natural key
    `bank|category|product_name|segment` lines up row-by-row; for a real PDF
    change the diff fires `new_rate` / `new_product` / `removed` events
    naturally, and a re-run on the same unchanged PDF finds 0 changes.
    """
    # Lazy import to keep `monitor.py` import-cheap (parser pulls pdfplumber
    # / openpyxl only when actually called).
    from . import parser_pdf

    results = parser_pdf.parse_bank(bank, DATA_DIR)

    products: dict[str, ProductSnapshot] = {}
    source_shas: list[str] = []
    for r in results:
        if r.source_sha256:
            source_shas.append(r.source_sha256)
        for pp in r.products:
            d = parser_pdf.parsed_product_to_snapshot_dict(pp)
            ps = ProductSnapshot(**d)
            products[ps.natural_key()] = ps

    out = {
        "date": date,
        "bank": bank,
        "product_count": len(products),
        "products": {k: v.to_dict() for k, v in products.items()},
    }
    p = snapshot_path(bank, date)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, ensure_ascii=False, indent=2))

    meta = _read_meta(bank)
    meta["last_scrape_at"] = date
    meta["total_snapshots"] = meta.get("total_snapshots", 0) + 1
    meta["last_status"] = "ok"
    meta["last_error"] = None
    meta["last_source"] = "pdf"
    meta["last_source_sha"] = ",".join(source_shas) if source_shas else None
    _write_meta(bank, meta)

    return {
        "bank": bank,
        "fetched": True,
        "source": "pdf",
        "source_count": len(results),
        "source_sha": ",".join(source_shas) if source_shas else None,
        "parser": ",".join(r.parser for r in results) if results else None,
        "product_count": len(products),
    }


def load_snapshot(bank: str, date: str) -> dict[str, ProductSnapshot] | None:
    p = snapshot_path(bank, date)
    if not p.exists():
        return None
    raw = json.loads(p.read_text())
    out: dict[str, ProductSnapshot] = {}
    for k, v in raw.get("products", {}).items():
        out[k] = ProductSnapshot(**v)
    return out


def should_rescrape(bank: str, today: str) -> bool:
    """A bank is re-scrape-eligible if no snapshot exists for today OR if
    its last_scrape_at is older than the configured interval (default 7 days).
    """
    if snapshot_path(bank, today).exists():
        return False
    meta = _read_meta(bank)
    last = meta.get("last_scrape_at")
    if not last:
        return True
    try:
        last_d = datetime.strptime(last, "%Y-%m-%d")
        today_d = datetime.strptime(today, "%Y-%m-%d")
    except ValueError:
        return True
    src = load_sources()
    interval = int(src.get("rescrape_interval_days", 7))
    return (today_d - last_d) >= timedelta(days=interval)


def probe_source(bank: str, today: str) -> dict:
    """Mock the re-scrape. Real pdfplumber / openpyxl integration is left for
    Sprint 2.5c. Returns a small record of the probe (source URL, sha256 of the
    `primary_pdf` string, status) so the digest and meta can be honest about
    whether a real fetch happened.
    """
    src = get_bank_source(bank)
    if not src or not src.get("primary_pdf"):
        return {"bank": bank, "fetched": False, "reason": "no primary_pdf configured"}
    pdf = src["primary_pdf"]
    digest = hashlib.sha256(pdf.encode()).hexdigest()
    return {
        "bank": bank,
        "fetched": True,
        "url": pdf,
        "sha256": digest,
        "parser": src.get("parser"),
        "note": "Sprint 2.5a: URL probe only, no bytes fetched.",
    }


# ============================================================ Diff engine


def _is_promo(conditions: str | None) -> bool:
    if not conditions:
        return False
    return bool(PROMO_RE.search(conditions))


def diff_snapshots(
    prev: dict[str, ProductSnapshot] | None,
    curr: dict[str, ProductSnapshot],
    date: str,
) -> list[Change]:
    """Classify the delta from `prev` to `curr` for one bank on `date`."""
    changes: list[Change] = []
    prev = prev or {}

    prev_keys = set(prev.keys())
    curr_keys = set(curr.keys())

    # New products
    for k in curr_keys - prev_keys:
        p = curr[k]
        changes.append(Change(
            bank=p.bank, category=p.category, product_name=p.product_name,
            change_type="new_product",
            old_value=None, new_value=f"rate={p.rate}; cond={p.conditions}",
            snapshot_date=date,
        ))

    # Removed products
    for k in prev_keys - curr_keys:
        p = prev[k]
        changes.append(Change(
            bank=p.bank, category=p.category, product_name=p.product_name,
            change_type="removed",
            old_value=f"rate={p.rate}; cond={p.conditions}", new_value=None,
            snapshot_date=date,
        ))

    # Modified products
    for k in curr_keys & prev_keys:
        old = prev[k]
        new = curr[k]
        if old.rate != new.rate:
            changes.append(Change(
                bank=new.bank, category=new.category, product_name=new.product_name,
                change_type="new_rate",
                old_value=str(old.rate), new_value=str(new.rate),
                snapshot_date=date,
            ))
        cond_changed = (old.conditions or "") != (new.conditions or "")
        if cond_changed:
            ct = "promo" if _is_promo(new.conditions) else "fee_change"
            changes.append(Change(
                bank=new.bank, category=new.category, product_name=new.product_name,
                change_type=ct,
                old_value=old.conditions, new_value=new.conditions,
                snapshot_date=date,
            ))

    return changes


# ============================================================ Persistence


def record_changes(changes: list[Change]) -> list[int]:
    """Idempotent INSERT OR IGNORE on (bank, product_name, change_type, snapshot_date).
    Returns the list of newly-inserted product_changes.id values. Idempotent:
    a second run for the same date returns [] because INSERT OR IGNORE short-circuits.
    Each returned id is routed to alert_ingest by the caller (run_daily_cycle).
    """
    if not changes:
        return []
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    inserted_ids: list[int] = []
    for c in changes:
        # Resolve product_id (best-effort) for the existing FK column.
        cur.execute(
            "SELECT id FROM products WHERE bank_name=? AND product_name=? AND category=?",
            (c.bank, c.product_name, c.category),
        )
        row = cur.fetchone()
        pid = row[0] if row else None

        try:
            cur.execute(
                """INSERT OR IGNORE INTO product_changes
                       (product_id, bank, category, product_name, change_type,
                        old_value, new_value, snapshot_date)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (pid, c.bank, c.category, c.product_name, c.change_type,
                 c.old_value, c.new_value, c.snapshot_date),
            )
            if cur.rowcount > 0:
                inserted_ids.append(cur.lastrowid)
        except sqlite3.IntegrityError:
            # Defensive: any other unique-key conflict (e.g. legacy rows).
            continue
    conn.commit()
    conn.close()
    return inserted_ids


def list_changes_for_date(date: str) -> list[dict]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute(
        """SELECT id, bank, category, product_name, change_type,
                  old_value, new_value, snapshot_date, detected_at
           FROM product_changes
           WHERE snapshot_date = ?
           ORDER BY bank, category, product_name, change_type""",
        (date,),
    )
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()
    return rows


# ============================================================ Digest


def _summary_by_bank(changes: list[dict]) -> dict:
    summary: dict[str, dict] = {}
    for c in changes:
        b = c["bank"]
        s = summary.setdefault(b, {"new_rate": 0, "new_product": 0,
                                   "removed": 0, "fee_change": 0, "promo": 0, "total": 0})
        t = c["change_type"]
        if t in s:
            s[t] += 1
        s["total"] += 1
    return summary


def _summary_by_type(summary: dict) -> dict:
    agg = {"new_rate": 0, "new_product": 0, "removed": 0, "fee_change": 0, "promo": 0}
    for b, s in summary.items():
        for t in agg:
            agg[t] += s.get(t, 0)
    return agg


def _render_markdown(date: str, changes: list[dict], summary: dict) -> str:
    by_type = _summary_by_type(summary)
    total = sum(by_type.values())
    lines: list[str] = []
    lines.append(f"# Дайджест изменений — {date}")
    lines.append("")
    lines.append(f"Всего изменений: **{total}** "
                 f"(новых ставок: {by_type['new_rate']}, "
                 f"новых продуктов: {by_type['new_product']}, "
                 f"удалено: {by_type['removed']}, "
                 f"изменений условий: {by_type['fee_change']}, "
                 f"промо: {by_type['promo']}).")
    lines.append("")
    if not changes:
        lines.append("_Изменений не обнаружено._")
        return "\n".join(lines) + "\n"

    lines.append("## Сводка по банкам")
    lines.append("")
    for bank, s in summary.items():
        lines.append(f"- **{bank}**: всего {s['total']} "
                     f"(ставок {s['new_rate']}, новых {s['new_product']}, "
                     f"удалено {s['removed']}, условий {s['fee_change']}, "
                     f"промо {s['promo']})")
    lines.append("")

    lines.append("## Детали")
    lines.append("")
    current_bank = None
    for c in changes:
        if c["bank"] != current_bank:
            current_bank = c["bank"]
            lines.append(f"### {current_bank}")
            lines.append("")
        ct = c["change_type"]
        ct_label = {
            "new_rate": "Новая ставка",
            "new_product": "Новый продукт",
            "removed": "Удалён",
            "fee_change": "Изменение условий",
            "promo": "Промо",
        }.get(ct, ct)
        lines.append(f"- **{c['product_name']}** ({c['category']}) — {ct_label}")
        if ct == "new_rate":
            lines.append(f"  - Ставка: `{c['old_value']}` → `{c['new_value']}`")
        elif ct in ("fee_change", "promo"):
            old = (c["old_value"] or "").strip()
            new = (c["new_value"] or "").strip()
            if old:
                lines.append(f"  - Было: {old[:200]}")
            if new:
                lines.append(f"  - Стало: {new[:200]}")
        elif ct == "new_product":
            lines.append(f"  - {c['new_value']}")
    return "\n".join(lines) + "\n"


def generate_digest(date: str) -> dict:
    """Read product_changes for `date`, write MD + JSON, return summary."""
    changes = list_changes_for_date(date)
    summary = _summary_by_bank(changes)
    by_type = _summary_by_type(summary)

    md = _render_markdown(date, changes, summary)
    md_path = DIGESTS_DIR / f"{date}.md"
    json_path = DIGESTS_DIR / f"{date}.json"
    md_path.write_text(md, encoding="utf-8")
    json_path.write_text(json.dumps({
        "date": date,
        "summary": summary,
        "by_type": by_type,
        "total": sum(by_type.values()),
        "changes": changes,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "date": date,
        "digest_md": str(md_path),
        "digest_json": str(json_path),
        "summary": summary,
        "by_type": by_type,
        "total": sum(by_type.values()),
        "changes": changes,
    }


# ============================================================ Orchestrator


def run_daily_cycle(date: str, force_rescrape: bool = False) -> dict:
    """Run one daily monitor cycle for `date`.

    For each active bank:
      1. If force_rescrape OR no snapshot for today OR cadence window elapsed →
         take a fresh snapshot from the DB (the Sprint 2.5a contract: snapshot
         is built from current DB state; real PDF parsing is Sprint 2.5c).
      2. If a previous snapshot exists for the same bank, diff and record.
    Then write a single day-level digest aggregating all banks.

    Returns a structured result for the endpoint.
    """
    banks = list_active_banks()
    rescrape_probes: list[dict] = []
    diffs_total = 0
    inserted_total = 0
    alerts_total = 0
    bank_reports: list[dict] = []

    for bank in banks:
        bank_report: dict[str, Any] = {"bank": bank}
        prev_date = (datetime.strptime(date, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")

        # For force_rescrape: capture the on-disk snapshot BEFORE overwriting
        # so the diff can use it as the "previous" baseline. This makes a
        # second force_rescrape against the same PDF return 0 changes
        # (idempotency), while a real PDF change fires new_rate / new_product.
        existing_today: dict[str, ProductSnapshot] | None = None
        if force_rescrape and snapshot_path(bank, date).exists():
            existing_today = load_snapshot(bank, date)

        if force_rescrape or should_rescrape(bank, date):
            if force_rescrape:
                src = get_bank_source(bank)
                if src and src.get("primary_pdf"):
                    # PDF-source snapshot via parser_pdf
                    probe = take_snapshot_from_sources(bank, date)
                    rescrape_probes.append(probe)
                    bank_report["rescraped"] = True
                    bank_report["source"] = "pdf"
                else:
                    # No PDF configured for this bank (e.g. Сбер) — honest
                    # no-op with a probe record; skip the diff loop for this
                    # bank so it doesn't surface as "current snapshot missing".
                    probe = {
                        "bank": bank,
                        "fetched": False,
                        "source": "pdf",
                        "reason": "no primary_pdf configured",
                    }
                    rescrape_probes.append(probe)
                    bank_report["rescraped"] = False
                    bank_report["source"] = "pdf"
                    bank_report["skipped"] = "no PDF source configured; force_rescrape is a no-op for this bank"
                    bank_report["probe"] = probe
                    bank_reports.append(bank_report)
                    continue
            else:
                # Cadence-based rescrape from DB (Sprint 2.5a contract).
                # Real PDF parsing for weekly cadence is a follow-up — for now
                # the weekly cycle stays probe-only.
                probe = probe_source(bank, date)
                rescrape_probes.append(probe)
                take_snapshot_from_db(bank, date)
                bank_report["rescraped"] = True
                bank_report["source"] = "db"
                bank_report["probe"] = probe
        else:
            # Diff-only path: snapshot must already exist for this date.
            if not snapshot_path(bank, date).exists():
                # First run for this date without rescrape — still create one
                # so the diff has a baseline.
                take_snapshot_from_db(bank, date)
                bank_report["rescraped"] = False
                bank_report["note"] = "snapshot created for diff baseline"
            else:
                bank_report["rescraped"] = False

        # Diff selection:
        #   - force_rescrape with existing on-disk snapshot → use that as prev
        #     (idempotent: second run finds 0 changes against the first).
        #   - otherwise → use yesterday's snapshot (existing 2.5a contract).
        if force_rescrape and existing_today is not None:
            prev_snap = existing_today
            prev_source = "today (pre-overwrite, for force_rescrape idempotency)"
        else:
            prev_snap = load_snapshot(bank, prev_date)
            prev_source = f"{prev_date} (yesterday)"

        curr_snap = load_snapshot(bank, date)
        if curr_snap is None:
            bank_report["error"] = "current snapshot missing"
            bank_reports.append(bank_report)
            continue

        if prev_snap is None:
            # No previous snapshot to compare against (first run, or the bank
            # has never had a baseline). This run is the baseline itself, not
            # a diff. Real diff events will appear on the next run.
            bank_report["baseline"] = True
            bank_report["changes_found"] = 0
            bank_report["changes_inserted"] = 0
            bank_report["prev_source"] = prev_source
            bank_report["note"] = (
                f"no snapshot for prev_source; this run established the baseline. "
                f"Diff events will appear on the next run."
            )
            bank_reports.append(bank_report)
            continue

        changes = diff_snapshots(prev_snap, curr_snap, date)
        inserted_ids = record_changes(changes)
        # Sprint 2.9: ingest alerts for freshly written change rows.
        # alert_ingest is idempotent via UNIQUE INDEX on alerts(change_id).
        from .services.alert_ingest import ingest_changes as alert_ingest_changes
        ingest_result = alert_ingest_changes(inserted_ids)
        alerts_total += ingest_result.get("ingested", 0)
        diffs_total += len(changes)
        inserted_total += len(inserted_ids)
        bank_report["changes_found"] = len(changes)
        bank_report["changes_inserted"] = len(inserted_ids)
        bank_report["alerts_ingested"] = ingest_result.get("ingested", 0)
        bank_report["prev_source"] = prev_source
        bank_reports.append(bank_report)

    digest = generate_digest(date)

    # Update monitor_meta
    conn = sqlite3.connect(DB_PATH)
    for br in bank_reports:
        bank = br["bank"]
        conn.execute(
            """INSERT INTO monitor_meta (bank_name, last_diff_at, last_status, last_error)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(bank_name) DO UPDATE SET
                   last_diff_at = excluded.last_diff_at,
                   last_status = excluded.last_status,
                   last_error = excluded.last_error""",
            (bank, date,
             "ok" if "error" not in br else "error",
             br.get("error")),
        )
    conn.commit()
    conn.close()

    # Keep the monitor useful as a standalone cron entry-point: event
    # detection and opportunity lifecycle are idempotent, so an external
    # event_monitor invocation may still run without creating duplicates.
    automation: dict[str, Any] = {}
    try:
        from .services.event_detector import run_all as run_event_detection
        automation["events"] = run_event_detection(date)
    except Exception as exc:  # network-free automation must not erase monitor output
        automation["events_error"] = f"{type(exc).__name__}: {exc}"
    try:
        from .services.rss_monitor import refresh_signals
        automation["rss"] = refresh_signals()
        # New review signals become eligible for the same day's sentiment
        # detector; event inserts are idempotent on their anchor.
        from .services.event_detector import run_all as run_event_detection_after_rss
        automation["events_after_rss"] = run_event_detection_after_rss(date)
    except Exception as exc:
        automation["rss_error"] = f"{type(exc).__name__}: {exc}"
    try:
        from .services.lifecycle_engine import run_cycle as run_lifecycle_cycle
        automation["lifecycle"] = run_lifecycle_cycle(as_of=date)
    except Exception as exc:
        automation["lifecycle_error"] = f"{type(exc).__name__}: {exc}"

    return {
        "date": date,
        "active_banks": banks,
        "force_rescrape": force_rescrape,
        "rescrape_probes": rescrape_probes,
        "total_changes": diffs_total,
        "total_inserted": inserted_total,
        "total_alerts_ingested": alerts_total,
        "bank_reports": bank_reports,
        "digest": {
            "markdown_path": digest["digest_md"],
            "json_path": digest["digest_json"],
            "by_type": digest["by_type"],
            "summary_by_bank": digest["summary"],
            "total": digest["total"],
        },
        "automation": automation,
    }


def get_digest(date: str) -> dict:
    """Read the on-disk digest for `date`. If the MD/JSON does not exist yet,
    but product_changes has rows, generate on demand.
    """
    md_path = DIGESTS_DIR / f"{date}.md"
    json_path = DIGESTS_DIR / f"{date}.json"
    if not (md_path.exists() and json_path.exists()):
        digest = generate_digest(date)
    else:
        digest = json.loads(json_path.read_text())
    return {
        "date": date,
        "digest_md": md_path.read_text(encoding="utf-8") if md_path.exists() else "",
        "changes": digest.get("changes", []),
        "summary": digest.get("summary", {}),
        "by_type": digest.get("by_type", {}),
        "total": digest.get("total", 0),
    }
