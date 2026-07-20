"""Sprint 2.8 — Aggregator parser for forward-only cross-validation.

Reads sravni.ru category pages, extracts the embedded __NEXT_DATA__ JSON,
normalizes each product to a flat record, and tags it with a sravni.ru
bank name that maps onto the canonical bank name in the project.

banki.ru is documented as a known anti-bot block in source_registry.json
and is NOT ingested here.

Forward-only contract:
  * No historical archive is consulted; we only see the current top-20
    products per category per crawl.
  * Diff engine (aggregator_monitor.py) compares today's snapshot to
    yesterday's snapshot and emits product_changes rows with
    source='sravni.ru' (or 'aggregator').
  * The event_detector (Sprint 2.5b) reads product_changes by
    change_type only, so aggregator-sourced rate_hike / rate_cut /
    new_product_launched / etc. events flow through the same pipeline
    as bank-direct events.
"""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.request
import urllib.error
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import BASE_DIR

DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "marketing_radar.db"
SOURCE_REGISTRY_PATH = DATA_DIR / "source_registry.json"


# ============================================================ Bank name normalization

CANONICAL_BANK_ALIASES = {
    "СберБанк": ["сбер", "sberbank"],
    "Альфа-Банк": ["альфа", "alfa", "alpha"],
    "ВТБ": ["втб", "vtb"],
    "Т-Банк": ["т-банк", "t-bank", "тинькофф", "tinkoff"],
}


def canonicalize_bank(raw_name: str) -> str | None:
    """Map a sravni.ru bank name (e.g. 'Сбербанк России') onto a canonical
    name in our project ('СберБанк'). Returns None if no alias matches.
    """
    if not raw_name:
        return None
    low = raw_name.lower()
    for canonical, aliases in CANONICAL_BANK_ALIASES.items():
        for alias in aliases:
            if alias in low:
                return canonical
    return None


# ============================================================ sravni.ru URL map

SRAVNI_CATEGORY_URLS = {
    "deposits": "https://www.sravni.ru/vklady/",
    "credits": "https://www.sravni.ru/kredity/",
    "cards": "https://www.sravni.ru/karty/",
    "mortgage": "https://www.sravni.ru/ipoteka/",
}

SRAVNI_CATEGORY_TO_PRODUCTS_CATEGORY = {
    "deposits": "deposits",
    "credits": "credits",
    "cards": "cards",
    "mortgage": "mortgage",
}


# ============================================================ Data classes

@dataclass
class RawProduct:
    """One product as observed from sravni.ru. We do NOT yet know whether
    it's new, changed, or unchanged — that's the diff engine's job."""
    bank: str  # canonical
    sravni_bank_name: str  # raw, for trace
    category: str  # canonical
    product_name: str
    rate: float | None
    min_amount: float | None
    max_amount: float | None
    period_from: int | None  # days
    period_to: int | None
    ext_id: str  # sravni searchResultId
    source_url: str

    def natural_key(self) -> str:
        return f"{self.bank}|{self.category}|{self.product_name}"


# ============================================================ HTTP / Next.js helpers

