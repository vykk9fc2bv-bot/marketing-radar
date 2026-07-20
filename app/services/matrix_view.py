"""Matrix and compare views over the products catalog.

Pure-function helpers shared by /api/matrix and /api/compare. Synchronous
sqlite3 — these queries touch ≤ ~200 rows; the FastAPI dispatcher wraps
them in anyio.to_thread.run_sync at the call site.

Schema touched:
  - products (bank_name, category, rate, segment, ...)
  - product_changes (recent_change_count via 30-day window)
  - alerts (critical_alert_count → severity override)
"""
from __future__ import annotations

import math
import sqlite3
from typing import Optional

from app.services.source_chain import load_sources_config, source_ui_meta


# Display order for categories. Anything not listed here lands at the end
# (sorted alphabetically) so future categories don't disappear from the UI.
CATEGORY_DISPLAY_ORDER = [
    "deposits", "cards", "credits", "mortgage",
    "investments", "business_credits", "rko", "acquiring",
]

# Categories that the matrix view NEVER surfaces. Hidden by product decision
# (owner said: don't show "накопительный счет" as a row in the matrix even when
# "Показать все категории" is on). Filter is structural so future code paths
# (compare view, exports) stay aligned.
MATRIX_HIDDEN_CATEGORIES = frozenset({"savings"})

# Russian display labels for category codes. Mirrors the schema's
# category_ru column fallback so the UI stays consistent even if a row
# was inserted with no category_ru.
CATEGORY_LABELS_RU = {
    "deposits": "Вклады",
    "cards": "Карты",
    "credits": "Кредиты",
    "mortgage": "Ипотека",
    "investments": "Инвестиции",
    "business_credits": "Кредиты для бизнеса",
    "rko": "РКО",
    "acquiring": "Эквайринг",
}

BASELINE_BANK = "СберБанк"
COMPARISON_TOLERANCE = 0.05  # percentage points

# Only categories where products.rate has one unambiguous meaning are compared.
# Unknown/new categories fail closed to a neutral marker rather than guessing.
# `savings` is intentionally absent — see MATRIX_HIDDEN_CATEGORIES.
CATEGORY_COMPARISON_POLICY = {
    "deposits": {"direction": "higher", "metric_label": "Макс. ставка"},
    "credits": {"direction": "lower", "metric_label": "Мин. ставка"},
    "mortgage": {"direction": "lower", "metric_label": "Мин. ставка"},
    "acquiring": {"direction": "lower", "metric_label": "Мин. комиссия"},
}


def _order_banks(banks: list[str]) -> list[str]:
    """Return a matrix-local order with Sber first and others alphabetical."""
    return sorted(
        banks,
        key=lambda bank: (0 if bank == BASELINE_BANK else 1, bank.casefold()),
    )


def _finite_number(value) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _representative_product(
    rows: list[dict],
    category: str,
    source_config: dict | None = None,
) -> tuple[dict, Optional[float], str]:
    """Pick the product used by both display and comparison.

    Comparable categories show the best advertised numeric offer in that category
    (max income rate, min borrowing rate/commission). Other categories still show
    one stable catalog representative but deliberately expose no comparable value.
    """
    if not rows:
        return {}, None, ""

    policy = CATEGORY_COMPARISON_POLICY.get(category)
    numeric_rows = [row for row in rows if _finite_number(row.get("rate"))]
    if policy and numeric_rows:
        direction = policy["direction"]
        selected = min(
            numeric_rows,
            key=lambda row: (
                -float(row["rate"]) if direction == "higher" else float(row["rate"]),
                str(row.get("product_name") or "").casefold(),
                int(row.get("id") or 0),
            ),
        )
        metric_value = float(selected["rate"])
        reason = "best_comparable_rate"
    else:
        selected = min(
            rows,
            key=lambda row: (
                int(row.get("id") or 0),
                str(row.get("product_name") or "").casefold(),
            ),
        )
        metric_value = None
        reason = "no_comparable_metric"

    product = {
        "id": selected.get("id"),
        "product_name": selected.get("product_name"),
        "rate": selected.get("rate"),
        "conditions": selected.get("conditions"),
        "segment": selected.get("segment"),
        "source": selected.get("source"),
        "external_url": selected.get("external_url"),
        "updated_at": selected.get("updated_at"),
    }
    product["data_source"] = source_ui_meta(
        selected.get("bank") or selected.get("bank_name") or "",
        selected.get("source"),
        selected.get("external_url"),
        config=source_config,
    )
    return product, metric_value, reason


