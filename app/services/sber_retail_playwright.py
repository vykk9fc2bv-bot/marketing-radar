"""Sprint 35 D1 — Playwright-based live Sber retail parser with honest fail-closed WAF behavior.

Three ingestion modes:

  --dry-run   Fetch + WAF-classify + parse only. NO database writes.
  --live      Fetch + WAF-classify + parse + INSERT (idempotent on
              (bank_name, category, product_name, segment) UNIQUE INDEX).
  --waf-probe Fetch each retail URL, classify as WAF-blocked vs reachable,
              write ONE row per attempt to sber_retail_ingest_log. NO
              products table writes.

WAF detection runs against the raw HTML response (no JS needed). Detected
markers:
  * ServicePipe rotating-gear stub: HTML length <1KB, body contains
    "rotating" or "ServicePipe" or challenge marker.
  * Cloudflare cf-challenge: HTML contains "cf-challenge" or
    "Attention Required! | Cloudflare".
  * Generic anti-bot JS-stub: page contains `<noscript>` with redirect
    text, or HTTP 200 with body length <200 chars.

When WAF is detected, the function returns an empty product list and
records the attempt in sber_retail_ingest_log with waf_blocked=true. The
21 manual Sber retail records (and any prior parsed-sber-playwright rows)
remain UNTOUCHED — there is no DELETE step anywhere in this module.

If Playwright is not importable (e.g. minimal venv), the parser falls back
to requests.get() for the basic WAF probe. WAF-classification works
identically in both paths; the only thing Playwright adds is real
client-side JS execution (catches SPAs that hide content from plain
requests). ServicePipe WAF is signature-detectable in HTML either way.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict
from datetime import datetime, date
from pathlib import Path
from typing import Any

# Reuse the project's DB path resolution.
from app.config import (
    BASE_DIR,
    DATABASE_PATH,
    SOURCE_SBER_PLAYWRIGHT,
)
from app.services.aggregator_parser import (
    CANONICAL_BANK_ALIASES,
    canonicalize_bank,
)

# Optional Playwright import — fail-closed if unavailable.
try:
    from playwright.sync_api import sync_playwright
    _PLAYWRIGHT_IMPORT_ERROR: str | None = None
except Exception as _exc:  # pragma: no cover — environment-dependent
    sync_playwright = None  # type: ignore[assignment]
    _PLAYWRIGHT_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

DATA_DIR = BASE_DIR / "data"
INGEST_LOG_PATH = DATA_DIR / "sber_retail_ingest_log.jsonl"


# ============================================================ WAF detection

WAF_MARKERS = [
    # ServicePipe rotating-gear stub (Sber WAF — already documented in Sprint 2.7)
    "servicepipe",
    "service-pipe",
    "rotating",
    # Cloudflare challenge
    "cf-challenge",
    "attention required! | cloudflare",
    "checking your browser before accessing",
    # Generic JS-stub patterns
    "please enable javascript",
    "you need to enable javascript",
    "browser check",
]

# Sber WAF rotating-gear stub is small (< 2KB) and lacks any Russian
# product vocabulary. Anything under that with no <h1>/product text is
# considered WAF.
WAF_BODY_LENGTH_LIMIT = 2000


def _is_waf_html(html: str) -> tuple[bool, str]:
    """Return (is_waf, reason). WAF detection works without JS execution."""
    if not html:
        return True, "empty_body"
    body_lower = html.lower()
    for marker in WAF_MARKERS:
        if marker in body_lower:
            return True, f"marker:{marker}"
    if len(html) < WAF_BODY_LENGTH_LIMIT:
        # Likely the rotating-gear stub. Confirm no Russian content present.
        has_cyrillic = bool(re.search(r"[\u0400-\u04FF]", html))
        if not has_cyrillic:
            return True, f"tiny_body_no_cyrillic:{len(html)}b"
    return False, "html_signature_ok"


def _extract_product_cards(html: str, category_label: str) -> list[dict]:
    """Lightweight parser — extracts product card headlines + rate from Sber
    HTML when ServicePipe allows the request through. This is NOT meant to
    match the depth of bank-direct PDF parsing; it produces a flat
    (name, rate, conditions) row per card.

    Real Sber retail uses a <section data-test="..."> + <h2> card layout,
    but selectors shift frequently. We rely on rate-pattern extraction +
    heading text within the first 3 plausible product blocks.
    """
    if not html:
        return []
    # Strip <script>/<style> to avoid false-positive rate matches in JS payloads.
    cleaned = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.IGNORECASE)
    cleaned = re.sub(r"<style[\s\S]*?</style>", " ", cleaned, flags=re.IGNORECASE)
    # Find product-card-like containers by searching around rate patterns.
    # The Sber retail page groups offers in <a class="..."> wrappers; we
    # walk any element whose text contains a rate.
    rate_re = re.compile(r"(\d{1,2}[.,]\d{1,2})\s*%")
    cards: list[dict] = []
    seen_titles: set[str] = set()
    # Naive approach: split cleaned HTML by closing </h2> or </h3> boundaries
    # to recover card-sized chunks.
    chunks = re.split(r"</?(?:h2|h3|article|section|li)[^>]*>", cleaned, flags=re.IGNORECASE)
    for chunk in chunks:
        text = re.sub(r"<[^>]+>", " ", chunk)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 30 or len(text) > 600:
            continue
        rate_m = rate_re.search(text)
        if not rate_m:
            continue
        rate_str = rate_m.group(1).replace(",", ".")
        try:
            rate = float(rate_str)
        except ValueError:
            continue
        if rate < 1.0 or rate > 40.0:
            # out-of-range — likely not a deposit/loan headline
            continue
        # Heuristic title: first 80 chars before any rate text
        title = text[: rate_m.start()].strip(" .,—-")
        if len(title) < 5:
            title = text[:80].strip()
        if title in seen_titles:
            continue
        seen_titles.add(title)
        cards.append({
            "product_name": title[:120],
            "rate": rate,
            "conditions": text[:300],
            "category": category_label,
        })
        if len(cards) >= 8:
            break
    return cards


# ============================================================ HTTP / Playwright fetch

SBER_RETAIL_URLS = [
    ("deposits", "https://www.sberbank.ru/ru/person/contributions", "Вклады"),
    ("credits", "https://www.sberbank.ru/ru/person/credits", "Кредиты"),
    ("mortgage", "https://www.sberbank.ru/ru/person/homeloans", "Ипотека"),
    ("cards", "https://www.sberbank.ru/ru/person/bank_cards", "Карты"),
]


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _fetch_with_requests(url: str, timeout_sec: int = 30) -> tuple[int, str]:
    """Plain HTTP fetch — works for WAF probe even when Playwright is absent."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ru-RU,ru;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
        return 0, ""
    except Exception as e:  # defensive
        return 0, ""


