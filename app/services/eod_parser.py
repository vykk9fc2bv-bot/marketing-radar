"""Marketing Radar — EOD (Енисейский объединённый банк) HTML probe.

Pure-funcs Bitrix CMS HTML probe for https://www.united.ru/. NO Playwright.
Idempotent and offline-testable: every parsing function takes HTML/URL inputs;
the only I/O caller is ``probe_url()`` (urllib) and ``seed_products()`` (sqlite).

URL STATE (verified 2026-07-19):

LIVE_URLS (3, HTTP 200, content ≥ 1KB):
- main       → /             (271 KB)
- deposits   → /personal/deposits/    (213 KB, redirects to /deposits/)
- acquiring  → /business/acquiring/   (97 KB, redirects to /business/qr-code/)

DEAD_URLS (3, HTTP 404 after Bitrix URL-normalize redirect):
- /personal/cards/salary/    → /cards/salary/  → 404
- /personal/loans/cash/      → /loans/cash/    → 404
- /personal/mortgage/        → /mortgage/      → 404

DEAD_URLS are documented in config with reason
``url_404_disabled_pending_owner_url`` and are NOT probed.

Each ``ProbeResult`` carries the live HTML and a status flag:
- ``"ok"``             HTTP 200 + HTML ≥ 1 KB
- ``"no_data"``        HTTP 200 + HTML < 1 KB (likely anti-bot stub)
- ``"probe_failed"``   network error / non-200 HTTP

``parse_products()`` converts a ProbeResult into 0+ ProductDict rows
following the products-table contract:
``bank_name, category, product_name, rate, conditions, segment,
source='parsed', external_url, parsed_at``.

``seed_products()`` INSERTs (bank_name, product_name, external_url)
uniquely via SELECT-then-INSERT, so re-runs are idempotent.
"""
from __future__ import annotations

import re
import sqlite3
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


BANK_NAME = "Енисейский объединённый банк"
BANK_ID = "eod"
DEFAULT_SOURCE = "parsed"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)

# (url, category, segment) — actively probed
LIVE_URLS = [
    ("https://www.united.ru/",                     "main",      "retail"),
    ("https://www.united.ru/personal/deposits/",   "deposits",  "retail"),
    ("https://www.united.ru/business/acquiring/",  "acquiring", "smb"),
]

# (url, category, reason) — NOT probed; documented as known-disabled.
# Reason string is the same flag owner requested in
# ``data/bank_sources.json`` notes for the EOD entry.
DEAD_URLS = [
    ("https://www.united.ru/personal/cards/salary/", "salary",        "url_404_disabled_pending_owner_url"),
    ("https://www.united.ru/personal/loans/cash/",   "consumer_loan", "url_404_disabled_pending_owner_url"),
    ("https://www.united.ru/personal/mortgage/",     "mortgage",      "url_404_disabled_pending_owner_url"),
]

# Status constants — keep in sync with parse_products docstring above.
STATUS_OK = "ok"
STATUS_NO_DATA = "no_data"
STATUS_PROBE_FAILED = "probe_failed"

# Bitrix-deposits product names discovered via grep 2026-07-19.
# These are the only known named products on /deposits/; if the bank
# adds more, extend this list.
DEPOSIT_NAMES = ["Удачное лето", "Основа", "Баланс"]

# Regex: captures max-rate or min-rate expressions like
# "до 13.04%", "от 12.51%", "ставка 6.40%".
_RATE_PATTERN = re.compile(
    r"(?:до|от|ставка)\s+([0-9]+[.,][0-9]+)\s*%",
    re.IGNORECASE,
)
_TITLE_PATTERN = re.compile(r"<title[^>]*>([^<]+)</title>", re.IGNORECASE)
_TAG_PATTERN = re.compile(r"<[^>]+>")
# Site-name suffix to strip from <title> (Bitrix sometimes appends it).
_TITLE_SUFFIXES = (
    " — Енисейский объединённый банк",
    " - Енисейский объединённый банк",
    " | Енисейский объединённый банк",
    ". Енисейский объединенный банк",
)
_SCRIPT_STYLE_PATTERN = re.compile(
    r"<(?:script|style)[^>]*>.*?</(?:script|style)>",
    re.DOTALL | re.IGNORECASE,
)
_CATEGORY_RU = {
    "main": "Главная",
    "deposits": "Вклады",
    "acquiring": "Эквайринг",
}


@dataclass(frozen=True)
class ProbeResult:
    url: str
    final_url: str
    http_code: int
    html: str
    status: str = ""
    error: Optional[str] = None


@dataclass(frozen=True)
class ProductDict:
    bank_name: str
    category: str
    product_name: str
    rate: Optional[float]
    conditions: Optional[str]
    segment: str
    source: str
    external_url: str
    parsed_at: str


# ============================================================ I/O

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def probe_url(url: str, *, timeout: float = 10.0) -> ProbeResult:
    """HTTP GET with Mozilla UA. urllib follows redirects by default.

    Returns ProbeResult. Does NOT raise on HTTP error / network failure —
    the failure is encoded in ``status`` and ``error`` instead, so callers
    can iterate uniformly without try/except.
    """
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            http_code = resp.status
            raw = resp.read()
    except urllib.error.HTTPError as e:
        return ProbeResult(
            url=url, final_url=url, http_code=e.code, html="",
            status=STATUS_PROBE_FAILED, error=f"HTTP {e.code}",
        )
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return ProbeResult(
            url=url, final_url=url, http_code=0, html="",
            status=STATUS_PROBE_FAILED, error=str(e),
        )

    try:
        html = raw.decode("utf-8")
    except UnicodeDecodeError:
        html = raw.decode("latin-1", errors="replace")

    if http_code != 200:
        return ProbeResult(
            url=url, final_url=final_url, http_code=http_code, html=html,
            status=STATUS_PROBE_FAILED, error=f"HTTP {http_code}",
        )
    if len(html) < 1024:
        return ProbeResult(
            url=url, final_url=final_url, http_code=http_code, html=html,
            status=STATUS_NO_DATA, error="HTML < 1024 bytes (likely anti-bot stub)",
        )
    return ProbeResult(
        url=url, final_url=final_url, http_code=http_code, html=html,
        status=STATUS_OK,
    )


