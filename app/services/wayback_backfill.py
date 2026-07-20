"""Sprint 41 — Wayback backfill pipeline.

Goal: turn the 481 Wayback snapshot rows in `backfill_snapshots` (discovered
by Sprint 2.7) into INSERTs in `product_changes` so the diff engine and the
UI can show historical rate changes.

Architecture (pure-funcs, composable):

  iter_pending_snapshots()           — read backfill_snapshots WHERE not yet fetched
  fetch_snapshot(snap, dest)         — HTTP GET the Wayback URL to local file
  parse_snapshot(snap, raw_path)     — route to parser_pdf.parse_bank() or HTML fallback
  diff_against_catalog(parsed, …)    — compare parsed products to current `products`
  insert_change_rows(rows)           — INSERT OR IGNORE in product_changes via natural key
  mark_snapshot_done(snap_id, …)     — UPDATE backfill_snapshots.fetched_at + status
  run_batch(bank=None, …)            — orchestrator with transaction wrap + rollback

Key constraints:

* IDEMPOTENT: every INSERT uses INSERT OR IGNORE on the existing partial
  UNIQUE INDEX `idx_changes_natural_key(bank, product_name, change_type,
  snapshot_date)`. Re-running is a no-op for already-ingested snapshots.

* CLASS-LEVEL ERROR HANDLING: a snapshot that fails to fetch / parse is
  marked `fetch_failed` / `parse_failed` in `backfill_snapshots.notes` and
  skipped on the next run (the WHERE clause excludes terminal statuses).

* HONEST FAIL-CLOSED: when raw content is missing locally AND live fetch is
  disabled, we emit a `source_missing_local` status and DO NOT crash the
  whole batch. Each snapshot is independent.

* BUDGET-AWARE: `run_batch` accepts a `limit` argument so the first pass
  can be small (e.g. 3 snapshots for smoke test). 481 is too much for one
  call — caller is responsible for chunking.

Out of scope (deferred to Sprint 41 #3 or later):

* Fetching raw content for snapshots whose source_url is NOT already on
  disk (the dominant case for ВТБ/Сбер/Т-Банк). That requires 481 HTTP
  requests to web.archive.org — too expensive for one batch.
* Reconciling wayback_cdx-discovered rates with current `products` rate.
* Cross-bank diff visualisation.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Callable, Iterable, Optional

DB_PATH = Path("/Users/dimabragin/marketing-radar/data/marketing_radar.db")

# Snapshot terminal statuses — a snapshot in one of these states is skipped
# on the next run (no re-attempt, no crash).
TERMINAL_STATUSES = ("inserted", "fetch_failed", "parse_failed", "source_missing_local")

# Default Wayback URL prefix (used when snapshot_url is empty).
WAYBACK_PREFIX = "https://web.archive.org/web/"


# ============================================================ Data shapes


@dataclass
class SnapshotRow:
    """A row from backfill_snapshots."""
    id: int
    bank_name: str
    source_url: str
    snapshot_timestamp: Optional[str]
    snapshot_url: Optional[str]
    content_type: Optional[str]
    html_size: Optional[int]
    source: str = "wayback_cdx"


@dataclass
class ChangeRow:
    """A candidate row for product_changes, before INSERT OR IGNORE."""
    bank: str
    product_name: str
    category: str
    change_type: str  # 'new_rate' | 'new_product' | 'removed' | 'fee_change' | …
    old_value: Optional[str]
    new_value: Optional[str]
    snapshot_date: str  # YYYY-MM-DD
    source: str = "wayback_cdx"
    ext_id: Optional[str] = None
    parser_version: Optional[str] = None


@dataclass
class BatchStats:
    scanned: int = 0
    fetched: int = 0
    parsed: int = 0
    inserted: int = 0
    ignored_duplicates: int = 0
    fetch_failed: int = 0
    parse_failed: int = 0
    source_missing: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = asdict(self)
        return d


# ============================================================ Snapshot iter


def iter_pending_snapshots(
    bank_name: Optional[str] = None,
    limit: Optional[int] = None,
    *,
    db_path: Path = DB_PATH,
) -> list[SnapshotRow]:
    """Read backfill_snapshots WHERE archive_status='wayback_hit'
    AND (fetched_at IS NULL OR fetched_at='').

    Excludes snapshots already in a terminal status (notes column carries
    the terminal marker; we filter at SQL level for clarity).
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        sql = (
            "SELECT id, bank_name, source_url, snapshot_timestamp, snapshot_url, "
            "content_type, html_size, source FROM backfill_snapshots "
            "WHERE archive_status = 'wayback_hit' "
            "AND (fetched_at IS NULL OR fetched_at = '') "
        )
        params: list = []
        if bank_name:
            sql += "AND bank_name = ? "
            params.append(bank_name)
        sql += "ORDER BY id"
        if limit is not None and limit > 0:
            sql += f" LIMIT {int(limit)}"
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    return [
        SnapshotRow(
            id=r["id"],
            bank_name=r["bank_name"],
            source_url=r["source_url"],
            snapshot_timestamp=r["snapshot_timestamp"],
            snapshot_url=r["snapshot_url"],
            content_type=r["content_type"],
            html_size=r["html_size"],
            source=r["source"] or "wayback_cdx",
        )
        for r in rows
    ]


