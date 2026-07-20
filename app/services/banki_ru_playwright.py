"""Sprint 37 Phase 2 — Playwright-based banki.ru aggregator parser with
honest fail-closed behavior on its custom JS-stub anti-bot challenge.

Three ingestion modes (mirroring sber_retail_playwright.py):

  --dry-run    Fetch + WAF-classify + parse only. NO database writes.
  --live       Fetch + WAF-classify + parse + INSERT (idempotent on the
               existing products UNIQUE INDEX idx_products_natural_key on
               (bank_name, category, product_name, segment)).
  --waf-probe  Fetch each URL, classify as WAF-blocked vs reachable, write
               ONE row per attempt to banki_ru_ingest_log. NO products
               table writes.

Banki.ru serves a custom JS-stub (rotating-gear gif + cookie/UTM redirect
after setTimeout(1000)) when it detects a non-browser request. The stub
LACKS the standard ServicePipe / Cloudflare / "please enable javascript"
markers — its own signatures are:

  * `<meta name="robots" content="noindex, noarchive" />`
  * `class="gorizontal-vertikal"` rotating-gear container
  * `data:image/gif;base64,R0lGODlhQgBCAPMA...` (banki.ru's specific gif)
  * `__js_p_` cookie parameter set/read pattern
  * `get_jhash(...)` JS function (their hash challenge)
  * `construct_utm_uri(...)` JS function (UTM tracking after challenge)
  * Tiny body (<2KB) with no Cyrillic content
  * `window.location.href = construct_utm_uri(...)` JS-driven redirect

When the JS-stub is detected, the function returns an empty product list
and records the attempt in banki_ru_ingest_log with waf_blocked=true.
Existing manual / parsed / sravni.ru products stay UNTOUCHED — there is
no DELETE step anywhere in this module.

Banki.ru is an AGGREGATOR (not bank-direct): the page lists products from
many banks. The parser extracts (bank_name, product_name, rate, url) per
card and inserts each row with its own bank_name — so the existing UNIQUE
index on (bank_name, category, product_name, segment) correctly dedupes
against sravni.ru / manual / bank-direct rows for the same product.

If Playwright is not importable (e.g. minimal venv) OR Chromium binary is
not installed, the parser falls back to plain requests.get() for the WAF
probe only. WAF-classification works identically in both paths; the only
thing Playwright adds is real client-side JS execution + cookie tracking
+ waiting through the setTimeout(1000) challenge to see if banki.ru
serves real content on the second pass.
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
from datetime import datetime
from pathlib import Path
from typing import Any

# Reuse the project's DB path resolution.
from app.config import (
    BASE_DIR,
    DATABASE_PATH,
    SOURCE_BANKI_PLAYWRIGHT,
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
INGEST_LOG_PATH = DATA_DIR / "banki_ru_ingest_log.jsonl"


# ============================================================ WAF detection

# Banki.ru-specific WAF signatures (distinct from Sber's ServicePipe stub).
BANKI_WAF_MARKERS = [
    # CSS class for the rotating-gear container (unique to banki.ru)
    "gorizontal-vertikal",
    # The exact base64 GIF signature banki.ru embeds in the stub
    "r0lgodlhqgbcapma",
    # Their custom cookie parameter (set/read on every stub request)
    "__js_p_",
    # JS hash challenge function name
    "get_jhash(",
    # UTM-tracking redirect after JS challenge
    "construct_utm_uri",
    # Their cookie writes after challenge completes
    "__jhash_=",
    "__jua_=",
    # Standard anti-bot JS-stub patterns they also use
    "noindex, noarchive",
]

# Banki.ru WAF body is small (~13.6KB of base64 gif + JS, no Cyrillic).
WAF_BODY_LENGTH_LIMIT = 2000


def _is_waf_html(html: str) -> tuple[bool, str]:
    """Return (is_waf, reason). banki.ru WAF detection works without JS
    execution because their stub is signature-detectable in the raw HTML.
    """
    if not html:
        return True, "empty_body"
    body_lower = html.lower()
    for marker in BANKI_WAF_MARKERS:
        if marker in body_lower:
            return True, f"marker:{marker}"
    if len(html) < WAF_BODY_LENGTH_LIMIT:
        has_cyrillic = bool(re.search(r"[\u0400-\u04FF]", html))
        if not has_cyrillic:
            return True, f"tiny_body_no_cyrillic:{len(html)}b"
    return False, "html_signature_ok"


# ============================================================ Product extraction

# banki.ru aggregator product cards: when reachable, the page renders
# product cards with bank name, product name, rate. We extract via rate
# pattern + nearest preceding heading/bank text.
RATE_RE = re.compile(r"(\d{1,2}[.,]\d{1,2})\s*%")


def _extract_product_cards(html: str, category_label: str, category_ru: str) -> list[dict]:
    """Lightweight aggregator parser — extracts (bank_name, product_name,
    rate) per card. Same heuristic depth as the Sber parser: we rely on
    rate-pattern extraction + heading text within card-sized chunks. This
    is NOT meant to match the depth of sravni.ru's RTK-Query parser — it
    produces a flat (bank, name, rate) row per visible card.

    When banki.ru returns real content (JS-challenge solved), the page
    contains many `<a class="...">` product-card wrappers grouped under
    bank names. We walk any element whose text contains a rate and
    capture the nearest bank-name token preceding the card.
    """
    if not html:
        return []
    # Strip <script>/<style> to avoid false-positive rate matches in JS payloads.
    cleaned = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.IGNORECASE)
    cleaned = re.sub(r"<style[\s\S]*?</style>", " ", cleaned, flags=re.IGNORECASE)
    cards: list[dict] = []
    seen: set[tuple[str, str]] = set()
    chunks = re.split(r"</?(?:h2|h3|h4|article|section|li|div)[^>]*>", cleaned, flags=re.IGNORECASE)
    for chunk in chunks:
        text = re.sub(r"<[^>]+>", " ", chunk)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 30 or len(text) > 700:
            continue
        rate_m = RATE_RE.search(text)
        if not rate_m:
            continue
        rate_str = rate_m.group(1).replace(",", ".")
        try:
            rate = float(rate_str)
        except ValueError:
            continue
        if rate < 1.0 or rate > 40.0:
            continue
        # Bank-name heuristic: scan chunk for canonical bank aliases (e.g.
        # "Сбер", "ВТБ", "Альфа", "Тинькофф"). If none found, skip — banki.ru
        # always labels its cards with the issuing bank name.
        bank_name = _detect_bank_in_text(text)
        if not bank_name:
            continue
        # Title heuristic: first 80 chars before any rate text
        title = text[: rate_m.start()].strip(" .,—-")
        if len(title) < 5:
            title = text[:80].strip()
        key = (bank_name, title)
        if key in seen:
            continue
        seen.add(key)
        cards.append({
            "bank_name": bank_name,
            "product_name": title[:120],
            "rate": rate,
            "conditions": text[:300],
            "category": category_label,
            "category_ru": category_ru,
        })
        if len(cards) >= 12:
            break
    return cards


def _detect_bank_in_text(text: str) -> str | None:
    """Return canonical bank name if the chunk mentions one of the active
    scope banks. Returns None when no alias matches — banki.ru cards
    always carry the issuing bank name, so a missing match means the chunk
    isn't a real product card."""
    lower = text.lower()
    for canonical, aliases in CANONICAL_BANK_ALIASES.items():
        for alias in aliases:
            if alias in lower:
                return canonical
    return None