def _comparison_for_metric(
    category: str,
    value: Optional[float],
    baseline_value: Optional[float],
    *,
    is_baseline: bool = False,
) -> dict:
    """Classify one comparable numeric value against Sber's category baseline."""
    if is_baseline:
        return {
            "state": "baseline", "symbol": "●", "label": "база Сбера",
            "reason": "baseline",
        }

    policy = CATEGORY_COMPARISON_POLICY.get(category)
    if not policy:
        return {
            "state": "neutral", "symbol": "—", "label": "нет сравнения",
            "reason": "unsupported_category",
        }
    if not _finite_number(value) or not _finite_number(baseline_value):
        return {
            "state": "neutral", "symbol": "?", "label": "недостаточно данных",
            "reason": "missing_metric_or_baseline",
        }

    delta = float(value) - float(baseline_value)
    if abs(delta) <= COMPARISON_TOLERANCE:
        return {
            "state": "equal", "symbol": "≈", "label": "на уровне Сбера",
            "reason": "within_tolerance",
        }

    competitor_is_better = (
        delta > 0 if policy["direction"] == "higher" else delta < 0
    )
    return {
        "state": "better" if competitor_is_better else "worse",
        "symbol": "▲" if competitor_is_better else "▼",
        "label": "лучше Сбера" if competitor_is_better else "хуже Сбера",
        "reason": "numeric_comparison",
    }