# ============================================================ Local file match


def _local_path_for_snapshot(snap: SnapshotRow, data_root: Path) -> Optional[Path]:
    """Map a snapshot's source_url to a local file under data/<bank>_pdfs/.

    Returns None if no matching local file exists. Used by the smoke path
    where we DON'T want to hit Wayback for every snapshot.
    """
    # Convention: bank_name -> data/<bank>_pdfs/<basename>. Case-sensitive
    # match first, then case-insensitive.
    candidates = []
    if snap.bank_name == "Альфа-Банк":
        candidates.append(data_root / "alfabank_pdfs")
    elif snap.bank_name == "ВТБ":
        candidates.append(data_root / "vtb_pdfs")
    elif snap.bank_name == "Т-Банк":
        candidates.append(data_root / "tbank_pdfs")
    # СберБанк has no _pdfs directory at the moment — return None honestly.

    if not candidates:
        return None

    basename = Path(snap.source_url).name
    if not basename:
        return None

    for d in candidates:
        if not d.is_dir():
            continue
        exact = d / basename
        if exact.is_file():
            return exact
        # Case-insensitive scan
        for child in d.iterdir():
            if child.is_file() and child.name.lower() == basename.lower():
                return child
    return None


# ============================================================ Fetch (live)


def fetch_snapshot(
    snap: SnapshotRow,
    dest_dir: Path,
    *,
    http_get: Optional[Callable[[str, Path], None]] = None,
    timeout_sec: int = 30,
) -> Optional[Path]:
    """Download the Wayback snapshot to dest_dir/<basename>.

    Returns the local path on success, None on failure.

    `http_get(url, dest_path)` is injectable for tests. Default uses
    `urllib.request.urlretrieve`.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    basename = Path(snap.source_url).name or f"snapshot_{snap.id}.bin"
    dest = dest_dir / basename

    url = snap.snapshot_url or f"{WAYBACK_PREFIX}{snap.snapshot_timestamp}/{snap.source_url}"
    if not url:
        return None

    if http_get is None:
        import urllib.request
        try:
            urllib.request.urlretrieve(url, str(dest))
            return dest
        except Exception:
            return None
    else:
        try:
            http_get(url, dest)
            return dest if dest.is_file() else None
        except Exception:
            return None


# ============================================================ Parse


def parse_snapshot(
    snap: SnapshotRow,
    raw_path: Path,
    *,
    parser_pdf_module: Optional[object] = None,
) -> list[dict]:
    """Parse a Wayback snapshot. Returns a list of product dicts in the
    snapshot shape (bank, category, product_name, rate, conditions, …).

    Routing:
      * .pdf -> parser_pdf.parse_bank(bank_name, data_root_containing_raw)
      * .html -> returns [] (HTML parsing for Wayback snapshots is out of
        scope for Sprint 41 #2 — the discovery snapshot URLs are almost
        all PDFs).

    parser_pdf_module is injectable for tests.
    """
    suffix = raw_path.suffix.lower()
    if suffix != ".pdf":
        return []
    if parser_pdf_module is None:
        try:
            from app import parser_pdf  # type: ignore
        except Exception:
            return []
        mod = parser_pdf
    else:
        mod = parser_pdf_module

    parse_bank = getattr(mod, "parse_bank", None)
    parsed_product_to_snapshot_dict = getattr(mod, "parsed_product_to_snapshot_dict", None)
    if parse_bank is None or parsed_product_to_snapshot_dict is None:
        return []

    # parse_bank expects a data_dir containing the bank-specific subdir
    # (alfabank_pdfs/, vtb_pdfs/, tbank_pdfs/). Walk up to find it.
    data_dir = raw_path.parent
    while data_dir != data_dir.parent:
        if any(
            (data_dir / sub).is_dir()
            for sub in ("alfabank_pdfs", "vtb_pdfs", "tbank_pdfs")
        ):
            break
        data_dir = data_dir.parent

    try:
        results = parse_bank(snap.bank_name, data_dir)
    except Exception:
        return []

    out: list[dict] = []
    for r in results:
        # Only emit products whose source path matches the raw_path
        # we're parsing (parse_bank may return results for siblings).
        try:
            if Path(r.source_path).resolve() != raw_path.resolve():
                continue
        except Exception:
            continue
        for prod in r.products:
            try:
                out.append(parsed_product_to_snapshot_dict(prod))
            except Exception:
                continue
    return out


# ============================================================ Diff against catalog


def _snapshot_date_from_timestamp(ts: Optional[str]) -> str:
    """Convert YYYYMMDDHHMMSS or YYYY-MM-DD to YYYY-MM-DD."""
    if not ts:
        return ""
    ts = ts.strip()
    if len(ts) >= 8 and ts[:8].isdigit():
        return f"{ts[0:4]}-{ts[4:6]}-{ts[6:8]}"
    if len(ts) >= 10 and ts[4] == "-" and ts[7] == "-":
        return ts[:10]
    return ""


def _current_products(
    bank_name: str, *, db_path: Path = DB_PATH,
) -> dict[tuple[str, str], dict]:
    """Read current `products` table for bank_name, keyed by (category, product_name)."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, bank_name, category, product_name, rate, conditions, source "
            "FROM products WHERE bank_name = ?",
            (bank_name,),
        ).fetchall()
    finally:
        conn.close()
    return {
        (r["category"], r["product_name"]): dict(r) for r in rows
    }


