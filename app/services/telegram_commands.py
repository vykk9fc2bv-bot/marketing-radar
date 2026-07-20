"""Marketing Radar — Phase 3A Telegram bot command helpers.

Pure-ish business-logic layer for /rate, /alert, /compliance. Kept out
of `telegram_bot.py` so the dispatcher stays a thin router and the
helpers stay independently unit-testable with a synthetic DB.

Public surface (consumed by telegram_bot.py and tests):

- ``RATE_PICK_PREFIX`` — collision-free callback prefix for inline
  disambiguation keyboards (``RATE_PICK:<product_id>:<source>``).
- ``lookup_rate(query, db_path)`` — match by bank name OR product
  name. Returns a ``RateMatch`` list (may be empty / single / many).
- ``format_rate_card(product, history, db_path)`` — single-product
  HTML card with up to 5 most recent product_changes rows.
- ``format_rate_ambiguous_keyboard(matches, page=0)`` — inline
  keyboard for N>1 matches (no silent first-result).
- ``recent_alerts(bank, severity, limit, offset, db_path)`` — JOIN
  alerts + product_changes, optional filters, role-aware (callers
  may pass role-based visibility — currently identical for all
  roles, kept open for future RBAC).
- ``format_alert_card(alert)`` — single-alert HTML card.
- ``compliance_check_text(text, db_path)`` — thin wrapper around
  ``compliance_check.check_text`` that catches validation errors
  and returns a structured error envelope.
- ``format_compliance_card(result)`` — HTML card with level,
  categories count, top flags (max 5), suggestions, disclaimer,
  rule_count, checked_at.

All helpers escape user-supplied strings before they reach the
formatter, because format_* functions emit HTML for Telegram's
parse_mode="HTML". NEVER trust caller escape discipline.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from app.config import BASE_DIR
from app.services import compliance_check as cc

LOG = logging.getLogger("marketing_radar.telegram_commands")
LOG.setLevel(logging.INFO)

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"
RATE_PICK_PREFIX = "RATE_PICK:"
ALERT_PAGE_PREFIX = "ALERT_PAGE:"
MAX_ALERTS_PER_PAGE = 5
MAX_HISTORY_PER_PRODUCT = 5
MAX_AMBIGUOUS_KEYBOARD = 8  # keep the inline keyboard readable

VALID_SEVERITIES = ("info", "warning", "critical")
VALID_ROLES = ("admin", "product", "sales", "marketing")


# ============================================================ Helpers

def _conn(db_path: Optional[Path] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _escape_html(s: Optional[str]) -> str:
    """Telegram HTML escape — kept locally so this module is independent.

    Same rules as telegram_bot.escape_html. Duplicated on purpose:
    keeping helpers self-contained avoids an import cycle between
    telegram_bot (the dispatcher) and this command layer.
    """
    if s is None:
        return ""
    return (
        s.replace("&", "&amp;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
         .replace('"', "&quot;")
    )


def _truncate(s: Optional[str], limit: int = 120) -> str:
    if not s:
        return ""
    s = str(s).replace("\n", " ").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


# ============================================================ /rate

@dataclass(frozen=True)
class RateMatch:
    """One row of /rate lookup result."""
    product_id: int
    bank: str
    category: str
    product_name: str
    rate: Optional[float]
    conditions: Optional[str]
    segment: Optional[str]
    source: Optional[str]
    updated_at: Optional[str]
    matched_on: str  # "bank" | "product" | "both"


def lookup_rate(query: str, db_path: Optional[Path] = None) -> list[RateMatch]:
    """Match by bank_name OR product_name (case-insensitive LIKE).

    Returns 0..N matches. Single-result callers should still inspect
    the count to avoid showing ambiguous results as authoritative.
    Empty string or whitespace-only query returns [].

    Implementation note: SQLite's built-in ``LOWER()`` is ASCII-only
    on the Python 3.9 build that ships with this project (cyrillic
    bank / product names round-trip unchanged). We do the case-fold
    in Python via ``str.casefold()`` so the match is Unicode-correct
    on the deploy host as well as on developer Macs.
    """
    if not query or not query.strip():
        return []
    q_cf = query.strip().casefold()
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            """SELECT id, bank_name, category, product_name, rate, conditions,
                      segment, source, updated_at
                 FROM products"""
        )
        rows = cur.fetchall()
    finally:
        conn.close()
    matches: list[RateMatch] = []
    for row in rows:
        bank = row["bank_name"] or ""
        product = row["product_name"] or ""
        bank_hit = q_cf in bank.casefold()
        product_hit = q_cf in product.casefold()
        if not (bank_hit or product_hit):
            continue
        if bank_hit and product_hit:
            matched_on = "both"
        elif bank_hit:
            matched_on = "bank"
        else:
            matched_on = "product"
        matches.append(
            RateMatch(
                product_id=int(row["id"]),
                bank=bank,
                category=row["category"] or "",
                product_name=product,
                rate=row["rate"],
                conditions=row["conditions"],
                segment=row["segment"],
                source=row["source"],
                updated_at=row["updated_at"],
                matched_on=matched_on,
            )
        )
    # Sort: "both" first, then bank, then product; alpha within tier.
    tier = {"both": 0, "bank": 1, "product": 2}
    matches.sort(key=lambda m: (tier.get(m.matched_on, 3), m.bank, m.product_name))
    return matches[:25]


def _rate_history_rows(product_id: int, db_path: Optional[Path],
                       limit: int = MAX_HISTORY_PER_PRODUCT) -> list[dict]:
    """Last N product_changes for one product_id."""
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            """SELECT change_type, old_value, new_value, snapshot_date,
                      detected_at, source
                 FROM product_changes
                WHERE product_id = ?
                ORDER BY detected_at DESC, id DESC
                LIMIT ?""",
            (int(product_id), int(limit)),
        )
        return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def _product_by_id(product_id: int, db_path: Optional[Path]) -> Optional[RateMatch]:
    """Lookup a single product by primary key (used by RATE_PICK callback).

    Returns None if the product no longer exists in the catalog
    (the caller renders an honest "removed" message instead of a
    silent first-result pick).
    """
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            """SELECT id, bank_name, category, product_name, rate, conditions,
                      segment, source, updated_at
                 FROM products WHERE id = ?""",
            (int(product_id),),
        )
        row = cur.fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return RateMatch(
        product_id=int(row["id"]),
        bank=row["bank_name"] or "",
        category=row["category"] or "",
        product_name=row["product_name"] or "",
        rate=row["rate"],
        conditions=row["conditions"],
        segment=row["segment"],
        source=row["source"],
        updated_at=row["updated_at"],
        matched_on="product",
    )


def format_rate_card(product: RateMatch,
                     history: Optional[list[dict]] = None,
                     db_path: Optional[Path] = None) -> str:
    """Render a single /rate result as HTML. No inline markup."""
    if history is None:
        history = _rate_history_rows(product.product_id, db_path)

    rate_str = "—" if product.rate is None else f"{product.rate:g}%"
    conditions_short = _truncate(product.conditions, 200)
    parts = [
        f"<b>📊 { _escape_html(product.bank)} · "
        f"{_escape_html(product.product_name)}</b>",
        f"🏷 Категория: <i>{_escape_html(product.category) or '—'}</i>",
        f"📈 Ставка: <b>{_escape_html(rate_str)}</b>",
        f"👥 Сегмент: <i>{_escape_html(product.segment) or '—'}</i>",
        f"📦 Источник: <i>{_escape_html(product.source) or '—'}</i>",
    ]
    if product.updated_at:
        parts.append(f"🕒 Обновлено: <i>{_escape_html(product.updated_at)}</i>")
    if conditions_short:
        parts.append(
            f"\n📝 Условия: <i>{_escape_html(conditions_short)}</i>"
        )
    if not history:
        parts.append("\n<i>История изменений пока пуста.</i>")
    else:
        parts.append(f"\n<b>📜 Последние изменения ({len(history)}):</b>")
        for entry in history:
            ct = entry.get("change_type") or "?"
            old = _truncate(entry.get("old_value"), 60) or "—"
            new = _truncate(entry.get("new_value"), 60) or "—"
            when = _truncate(entry.get("detected_at"), 19) or "—"
            parts.append(
                f"\n• <i>{_escape_html(when)}</i> "
                f"<b>{_escape_html(ct)}</b>: "
                f"{_escape_html(old)} → {_escape_html(new)}"
            )
    return "\n".join(parts)


def format_rate_ambiguous_keyboard(matches: list[RateMatch],
                                   page: int = 0) -> dict:
    """Inline keyboard for /rate with >1 matches.

    Up to ``MAX_AMBIGUOUS_KEYBOARD`` entries. Multi-page support
    is delegated to ``format_rate_ambiguous`` (the caller decides
    whether to paginate via the ALERT_PAGE_PREFIX callback). For
    Phase 3A we cap at the first page to keep handlers simple.
    """
    rows: list[list[dict]] = []
    for m in matches[:MAX_AMBIGUOUS_KEYBOARD]:
        bank_short = _truncate(m.bank, 18)
        name_short = _truncate(m.product_name, 22)
        label = f"{bank_short} · {name_short}"
        rows.append([{
            "text": label,
            "callback_data": f"{RATE_PICK_PREFIX}{int(m.product_id)}",
        }])
    return {"inline_keyboard": rows}


def format_rate_ambiguous(matches: list[RateMatch]) -> str:
    """Render the 'multiple matches' preamble + count.

    The keyboard itself is returned separately via
    ``format_rate_ambiguous_keyboard``.
    """
    count = len(matches)
    sample = matches[:5]
    parts = [
        f"<b>🔎 Найдено {count} совпадений</b> — выбери нужное:",
    ]
    for m in sample:
        rate_str = "—" if m.rate is None else f"{m.rate:g}%"
        parts.append(
            f"\n• <i>#{int(m.product_id)}</i> "
            f"<b>{_escape_html(m.bank)}</b> · "
            f"{_escape_html(m.product_name)} — {_escape_html(rate_str)}"
            f" <i>({_escape_html(m.matched_on)})</i>"
        )
    if count > 5:
        parts.append(f"\n<i>… и ещё {count - 5}.</i>")
    return "\n".join(parts)


# ============================================================ /alert

def recent_alerts(
    bank: Optional[str] = None,
    severity: Optional[str] = None,
    *,
    role: Optional[str] = None,  # noqa: ARG001 — reserved for future RBAC
    limit: int = MAX_ALERTS_PER_PAGE,
    offset: int = 0,
    db_path: Optional[Path] = None,
) -> dict:
    """Recent alerts joined with product_changes lineage.

    Filters: bank (LIKE), severity (exact). role is accepted but
    currently a no-op (all four roles see the same alerts in
    Phase 3A). Returns::

        {
            "total": <int>,
            "items": [<dict>, ...],
            "limit": <int>,
            "offset": <int>,
        }

    Each item carries id, severity, message, bank, change_type,
    snapshot_date, detected_at, acknowledged. ``acknowledged`` is
    normalized to bool for callers.
    """
    if limit < 1:
        limit = 1
    if limit > 50:
        limit = 50
    if offset < 0:
        offset = 0
    if severity and severity not in VALID_SEVERITIES:
        # Silently normalize unknown severities to "all" — never raise
        # to the Telegram user mid-handler.
        severity = None

    where: list[str] = []
    params: list[Any] = []
    if bank:
        where.append("LOWER(pc.bank) LIKE LOWER(?)")
        params.append(f"%{bank.strip()}%")
    if severity:
        where.append("a.severity = ?")
        params.append(severity)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    conn = _conn(db_path)
    try:
        # Always LEFT JOIN: the WHERE clause may reference pc.bank
        # even when no other filter is present, and a missing JOIN
        # would otherwise raise "no such column: pc.bank".
        cur = conn.execute(
            f"SELECT COUNT(*) FROM alerts a "
            f"LEFT JOIN product_changes pc ON pc.id = a.change_id "
            f"{where_sql}",
            params,
        )
        total = int(cur.fetchone()[0])
        cur = conn.execute(
            f"""SELECT a.id, a.severity, a.message, a.acknowledged,
                       a.created_at,
                       pc.bank, pc.product_name, pc.change_type,
                       pc.snapshot_date, pc.detected_at
                  FROM alerts a
                  LEFT JOIN product_changes pc ON pc.id = a.change_id
                  {where_sql}
                 ORDER BY a.id DESC
                 LIMIT ? OFFSET ?""",
            params + [int(limit), int(offset)],
        )
        rows = []
        for r in cur.fetchall():
            d = dict(r)
            d["acknowledged"] = bool(d.get("acknowledged"))
            rows.append(d)
    finally:
        conn.close()
    return {"total": total, "items": rows, "limit": limit, "offset": offset}


def format_alert_card(alert: dict) -> str:
    """Single-alert HTML card."""
    severity_icon = {"info": "ℹ️", "warning": "⚠️", "critical": "🔴"}.get(
        alert.get("severity"), "ℹ️",
    )
    severity_label = alert.get("severity") or "info"
    message = _escape_html(alert.get("message") or "")
    bank = _escape_html(alert.get("bank") or "—")
    ct = _escape_html(alert.get("change_type") or "—")
    when = _escape_html(_truncate(alert.get("detected_at"), 19) or "—")
    ack = "✅ прочитано" if alert.get("acknowledged") else "🆕 не прочитано"
    return (
        f"<b>{severity_icon} Алерты</b>\n\n"
        f"📨 <b>#{int(alert.get('id', 0))}</b> · "
        f"<i>{_escape_html(severity_label)}</i>\n"
        f"{message}\n\n"
        f"🏦 {bank} · <i>{ct}</i>\n"
        f"🕒 {when}\n"
        f"👁 {ack}"
    )


def format_alerts_overview(result: dict, *, bank: Optional[str] = None,
                           severity: Optional[str] = None) -> str:
    """Multi-alert preamble + count + per-item lines."""
    total = int(result.get("total", 0))
    items = list(result.get("items", []))
    if not items:
        filters = []
        if bank:
            filters.append(f"банк <i>{_escape_html(bank)}</i>")
        if severity:
            filters.append(f"severity <i>{_escape_html(severity)}</i>")
        suffix = f" ({', '.join(filters)})" if filters else ""
        return f"<b>📨 Алерты</b>{_escape_html(suffix)}: пусто."
    severity_breakdown: dict[str, int] = {}
    for it in items:
        sev = it.get("severity") or "info"
        severity_breakdown[sev] = severity_breakdown.get(sev, 0) + 1
    breakdown = ", ".join(
        f"{k}: {v}" for k, v in sorted(severity_breakdown.items())
    )
    filters = []
    if bank:
        filters.append(f"банк <i>{_escape_html(bank)}</i>")
    if severity:
        filters.append(f"severity <i>{_escape_html(severity)}</i>")
    suffix = f" · {', '.join(filters)}" if filters else ""
    parts = [
        f"<b>📨 Алерты</b>{_escape_html(suffix)}",
        f"<i>Всего: {total}, на странице: {len(items)} ({breakdown})</i>",
    ]
    for it in items:
        severity_icon = {"info": "ℹ️", "warning": "⚠️", "critical": "🔴"}.get(
            it.get("severity"), "ℹ️",
        )
        ack = "✅" if it.get("acknowledged") else "🆕"
        when = _escape_html(_truncate(it.get("detected_at"), 16) or "—")
        msg = _escape_html(_truncate(it.get("message"), 140) or "")
        parts.append(
            f"\n{severity_icon} <b>#{int(it.get('id', 0))}</b> {ack} "
            f"<i>{when}</i>\n{msg}"
        )
    if total > len(items):
        next_offset = int(result.get("offset", 0)) + len(items)
        # Page number uses the effective page size (limit), not the
        # partial-page len(items), otherwise a tail page mislabels
        # itself as the next full page.
        page_size = max(int(result.get("limit", MAX_ALERTS_PER_PAGE)), 1)
        page_no = next_offset // page_size + 1
        parts.append(
            f"\n<i>Стр. {page_no}. "
            f"Показать ещё: <code>/alert "
            f"{bank or ''} {severity or ''} {next_offset}</code></i>"
        )
    return "\n".join(parts)


# ============================================================ /compliance

def compliance_check_text(text: str,
                          db_path: Optional[Path] = None
                          ) -> dict[str, Any]:
    """Wrap compliance_check.check_text with a structured error envelope.

    A bad call (empty / too long / non-string) never raises out of
    the Telegram handler — instead we return a dict with
    ``level="error"`` and a localized message the caller can format.
    """
    if not isinstance(text, str):
        return {
            "level": "error",
            "error": "empty_or_invalid",
            "message": "compliance: передан не текст",
        }
    stripped = text.strip()
    if not stripped:
        return {
            "level": "error",
            "error": "empty",
            "message": "compliance: пустой текст",
        }
    if len(stripped) > 100_000:
        return {
            "level": "error",
            "error": "too_long",
            "message": "compliance: текст > 100000 символов",
        }
    try:
        return cc.check_text(stripped)
    except (ValueError, FileNotFoundError) as exc:
        return {
            "level": "error",
            "error": "engine_error",
            "message": f"compliance: {exc}",
        }


def format_compliance_card(result: dict[str, Any]) -> str:
    """Render compliance result as HTML. Tolerates error envelopes."""
    if result.get("level") == "error":
        return (
            f"⚠️ <b>Compliance pre-check</b>\n\n"
            f"❌ Не получилось: <i>{_escape_html(result.get('message', ''))}</i>"
        )
    level = result.get("level") or "ok"
    icon = {"ok": "✅", "warn": "⚠️", "block": "🛑"}.get(level, "ℹ️")
    categories = result.get("categories") or {}
    cat_line = ", ".join(
        f"{k}: {v}" for k, v in categories.items() if v
    ) or "0"
    flags = list(result.get("flags") or [])
    suggestions = list(result.get("suggestions") or [])
    rule_count = result.get("rule_count", 0)
    checked_at = result.get("checked_at") or ""
    disclaimer = result.get("disclaimer") or ""
    parts = [
        f"<b>{icon} Compliance pre-check</b> — уровень <b>{_escape_html(level)}</b>",
        f"📚 Категории: <i>{_escape_html(cat_line)}</i>",
        f"🧮 Правил в движке: <b>{int(rule_count)}</b>",
    ]
    if checked_at:
        parts.append(f"🕒 Проверено: <i>{_escape_html(checked_at)}</i>")
    if flags:
        parts.append(f"\n<b>🚩 Флаги ({len(flags)}):</b>")
        for flag in flags[:5]:
            level_icon = {"warn": "⚠️", "block": "🛑"}.get(flag.get("level"), "ℹ️")
            cat = _escape_html(flag.get("category") or "")
            msg = _escape_html(_truncate(flag.get("message"), 140))
            parts.append(
                f"\n{level_icon} <i>{cat}</i> "
                f"<b>{_escape_html(flag.get('id') or '?')}</b>: {msg}"
            )
        if len(flags) > 5:
            parts.append(f"\n<i>… и ещё {len(flags) - 5} флагов.</i>")
    else:
        parts.append("\n<i>Нарушений не найдено.</i>")
    if suggestions:
        parts.append("\n<b>💡 Подсказки:</b>")
        for s in suggestions[:5]:
            parts.append(f"\n• <i>{_escape_html(_truncate(s, 180))}</i>")
    if disclaimer:
        parts.append(f"\n\n<i>{_escape_html(disclaimer)}</i>")
    return "\n".join(parts)


# ============================================================ CLI

def _build_parser():
    import argparse
    p = argparse.ArgumentParser(
        prog="python -m app.services.telegram_commands",
        description="Marketing Radar — Phase 3A bot command helpers.",
    )
    sub = p.add_subparsers(dest="cmd", required=False)

    p_rate = sub.add_parser("rate", help="Lookup products by bank or name")
    p_rate.add_argument("query")

    p_alert = sub.add_parser("alert", help="List recent alerts")
    p_alert.add_argument("--bank", default=None)
    p_alert.add_argument("--severity", choices=VALID_SEVERITIES, default=None)
    p_alert.add_argument("--limit", type=int, default=MAX_ALERTS_PER_PAGE)

    p_comp = sub.add_parser("compliance", help="Compliance pre-check")
    p_comp.add_argument("text")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.cmd == "rate":
        matches = lookup_rate(args.query)
        print(json.dumps(
            [m.__dict__ for m in matches],
            ensure_ascii=False, indent=2,
        ))
        return 0
    if args.cmd == "alert":
        result = recent_alerts(
            bank=args.bank,
            severity=args.severity,
            limit=args.limit,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "compliance":
        result = compliance_check_text(args.text)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    _build_parser().print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())