def _connect(db_path: str) -> sqlite3.Connection:
    """Open a sqlite3 connection for read-only consumers.

    WAL mode is set at init_db time; the connect-time busy_timeout keeps
    short-lived reads from colliding with the daily-monitor writer.
    """
    conn = sqlite3.connect(db_path, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _safe_avg(values: list) -> Optional[float]:
    """Mean of finite numeric values, ignoring None. Returns None on empty."""
    cleaned = [v for v in values if isinstance(v, (int, float))]
    if not cleaned:
        return None
    return round(sum(cleaned) / len(cleaned), 2)


def _safe_max(values: list) -> Optional[float]:
    """Max of finite numeric values, ignoring None. Returns None on empty."""
    cleaned = [v for v in values if isinstance(v, (int, float))]
    if not cleaned:
        return None
    return max(cleaned)


def _severity_for_count(count: int, has_critical: bool) -> str:
    """Severity bucket for a (bank, category) cell.

    Buckets:
      0 changes → "stable"
      1-2 → "info"
      3-5 → "warning"
      ≥6 OR any critical alert → "critical"
    """
    if has_critical:
        return "critical"
    if count >= 6:
        return "critical"
    if count >= 3:
        return "warning"
    if count >= 1:
        return "info"
    return "stable"


def build_matrix(
    db_path: str,
    segment: Optional[str] = None,
    category: Optional[str] = None,
) -> dict:
    """Build the bank × category matrix with an honest Sber baseline.

    Each non-empty cell keeps the legacy activity/severity fields and adds one
    deterministic representative product plus a category-aware comparison. The
    representative is the best *comparable* advertised offer when products.rate
    has a single meaning for that category; otherwise it is a stable catalog row
    and the comparison is neutral. Missing Sber metrics make the whole category
    neutral rather than triggering an inferred comparison.
    """
    segment = (segment or "").strip().lower() or None
    category = (category or "").strip().lower() or None

    where_clauses: list[str] = []
    params: list = []
    if segment:
        where_clauses.append("p.segment = ?")
        params.append(segment)
    if category:
        where_clauses.append("p.category = ?")
        params.append(category)
    products_where = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    conn = _connect(db_path)
    try:
        bank_rows = conn.execute(
            f"""
            SELECT DISTINCT p.bank_name AS bank
              FROM products p
              {products_where}
             ORDER BY p.bank_name
            """,
            params,
        ).fetchall()
        banks = _order_banks([r["bank"] for r in bank_rows])

        if category:
            categories = [category]
        else:
            cat_rows = conn.execute(
                f"""
                SELECT DISTINCT p.category
                  FROM products p
                  {products_where}
                 ORDER BY p.category
                """,
                params,
            ).fetchall()
            present = [r["category"] for r in cat_rows]
            ordered = [c for c in CATEGORY_DISPLAY_ORDER if c in present]
            extras = sorted(c for c in present if c not in CATEGORY_DISPLAY_ORDER)
            # Structural hide: MATRIX_HIDDEN_CATEGORIES never surface as rows,
            # regardless of CATEGORY_DISPLAY_ORDER or the "Показать все категории"
            # toggle. Keeps the matrix view aligned with the owner's product decision.
            categories = [
                c for c in (ordered + extras) if c not in MATRIX_HIDDEN_CATEGORIES
            ]

        product_rows = conn.execute(
            f"""
            WITH recent_changes AS (
              SELECT pc.product_id,
                     COUNT(*) AS change_count_30d,
                     MAX(pc.detected_at) AS latest_change_at
                FROM product_changes pc
               WHERE pc.detected_at >= datetime('now', '-30 days')
               GROUP BY pc.product_id
            ),
            critical_per_product AS (
              SELECT pc.product_id, COUNT(*) AS critical_count
                FROM product_changes pc
                JOIN alerts a
                  ON a.change_id = pc.id
                 AND a.severity = 'critical'
                 AND a.acknowledged = 0
               WHERE pc.detected_at >= datetime('now', '-30 days')
               GROUP BY pc.product_id
            )
            SELECT p.id, p.bank_name AS bank, p.category, p.product_name,
                   p.rate, p.conditions, p.segment, p.source, p.external_url,
                   p.updated_at,
                   COALESCE(rc.change_count_30d, 0) AS change_count_30d,
                   rc.latest_change_at,
                   COALESCE(cp.critical_count, 0) AS critical_alert_count
              FROM products p
              LEFT JOIN recent_changes rc ON rc.product_id = p.id
              LEFT JOIN critical_per_product cp ON cp.product_id = p.id
              {products_where}
             ORDER BY p.bank_name, p.category, p.id
            """,
            params,
        ).fetchall()

        totals_where_parts: list[str] = []
        totals_params: list = []
        if segment:
            totals_where_parts.append("segment = ?")
            totals_params.append(segment)
        totals_where = ("WHERE " + " AND ".join(totals_where_parts)) if totals_where_parts else ""
        totals_row = conn.execute(
            f"SELECT COUNT(*) AS products, COUNT(DISTINCT bank_name) AS banks_with_products FROM products {totals_where}",
            totals_params,
        ).fetchone()
        total_categories = conn.execute(
            f"SELECT COUNT(DISTINCT category) AS c FROM products {totals_where}",
            totals_params,
        ).fetchone()["c"]
    finally:
        conn.close()

    grouped: dict[tuple[str, str], list[dict]] = {}
    for raw_row in product_rows:
        row = dict(raw_row)
        grouped.setdefault((row["bank"], row["category"]), []).append(row)

    source_config = load_sources_config()
    matrix: dict = {cat: {} for cat in categories}
    for (bank, cat), rows in grouped.items():
        if cat not in matrix:
            continue
        change_count = sum(int(row["change_count_30d"] or 0) for row in rows)
        critical_count = sum(int(row["critical_alert_count"] or 0) for row in rows)
        latest_change_at = max(
            (row["latest_change_at"] for row in rows if row["latest_change_at"]),
            default=None,
        )
        representative, metric_value, representative_reason = _representative_product(
            rows,
            cat,
            source_config,
        )
        policy = CATEGORY_COMPARISON_POLICY.get(cat)
        matrix[cat][bank] = {
            "product_count": len(rows),
            "avg_rate": _safe_avg([row["rate"] for row in rows]),
            "representative_product": representative,
            "representative_reason": representative_reason,
            "metric_value": metric_value,
            "metric_label": policy["metric_label"] if policy else "Нет сопоставимой метрики",
            "metric_unit": "%" if metric_value is not None else "",
            "change_count_30d": change_count,
            "has_critical": bool(critical_count),
            "critical_alert_count": critical_count,
            "severity": _severity_for_count(change_count, bool(critical_count)),
            "latest_change_at": latest_change_at,
            "is_baseline": bank == BASELINE_BANK,
        }

    for cat in categories:
        baseline_cell = matrix[cat].get(BASELINE_BANK)
        baseline_value = baseline_cell.get("metric_value") if baseline_cell else None
        for bank, cell in matrix[cat].items():
            cell["comparison"] = _comparison_for_metric(
                cat,
                cell.get("metric_value"),
                baseline_value,
                is_baseline=bank == BASELINE_BANK,
            )

    return {
        "baseline_bank": BASELINE_BANK,
        "banks": banks,
        "categories": categories,
        "matrix": matrix,
        "totals": {
            "products": totals_row["products"],
            "banks_with_products": totals_row["banks_with_products"],
            "categories": total_categories,
        },
        "filters": {"segment": segment or "", "category": category or ""},
        "category_labels": CATEGORY_LABELS_RU,
        "comparison_tolerance_pp": COMPARISON_TOLERANCE,
    }

def build_compare(
    db_path: str,
    bank1: str,
    bank2: str,
    category: str,
    segment: Optional[str] = None,
    *,
    provenance: bool = False,
) -> dict:
    """Side-by-side comparison for two banks in one category (Phase 1 gap #2).

    Backward-compat: when `provenance=False` (default), the response shape is
    unchanged — left/right products and summary, no provenance metadata. Existing
    /api/compare callers see no difference.

    When `provenance=True` (Sprint 35 D4 — our-bank-vs-competitor), each product
    row gets explicit provenance + gap_reason metadata. The `our_bank` /
    `competitor_bank` view is computed from the `bank1` / `bank2` arguments —
    this module does not hardcode "Sber". Callers (the gateway handler and the
    compare page) pass `our_bank` + `competitor_bank` instead of generic
    bank1/bank2 when they want the explicit semantics.

    Output shape (provenance=False, unchanged):
      {
        "category": "deposits",
        "category_label": "Вклады",
        "left_bank": "Альфа-Банк",
        "right_bank": "ВТБ",
        "segment": "retail",
        "left_products": [{id, product_name, rate, conditions, segment, source, category_ru, updated_at}, ...],
        "right_products": [...],
        "summary": {
          "left_product_count": 8,
          "right_product_count": 6,
          "left_avg_rate": 10.34,
          "right_avg_rate": 10.46,
          "left_max_rate": 12.5,
          "right_max_rate": 13.1,
          "delta_avg_pct": 0.12,
          "left_change_count_30d": 5,
          "right_change_count_30d": 7
        }
      }

    Output shape additions (provenance=True):
      {
        ...same as above, plus:
        "our_bank": "СберБанк",
        "competitor_bank": "Альфа-Банк",
        "our_products": [...],  // alias of left_products when our_bank == left_bank
        "competitor_products": [...],
        "provenance": {
          "our_bank": {
            "live_count": N,
            "manual_count": N,
            "parsed_count": N,
            "source_breakdown": {"manual": 21, "parsed-sber-playwright": 0, ...},
            "fetched_at": "2026-07-17T...",
            "gap_count": 0
          },
          "competitor_bank": {...}
        }
      }
      Each product row additionally carries: provenance_chip, is_live, source_label,
      gap_reason (None when the row exists; populated only when `gap_reason` filter
      asks for missing categories, which is a separate endpoint).

    No product is ever substituted with a placeholder rate. Missing rows are
    omitted (left_products / right_products lists stay shorter); the UI shows
    them as "Нет данных" with gap_reason="no_db_row" if requested.
    """
    bank1 = (bank1 or "").strip()
    bank2 = (bank2 or "").strip()
    category = (category or "").strip().lower()
    segment = (segment or "").strip().lower() or None

    if not bank1 or not bank2:
        raise ValueError("bank1 and bank2 are required")
    if not category:
        raise ValueError("category is required")
    if bank1 == bank2:
        raise ValueError("bank1 and bank2 must differ")

    where = ["p.category = ?", "p.bank_name IN (?, ?)"]
    params: list = [category, bank1, bank2]
    if segment:
        where.append("p.segment = ?")
        params.append(segment)
    where_sql = " AND ".join(where)

    conn = _connect(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT p.id, p.bank_name, p.product_name, p.rate, p.conditions,
                   p.segment, p.source, p.category_ru, p.updated_at
              FROM products p
             WHERE {where_sql}
             ORDER BY p.bank_name,
                      CASE WHEN p.rate IS NULL THEN 1 ELSE 0 END,
                      p.rate DESC,
                      p.product_name
            """,
            params,
        ).fetchall()

        change_rows = conn.execute(
            f"""
            SELECT p.bank_name AS bank, COUNT(pc.id) AS change_count_30d
              FROM products p
              LEFT JOIN product_changes pc
                ON pc.product_id = p.id
               AND pc.detected_at >= datetime('now', '-30 days')
             WHERE {where_sql}
             GROUP BY p.bank_name
            """,
            params,
        ).fetchall()
        change_map = {r["bank"]: r["change_count_30d"] for r in change_rows}
    finally:
        conn.close()

    # Source → provenance chip + is_live flag (Sprint 35 D4 SSOT).
    PROVENANCE_CHIP = {
        "manual": "manual",
        "parsed": "parsed-bank-direct",
        "bank-direct": "parsed-bank-direct",
        "parsed-bank-direct": "parsed-bank-direct",
        "parsed-sber-playwright": "live-sber-playwright",
        "sravni.ru": "live-sravni-html",
        "sravni.ru-rtk": "live-sravni-rtk",
        "aggregator": "aggregator",
    }
    IS_LIVE_SOURCES = {"parsed-sber-playwright", "sravni.ru", "sravni.ru-rtk"}

    def _decorate(r: sqlite3.Row) -> dict:
        row = _to_product_dict(r)
        if provenance:
            src = row.get("source") or ""
            row["provenance_chip"] = PROVENANCE_CHIP.get(src, src or "unknown")
            row["is_live"] = src in IS_LIVE_SOURCES
            row["source_label"] = src
        return row

    def _to_product_dict(r: sqlite3.Row) -> dict:
        return {
            "id": r["id"],
            "bank_name": r["bank_name"],
            "product_name": r["product_name"],
            "rate": r["rate"],
            "conditions": r["conditions"],
            "segment": r["segment"],
            "source": r["source"],
            "category_ru": r["category_ru"],
            "updated_at": r["updated_at"],
        }

    left_products = [_decorate(r) for r in rows if r["bank_name"] == bank1]
    right_products = [_decorate(r) for r in rows if r["bank_name"] == bank2]

    left_rates = [p["rate"] for p in left_products]
    right_rates = [p["rate"] for p in right_products]
    left_avg = _safe_avg(left_rates)
    right_avg = _safe_avg(right_rates)
    delta_pct = (
        round(right_avg - left_avg, 2)
        if left_avg is not None and right_avg is not None
        else None
    )

    result: dict = {
        "category": category,
        "category_label": CATEGORY_LABELS_RU.get(category, category),
        "left_bank": bank1,
        "right_bank": bank2,
        "segment": segment or "",
        "left_products": left_products,
        "right_products": right_products,
        "summary": {
            "left_product_count": len(left_products),
            "right_product_count": len(right_products),
            "left_avg_rate": left_avg,
            "right_avg_rate": right_avg,
            "left_max_rate": _safe_max(left_rates),
            "right_max_rate": _safe_max(right_rates),
            "delta_avg_pct": delta_pct,
            "left_change_count_30d": change_map.get(bank1, 0),
            "right_change_count_30d": change_map.get(bank2, 0),
        },
    }

    if provenance:
        def _provenance_summary(products: list[dict]) -> dict:
            breakdown: dict[str, int] = {}
            for p in products:
                src = p.get("source") or "unknown"
                breakdown[src] = breakdown.get(src, 0) + 1
            live_count = sum(1 for p in products if p.get("is_live"))
            manual_count = sum(1 for p in products if p.get("source") == "manual")
            # parsed_count = total products with a known (non-None, non-empty) source.
            # Includes manual rows (they have source='manual') — the operator-entered
            # baseline IS provenance data, just one we explicitly mark as not live.
            parsed_count = sum(
                1 for p in products
                if p.get("source") not in (None, "", "unknown")
            )
            # No placeholder substitution: missing rows are not in the list at all,
            # so gap_count reflects products absent for this bank+category.
            return {
                "live_count": live_count,
                "manual_count": manual_count,
                "parsed_count": parsed_count,
                "source_breakdown": breakdown,
                "fetched_at": max(
                    (p.get("updated_at") for p in products if p.get("updated_at")),
                    default=None,
                ),
                "gap_count": 0,  # rows absent are not on the list; per-row gap_reason only when requested
            }

        result["our_bank"] = bank1
        result["competitor_bank"] = bank2
        result["our_products"] = left_products
        result["competitor_products"] = right_products
        result["provenance"] = {
            bank1: _provenance_summary(left_products),
            bank2: _provenance_summary(right_products),
        }

    return result

# Sprint 40a: side-by-side comparator for 2..4 banks (was 2-only in build_compare).
MIN_COMPARATOR_BANKS = 2
MAX_COMPARATOR_BANKS = 4


def build_compare_multi(
    db_path: str,
    banks: list,
    category: str,
    segment=None,
    *,
    provenance: bool = False,
):
    """Side-by-side comparison for 2..4 banks in one category (Sprint 40a).

    Mirrors `build_compare`'s per-bank row shape (id, product_name, rate,
    conditions, segment, source, category_ru, updated_at) and the provenance
    decoration contract so the comparator page and any downstream PDF
    exporter can reuse the same product dict.

    Output shape:
      {
        "category": "deposits",
        "category_label": "Вклады",
        "segment": "retail",
        "banks": ["Альфа-Банк", "ВТБ", "СберБанк"],   # deduped, input order preserved
        "bank_data": {
          "Альфа-Банк": {
            "products": [ {...product row...}, ... ],
            "summary": {
              "product_count": N,
              "avg_rate": X,        # None if all NULL
              "max_rate": X,
              "change_count_30d": N
            },
            "is_live_count": N,     # only when provenance=True
            "manual_count": N,
            "source_breakdown": {...}
          },
          ...
        },
        "matrix_summary": {
          "bank_avg_rates": {"Альфа-Банк": 10.34, ...},
          "bank_max_rates": {"Альфа-Банк": 12.5, ...},
          "best_max_rate":  {"bank": "ВТБ", "value": 13.1},   # highest max across banks
          "best_min_avg":   {"bank": "...", "value": ...},   # lowest per-bank avg
          "worst_max_avg":  {"bank": "...", "value": ...},   # highest per-bank avg
          "category_avg": X,                                # mean of per-bank avgs
          "delta_avg_range_pct": X,                         # max(avg) - min(avg)
          "total_product_count": N,
          "banks_with_products": K
        },
        "provenance": {...}  # only when provenance=True (aggregate across banks)
      }

    Validation raises ValueError → HTTP 400 at the caller:
      - 2 <= len(banks) <= 4
      - bank names are non-empty strings, deduplicated (case-sensitive,
        first-seen wins)
      - category is required and non-empty

    Missing banks (no products in category) return an empty `products` list
    with `summary.product_count = 0` — same shape as build_compare's no-data
    case. Never a placeholder.
    """
    if not isinstance(banks, (list, tuple)):
        raise ValueError("banks must be a list/tuple of 2..4 bank names")
    if len(banks) < MIN_COMPARATOR_BANKS or len(banks) > MAX_COMPARATOR_BANKS:
        raise ValueError(
            f"comparator supports {MIN_COMPARATOR_BANKS}..{MAX_COMPARATOR_BANKS} banks, "
            f"got {len(banks)}"
        )

    seen = set()
    deduped = []
    for b in banks:
        if not isinstance(b, str):
            raise ValueError(f"bank name must be a string, got {type(b).__name__}")
        s = b.strip()
        if not s:
            raise ValueError("bank names must be non-empty")
        if s in seen:
            raise ValueError(f"duplicate bank in list: '{s}'")
        seen.add(s)
        deduped.append(s)

    category = (category or "").strip().lower()
    if not category:
        raise ValueError("category is required")
    segment = (segment or "").strip().lower() or None

    banks = deduped  # normalized list drives the rest

    placeholders = ",".join("?" * len(banks))
    where_sql = f"p.category = ? AND p.bank_name IN ({placeholders})"
    params: list = [category] + list(banks)
    if segment:
        where_sql += " AND p.segment = ?"
        params.append(segment)

    conn = _connect(db_path)
    try:
        rows = conn.execute(
            f"""
            SELECT p.id, p.bank_name, p.product_name, p.rate, p.conditions,
                   p.segment, p.source, p.category_ru, p.updated_at
              FROM products p
             WHERE {where_sql}
             ORDER BY p.bank_name,
                      CASE WHEN p.rate IS NULL THEN 1 ELSE 0 END,
                      p.rate DESC,
                      p.product_name
            """,
            params,
        ).fetchall()

        change_rows = conn.execute(
            f"""
            SELECT p.bank_name AS bank, COUNT(pc.id) AS change_count_30d
              FROM products p
              LEFT JOIN product_changes pc
                ON pc.product_id = p.id
               AND pc.detected_at >= datetime('now', '-30 days')
             WHERE {where_sql}
             GROUP BY p.bank_name
            """,
            params,
        ).fetchall()
        change_map = {r["bank"]: r["change_count_30d"] for r in change_rows}
    finally:
        conn.close()

    # Provenance source mapping (mirrors build_compare)
    PROVENANCE_CHIP = {
        "manual": "manual",
        "parsed": "parsed-bank-direct",
        "bank-direct": "parsed-bank-direct",
        "parsed-bank-direct": "parsed-bank-direct",
        "parsed-sber-playwright": "live-sber-playwright",
        "sravni.ru": "live-sravni-html",
        "sravni.ru-rtk": "live-sravni-rtk",
        "aggregator": "aggregator",
    }
    IS_LIVE_SOURCES = {"parsed-sber-playwright", "sravni.ru", "sravni.ru-rtk"}

    def _decorate(r):
        row = {
            "id": r["id"],
            "bank_name": r["bank_name"],
            "product_name": r["product_name"],
            "rate": r["rate"],
            "conditions": r["conditions"],
            "segment": r["segment"],
            "source": r["source"],
            "category_ru": r["category_ru"],
            "updated_at": r["updated_at"],
        }
        if provenance:
            src = row.get("source") or ""
            row["provenance_chip"] = PROVENANCE_CHIP.get(src, src or "unknown")
            row["is_live"] = src in IS_LIVE_SOURCES
            row["source_label"] = src
        return row

    bank_data: dict = {
        bank: {
            "products": [],
            "summary": {},
            "is_live_count": 0,
            "manual_count": 0,
            "source_breakdown": {},
        }
        for bank in banks
    }
    for r in rows:
        bank = r["bank_name"]
        if bank in bank_data:
            bank_data[bank]["products"].append(_decorate(r))

    for bank in banks:
        products = bank_data[bank]["products"]
        rates = [p["rate"] for p in products]
        bank_data[bank]["summary"] = {
            "product_count": len(products),
            "avg_rate": _safe_avg(rates),
            "max_rate": _safe_max(rates),
            "change_count_30d": change_map.get(bank, 0),
        }
        if provenance:
            breakdown: dict = {}
            is_live = 0
            manual = 0
            for p in products:
                src = p.get("source") or "unknown"
                breakdown[src] = breakdown.get(src, 0) + 1
                if p.get("is_live"):
                    is_live += 1
                if src == "manual":
                    manual += 1
            bank_data[bank]["is_live_count"] = is_live
            bank_data[bank]["manual_count"] = manual
            bank_data[bank]["source_breakdown"] = breakdown

    bank_avg_rates = {
        bank: bank_data[bank]["summary"]["avg_rate"]
        for bank in banks
        if bank_data[bank]["summary"]["avg_rate"] is not None
    }
    bank_max_rates = {
        bank: bank_data[bank]["summary"]["max_rate"]
        for bank in banks
        if bank_data[bank]["summary"]["max_rate"] is not None
    }

    best_max_rate: dict = {}
    if bank_max_rates:
        winner = max(bank_max_rates, key=bank_max_rates.get)
        best_max_rate = {"bank": winner, "value": bank_max_rates[winner]}

    best_min_avg: dict = {}
    worst_max_avg: dict = {}
    if bank_avg_rates:
        min_bank = min(bank_avg_rates, key=bank_avg_rates.get)
        max_bank = max(bank_avg_rates, key=bank_avg_rates.get)
        best_min_avg = {"bank": min_bank, "value": bank_avg_rates[min_bank]}
        worst_max_avg = {"bank": max_bank, "value": bank_avg_rates[max_bank]}

    category_avg = _safe_avg(list(bank_avg_rates.values()))
    delta_avg_range_pct = (
        round(worst_max_avg["value"] - best_min_avg["value"], 2)
        if best_min_avg and worst_max_avg
        else None
    )
    total_product_count = sum(
        bank_data[bank]["summary"]["product_count"] for bank in banks
    )
    banks_with_products = sum(
        1 for bank in banks
        if bank_data[bank]["summary"]["product_count"] > 0
    )

    matrix_summary = {
        "bank_avg_rates": bank_avg_rates,
        "bank_max_rates": bank_max_rates,
        "best_max_rate": best_max_rate,
        "best_min_avg": best_min_avg,
        "worst_max_avg": worst_max_avg,
        "category_avg": category_avg,
        "delta_avg_range_pct": delta_avg_range_pct,
        "total_product_count": total_product_count,
        "banks_with_products": banks_with_products,
    }

    result: dict = {
        "category": category,
        "category_label": CATEGORY_LABELS_RU.get(category, category),
        "segment": segment or "",
        "banks": banks,
        "bank_data": bank_data,
        "matrix_summary": matrix_summary,
    }

    if provenance:
        all_live = sum(bank_data[b]["is_live_count"] for b in banks)
        all_manual = sum(bank_data[b]["manual_count"] for b in banks)
        merged_breakdown: dict = {}
        for b in banks:
            for src, count in bank_data[b]["source_breakdown"].items():
                merged_breakdown[src] = merged_breakdown.get(src, 0) + count
        fetched_at = max(
            (
                p.get("updated_at")
                for b in banks
                for p in bank_data[b]["products"]
                if p.get("updated_at")
            ),
            default=None,
        )
        result["provenance"] = {
            "is_live_count": all_live,
            "manual_count": all_manual,
            "source_breakdown": merged_breakdown,
            "fetched_at": fetched_at,
            "gap_count": 0,
        }

    return result