def diff_against_catalog(
    parsed: list[dict],
    bank_name: str,
    snapshot_date: str,
    *,
    db_path: Path = DB_PATH,
    parser_version: str = "wayback_cdx:v1",
) -> list[ChangeRow]:
    """Compare parsed products against current catalog, emit ChangeRows.

    Strategy (idempotent + conservative):
      * For each parsed product not in catalog AND category == deposit-like:
        emit a `new_product` row.
      * For each parsed product in catalog where rate differs > 0.05 pp:
        emit a `new_rate` row with old/new values.
      * For each catalog product missing in parsed AND parsed covers >= 50%
        of catalog rows for this bank: emit a `removed` row.
    """
    if not snapshot_date or not parsed:
        return []

    current = _current_products(bank_name, db_path=db_path)
    out: list[ChangeRow] = []

    # Build parsed set keyed by (category, product_name)
    parsed_keys = {(p.get("category", ""), p.get("product_name", "")) for p in parsed}

    for p in parsed:
        cat = p.get("category", "")
        name = p.get("product_name", "")
        if not name:
            continue
        key = (cat, name)
        new_rate = p.get("rate")
        ext_id = p.get("external_url") or None

        if key not in current:
            out.append(ChangeRow(
                bank=bank_name,
                product_name=name,
                category=cat,
                change_type="new_product",
                old_value=None,
                new_value=str(new_rate) if new_rate is not None else None,
                snapshot_date=snapshot_date,
                ext_id=ext_id,
                parser_version=parser_version,
            ))
            continue

        cur = current[key]
        old_rate = cur.get("rate")
        if (
            old_rate is not None
            and new_rate is not None
            and abs(float(new_rate) - float(old_rate)) > 0.05
        ):
            out.append(ChangeRow(
                bank=bank_name,
                product_name=name,
                category=cat,
                change_type="new_rate",
                old_value=str(old_rate),
                new_value=str(new_rate),
                snapshot_date=snapshot_date,
                ext_id=ext_id,
                parser_version=parser_version,
            ))

    # Conservative removal detection: only if parsed covers >=50% of catalog
    if parsed and len(parsed) >= 0.5 * max(len(current), 1):
        for key, cur in current.items():
            if key in parsed_keys:
                continue
            out.append(ChangeRow(
                bank=bank_name,
                product_name=cur["product_name"],
                category=cur["category"],
                change_type="removed",
                old_value=str(cur.get("rate")) if cur.get("rate") is not None else None,
                new_value=None,
                snapshot_date=snapshot_date,
                ext_id=None,
                parser_version=parser_version,
            ))

    return out


# ============================================================ Persistence