_NEXT_DATA_RE = re.compile(
    r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.+?)</script>', re.DOTALL
)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def fetch_html(url: str, timeout_sec: int = 30) -> tuple[int, str]:
    """Return (http_code, html_text). On network error, returns (0, '')."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ru-RU,ru;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as e:
        print(f"[aggregator_parser] network error for {url}: {e}", file=__import__("sys").stderr)
        return 0, ""
    except Exception as e:  # pragma: no cover — defensive
        print(f"[aggregator_parser] unexpected error for {url}: {type(e).__name__}: {e}", file=__import__("sys").stderr)
        return 0, ""


def extract_next_data(html: str) -> dict | None:
    """Pull the __NEXT_DATA__ JSON dict out of the HTML. Returns None on no match."""
    if not html:
        return None
    m = _NEXT_DATA_RE.search(html)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError as e:
        print(f"[aggregator_parser] __NEXT_DATA__ parse failed: {e}", file=__import__("sys").stderr)
        return None


def _queries(next_data: dict) -> dict:
    """Locate the api.queries dict — sravni.ru's Next.js tree has the
    `api.queries` at `props.initialReduxState.api.queries` (NOT under
    `pageProps`). Probe at startup confirms the path.
    """
    props = next_data.get("props") or {}
    state = props.get("initialReduxState") or {}
    api = state.get("api") or {}
    return api.get("queries") or {}


def _first_query_data(next_data: dict, query_kind: str) -> list[dict]:
    """Find the api.queries entry whose key starts with `query_kind(` and
    return the inner .data.data list (sravni's pattern for a list of
    product offers).

    Returns [] if not found.
    """
    queries = _queries(next_data)
    for key, value in queries.items():
        if not key.startswith(f"{query_kind}("):
            continue
        data = value.get("data") if isinstance(value, dict) else None
        if not isinstance(data, dict):
            continue
        items = data.get("data")
        if isinstance(items, list):
            return items
    return []


def _coerce_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _coerce_int(v: Any) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _extract_rate(product: dict) -> float | None:
    """Sravni stores the rate inside `product.details[]` as a
    `{type: 'rate', displayValue: '13,5 %'}` entry. Sometimes there
    are two (rateFrom, rateTo) — we take the first numeric one.
    """
    details = product.get("details") or []
    for d in details:
        if not isinstance(d, dict):
            continue
        if d.get("type") == "rate" or d.get("label") == "Ставка":
            v = d.get("displayValue") or d.get("value")
            if isinstance(v, str):
                # Parse '13,5 %' or '13.5' or 'до 14%'
                m = re.search(r"(\d+[.,]?\d*)", v.replace(" ", ""))
                if m:
                    return _coerce_float(m.group(1).replace(",", "."))
            else:
                r = _coerce_float(v)
                if r is not None and r > 0:
                    return r
    # Top-level fallback (legacy shape)
    for key in ("rateFrom", "rate"):
        v = product.get(key)
        r = _coerce_float(v)
        if r is not None and r > 0:
            return r
    return None


def _extract_amount_range(product: dict) -> tuple[float | None, float | None]:
    """Sravni has amountFrom / amountTo either as scalars or as
    `{amount, currency}` dicts. Normalize both shapes."""
    lo = product.get("amountFrom") or product.get("minAmount")
    hi = product.get("amountTo") or product.get("maxAmount")
    if isinstance(lo, dict):
        lo = lo.get("amount")
    if isinstance(hi, dict):
        hi = hi.get("amount")
    return _coerce_float(lo), _coerce_float(hi)


def _extract_period(product: dict) -> tuple[int | None, int | None]:
    """Period is stored as `product.seedPeriodDays` (sravni v2 schema)."""
    p = product.get("product") or {}
    if "seedPeriodDays" in p:
        days = _coerce_int(p["seedPeriodDays"])
        return days, days
    # Legacy fallback
    lo = product.get("periodFrom")
    hi = product.get("periodTo")
    if isinstance(lo, dict):
        lo = lo.get("value") or lo.get("amount")
    if isinstance(hi, dict):
        hi = hi.get("value") or hi.get("amount")
    return _coerce_int(lo), _coerce_int(hi)


def _extract_product_name(product: dict, bank_detail: dict) -> str:
    """Sravni nests the product under product.{...} sometimes. Look in
    several places and fall back to bank name + category if missing.
    """
    p = product.get("product") or {}
    for key in ("productName", "name", "title"):
        v = p.get(key) or product.get(key)
        if v and isinstance(v, str) and v.strip():
            return v.strip()
    # Fallback: synthesize a name from bank + category
    bn = bank_detail.get("bankName") or bank_detail.get("bankFullName") or "?"
    return f"{bn} — продукт {product.get('searchResultId', '?')}"


# ============================================================ Public API

def parse_sravni_category(category: str, html: str) -> list[RawProduct]:
    """Parse a saved sravni.ru category page into a list of RawProduct."""
    if category not in SRAVNI_CATEGORY_URLS:
        raise ValueError(f"unknown category: {category!r}")
    next_data = extract_next_data(html)
    if next_data is None:
        return []
    raw_items = _first_query_data(next_data, category)
    products: list[RawProduct] = []
    seen_ids: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        bank_detail = item.get("bankDetail") or {}
        sravni_bank_name = bank_detail.get("bankName") or bank_detail.get("bankFullName") or ""
        canonical = canonicalize_bank(sravni_bank_name)
        if canonical is None:
            # Skip banks we don't track in our 4-bank scope
            continue
        ext_id = str(item.get("searchResultId") or bank_detail.get("bankId") or "")
        if not ext_id or ext_id in seen_ids:
            continue
        seen_ids.add(ext_id)
        # The "product" sub-dict is where name, period, details live in sravni v2
        p_sub = item.get("product") or {}
        rate = _extract_rate(p_sub)
        min_amt, max_amt = _extract_amount_range(item)
        p_from, p_to = _extract_period(item)
        product_name = _extract_product_name(item, bank_detail)
        # If rate still None after details-scan, try the top-level item
        if rate is None:
            rate = _coerce_float(p_sub.get("rate") or p_sub.get("rateFrom") or p_sub.get("minRate"))
        products.append(RawProduct(
            bank=canonical,
            sravni_bank_name=sravni_bank_name,
            category=SRAVNI_CATEGORY_TO_PRODUCTS_CATEGORY[category],
            product_name=product_name,
            rate=rate,
            min_amount=min_amt,
            max_amount=max_amt,
            period_from=p_from,
            period_to=p_to,
            ext_id=ext_id,
            source_url=SRAVNI_CATEGORY_URLS[category],
        ))
    return products


def fetch_and_parse_category(category: str) -> tuple[int, list[RawProduct]]:
    """Fetch a live sravni.ru category page and parse it. Returns
    (http_code, products). http_code=0 means a network error.
    """
    if category not in SRAVNI_CATEGORY_URLS:
        raise ValueError(f"unknown category: {category!r}")
    code, html = fetch_html(SRAVNI_CATEGORY_URLS[category])
    if code != 200 or not html:
        return code, []
    return code, parse_sravni_category(category, html)


def fetch_all_active_banks() -> dict[str, list[RawProduct]]:
    """Convenience: fetch + parse all 4 categories, return products grouped
    by canonical bank name. Network-failed categories contribute [].
    """
    by_bank: dict[str, list[RawProduct]] = {b: [] for b in CANONICAL_BANK_ALIASES}
    for category in SRAVNI_CATEGORY_URLS:
        code, products = fetch_and_parse_category(category)
        if code != 200:
            print(f"[aggregator_parser] WARN: category={category} http={code} — skipped")
            continue
        for p in products:
            by_bank.setdefault(p.bank, []).append(p)
    return by_bank


# ============================================================ CLI

def _build_parser():
    import argparse
    p = argparse.ArgumentParser(
        prog="python -m app.services.aggregator_parser",
        description="Marketing Radar — aggregator cross-validation parser (Sprint 2.8)",
    )
    p.add_argument("category", nargs="?", default=None,
                   help="deposits|credits|cards|mortgage (default: all)")
    p.add_argument("--dry-run", action="store_true",
                   help="Fetch + parse only; do not write to DB")
    p.add_argument("--json", action="store_true",
                   help="Print JSON output")
    return p


def main(argv=None) -> int:
    import argparse
    args = _build_parser().parse_args(argv)
    if args.category:
        categories = [args.category]
    else:
        categories = list(SRAVNI_CATEGORY_URLS.keys())
    out: dict[str, Any] = {"categories": {}}
    for cat in categories:
        code, products = fetch_and_parse_category(cat)
        out["categories"][cat] = {
            "http_code": code,
            "products_count": len(products),
            "products": [asdict(p) for p in products],
        }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for cat, info in out["categories"].items():
            print(f"{cat}: http={info['http_code']} products={info['products_count']}")
            for p in info["products"]:
                print(f"  - {p['bank']} | {p['category']} | {p['product_name'][:60]} | rate={p['rate']} | ext_id={p['ext_id']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