# ============================================================ Pure parsing

def _strip_tags(html_fragment: str) -> str:
    return _TAG_PATTERN.sub("", html_fragment).strip()


def _extract_title(html: str) -> str:
    m = _TITLE_PATTERN.search(html)
    if not m:
        return ""
    title = _strip_tags(m.group(1)).strip()
    for suffix in _TITLE_SUFFIXES:
        if title.endswith(suffix):
            title = title[: -len(suffix)].strip()
            break
    return title


def _extract_max_rate(html_chunk: str) -> Optional[float]:
    """Max rate in chunk. Sanity-bound: 0 < r < 100."""
    rates: list[float] = []
    for m in _RATE_PATTERN.finditer(html_chunk):
        try:
            r = float(m.group(1).replace(",", "."))
            if 0 < r < 100:
                rates.append(r)
        except ValueError:
            continue
    return max(rates) if rates else None


def _strip_to_text(html: str) -> str:
    text = _SCRIPT_STYLE_PATTERN.sub(" ", html)
    text = _strip_tags(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_products(probe: ProbeResult, *, parsed_at: Optional[str] = None) -> list[ProductDict]:
    """Convert ProbeResult → 0+ ProductDict.

    - ``deposits`` URL → 1 row per known DEPOSIT_NAMES match.
    - Other URLs     → 1 row from page title (fallback).
    - status != ok   → [] (no_data / probe_failed).
    """
    parsed_at = parsed_at or _now_iso()

    if probe.status != STATUS_OK:
        return []

    html = probe.html
    final_url = probe.final_url or probe.url

    # Resolve category + segment from LIVE_URLS by original URL.
    category = "main"
    segment = "retail"
    for u, cat, seg in LIVE_URLS:
        if u == probe.url:
            category = cat
            segment = seg
            break

    products: list[ProductDict] = []

    if category == "deposits":
        for name in DEPOSIT_NAMES:
            if name in html:
                idx = html.find(name)
                # 2 KB forward window captures the rate block after the product name.
                chunk = html[idx : idx + 2000]
                rate = _extract_max_rate(chunk)
                products.append(ProductDict(
                    bank_name=BANK_NAME,
                    category="deposits",
                    product_name=f"Вклад «{name}»",
                    rate=rate,
                    conditions=f"HTML probe united.ru/personal/deposits/ ({parsed_at[:10]})",
                    segment="retail",
                    source=DEFAULT_SOURCE,
                    external_url=final_url,
                    parsed_at=parsed_at,
                ))

    if not products:
        # Fallback: single product from page title.
        title = _extract_title(html)
        if title:
            rate = _extract_max_rate(html)
            products.append(ProductDict(
                bank_name=BANK_NAME,
                category=category,
                product_name=title,
                rate=rate,
                conditions=f"HTML probe {probe.url} ({parsed_at[:10]})",
                segment=segment,
                source=DEFAULT_SOURCE,
                external_url=final_url,
                parsed_at=parsed_at,
            ))

    return products


def probe_bank(*, timeout: float = 10.0) -> list[tuple[ProbeResult, list[ProductDict]]]:
    """Probe all LIVE_URLS. Returns [(probe, products), ...]."""
    return [(p, parse_products(p)) for p in (probe_url(u, timeout=timeout) for u, _, _ in LIVE_URLS)]


# ============================================================ Idempotent seed

def seed_products(products: list[ProductDict], db_path: Path, *, parsed_at: Optional[str] = None) -> dict:
    """SELECT-then-INSERT idempotent seed. Dedup key: (bank_name, product_name, external_url).

    Returns: ``{"inserted": N, "skipped": M, "errors": [...]}``.
    """
    stats = {"inserted": 0, "skipped": 0, "errors": []}
    if not products:
        return stats

    parsed_at = parsed_at or _now_iso()
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        for p in products:
            try:
                cur.execute(
                    "SELECT id FROM products WHERE bank_name=? AND product_name=? AND external_url=? LIMIT 1",
                    (p.bank_name, p.product_name, p.external_url),
                )
                if cur.fetchone() is not None:
                    stats["skipped"] += 1
                    continue
                cur.execute(
                    """INSERT INTO products
                       (bank_name, category, product_name, rate, conditions, segment,
                        source, external_url, parsed_at, last_seen_at, category_ru)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        p.bank_name, p.category, p.product_name, p.rate, p.conditions,
                        p.segment, p.source, p.external_url, p.parsed_at, p.parsed_at,
                        _CATEGORY_RU.get(p.category, p.category),
                    ),
                )
                stats["inserted"] += 1
            except sqlite3.Error as e:
                stats["errors"].append(f"{p.product_name}: {e}")
        conn.commit()
    finally:
        conn.close()
    return stats


# ============================================================ CLI

if __name__ == "__main__":
    import json
    import sys
    results = probe_bank()
    for probe, products in results:
        print(json.dumps({
            "url": probe.url,
            "final_url": probe.final_url,
            "http_code": probe.http_code,
            "status": probe.status,
            "error": probe.error,
            "products_found": len(products),
            "products": [
                {**p.__dict__} for p in products
            ],
        }, ensure_ascii=False))