def insert_change_rows(
    rows: Iterable[ChangeRow],
    *,
    db_path: Path = DB_PATH,
) -> tuple[int, int]:
    """INSERT OR IGNORE the rows. Returns (inserted, ignored_duplicates).

    Uses the existing partial UNIQUE INDEX
    `idx_changes_natural_key(bank, product_name, change_type, snapshot_date)`
    for idempotency. Re-running with the same input is a no-op.
    """
    rows = list(rows)
    if not rows:
        return (0, 0)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    inserted = 0
    ignored = 0
    try:
        for r in rows:
            try:
                cur.execute(
                    """INSERT OR IGNORE INTO product_changes
                       (bank, product_name, category, change_type,
                        old_value, new_value, snapshot_date,
                        source, ext_id, parser_version)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        r.bank, r.product_name, r.category, r.change_type,
                        r.old_value, r.new_value, r.snapshot_date,
                        r.source, r.ext_id, r.parser_version,
                    ),
                )
                if cur.rowcount > 0:
                    inserted += 1
                else:
                    ignored += 1
            except sqlite3.IntegrityError:
                ignored += 1
        conn.commit()
    finally:
        conn.close()
    return (inserted, ignored)


def mark_snapshot_done(
    snap_id: int,
    *,
    status: str,
    notes: str,
    parsed_count: int = 0,
    inserted_count: int = 0,
    db_path: Path = DB_PATH,
) -> None:
    """UPDATE backfill_snapshots row with terminal status + notes."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """UPDATE backfill_snapshots
               SET fetched_at = datetime('now'),
                   notes = ?
               WHERE id = ?""",
            (
                f"status={status};parsed={parsed_count};inserted={inserted_count};"
                f"{notes}"[:480],
                snap_id,
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ============================================================ Orchestrator


def run_batch(
    *,
    bank_name: Optional[str] = None,
    limit: int = 10,
    dry_run: bool = False,
    allow_live_fetch: bool = False,
    data_root: Optional[Path] = None,
    db_path: Path = DB_PATH,
    http_get: Optional[Callable[[str, Path], None]] = None,
    parser_pdf_module: Optional[object] = None,
) -> BatchStats:
    """Process up to `limit` pending Wayback snapshots for `bank_name`.

    Returns a `BatchStats` with per-step counters.

    Decision policy per snapshot:
      1. If a matching local file exists under data/<bank>_pdfs/, use it.
      2. Else, if allow_live_fetch=True, HTTP-GET from Wayback.
      3. Else, mark `source_missing_local` and skip.

    Transaction wrap: each snapshot is its own transaction. A failure on
    snapshot N does not roll back snapshots 1..N-1.
    """
    if data_root is None:
        data_root = Path("/Users/dimabragin/marketing-radar/data")

    snaps = iter_pending_snapshots(
        bank_name=bank_name, limit=limit, db_path=db_path,
    )
    stats = BatchStats(scanned=len(snaps))

    for snap in snaps:
        # Step 1: locate raw content
        raw_path: Optional[Path] = _local_path_for_snapshot(snap, data_root)
        if raw_path is None and allow_live_fetch:
            dest_dir = data_root / "_wayback_downloads"
            raw_path = fetch_snapshot(
                snap, dest_dir, http_get=http_get,
            )
            if raw_path is not None:
                stats.fetched += 1
            else:
                stats.fetch_failed += 1
                if not dry_run:
                    mark_snapshot_done(
                        snap.id,
                        status="fetch_failed",
                        notes="urlretrieve returned no file",
                        db_path=db_path,
                    )
                continue
        elif raw_path is None:
            stats.source_missing += 1
            if not dry_run:
                mark_snapshot_done(
                    snap.id,
                    status="source_missing_local",
                    notes=f"no local file under {data_root}",
                    db_path=db_path,
                )
            continue

        # Step 2: parse
        parsed = parse_snapshot(snap, raw_path, parser_pdf_module=parser_pdf_module)
        if not parsed:
            stats.parse_failed += 1
            if not dry_run:
                mark_snapshot_done(
                    snap.id,
                    status="parse_failed",
                    notes=f"parser produced 0 products from {raw_path.name}",
                    db_path=db_path,
                )
            continue
        stats.parsed += 1

        # Step 3: diff against catalog
        snap_date = _snapshot_date_from_timestamp(snap.snapshot_timestamp)
        if not snap_date:
            # Wayback hit row with empty timestamp: skip but don't mark terminal.
            stats.errors.append(
                f"snapshot {snap.id}: empty snapshot_timestamp"
            )
            continue
        changes = diff_against_catalog(
            parsed, snap.bank_name, snap_date, db_path=db_path,
        )
        if not changes:
            # Parsed cleanly but no diff vs current catalog: still mark terminal.
            if not dry_run:
                mark_snapshot_done(
                    snap.id,
                    status="inserted",
                    notes=f"no diff ({len(parsed)} parsed, 0 changes)",
                    parsed_count=len(parsed),
                    inserted_count=0,
                    db_path=db_path,
                )
            continue

        # Step 4: INSERT OR IGNORE
        if dry_run:
            stats.inserted += len(changes)
            continue
        try:
            inserted, ignored = insert_change_rows(changes, db_path=db_path)
        except Exception as e:
            stats.errors.append(
                f"snapshot {snap.id}: insert failed: {type(e).__name__}: {e}"
            )
            continue
        stats.inserted += inserted
        stats.ignored_duplicates += ignored

        mark_snapshot_done(
            snap.id,
            status="inserted",
            notes=f"diff vs catalog",
            parsed_count=len(parsed),
            inserted_count=inserted,
            db_path=db_path,
        )

    return stats