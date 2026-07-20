"""Sprint 2.5a — Weekly re-scrape worker entry-point.

For each bank in `data/bank_sources.json::active_banks`:
  1. If no `primary_pdf` configured → log "source not configured" (Sber, 6 ghost
     banks); honest no-op, never a fake "no changes" result.
  2. Otherwise: HTTP HEAD the primary_pdf, compare Last-Modified / ETag with
     the locally stored `data/bank_snapshots/<bank>/source_meta.json`.
     - First probe → record, mark as "first_probe_recorded".
     - Unchanged → mark "no_change".
     - Changed → mark "changed" and update meta. The actual PDF bytes
       download + pdfplumber parsing is deferred to Sprint 2.5c by design
       (this is the structural split agreed in Sprint 2.5a); this worker
       owns the Last-Modified/sha256 layer, the parser module owns the
       pdfplumber layer.

Idempotent: source_meta.json is read+rewritten per bank; multiple runs on the
same week converge to the same state.

Usage:
    python -m app.services.weekly_rescrape
    python -m app.services.weekly_rescrape --json
"""
from __future__ import annotations

import argparse
import json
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
from app.monitor import load_sources  # noqa: E402


def source_meta_path(bank_name: str) -> Path:
    safe = bank_name.replace("/", "_").replace(" ", "_")
    return BASE_DIR / "data" / "bank_snapshots" / safe / "source_meta.json"


def load_source_meta(bank_name: str) -> dict:
    p = source_meta_path(bank_name)
    if p.exists():
        return json.loads(p.read_text())
    return {
        "bank_name": bank_name,
        "last_check_at": None,
        "last_modified": None,
        "etag": None,
        "last_error": None,
    }


def save_source_meta(bank_name: str, meta: dict) -> None:
    p = source_meta_path(bank_name)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def http_head(url: str, timeout: int = 15) -> tuple[int | None, dict | str]:
    """Return (status, headers) on success, (None, error_str) on failure."""
    try:
        import requests  # type: ignore
    except ImportError as e:  # pragma: no cover - guarded by requirements.txt
        return None, f"requests not importable: {e}"
    try:
        r = requests.head(url, allow_redirects=True, timeout=timeout)
        return r.status_code, dict(r.headers)
    except Exception as e:  # network errors, DNS, SSL, etc.
        return None, str(e)


def probe_one(bank: dict, today: str) -> dict:
    name = bank["name"]
    primary = bank.get("primary_pdf")
    report: dict = {"bank": name, "domain": bank.get("domain")}

    if not primary:
        report["status"] = "source_not_configured"
        report["reason"] = (
            f"bank_sources.json has no primary_pdf for {name}; "
            "add a PDF/XLSX URL to enable re-scrape"
        )
        return report

    meta = load_source_meta(name)
    meta["last_check_at"] = today

    status, headers_or_err = http_head(primary)

    if status is None:
        report["status"] = "probe_error"
        report["reason"] = headers_or_err
        report["url"] = primary
        meta["last_error"] = headers_or_err
        save_source_meta(name, meta)
        return report

    if status != 200:
        report["status"] = "http_error"
        report["reason"] = f"HEAD {url_status(status)}"
        report["url"] = primary
        meta["last_error"] = f"HTTP {status}"
        save_source_meta(name, meta)
        return report

    new_modified = headers_or_err.get("Last-Modified") if isinstance(headers_or_err, dict) else None
    new_etag = headers_or_err.get("ETag") if isinstance(headers_or_err, dict) else None

    old_modified = meta.get("last_modified")
    old_etag = meta.get("etag")

    if old_modified is None and old_etag is None:
        report["status"] = "first_probe_recorded"
        report["url"] = primary
        report["last_modified"] = new_modified
        report["etag"] = new_etag
        meta["last_modified"] = new_modified
        meta["etag"] = new_etag
        meta["last_error"] = None
        save_source_meta(name, meta)
        return report

    modified_changed = bool(new_modified) and new_modified != old_modified
    etag_changed = bool(new_etag) and new_etag != old_etag

    if modified_changed or etag_changed:
        report["status"] = "changed"
        report["url"] = primary
        report["reason"] = (
            "Last-Modified differs" if modified_changed else "ETag differs"
        )
        report["last_modified_old"] = old_modified
        report["last_modified_new"] = new_modified
        report["etag_old"] = old_etag
        report["etag_new"] = new_etag
        meta["last_modified"] = new_modified
        meta["etag"] = new_etag
        meta["last_error"] = None
        save_source_meta(name, meta)
        return report

    report["status"] = "no_change"
    report["url"] = primary
    report["last_modified"] = new_modified
    report["etag"] = new_etag
    meta["last_modified"] = new_modified
    meta["last_error"] = None
    save_source_meta(name, meta)
    return report


def url_status(code: int) -> str:
    return {200: "OK", 301: "Moved Permanently", 302: "Found",
            304: "Not Modified", 403: "Forbidden", 404: "Not Found",
            500: "Server Error", 503: "Service Unavailable"}.get(
        code, f"HTTP {code}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.services.weekly_rescrape",
        description="Marketing Radar — weekly re-scrape probe",
    )
    parser.add_argument("--date", default=None, help="Override today (YYYY-MM-DD)")
    args = parser.parse_args(argv)
    today = args.date or datetime.now().strftime("%Y-%m-%d")

    src = load_sources()
    banks = src.get("active_banks", [])
    results = [probe_one(b, today) for b in banks]

    summary = {
        "first_probe": sum(1 for r in results if r["status"] == "first_probe_recorded"),
        "no_change": sum(1 for r in results if r["status"] == "no_change"),
        "changed": sum(1 for r in results if r["status"] == "changed"),
        "source_not_configured": sum(
            1 for r in results if r["status"] == "source_not_configured"
        ),
        "probe_error": sum(1 for r in results if r["status"] == "probe_error"),
        "http_error": sum(1 for r in results if r["status"] == "http_error"),
    }

    print(json.dumps({
        "date": today,
        "interval_days": src.get("rescrape_interval_days", 7),
        "total_banks": len(banks),
        "summary": summary,
        "results": results,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