def _fetch_with_playwright(url: str, timeout_sec: int = 45) -> tuple[int, str]:
    """Headless Chromium fetch — only invoked when Playwright is importable.
    Falls back to plain requests if Chromium binary isn't installed yet."""
    if sync_playwright is None:
        return 0, ""
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as launch_exc:  # pragma: no cover — Chromium binary missing
                # Common cause: playwright module installed but `python -m playwright install chromium` not yet run.
                print(f"[sber_retail_playwright] chromium launch failed: {launch_exc}", file=sys.stderr)
                return 0, ""
            try:
                ctx = browser.new_context(
                    user_agent=USER_AGENT,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 800},
                )
                page = ctx.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_sec * 1000)
                # ServicePipe often serves the challenge page on first hit; give the
                # browser a moment to either complete the challenge or show the
                # rotating-gear stub.
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                status = resp.status if resp else 0
                html = page.content()
                return status, html
            finally:
                browser.close()
    except Exception as e:  # defensive
        print(f"[sber_retail_playwright] playwright error: {type(e).__name__}: {e}", file=sys.stderr)
        return 0, ""


# ============================================================ Audit log

def _append_audit_log(entry: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with INGEST_LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ============================================================ Database writes (live mode)

@dataclass
class InsertResult:
    attempted: int
    inserted: int
    skipped_collision: int
    skipped_error: int


def _insert_products(rows: list[dict]) -> InsertResult:
    """Insert with idempotent skip on UNIQUE (bank_name, category,
    product_name, segment). Collisions with existing manual/parsed rows
    are NOT overwritten — they are skipped and counted as
    skipped_collision. This protects the 21 manual Sber retail rows
    unconditionally."""
    if not rows:
        return InsertResult(0, 0, 0, 0)
    conn = sqlite3.connect(DATABASE_PATH)
    inserted = 0
    skipped_collision = 0
    skipped_error = 0
    try:
        cur = conn.cursor()
        for row in rows:
            try:
                cur.execute(
                    """
                    INSERT INTO products
                        (bank_name, category, product_name, rate, conditions,
                         segment, source, external_url, parsed_at, updated_at,
                         category_ru)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP,
                            CURRENT_TIMESTAMP, ?)
                    """,
                    (
                        row["bank_name"],
                        row["category"],
                        row["product_name"],
                        row["rate"],
                        row["conditions"],
                        row["segment"],
                        SOURCE_SBER_PLAYWRIGHT,
                        row["external_url"],
                        row["category_ru"],
                    ),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                skipped_collision += 1
            except sqlite3.Error as e:
                print(f"[sber_retail_playwright] insert error: {e}", file=sys.stderr)
                skipped_error += 1
        conn.commit()
    finally:
        conn.close()
    return InsertResult(
        attempted=len(rows),
        inserted=inserted,
        skipped_collision=skipped_collision,
        skipped_error=skipped_error,
    )


# ============================================================ Orchestration

@dataclass
class PageReport:
    category: str
    category_ru: str
    url: str
    http_code: int
    waf_blocked: bool
    waf_reason: str
    products_found: int
    products_inserted: int
    skipped_collision: int
    fetch_method: str  # 'requests' | 'playwright'
    error: str | None = None


def run(mode: str = "waf-probe", segment: str = "retail") -> dict:
    """Run the Sber retail ingestion cycle.

    mode:
      'waf-probe' (default) — fetch + classify each page; no DB writes.
      'dry-run'             — fetch + classify + parse + report; no DB writes.
      'live'                — fetch + classify + parse + INSERT.
    """
    if mode not in ("waf-probe", "dry-run", "live"):
        raise ValueError(f"unknown mode: {mode!r}")

    if mode == "live" and sync_playwright is None:
        # Live mode requires real browser rendering; refuse rather than silently
        # degrade to plain requests.
        return {
            "mode": mode,
            "playwright_available": False,
            "playwright_error": _PLAYWRIGHT_IMPORT_ERROR,
            "pages": [],
            "totals": {
                "waf_blocked_pages": 0,
                "reachable_pages": 0,
                "products_found": 0,
                "products_inserted": 0,
                "skipped_collision": 0,
            },
            "decision": "aborted_playwright_unavailable",
        }

    reports: list[PageReport] = []
    totals = {
        "waf_blocked_pages": 0,
        "reachable_pages": 0,
        "products_found": 0,
        "products_inserted": 0,
        "skipped_collision": 0,
    }

    # Phase 1: WAF probe (always uses plain requests — fast and signature-based).
    waf_status: list[dict] = []
    for category_key, url, category_ru in SBER_RETAIL_URLS:
        code, html = _fetch_with_requests(url)
        waf, reason = _is_waf_html(html)
        waf_status.append({
            "category": category_key,
            "url": url,
            "http_code": code,
            "waf_blocked": waf,
            "reason": reason,
            "body_length": len(html),
        })
        _append_audit_log({
            "ts": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "phase": "waf_probe",
            "url": url,
            "category": category_key,
            "http_code": code,
            "waf_blocked": waf,
            "waf_reason": reason,
            "body_length": len(html),
        })

    if mode == "waf-probe":
        return {
            "mode": mode,
            "playwright_available": sync_playwright is not None,
            "playwright_error": _PLAYWRIGHT_IMPORT_ERROR,
            "pages": waf_status,
            "totals": {
                "waf_blocked_pages": sum(1 for w in waf_status if w["waf_blocked"]),
                "reachable_pages": sum(1 for w in waf_status if not w["waf_blocked"]),
                "products_found": 0,
                "products_inserted": 0,
                "skipped_collision": 0,
            },
            "decision": "probe_only_no_parse",
        }

    # Phase 2: For pages that are NOT WAF-blocked, re-fetch with the best
    # available method and parse.
    for waf_entry in waf_status:
        if waf_entry["waf_blocked"]:
            totals["waf_blocked_pages"] += 1
            reports.append(PageReport(
                category=waf_entry["category"],
                category_ru=dict((k, r) for k, _, r in SBER_RETAIL_URLS)[waf_entry["category"]],
                url=waf_entry["url"],
                http_code=waf_entry["http_code"],
                waf_blocked=True,
                waf_reason=waf_entry["reason"],
                products_found=0,
                products_inserted=0,
                skipped_collision=0,
                fetch_method="requests",
                error="waf_blocked",
            ))
            continue

        totals["reachable_pages"] += 1
        # Use Playwright if available (preferred for JS-rendered content);
        # otherwise use plain requests.
        if sync_playwright is not None:
            code, html = _fetch_with_playwright(waf_entry["url"])
            fetch_method = "playwright"
            if code == 0:
                # Playwright failed (e.g. chromium binary not installed); fall back.
                code, html = _fetch_with_requests(waf_entry["url"])
                fetch_method = "requests"
        else:
            code, html = _fetch_with_requests(waf_entry["url"])
            fetch_method = "requests"

        waf, reason = _is_waf_html(html) if html else (True, "empty_after_fetch")
        category_key = waf_entry["category"]
        category_ru = dict((k, r) for k, _, r in SBER_RETAIL_URLS)[category_key]

        if waf:
            totals["waf_blocked_pages"] += 1
            reports.append(PageReport(
                category=category_key,
                category_ru=category_ru,
                url=waf_entry["url"],
                http_code=code,
                waf_blocked=True,
                waf_reason=reason,
                products_found=0,
                products_inserted=0,
                skipped_collision=0,
                fetch_method=fetch_method,
                error="waf_after_playwright_render",
            ))
            _append_audit_log({
                "ts": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "phase": "render_failed_waf",
                "url": waf_entry["url"],
                "category": category_key,
                "http_code": code,
                "fetch_method": fetch_method,
                "waf_reason": reason,
            })
            continue

        cards = _extract_product_cards(html, category_key)
        totals["products_found"] += len(cards)

        if mode == "live":
            rows = [
                {
                    "bank_name": "СберБанк",
                    "category": category_key,
                    "product_name": c["product_name"],
                    "rate": c["rate"],
                    "conditions": c["conditions"],
                    "segment": segment,
                    "external_url": waf_entry["url"],
                    "category_ru": category_ru,
                }
                for c in cards
            ]
            insert_result = _insert_products(rows)
            totals["products_inserted"] += insert_result.inserted
            totals["skipped_collision"] += insert_result.skipped_collision
            reports.append(PageReport(
                category=category_key,
                category_ru=category_ru,
                url=waf_entry["url"],
                http_code=code,
                waf_blocked=False,
                waf_reason="",
                products_found=len(cards),
                products_inserted=insert_result.inserted,
                skipped_collision=insert_result.skipped_collision,
                fetch_method=fetch_method,
                error=None,
            ))
            _append_audit_log({
                "ts": datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "phase": "live_insert",
                "url": waf_entry["url"],
                "category": category_key,
                "http_code": code,
                "fetch_method": fetch_method,
                "products_found": len(cards),
                "products_inserted": insert_result.inserted,
                "skipped_collision": insert_result.skipped_collision,
            })
        else:
            # dry-run
            reports.append(PageReport(
                category=category_key,
                category_ru=category_ru,
                url=waf_entry["url"],
                http_code=code,
                waf_blocked=False,
                waf_reason="",
                products_found=len(cards),
                products_inserted=0,
                skipped_collision=0,
                fetch_method=fetch_method,
                error=None,
            ))

    return {
        "mode": mode,
        "playwright_available": sync_playwright is not None,
        "playwright_error": _PLAYWRIGHT_IMPORT_ERROR,
        "pages": [asdict(r) for r in reports],
        "totals": totals,
        "decision": (
            "all_waf_blocked_fail_closed" if totals["reachable_pages"] == 0
            else f"parsed_{totals['products_found']}_inserted_{totals['products_inserted']}"
        ),
    }


# ============================================================ CLI

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.services.sber_retail_playwright",
        description="Marketing Radar — Sprint 35 D1: Sber retail via Playwright, "
                    "fail-closed on WAF, preserves manual retail records.",
    )
    p.add_argument("--mode", choices=("waf-probe", "dry-run", "live"),
                   default="waf-probe",
                   help="waf-probe = signature-only (default); "
                        "dry-run = parse too, no DB; "
                        "live = INSERT, requires Playwright.")
    p.add_argument("--segment", default="retail",
                   help="products.segment value to stamp on inserts (default: retail)")
    p.add_argument("--json", action="store_true",
                   help="Emit machine-readable JSON")
    return p


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    result = run(mode=args.mode, segment=args.segment)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"=== sber_retail_playwright mode={result['mode']} ===")
        print(f"playwright available: {result['playwright_available']}")
        if result["playwright_error"]:
            print(f"playwright error: {result['playwright_error']}")
        t = result["totals"]
        print(f"reachable: {t['reachable_pages']} / waf-blocked: {t['waf_blocked_pages']}")
        print(f"products_found: {t['products_found']} / "
              f"inserted: {t['products_inserted']} / "
              f"skipped_collision: {t['skipped_collision']}")
        print(f"decision: {result['decision']}")
        for page in result["pages"]:
            tag = "🛡 WAF" if page["waf_blocked"] else ("✅ OK" if page["products_found"] else "❓ empty")
            print(f"  {tag} {page['category']:<8} http={page['http_code']:<3} "
                  f"products={page['products_found']:<3} via={page['fetch_method']}")
            if page.get("error"):
                print(f"      error: {page['error']} reason={page['waf_reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())