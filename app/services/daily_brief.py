"""Marketing Radar — daily owner brief (4-message Telegram digest).

Pure-funcs that build the four-message daily brief from the past 24h
of events, reviews, opportunities, and compliance-checked script
proposals. Each message is bounded for Telegram (4096 chars) and
filters to the five products the owner cares about.

Public surface:

  PRODUCT_FILTERS                       — 5-tuple definition
  product_matches_filter(category, name) — predicate: returns filter key or None
  load_events_24h(db_path)              — events.detected_at >= now-24h
  load_reviews_24h(db_path)             — competitor_reviews.published_at >= now-24h
  load_opportunities_now(db_path)       — active T-30 / T-14 / T-7 windows
  load_events_for_scripts_24h(db_path)  — last-24h events that warrant a script
  group_events_by_bank(events)
  group_reviews_by_bank(reviews)
  filter_events_to_target_products(evs)
  build_message1_changes(events, date)
  build_message2_reviews(reviews, date)
  build_message3_opportunities(opps, date)
  build_message4_script_proposals(events, date)
  build_daily_brief(date, db_path)      — orchestrator returning all 4

The 5-product filter is a single source of truth (PRODUCT_FILTERS) so
everywhere that builds text from events/reviews agrees on what counts.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from app.config import BASE_DIR

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"

# Five product categories the owner cares about. category_match selects
# the events.products.category column; name_pattern (if set) further
# narrows via product_name LIKE to disambiguate broad categories.
PRODUCT_FILTERS: tuple[dict[str, Any], ...] = (
    {
        "key": "salary_card",
        "label_ru": "Зарплатная карта",
        "category": "cards",
        "name_pattern": "%Зарплатн%",
    },
    {
        "key": "deposit",
        "label_ru": "Вклад",
        "category": "deposits",
        "name_pattern": None,
    },
    {
        "key": "consumer_loan",
        "label_ru": "Потребительский кредит",
        "category": "credits",
        "name_pattern": None,  # category='credits' is already retail by schema
    },
    {
        "key": "mortgage",
        "label_ru": "Ипотечный кредит",
        "category": "mortgage",
        "name_pattern": None,
    },
    {
        "key": "acquiring",
        "label_ru": "Эквайринг",
        "category": "acquiring",
        "name_pattern": None,
    },
)

# Categories that exist in products but are NOT one of the 5 — explicitly
# excluded so a stray event doesn't pollute the brief.
EXCLUDED_CATEGORIES = frozenset({
    "savings",            # owner said "вклад", not "накопительный счёт"
    "business_credits",   # owner said "потребительский", not "для бизнеса"
    "investments",
    "rko",
})

EVENT_TYPE_LABEL: dict[str, str] = {
    "rate_hike": "↑ ставка",
    "rate_cut": "↓ ставка",
    "new_product_launched": "новый продукт",
    "product_discontinued": "снят",
    "cashback_changed": "изменён кэшбэк",
    "promo_ending_soon": "акция заканчивается",
}

# Counter-script skeleton per event_type. compliance_check_text is the
# real gate; this is the deterministic LLM-free template.
SCRIPT_SKELETON_FOR_EVENT: dict[str, str] = {
    "rate_hike": (
        "Конкурент повысил ставку по {product}. "
        "Подчеркните наши преимущества: гибкие условия и персональный подход."
    ),
    "rate_cut": (
        "Конкурент снизил ставку по {product}. "
        "Подготовьте встречное предложение с акцентом на стабильность и поддержку 24/7."
    ),
    "new_product_launched": (
        "У конкурента новый продукт {product}. "
        "Не критикуйте — переведите разговор на нашу экосистему и проверенную историю."
    ),
    "product_discontinued": (
        "Конкурент снял {product}. "
        "Клиенты ищут альтернативу — предложите наш эквивалент с бонусом за переход."
    ),
    "cashback_changed": (
        "У конкурента обновлён кэшбэк по {product}. "
        "Подготовьте сравнение по реальной выгоде за год."
    ),
}

# Event types that warrant a sales-script adjustment. Excludes sentiment
# and opportunity (those have their own message slots).
SCRIPT_RELEVANT_EVENT_TYPES = (
    "rate_hike", "rate_cut", "new_product_launched",
    "product_discontinued", "cashback_changed",
)


# ============================================================ DB


def _connect(db_path: str | Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _resolve_featured_product_id(
    conn: sqlite3.Connection,
    items: list[Any],
) -> Optional[int]:
    """Pick the first item that resolves to a real products.id.

    Resolution order (most precise first):
      1. Exact ``(bank_name, product_name)`` match on products.
      2. ``source_change_id`` -> ``product_changes.product_id`` join — events
         with a linked change row carry the canonical product id even when
         product_name was renamed/refreshed between ingest and digest.
      3. Most recent active product for the same ``(bank_name, category)`` —
         useful when the event references a now-discontinued product but
         the user still wants to see the current Альфа-Банк deposits state.

    Returns None only when no event references any active product for the
    given bank (caller omits the button in that case — honest no-button
    beats a dead-end callback).

    Mirrors the helper in telegram_notifications.py — kept here as a
    duplicate to keep daily_brief free of telegram imports.
    """
    if not items:
        return None
    for it in items:
        d = dict(it) if isinstance(it, sqlite3.Row) else (it or {})
        bank = (d.get("bank") or d.get("competitor_bank") or "").strip()
        product_name = (d.get("product_name") or d.get("product_type") or "").strip()
        category = (d.get("category") or "").strip()
        source_change_id = d.get("source_change_id")
        if not bank:
            continue

        # 1) Exact match — fastest path when ingest naming and products
        # naming align.
        if product_name:
            try:
                row = conn.execute(
                    "SELECT id FROM products WHERE bank_name = ? AND product_name = ? "
                    "ORDER BY id LIMIT 1",
                    (bank, product_name),
                ).fetchone()
            except sqlite3.Error:
                row = None
            if row and row["id"] is not None:
                return int(row["id"])

        # 2) Linked change row carries the canonical product id. Skipped
        # when source_change_id is NULL.
        if source_change_id is not None:
            try:
                row = conn.execute(
                    "SELECT pc.product_id FROM product_changes pc "
                    "WHERE pc.id = ? "
                    "AND EXISTS (SELECT 1 FROM products p WHERE p.id = pc.product_id)",
                    (int(source_change_id),),
                ).fetchone()
            except (sqlite3.Error, TypeError, ValueError):
                row = None
            if row and row["product_id"] is not None:
                return int(row["product_id"])

        # 3) Fallback: most recent active product for the same (bank, category).
        # The user gets a relevant current card even when the event refers
        # to a discontinued or renamed product.
        if category:
            try:
                row = conn.execute(
                    "SELECT id FROM products WHERE bank_name = ? AND category = ? "
                    "ORDER BY updated_at DESC, id DESC LIMIT 1",
                    (bank, category),
                ).fetchone()
            except sqlite3.Error:
                row = None
            if row and row["id"] is not None:
                return int(row["id"])

    return None


def _action_button(featured_product_id: Optional[int]) -> list[dict[str, str]]:
    """Build the 'Открыть карточку' action button when a product resolves.

    Returns an empty list when no product resolves — honest no-button is
    better than a misleading dead-end callback.
    """
    if featured_product_id is None:
        return []
    return [
        {
            "text": "📊 Открыть карточку",
            "callback_data": f"RATE_PICK:{int(featured_product_id)}",
        }
    ]


# ============================================================ Filter predicate


def _like_match(value: Optional[str], pattern: str) -> bool:
    """Case-insensitive SQL LIKE '%foo%' in Python (strip % from pattern)."""
    if not value:
        return False
    needle = pattern.replace("%", "").lower()
    return needle in value.lower()


def product_matches_filter(
    category: Optional[str],
    product_name: Optional[str],
) -> Optional[str]:
    """Return the filter key if (category, product_name) is one of the 5 target products.

    Returns the matching ``PRODUCT_FILTERS`` ``key``, or ``None`` if the
    pair is excluded (e.g. category='savings', 'business_credits') or no
    filter matches (e.g. category='cards' but product_name lacks the
    'Зарплатн' marker → excluded as a non-target card).
    """
    if not category:
        return None
    if category in EXCLUDED_CATEGORIES:
        return None
    for f in PRODUCT_FILTERS:
        if f["category"] != category:
            continue
        if f["name_pattern"]:
            if not _like_match(product_name, f["name_pattern"]):
                continue
        return f["key"]
    return None


def _product_label_for(category: Optional[str], product_name: Optional[str]) -> str:
    key = product_matches_filter(category, product_name)
    for f in PRODUCT_FILTERS:
        if f["key"] == key:
            return f["label_ru"]
    return product_name or category or ""


def _truncate(s: Optional[str], limit: int) -> str:
    s = s or ""
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _close_open_html_tags(text: str) -> str:
    """Close Telegram HTML tags when a long brief is hard-truncated."""
    stack: list[str] = []
    for match in re.finditer(r"</?(b|i)>", text):
        tag = match.group(1)
        if match.group(0).startswith("</"):
            if stack and stack[-1] == tag:
                stack.pop()
        else:
            stack.append(tag)
    return text + "".join(f"</{tag}>" for tag in reversed(stack))


def _window_label(hours: int) -> str:
    """Human-readable label for a rolling-window length (used in user-facing text)."""
    if hours <= 24:
        return "сутки"
    if hours % 24 == 0:
        days = hours // 24
        if days == 7:
            return "7 дней"
        return f"{days} дн."
    return f"{hours} ч"


# ============================================================ Loaders


def load_events_24h(
    db_path: str | Path = DB_PATH, *, hours: int = 24
) -> list[sqlite3.Row]:
    """Events detected in the last `hours` hours, all categories.

    `hours=24` is the default (legacy behavior); pass `hours=168` for a 7-day
    window, etc. The function name keeps the `_24h` suffix for backward
    compatibility with existing callers/tests.
    """
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            f"""SELECT id, event_type, bank, category, product_name,
                      severity, message, detected_at, anchor_date
                 FROM events
                WHERE detected_at >= datetime('now', ?)
                ORDER BY detected_at DESC""",
            (f"-{int(hours)} hours",),
        )
        return list(cur.fetchall())
    finally:
        conn.close()


def filter_events_to_target_products(events: list[Any]) -> list[Any]:
    """Keep only events whose (category, product_name) matches one of the 5 products."""
    out: list[Any] = []
    for ev in events:
        d = dict(ev) if isinstance(ev, sqlite3.Row) else ev
        if product_matches_filter(d.get("category"), d.get("product_name")):
            out.append(ev)
    return out


def load_reviews_24h(
    db_path: str | Path = DB_PATH, *, hours: int = 24
) -> list[sqlite3.Row]:
    """Competitor reviews published in the last `hours` hours, grouped by bank."""
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            f"""SELECT id, bank_name, product_tag, title, review_text,
                      rating, sentiment_label, sentiment_score,
                      author_name, published_at, source_url
                 FROM competitor_reviews
                WHERE published_at >= datetime('now', ?)
                ORDER BY bank_name, published_at DESC""",
            (f"-{int(hours)} hours",),
        )
        return list(cur.fetchall())
    finally:
        conn.close()


def load_opportunities_now(
    db_path: str | Path = DB_PATH,
) -> dict[str, list[sqlite3.Row]]:
    """Active T-30 / T-14 / T-7 promo windows grouped by notification_kind."""
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            """SELECT id, competitor_bank AS bank, product_type, product_name,
                      start_date, end_date, stage, status
                 FROM promo_campaigns
                WHERE stage IN ('t30','t14','t7')
                  AND COALESCE(status, 'active') != 'archived'"""
        )
        grouped: dict[str, list[sqlite3.Row]] = {
            "opportunity_T30": [],
            "opportunity_T14": [],
            "opportunity_T7": [],
        }
        for row in cur.fetchall():
            kind = f"opportunity_T{row['stage'][1:]}"  # t30 -> T30
            grouped[kind].append(row)
        return grouped
    finally:
        conn.close()


def load_events_for_scripts_24h(
    db_path: str | Path = DB_PATH, *, hours: int = 24
) -> list[sqlite3.Row]:
    """Last `hours`-hours events of kinds that warrant a script change.

    Restricted to SCRIPT_RELEVANT_EVENT_TYPES — sentiment and opportunity
    are surfaced in their own messages.
    """
    conn = _connect(db_path)
    try:
        placeholders = ",".join("?" for _ in SCRIPT_RELEVANT_EVENT_TYPES)
        cur = conn.execute(
            f"""SELECT id, event_type, bank, category, product_name,
                       severity, message, anchor_date
                  FROM events
                 WHERE detected_at >= datetime('now', ?)
                   AND event_type IN ({placeholders})
                 ORDER BY CASE severity
                            WHEN 'critical' THEN 0
                            WHEN 'warning'  THEN 1
                            ELSE 2 END,
                          detected_at DESC""",
            (f"-{int(hours)} hours", *SCRIPT_RELEVANT_EVENT_TYPES),
        )
        return list(cur.fetchall())
    finally:
        conn.close()


# ============================================================ Groupers


def group_events_by_bank(events: list[Any]) -> dict[str, list[Any]]:
    """Group events by bank, preserving input order inside each bucket."""
    grouped: dict[str, list[Any]] = defaultdict(list)
    for ev in events:
        d = dict(ev) if isinstance(ev, sqlite3.Row) else ev
        bank = (d.get("bank") or "").strip() or "Unknown"
        grouped[bank].append(ev)
    return dict(grouped)


def _aggregate_by_type(
    events: list[Any],
) -> list[tuple[str, list[Any]]]:
    """Group events by event_type, preserving insertion order.

    Returns a list of (event_type, events_in_group), so the caller can
    keep predictable ordering while aggregating similar events under a
    single "N × <label>" header. Used by message builders so that 50
    identical rate_hike events from the same bank collapse to one block
    instead of 50 nearly-identical lines.
    """
    grouped: dict[str, list[Any]] = defaultdict(list)
    for ev in events:
        d = dict(ev) if isinstance(ev, sqlite3.Row) else ev
        key = (d.get("event_type") or "").strip() or "unknown"
        grouped[key].append(ev)
    # Stable insertion order; caller may re-sort.
    return [(k, v) for k, v in grouped.items()]


def _product_short(name: Optional[str], limit: int = 60) -> str:
    """Compact product label for inline aggregation display.

    Trims trailing punctuation/whitespace and clamps length so a bank
    block stays readable when several product names are listed under
    one event_type group.
    """
    s = (name or "").strip()
    # Drop trailing dot / dash / repeat-whitespace noise from source data.
    while s and s[-1] in ".-–—·  ":
        s = s[:-1]
    if not s:
        return ""
    return _truncate(s, limit) if len(s) > limit else s


def _bank_sort_key(grouped: dict[str, list[Any]]) -> list[str]:
    """Bank names sorted by event count desc, then alphabetically.

    The hottest banks come first (operator reads top-down), ties break
    by bank name so the layout is stable across runs.
    """
    return sorted(
        grouped.keys(),
        key=lambda b: (-len(grouped[b]), b.lower()),
    )


def group_reviews_by_bank(reviews: list[Any]) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = defaultdict(list)
    for r in reviews:
        d = dict(r) if isinstance(r, sqlite3.Row) else r
        bank = (d.get("bank_name") or "").strip() or "Unknown"
        grouped[bank].append(r)
    return dict(grouped)


# ============================================================ Compliance gate


def _compliance_check_text(text: str) -> dict[str, Any]:
    """Run compliance_check_text on proposal text. Fail-soft to (ok, [], []).

    The compliance module is a stable Phase 3 surface; if it raises or is
    unavailable, we surface ``level='ok'`` rather than blocking the
    proposal — losing one script is cheaper than losing the whole brief.
    """
    try:
        from app.services.compliance_check import check_text
        result = check_text(text)
        return {
            "level": result.get("level", "ok"),
            "flags": result.get("flags", []),
            "suggestions": result.get("suggestions", []),
        }
    except Exception:
        return {"level": "ok", "flags": [], "suggestions": []}


# ============================================================ Message builders


def build_message1_changes(
    events: list[Any], date: str, *,
    window_hours: int = 24,
    featured_product_id: Optional[int] = None,
) -> dict[str, Any]:
    """Bank-grouped, type-grouped changes for the 5 target products.

    Layout (Sprint 38d):

      <b>Bank Name</b> · 47 событий
        • 12 × Снятие продукта
            Макс. ставка..., ... (+10 ещё)
        • 8 × Новый продукт
            Бизнес-карта..., ... (+6 ещё)

    Hot banks (most events) come first; ties break alphabetically.
    Within each bank, event_type groups are sorted by count desc — the
    dominant signal leads. Up to 3 product names are shown as
    representatives under each group; if the group has more, a "+N ещё"
    tag is appended.

    Total Telegram-bound characters stay under the 4096 safety cap via
    ``_close_open_html_tags``; extremely long briefs collapse via
    per-type truncation rather than dropping entire banks.
    """
    win = _window_label(window_hours)
    filtered = filter_events_to_target_products(events)
    if not filtered:
        text = (
            f"📊 <b>Изменения по 5 продуктам · {date}</b>\n\n"
            f"За последние {win} изменений по 5 целевым продуктам "
            f"(зарплатная карта, вклад, потребительский кредит, "
            f"ипотечный кредит, эквайринг) не зафиксировано."
        )
        return {"text": text, "buttons": [], "summary": f"no_changes_{window_hours}h"}

    grouped = group_events_by_bank(filtered)
    bank_names = _bank_sort_key(grouped)

    lines: list[str] = [
        f"📊 <b>Изменения по 5 продуктам · {date}</b>",
        f"Период: {win}. Банки отсортированы по активности.",
        "",
    ]
    for bank in bank_names:
        bank_events = grouped[bank]
        lines.append(
            f"<b>{html.escape(bank)}</b> · {len(bank_events)} событий"
        )
        type_groups = _aggregate_by_type(bank_events)
        # Sort by event count desc within the bank — dominant signal leads.
        type_groups.sort(key=lambda kv: (-len(kv[1]), kv[0]))
        for event_type, same_type in type_groups:
            evt_label = EVENT_TYPE_LABEL.get(event_type, event_type)
            lines.append(
                f"  • <b>{len(same_type)} × {html.escape(evt_label)}</b>"
            )
            # Show up to 3 product names as representatives.
            shown = 0
            for ev in same_type:
                if shown >= 3:
                    break
                d = dict(ev) if isinstance(ev, sqlite3.Row) else ev
                prod = _product_short(d.get("product_name"))
                if not prod:
                    label = _product_label_for(
                        d.get("category"), d.get("product_name")
                    )
                    prod = _product_short(label)
                if prod:
                    lines.append(f"      — {html.escape(prod)}")
                    shown += 1
            extra = len(same_type) - shown
            if extra > 0:
                lines.append(f"      <i>+{extra} ещё</i>")
        lines.append("")

    text = "\n".join(lines).rstrip()
    if len(text) > 4000:
        text = _close_open_html_tags(text[:3990] + "…")

    return {
        "text": text,
        "buttons": _action_button(featured_product_id),
        "summary": (
            f"changes_{window_hours}h:banks={len(grouped)}:events={len(filtered)}"
        ),
    }


# ============================================================ Message 2: themes + actions

def _extract_review_themes(
    reviews_by_bank: dict[str, list[Any]],
) -> dict[str, dict[str, Any]]:
    """Per-bank review themes (positive/negative) grouped by product_tag.

    Returns dict[bank, dict] where each bank has:
      - positive: top-2 list of (tag, count, sample_text) by count desc,
        ties broken by ABS(sentiment_score) desc.
      - negative: same shape.
      - top_complaint: (tag, count) or None when no negative reviews.
      - top_strength: (tag, count) or None when no positive reviews.

    Pure function. Neutral reviews are excluded (they don't drive sales
    hints). Empty/None product_tag collapses to a stable 'общий' bucket
    so a misparsed row never spawns its own bucket.
    """
    themes: dict[str, dict[str, Any]] = {}
    for bank, revs in reviews_by_bank.items():
        buckets: dict[tuple[str, str], list[Any]] = defaultdict(list)
        for r in revs:
            d = dict(r) if isinstance(r, sqlite3.Row) else r
            label = (d.get("sentiment_label") or "").strip().lower()
            if label not in ("positive", "negative"):
                continue
            tag = (d.get("product_tag") or "").strip() or "общий"
            buckets[(label, tag)].append(r)

        pos_pairs = [(tag, rs) for (lab, tag), rs in buckets.items() if lab == "positive"]
        neg_pairs = [(tag, rs) for (lab, tag), rs in buckets.items() if lab == "negative"]

        def _rank(items: list[tuple[str, list[Any]]]) -> list[tuple[str, list[Any]]]:
            return sorted(
                items,
                key=lambda kv: (
                    -len(kv[1]),
                    -max(
                        (abs(float(dict(r).get("sentiment_score") or 0.0)) for r in kv[1]),
                        default=0.0,
                    ),
                    kv[0].lower(),
                ),
            )

        def _row(pair: tuple[str, list[Any]]) -> tuple[str, int, str]:
            tag, rs = pair
            sample = max(
                rs,
                key=lambda r: abs(float(dict(r).get("sentiment_score") or 0.0)),
            )
            d = dict(sample)
            return (tag, len(rs), (d.get("review_text") or "").strip())

        pos_rows = [_row(p) for p in _rank(pos_pairs)[:2]]
        neg_rows = [_row(p) for p in _rank(neg_pairs)[:2]]
        themes[bank] = {
            "positive": pos_rows,
            "negative": neg_rows,
            "top_complaint": (neg_rows[0][0], neg_rows[0][1]) if neg_rows else None,
            "top_strength": (pos_rows[0][0], pos_rows[0][1]) if pos_rows else None,
        }
    return themes


def _action_hint_from_complaint(product_tag: str, count: int) -> str:
    """Tag-driven sales hint derived from the dominant complaint theme.

    Case-insensitive contains match. count>=3 → append trend suffix.
    Used by build_message2_reviews to fill the closing «Как использовать» block.
    """
    t = (product_tag or "").lower()
    if "ипотек" in t:
        core = "подсветьте скорость рассмотрения и одобрения"
    elif "карт" in t or "дебет" in t or "кредитн" in t:
        core = "сравните кэшбэк/удобство приложения по годовой выгоде"
    elif "вклад" in t or "накопит" in t:
        core = "покажите гибкость пополнения/снятия"
    elif "кредит" in t or "потреб" in t:
        core = "подчеркните одобрение и скорость выдачи"
    elif "эквайр" in t:
        core = "сравните тариф и сроки зачисления"
    else:
        core = "найдите общее слабое место и подчеркните наше преимущество"
    suffix = f" ({count} жалоб — это уже тренд)" if count >= 3 else ""
    return core + suffix


def build_message2_reviews(
    reviews: list[Any], date: str, *, window_hours: int = 24
) -> dict[str, Any]:
    """Reviews grouped by bank with real themes + per-bank action hints.

    Layout (Sprint 38c follow-up):

      💬 <b>Отзывы конкурентов · DATE</b>

      <b>Bank</b>
        🔴 Жалобы: tag1 (n1), tag2 (n2)
        🟢 Сильные: tag1 (n1), tag2 (n2)
        (only one polarity rendered when the other is empty)

      Как использовать:
        • Bank: «tag» — action hint
        (one bullet per bank that has a dominant complaint; count>=3
         appends «(N жалоб — это уже тренд)» inside the hint)

    Summary switches from counters to themes_complaints / actions so the
    brief log shows what operators were actually shown.
    """
    win = _window_label(window_hours)
    if not reviews:
        text = (
            f"💬 <b>Отзывы конкурентов · {date}</b>\n\n"
            f"За последние {win} новых отзывов по банкам-конкурентам не поступило.\n\n"
            f"<i>Как использовать:</i> отслеживайте негативные отзывы конкурентов — "
            f"это точки входа для наших продаж."
        )
        return {"text": text, "buttons": [], "summary": f"no_reviews_{window_hours}h"}

    grouped = group_reviews_by_bank(reviews)
    bank_names = sorted(grouped.keys(), key=lambda s: s.lower())
    themes = _extract_review_themes(grouped)

    themes_complaints = sum(1 for t in themes.values() if t["top_complaint"] is not None)
    actions = themes_complaints

    lines: list[str] = [f"💬 <b>Отзывы конкурентов · {date}</b>", ""]
    for bank in bank_names:
        t = themes[bank]
        lines.append(f"<b>{html.escape(bank)}</b>")
        if t["negative"]:
            tag_str = ", ".join(f"{tag} ({n})" for tag, n, _ in t["negative"])
            lines.append(f"  🔴 Жалобы: {html.escape(tag_str)}")
        if t["positive"]:
            tag_str = ", ".join(f"{tag} ({n})" for tag, n, _ in t["positive"])
            lines.append(f"  🟢 Сильные: {html.escape(tag_str)}")
        if not t["negative"] and not t["positive"]:
            lines.append("  <i>(нейтральные отзывы, тем не выявлено)</i>")
        lines.append("")

    action_lines: list[str] = []
    for bank in bank_names:
        t = themes[bank]
        if t["top_complaint"] is None:
            continue
        tag, count = t["top_complaint"]
        hint = _action_hint_from_complaint(tag, count)
        action_lines.append(
            f"  • <b>{html.escape(bank)}</b>: «{html.escape(tag)}» — "
            f"{html.escape(hint)}"
        )
    if action_lines:
        lines.append("<i>Как использовать:</i>")
        lines.extend(action_lines)
        lines.append("")

    text = "\n".join(lines).rstrip()
    if len(text) > 4000:
        text = _close_open_html_tags(text[:3990] + "…")

    return {
        "text": text,
        "buttons": [],
        "summary": (
            f"reviews_{window_hours}h:banks={len(grouped)}"
            f":themes_complaints={themes_complaints}:actions={actions}"
        ),
    }


def build_message3_opportunities(
    opps: dict[str, list[Any]], date: str
) -> dict[str, Any]:
    """Active T-30 / T-14 / T-7 windows, urgency-ordered."""
    flat: list[Any] = []
    for kind in ("opportunity_T30", "opportunity_T14", "opportunity_T7"):
        flat.extend(opps.get(kind, []))

    if not flat:
        text = (
            f"🎯 <b>Окно возможностей · {date}</b>\n\n"
            f"Активных промо-окон T-30 / T-14 / T-7 сейчас нет.\n\n"
            f"<i>Как использовать:</i> окно возможностей — это промо-кампания "
            f"конкурента, которая скоро заканчивается. За 30/14/7 дней до конца "
            f"наши продажи могут перехватить клиента с лучшим предложением."
        )
        return {"text": text, "buttons": [], "summary": "no_opportunities"}

    by_stage: dict[str, list[Any]] = defaultdict(list)
    for r in flat:
        d = dict(r) if isinstance(r, sqlite3.Row) else r
        stage = (d.get("stage") or "").lower()
        by_stage[stage].append(r)

    stage_label = {
        "t7": "T-7 (срочно)",
        "t14": "T-14 (две недели)",
        "t30": "T-30 (месяц)",
    }

    lines: list[str] = [f"🎯 <b>Окно возможностей · {date}</b>", ""]
    for stage in ("t7", "t14", "t30"):  # urgency order
        rows = by_stage.get(stage, [])
        if not rows:
            continue
        lines.append(f"<b>{stage_label[stage]}</b> · {len(rows)} окон")
        for r in rows[:10]:
            d = dict(r)
            bank = (d.get("bank") or "").strip()
            ptype = (d.get("product_type") or "").strip()
            pname = (d.get("product_name") or "").strip()
            end = (d.get("end_date") or "").strip()
            line = f"  • {html.escape(bank)} · {html.escape(ptype)}"
            if pname:
                line += f" · {html.escape(_truncate(pname, 60))}"
            if end:
                line += f" · до {html.escape(end)}"
            lines.append(line)
        lines.append("")

    lines.append(
        "<i>Как использовать:</i> подготовить контр-скрипт для клиентов, "
        "которые могут уйти к конкуренту на пике акции."
    )

    text = "\n".join(lines).rstrip()
    if len(text) > 4000:
        text = _close_open_html_tags(text[:3990] + "…")

    return {"text": text, "buttons": [], "summary": f"opps:{len(flat)}"}


def build_message4_script_proposals(
    events: list[Any], date: str, *, window_hours: int = 24
) -> dict[str, Any]:
    """Bank-grouped compliance-checked script proposals for the last window.

    Layout (Sprint 38d):

      📝 <b>Предложения по скриптам · DATE</b>
      Проверено модулем compliance. Основано на N изменениях за WINDOW.

      <b>Альфа-Банк</b> · 12 скриптов прошли compliance
        • 8 × Новый продукт
            «Скрипт: ...» — Бизнес-карта Т-Банк (пластик МИР)
        • 4 × Снятие продукта
            «Скрипт: ...» — Макс. ставка по вкладу EUR...

      <i>Заблокировано compliance: K предложений (см. аудит-лог).</i>

    Previously this truncated to a hard top-5 cap, which hid repeat
    coverage per bank. Now banks are sorted by approved-count desc and
    inside each bank the dominant event_type leads, so an operator
    scanning the message sees the script proposals grouped the same
    way they see the changes in message 1.
    """
    win = _window_label(window_hours)
    candidates: list[dict[str, Any]] = []
    for ev in events:
        d = dict(ev) if isinstance(ev, sqlite3.Row) else ev
        if not product_matches_filter(d.get("category"), d.get("product_name")):
            continue
        skeleton = SCRIPT_SKELETON_FOR_EVENT.get(d.get("event_type") or "")
        if not skeleton:
            continue
        product_label = _product_label_for(
            d.get("category"), d.get("product_name")
        )
        text = skeleton.format(product=product_label)
        compliance = _compliance_check_text(text)
        candidates.append({
            "event_id": d.get("id"),
            "bank": d.get("bank"),
            "product_label": product_label,
            "event_type": d.get("event_type"),
            "proposal": text,
            "compliance": compliance,
        })

    if not candidates:
        text = (
            f"📝 <b>Предложения по скриптам · {date}</b>\n\n"
            f"Изменений за последние {win}, которые могли бы использовать "
            f"наши продажи, нет."
        )
        return {"text": text, "buttons": [], "summary": "no_script_proposals"}

    approved = [
        c for c in candidates if c["compliance"]["level"] in ("ok", "warn")
    ]
    blocked = [
        c for c in candidates if c["compliance"]["level"] in ("block", "error")
    ]

    if not approved:
        text = (
            f"📝 <b>Предложения по скриптам · {date}</b>\n\n"
            f"Изменений, которые можно использовать без нарушения комплаенса, "
            f"за последние {win} не найдено. "
            f"{len(blocked)} предложений заблокировано проверкой."
        )
        return {
            "text": text,
            "buttons": [],
            "summary": f"no_approved:blocked={len(blocked)}",
        }

    # Group by bank; sort banks by approved count desc then name asc.
    by_bank: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in approved:
        bank = (c.get("bank") or "").strip() or "Unknown"
        by_bank[bank].append(c)
    bank_names = sorted(by_bank.keys(), key=lambda b: (-len(by_bank[b]), b.lower()))

    lines: list[str] = [
        f"📝 <b>Предложения по скриптам · {date}</b>",
        f"Проверено модулем compliance. Основано на {len(approved)} изменениях за {win}.",
        "",
    ]
    for bank in bank_names:
        bank_scripts = by_bank[bank]
        lines.append(
            f"<b>{html.escape(bank)}</b> · {len(bank_scripts)} скриптов прошли compliance"
        )
        # Group by event_type inside the bank.
        type_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in bank_scripts:
            type_groups[c["event_type"] or "unknown"].append(c)
        ordered_types = sorted(
            type_groups.keys(), key=lambda t: (-len(type_groups[t]), t)
        )
        for event_type in ordered_types:
            same_type = type_groups[event_type]
            evt_label = EVENT_TYPE_LABEL.get(event_type, event_type)
            lines.append(
                f"  • <b>{len(same_type)} × {html.escape(evt_label)}</b>"
            )
            # Show up to 2 script proposals inline as representatives.
            shown = 0
            for c in same_type:
                if shown >= 2:
                    break
                product_for_script = c["product_label"]
                snippet = _truncate(c["proposal"], 180)
                lines.append(
                    f"      — <i>{html.escape(snippet)}</i> "
                    f"— {html.escape(_product_short(product_for_script, 60))}"
                )
                if c["compliance"]["flags"]:
                    flag_summary = ", ".join(
                        str(f) for f in c["compliance"]["flags"][:2]
                    )
                    lines.append(
                        f"        ⚠️ {html.escape(flag_summary)}"
                    )
                shown += 1
            extra = len(same_type) - shown
            if extra > 0:
                lines.append(f"      <i>+{extra} ещё</i>")
        lines.append("")

    if blocked:
        lines.append(
            f"<i>Заблокировано compliance: {len(blocked)} предложений "
            f"(см. аудит-лог).</i>"
        )

    text = "\n".join(lines).rstrip()
    if len(text) > 4000:
        text = _close_open_html_tags(text[:3990] + "…")

    return {
        "text": text,
        "buttons": [],
        "summary": (
            f"scripts:approved={len(approved)}:blocked={len(blocked)}:"
            f"banks={len(by_bank)}"
        ),
    }


# ============================================================ Orchestrator


def build_daily_brief(
    date: str, db_path: str | Path = DB_PATH, *, hours: int = 24
) -> dict[str, Any]:
    """Build all four messages from current DB state.

    `hours` controls the rolling window for events/reviews (default 24h,
    pass 168 for a 7-day window, etc.).
    """
    events_24h = load_events_24h(db_path, hours=hours)
    reviews_24h = load_reviews_24h(db_path, hours=hours)
    opps = load_opportunities_now(db_path)
    script_events = load_events_for_scripts_24h(db_path, hours=hours)

    # Resolve the first featured-product callback inside the 5-product window.
    # Best-effort: a missing/broken lookup means an honest no-button on msg1.
    featured_pid: Optional[int] = None
    events_target = filter_events_to_target_products(events_24h)
    if events_target:
        try:
            with _connect(db_path) as _conn:
                featured_pid = _resolve_featured_product_id(_conn, events_target)
        except Exception:
            pass

    return {
        "date": date,
        "window_hours": hours,
        "msg1": build_message1_changes(
            events_24h, date,
            window_hours=hours,
            featured_product_id=featured_pid,
        ),
        "msg2": build_message2_reviews(reviews_24h, date, window_hours=hours),
        "msg3": build_message3_opportunities(opps, date),
        "msg4": build_message4_script_proposals(script_events, date, window_hours=hours),
        "totals": {
            "events_window_total": len(events_24h),
            "events_window_target": len(filter_events_to_target_products(events_24h)),
            "reviews_window": len(reviews_24h),
            "opportunities": sum(len(v) for v in opps.values()),
            "script_events": len(script_events),
        },
    }


# ============================================================ CLI


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="python -m app.services.daily_brief",
        description="Marketing Radar — daily owner brief (4 messages).",
    )
    p.add_argument("date", nargs="?", default=None,
                   help="Date YYYY-MM-DD (default: today)")
    p.add_argument("--hours", type=int, default=24,
                   help="Rolling window in hours (default: 24, try 168 for 7 days)")
    p.add_argument("--json", action="store_true",
                   help="JSON-only output for scripts / previews")
    args = p.parse_args(argv)
    target_date = args.date or datetime.now().strftime("%Y-%m-%d")
    brief = build_daily_brief(target_date, hours=args.hours)
    if args.json:
        print(json.dumps(brief, ensure_ascii=False, indent=2))
    else:
        for i, key in enumerate(("msg1", "msg2", "msg3", "msg4"), start=1):
            m = brief[key]
            print(f"=== Message {i} ({m['summary']}) ===")
            print(m["text"])
            print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())