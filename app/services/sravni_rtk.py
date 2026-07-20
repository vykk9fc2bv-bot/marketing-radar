"""Sprint 35 D2/D3 — sravni.ru credits + mortgage via headless browser.

Sprint 2.8's `aggregator_parser.py` confirms that the deposits category is
hydrated server-side in `__NEXT_DATA__.initialReduxState.api.queries`, but
the credits and mortgage pages ship with `data=None` in SSR — the products
list is fetched client-side after hydration via an RTK Query call whose
endpoint is `getCreditsSearchResults({...})` or `getMortgageSearchResults({...})`.

This module renders those pages in headless Chromium, waits for the RTK
Query endpoint to land, and extracts the products from the post-hydration
`window.__NEXT_DATA__.props.initialReduxState.api.queries` (or the network
response cache that Next.js rehydrates into the DOM).

Same fail-closed contract as `sber_retail_playwright`:
  * Playwright unavailable → module refuses `--mode live`, only `--mode probe`
    works (signature check + plain requests HTML).
  * Hydration timeout / WAF / no RTK data → empty result, log to ingest log.
  * Manual and existing parsed rows are NEVER deleted.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import (
    BASE_DIR,
    DATABASE_PATH,
    SOURCE_SRAVNI_RTK,
)
from app.services.aggregator_parser import (
    CANONICAL_BANK_ALIASES,
    canonicalize_bank,
    _extract_rate,
    _extract_amount_range,
    _extract_period,
    _extract_product_name,
)


def _queries(next_data: dict) -> dict:
    """Sravni v2 ships two layouts depending on the page:
    - deposits: ``props.initialReduxState.api.queries``
    - credits / mortgage: ``props.pageProps.initialReduxState.api.queries``

    Probe both paths and return the first non-empty ``queries`` dict.
    Falls back to ``{}`` when neither path yields data. Local override of
    ``aggregator_parser._queries`` so the credits/mortgage tests with
    ``pageProps`` fixtures still resolve query keys, while the deposits
    parser (which only ever looks at the bare ``initialReduxState`` path)
    is untouched.
    """
    if not isinstance(next_data, dict):
        return {}
    props = next_data.get("props") or {}
    # Path A: props.initialReduxState.api.queries (deposits layout)
    state = props.get("initialReduxState") or {}
    api = state.get("api") or {}
    queries_a = api.get("queries") or {}
    if queries_a:
        return queries_a
    # Path B: props.pageProps.initialReduxState.api.queries (credits/mortgage)
    page_props = props.get("pageProps") or {}
    state_b = page_props.get("initialReduxState") or {}
    api_b = state_b.get("api") or {}
    return api_b.get("queries") or {}

try:
    from playwright.sync_api import sync_playwright
    _PLAYWRIGHT_IMPORT_ERROR: str | None = None
except Exception as _exc:  # pragma: no cover — environment-dependent
    sync_playwright = None  # type: ignore[assignment]
    _PLAYWRIGHT_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

DATA_DIR = BASE_DIR / "data"
RTK_INGEST_LOG_PATH = DATA_DIR / "sravni_rtk_ingest_log.jsonl"

SRAVNI_RTK_URLS = {
    "credits": "https://www.sravni.ru/kredity/",
    "mortgage": "https://www.sravni.ru/ipoteka/",
}

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


# ============================================================ WAF detection (reused)

def _is_waf_html(html: str) -> tuple[bool, str]:
    """Same signature-based WAF detection used by sber_retail_playwright."""
    if not html:
        return True, "empty_body"
    body_lower = html.lower()
    for marker in (
        "servicepipe", "cf-challenge", "checking your browser",
        "please enable javascript", "browser check",
    ):
        if marker in body_lower:
            return True, f"marker:{marker}"
    if len(html) < 2000 and not re.search(r"[\u0400-\u04FF]", html):
        return True, f"tiny_body_no_cyrillic:{len(html)}b"
    return False, "html_signature_ok"


# ============================================================ RTK Query discovery

def _extract_rtk_queries(next_data: dict, query_kind: str) -> list[dict]:
    """Locate RTK Query entries whose key references `query_kind(`.

    Sravni v2 stores queries at props.pageProps.initialReduxState.api.queries
    OR props.initialReduxState.api.queries — probe both paths so we don't
    silently miss when the page is served via one path or the other.

    Keys look like `getCreditsSearchResults({...})`, `getMortgageSearchResults({...})`,
    `getBestMortgageOffers({...})` — we match by SUBSTRING (`query_kind` is in key)
    rather than startswith, because the kind is part of the function name not
    a prefix.

    Matching is CASE-INSENSITIVE on the function name (sravni mixes case
    across deployments) and tolerant of intervening words — e.g.
    ``query_kind="credits"`` matches both ``getCreditsSearchResults(...)``
    and ``getRelatedCreditsList(...)``. The check runs against the
    function name portion (text before the opening paren), not the
    argument string.
    """
    queries = _queries(next_data)
    candidates: list[dict] = []
    seen_keys: set[tuple[str, str]] = set()
    qk = query_kind.lower()
    for key, value in queries.items():
        if not isinstance(key, str):
            continue
        paren_idx = key.find("(")
        func_name = key[:paren_idx] if paren_idx >= 0 else key
        if qk not in func_name.lower():
            continue
        data = value.get("data") if isinstance(value, dict) else None
        if not isinstance(data, dict):
            continue
        items = data.get("data")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    sig = (key, str(item.get("searchResultId") or item.get("id") or ""))
                    if sig not in seen_keys:
                        seen_keys.add(sig)
                        candidates.append(item)
        # If direct data list is empty, try 'searchResultIds' (newer sravni shape)
        # — RTK stores under data.searchResultIds.data or similar for some endpoints.
        if not items:
            for sub_key in ("searchResultIds", "products", "bestOffers"):
                sub = data.get(sub_key)
                if isinstance(sub, dict):
                    inner = sub.get("data")
                    if isinstance(inner, list):
                        for item in inner:
                            if isinstance(item, dict):
                                sig = (key, str(item.get("searchResultId") or item.get("id") or ""))
                                if sig not in seen_keys:
                                    seen_keys.add(sig)
                                    candidates.append(item)
                    elif isinstance(inner, list):
                        for sid in inner:
                            candidates.append({"searchResultId": sid})
                elif isinstance(sub, list):
                    for item in sub:
                        if isinstance(item, dict):
                            sig = (key, str(item.get("searchResultId") or item.get("id") or ""))
                            if sig not in seen_keys:
                                seen_keys.add(sig)
                                candidates.append(item)
    return candidates


def _extract_best_offers(next_data: dict) -> list[dict]:
    """The mortgage page serves `seoTopOffers` and `bestOffers` aggregations.

    Search for keys containing any 'offer'-flavored token (bestOffers,
    seoTopOffers, topOffers, mortgageOffers, creditOffers, etc.) and
    merge them into one product list. Matching is case-insensitive
    against the function name (text before the opening paren), so
    `getBestMortgageOffers(...)` matches even though the canonical
    ``bestOffers`` substring is split by `Mortgage`.

    Each item usually has the same shape as the credits/dataset entry
    (bankDetail, product, searchResultId).
    """
    queries = _queries(next_data)
    aggregated: list[dict] = []
    seen_ids: set[str] = set()
    # Matches any function name containing an 'offer' marker, regardless
    # of intervening words. Case-insensitive.
    _OFFER_KEY_RE = re.compile(
        r"(bestoffers?|topoffers?|seotopoffers?|mortgageoffers?|creditoffers?|offeraggregations?)",
        re.IGNORECASE,
    )
    for key, value in queries.items():
        if not isinstance(value, dict):
            continue
        if not isinstance(key, str):
            continue
        paren_idx = key.find("(")
        func_name = key[:paren_idx] if paren_idx >= 0 else key
        if not _OFFER_KEY_RE.search(func_name):
            continue
        data = value.get("data")
        if not isinstance(data, dict):
            continue
        for sub_key in ("data", "bestOffers", "products", "searchResultIds"):
            sub = data.get(sub_key)
            if isinstance(sub, dict):
                items = sub.get("data") or sub.get("ids")
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict):
                            ext_id = str(it.get("searchResultId") or it.get("id") or "")
                            if ext_id and ext_id in seen_ids:
                                continue
                            if ext_id:
                                seen_ids.add(ext_id)
                            aggregated.append(it)
            elif isinstance(sub, list):
                for it in sub:
                    if isinstance(it, dict):
                        ext_id = str(it.get("searchResultId") or it.get("id") or "")
                        if ext_id and ext_id in seen_ids:
                            continue
                        if ext_id:
                            seen_ids.add(ext_id)
                        aggregated.append(it)
    return aggregated


# ============================================================ Product shaping

@dataclass
class RTKProduct:
    bank: str
    sravni_bank_name: str
    category: str
    product_name: str
    rate: float | None
    min_amount: float | None
    max_amount: float | None
    period_from: int | None
    period_to: int | None
    ext_id: str
    source_url: str
    query_origin: str  # 'rtk_dataset' | 'best_offers' | 'html_ssr'


def shape_product(item: dict, bank_detail: dict, category: str, source_url: str,
                  query_origin: str) -> RTKProduct | None:
    sravni_bank_name = bank_detail.get("bankName") or bank_detail.get("bankFullName") or ""
    canonical = canonicalize_bank(sravni_bank_name)
    if canonical is None:
        return None
    ext_id = str(item.get("searchResultId") or item.get("productId") or item.get("id") or "")
    if not ext_id:
        return None
    p_sub = item.get("product") or item
    rate = _extract_rate(p_sub)
    if rate is None:
        rate = _extract_rate(item)
    min_amt, max_amt = _extract_amount_range(item)
    p_from, p_to = _extract_period(item)
    product_name = _extract_product_name(item, bank_detail)
    return RTKProduct(
        bank=canonical,
        sravni_bank_name=sravni_bank_name,
        category=category,
        product_name=product_name,
        rate=rate,
        min_amount=min_amt,
        max_amount=max_amt,
        period_from=p_from,
        period_to=p_to,
        ext_id=ext_id,
        source_url=source_url,
        query_origin=query_origin,
    )


# ============================================================ Hydration via Playwright

HYDRATION_TIMEOUT_SEC = 12  # enough for slow RTK Query + rehydrate


def _fetch_with_playwright_hydration(url: str, query_kind: str) -> tuple[int, str, str]:
    """Render the page in headless Chromium, wait for RTK Query hydration,
    return (http_code, post_hydration_html, diagnostics).

    diagnostics is a short string describing what happened. Empty on success.
    """
    if sync_playwright is None:
        return 0, "", "playwright_module_unavailable"
    try:
        with sync_playwright() as pw:
            try:
                browser = pw.chromium.launch(headless=True)
            except Exception as launch_exc:  # pragma: no cover
                return 0, "", f"chromium_launch_failed:{launch_exc}"
            try:
                ctx = browser.new_context(
                    user_agent=USER_AGENT,
                    locale="ru-RU",
                    viewport={"width": 1280, "height": 800},
                )
                page = ctx.new_page()
                try:
                    resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    status = resp.status if resp else 0
                except Exception as nav_exc:
                    return 0, "", f"goto_failed:{nav_exc}"

                # Probe hydration: poll __NEXT_DATA__ for a non-empty api.queries
                # matching our query_kind for up to HYDRATION_TIMEOUT_SEC.
                deadline = time.time() + HYDRATION_TIMEOUT_SEC
                hydrated_html = page.content()
                while time.time() < deadline:
                    hydrated_html = page.content()
                    next_data_json = page.evaluate(
                        "() => { const el = document.getElementById('__NEXT_DATA__'); return el ? el.textContent : null; }"
                    )
                    if next_data_json:
                        try:
                            nd = json.loads(next_data_json)
                            queries = _queries(nd)
                            if any(query_kind in k for k in queries):
                                return status, hydrated_html, "hydrated_via_query_key"
                            if "bestOffers" in str(queries) or "topOffers" in str(queries):
                                return status, hydrated_html, "hydrated_via_offers_key"
                        except (ValueError, TypeError):
                            pass
                    time.sleep(0.5)

                return status, hydrated_html, "hydration_timeout"
            finally:
                browser.close()
    except Exception as e:  # defensive
        return 0, "", f"playwright_error:{type(e).__name__}:{e}"


def _fetch_with_requests(url: str, timeout_sec: int = 30) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ru-RU,ru;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
        return 0, ""
    except Exception:
        return 0, ""


def _parse_html_to_products(html: str, category: str, source_url: str) -> tuple[list[RTKProduct], dict]:
    """Best-effort parser over post-hydration HTML. Returns
    (products, metadata) where metadata carries which query origins fired."""
    metadata: dict[str, Any] = {
        "query_origins_found": [],
        "best_offers_count": 0,
        "raw_query_count": 0,
    }
    if not html:
        return [], metadata
    next_data_re = re.compile(
        r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.+?)</script>', re.DOTALL
    )
    m = next_data_re.search(html)
    if not m:
        return [], metadata
    try:
        next_data = json.loads(m.group(1))
    except json.JSONDecodeError:
        return [], metadata

    products: list[RTKProduct] = []
    seen_ext_ids: set[str] = set()

    query_kind = "credits" if category == "credits" else "mortgage"
    raw_items = _extract_rtk_queries(next_data, query_kind)
    metadata["raw_query_count"] = len(raw_items)
    if raw_items:
        metadata["query_origins_found"].append("rtk_dataset")
    for item in raw_items:
        bank_detail = item.get("bankDetail") or {}
        prod = shape_product(item, bank_detail, category, source_url, "rtk_dataset")
        if prod and prod.ext_id not in seen_ext_ids:
            seen_ext_ids.add(prod.ext_id)
            products.append(prod)

    # Mortgage has an additional bestOffers aggregation.
    if category == "mortgage":
        best_items = _extract_best_offers(next_data)
        metadata["best_offers_count"] = len(best_items)
        if best_items:
            metadata["query_origins_found"].append("best_offers")
        for item in best_items:
            bank_detail = item.get("bankDetail") or item.get("bank") or {}
            prod = shape_product(item, bank_detail, category, source_url, "best_offers")
            if prod and prod.ext_id not in seen_ext_ids:
                seen_ext_ids.add(prod.ext_id)
                products.append(prod)

    return products, metadata


# ============================================================ Database writes

@dataclass
class RTKInsertResult:
    attempted: int
    inserted: int
    skipped_collision: int
    skipped_error: int


def _insert_products(rows: list[RTKProduct]) -> RTKInsertResult:
    if not rows:
        return RTKInsertResult(0, 0, 0, 0)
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
                        row.bank,
                        row.category,
                        row.product_name,
                        row.rate,
                        None,
                        "retail",
                        SOURCE_SRAVNI_RTK,
                        row.source_url,
                        None,
                    ),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                skipped_collision += 1
            except sqlite3.Error as e:
                print(f"[sravni_rtk] insert error: {e}", file=sys.stderr)
                skipped_error += 1
        conn.commit()
    finally:
        conn.close()
    return RTKInsertResult(
        attempted=len(rows),
        inserted=inserted,
        skipped_collision=skipped_collision,
        skipped_error=skipped_error,
    )


def _append_audit_log(entry: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with RTK_INGEST_LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ============================================================ Orchestration

@dataclass
class CategoryReport:
    category: str
    url: str
    http_code: int
    waf_blocked: bool
    waf_reason: str
    fetch_method: str
    hydration_diagnostic: str
    raw_query_count: int
    best_offers_count: int
    products_found: int
    products_inserted: int
    skipped_collision: int
    query_origins: list[str]
    error: str | None = None


def run(mode: str = "probe", categories: list[str] | None = None) -> dict:
    """Run the sravni.ru RTK Query ingestion cycle.

    mode:
      'probe' (default) — signature-only, no Playwright required.
      'dry-run'         — fetch + parse only; no DB writes; needs Playwright.
      'live'            — fetch + parse + INSERT; needs Playwright.
    """
    if mode not in ("probe", "dry-run", "live"):
        raise ValueError(f"unknown mode: {mode!r}")
    if mode in ("dry-run", "live") and sync_playwright is None:
        return {
            "mode": mode,
            "playwright_available": False,
            "playwright_error": _PLAYWRIGHT_IMPORT_ERROR,
            "categories": [],
            "totals": {
                "waf_blocked": 0, "reachable": 0,
                "products_found": 0, "products_inserted": 0,
                "skipped_collision": 0,
            },
            "decision": "aborted_playwright_unavailable",
        }

    cats = categories or list(SRAVNI_RTK_URLS.keys())
    reports: list[CategoryReport] = []
    totals = {
        "waf_blocked": 0, "reachable": 0,
        "products_found": 0, "products_inserted": 0,
        "skipped_collision": 0,
    }

    for category in cats:
        if category not in SRAVNI_RTK_URLS:
            continue
        url = SRAVNI_RTK_URLS[category]

        # Phase 1: WAF signature probe (plain requests).
        code, html = _fetch_with_requests(url)
        waf, reason = _is_waf_html(html)
        _append_audit_log({
            "ts": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "phase": "waf_probe",
            "category": category,
            "url": url,
            "http_code": code,
            "waf_blocked": waf,
            "waf_reason": reason,
        })

        if waf:
            totals["waf_blocked"] += 1
            reports.append(CategoryReport(
                category=category, url=url,
                http_code=code, waf_blocked=True, waf_reason=reason,
                fetch_method="requests",
                hydration_diagnostic="skipped_waf",
                raw_query_count=0, best_offers_count=0,
                products_found=0, products_inserted=0,
                skipped_collision=0, query_origins=[],
                error="waf_blocked",
            ))
            continue

        if mode == "probe":
            totals["reachable"] += 1
            reports.append(CategoryReport(
                category=category, url=url,
                http_code=code, waf_blocked=False, waf_reason=reason,
                fetch_method="requests",
                hydration_diagnostic="probe_only",
                raw_query_count=0, best_offers_count=0,
                products_found=0, products_inserted=0,
                skipped_collision=0, query_origins=[],
                error=None,
            ))
            continue

        # Phase 2: hydrate via Playwright.
        h_code, h_html, diag = _fetch_with_playwright_hydration(url, category)
        fetch_method = "playwright"
        # Some queries are stored at the page level even without full hydration
        # — try parsing whatever HTML we got.
        products, metadata = _parse_html_to_products(h_html, category, url)
        totals["products_found"] += len(products)
        totals["reachable"] += 1

        insert_result = None
        if mode == "live":
            insert_result = _insert_products(products)
            totals["products_inserted"] += insert_result.inserted
            totals["skipped_collision"] += insert_result.skipped_collision

        _append_audit_log({
            "ts": datetime.utcnow().isoformat(timespec="seconds") + "Z",
            "phase": "render",
            "category": category,
            "url": url,
            "http_code": h_code,
            "fetch_method": fetch_method,
            "hydration_diagnostic": diag,
            "raw_query_count": metadata["raw_query_count"],
            "best_offers_count": metadata["best_offers_count"],
            "query_origins": metadata["query_origins_found"],
            "products_found": len(products),
            "products_inserted": insert_result.inserted if insert_result else 0,
            "skipped_collision": insert_result.skipped_collision if insert_result else 0,
        })

        reports.append(CategoryReport(
            category=category, url=url,
            http_code=h_code, waf_blocked=False, waf_reason="",
            fetch_method=fetch_method,
            hydration_diagnostic=diag,
            raw_query_count=metadata["raw_query_count"],
            best_offers_count=metadata["best_offers_count"],
            products_found=len(products),
            products_inserted=insert_result.inserted if insert_result else 0,
            skipped_collision=insert_result.skipped_collision if insert_result else 0,
            query_origins=metadata["query_origins_found"],
            error=None if products or diag == "hydrated_via_query_key" else "no_rtk_data",
        ))

    return {
        "mode": mode,
        "playwright_available": sync_playwright is not None,
        "playwright_error": _PLAYWRIGHT_IMPORT_ERROR,
        "categories": [asdict(r) for r in reports],
        "totals": totals,
        "decision": (
            "all_waf_blocked_fail_closed" if totals["reachable"] == 0
            else f"parsed_{totals['products_found']}_inserted_{totals['products_inserted']}"
        ),
    }


# ============================================================ CLI

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.services.sravni_rtk",
        description="Marketing Radar — Sprint 35 D2/D3: sravni.ru credits/mortgage via Playwright.",
    )
    p.add_argument("--mode", choices=("probe", "dry-run", "live"), default="probe")
    p.add_argument("--categories", default=",".join(SRAVNI_RTK_URLS.keys()),
                   help="Comma-separated category names (credits,mortgage)")
    p.add_argument("--json", action="store_true")
    return p


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    cats = [c.strip() for c in args.categories.split(",") if c.strip()]
    result = run(mode=args.mode, categories=cats)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"=== sravni_rtk mode={result['mode']} ===")
        print(f"playwright available: {result['playwright_available']}")
        t = result["totals"]
        print(f"reachable: {t['reachable']} / waf-blocked: {t['waf_blocked']}")
        print(f"products_found: {t['products_found']} / inserted: {t['products_inserted']}")
        for cat in result["categories"]:
            tag = "🛡 WAF" if cat["waf_blocked"] else ("✅" if cat["products_found"] else "⚠ empty")
            print(f"  {tag} {cat['category']:<9} http={cat['http_code']:<3} "
                  f"queries={cat['raw_query_count']:<3} "
                  f"best_offers={cat['best_offers_count']:<3} "
                  f"products={cat['products_found']:<3} via={cat['fetch_method']}")
            if cat["hydration_diagnostic"]:
                print(f"      diagnostic: {cat['hydration_diagnostic']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())