# ============================================================ HTTP / Playwright fetch

# Aggregator product URLs banki.ru exposes. Each entry maps a category_key
# (which becomes products.category) to a public URL and a Russian label.
BANKI_RU_URLS = [
    ("deposits", "https://www.banki.ru/products/deposits/", "Вклады"),
    ("credits", "https://www.banki.ru/products/credits/", "Кредиты"),
    ("mortgage", "https://www.banki.ru/products/hypothec/", "Ипотека"),
    ("cards", "https://www.banki.ru/products/bank-cards/", "Банковские карты"),
]


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _fetch_with_requests(url: str, timeout_sec: int = 30) -> tuple[int, str]:
    """Plain HTTP fetch — works for WAF probe even when Playwright is absent.
    Real banki.ru pages won't be reachable this way (they trigger the
    JS-stub on every non-browser request), but the WAF signature is
    detectable in the stub HTML either way."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
        return 0, ""
    except Exception:  # defensive
        return 0, ""


def _fetch_with_playwright(url: str, timeout_sec: int = 60) -> tuple[int, str]:
    """Headless Chromium fetch — only invoked when Playwright is importable.
    Banki.ru's JS-stub fires a setTimeout(1000) redirect after writing
    __jhash_ + __jua_ cookies; we wait ~2s and then re-read page.content().
    Real content (if the challenge passes) renders in the second pass.

    Falls back to empty (0, "") if Chromium binary isn't installed yet —
    the caller MUST check sync_playwright availability separately, since
    the Playwright import alone doesn't guarantee a browser is on disk.
    """
    if sync_playwright is None:
        return 0, ""
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as launch_exc:  # pragma: no cover
                # Common cause: playwright module installed but
                # `python -m playwright install chromium` not yet run.
                print(
                    f"[banki_ru_playwright] chromium launch failed: {launch_exc}",
                    file=sys.stderr,
                )
                return 0, ""
            try:
                ctx = browser.new_context(
                    user_agent=USER_AGENT,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 800},
                    # Anti-bot-detection softening: real Chrome flags so
                    # navigator.webdriver stays undefined (Playwright default
                    # sets it true and is fingerprintable).
                    extra_http_headers={
                        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
                    },
                )
                # Drop the navigator.webdriver fingerprint flag.
                ctx.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                )
                page = ctx.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_sec * 1000)
                # banki.ru's JS-challenge fires setTimeout(1000) → redirect.
                # Wait long enough for both the redirect and any follow-up
                # JS-rendered content. networkidle is the safest signal.
                try:
                    page.wait_for_load_state("networkidle", timeout=15000)
                except Exception:
                    pass
                status = resp.status if resp else 0
                html = page.content()
                # If we still see the JS-stub markers, the challenge failed
                # even with Playwright — return what we have so the WAF
                # classifier records it honestly.
                return status, html
            finally:
                browser.close()
    except Exception as e:  # defensive
        print(f"[banki_ru_playwright] playwright error: {type(e).__name__}: {e}", file=sys.stderr)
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
    """Insert with idempotent skip on the existing UNIQUE INDEX
    idx_products_natural_key (bank_name, category, product_name, segment).
    Collisions with existing manual / sravni.ru / bank-direct rows are
    NOT overwritten — they are skipped and counted as skipped_collision."""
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
                        SOURCE_BANKI_PLAYWRIGHT,
                        row["external_url"],
                        row["category_ru"],
                    ),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                skipped_collision += 1
            except sqlite3.Error as e:
                print(f"[banki_ru_playwright] insert error: {e}", file=sys.stderr)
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
    """Run the banki.ru aggregator ingestion cycle.

    mode:
      'waf-probe' (default) — fetch + classify each page; no DB writes.
      'dry-run'             — fetch + classify + parse + report; no DB writes.
      'live'                — fetch + classify + parse + INSERT (requires
                              Playwright + Chromium binary installed).
    """
    if mode not in ("waf-probe", "dry-run", "live"):
        raise ValueError(f"unknown mode: {mode!r}")

    if mode == "live" and sync_playwright is None:
        # Live mode requires real browser rendering; refuse rather than
        # silently degrade to plain requests (which would always be WAF).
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
    for category_key, url, category_ru in BANKI_RU_URLS:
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
        category_ru = dict((k, r) for k, _, r in BANKI_RU_URLS)[waf_entry["category"]]

        if waf_entry["waf_blocked"]:
            totals["waf_blocked_pages"] += 1
            reports.append(PageReport(
                category=waf_entry["category"],
                category_ru=category_ru,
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
        # Use Playwright if available (preferred for JS-rendered content
        # and to clear the setTimeout(1000) JS-challenge redirect).
        if sync_playwright is not None:
            code, html = _fetch_with_playwright(waf_entry["url"])
            fetch_method = "playwright"
            if code == 0:
                # Playwright failed (e.g. chromium binary not installed);
                # fall back to plain requests for the parse step.
                code, html = _fetch_with_requests(waf_entry["url"])
                fetch_method = "requests"
        else:
            code, html = _fetch_with_requests(waf_entry["url"])
            fetch_method = "requests"

        # Re-check WAF after the (potentially Playwright-rendered) fetch —
        # banki.ru may serve the JS-stub even to a real browser, in which
        # case the challenge failed and we record it honestly.
        waf, reason = _is_waf_html(html) if html else (True, "empty_after_fetch")
        if waf:
            totals["waf_blocked_pages"] += 1
            reports.append(PageReport(
                category=waf_entry["category"],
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
                "category": waf_entry["category"],
                "http_code": code,
                "fetch_method": fetch_method,
                "waf_reason": reason,
            })
            continue

        cards = _extract_product_cards(html, waf_entry["category"], category_ru)
        totals["products_found"] += len(cards)

        if mode == "live":
            rows = [
                {
                    "bank_name": c["bank_name"],
                    "category": c["category"],
                    "product_name": c["product_name"],
                    "rate": c["rate"],
                    "conditions": c["conditions"],
                    "segment": segment,
                    "external_url": waf_entry["url"],
                    "category_ru": c["category_ru"],
                }
                for c in cards
            ]
            insert_result = _insert_products(rows)
            totals["products_inserted"] += insert_result.inserted
            totals["skipped_collision"] += insert_result.skipped_collision
            reports.append(PageReport(
                category=waf_entry["category"],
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
                "category": waf_entry["category"],
                "http_code": code,
                "fetch_method": fetch_method,
                "products_found": len(cards),
                "products_inserted": insert_result.inserted,
                "skipped_collision": insert_result.skipped_collision,
            })
        else:
            # dry-run
            reports.append(PageReport(
                category=waf_entry["category"],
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
        prog="python -m app.services.banki_ru_playwright",
        description="Marketing Radar — Sprint 37 Phase 2: banki.ru aggregator "
                    "via Playwright, fail-closed on custom JS-stub, preserves "
                    "manual / sravni.ru / bank-direct rows.",
    )
    p.add_argument("--mode", choices=("waf-probe", "dry-run", "live"),
                   default="waf-probe",
                   help="waf-probe = signature-only (default); "
                        "dry-run = parse too, no DB; "
                        "live = INSERT, requires Playwright + Chromium binary.")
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
        print(f"=== banki_ru_playwright mode={result['mode']} ===")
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