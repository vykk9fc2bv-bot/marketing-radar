"""Marketing Radar — Phase 3B script rewriter.

Pure-ish business logic for the Telegram ``/script`` command. Lives in
its own module (mirrors the Phase 3A ``telegram_commands.py`` pattern)
so the dispatcher stays a thin router and these helpers stay
independently unit-testable with a synthetic DB and a fake LLM.

Public surface:

- ``LLMCall`` — type alias ``(system_prompt, user_prompt) -> str``
  for dependency injection. Tests pass a fake LLM; production code
  would pass an HTTP-backed LLM (the project does not depend on a
  specific LLM provider).
- ``stub_llm_call`` — the default placeholder LLM. Returns canned
  HTML for development and tests. Production should pass a real LLM
  through ``generate_scripts(..., llm_call=...)``.
- ``ScriptVariant`` dataclass — one rendered variant with its
  compliance gate result and persisted id.
- ``ScriptResult`` dataclass — the full ``/script`` response: both
  variants, their compliance badges, persisted ids, and the number
  of LLM invocations made (idempotency hit ⇒ 0; cold ⇒ 2).
- ``lookup_existing_scripts(product_id, event_id, db_path)`` —
  fetch the persisted A/B rows for idempotency.
- ``generate_scripts(...)`` — top-level entry. Checks idempotency,
  generates missing variants via LLM, runs ``compliance_check_text``
  on each, and persists them with the right status:
  * ok / warn    → status='ready'
  * block / error → status='compliance_blocked'
  Ready and warn variants are tagged with the generating
  ``created_by_telegram_id`` (auto-save). Block variants stay
  ``compliance_blocked`` until admin/product explicitly marks them
  ``draft`` via ``save_draft``.
- ``save_draft(script_id, db_path)`` — admin/product-only transition
  of a persisted ``compliance_blocked`` row to status='draft'. Idempotent
  (no-op if already 'draft').

The LLM is injected through a parameter, not monkeypatched at module
level, so the helpers are straightforward to test. Caller passes
``llm_call=stub_llm_call`` (or any callable with the same signature)
to generate, or omits it to use the stub default.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from app.config import BASE_DIR
from app.services import compliance_check as cc
from app.services.telegram_commands import compliance_check_text as _compliance_text

LOG = logging.getLogger("marketing_radar.script_rewriter")
LOG.setLevel(logging.INFO)

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"

# Variant identity
VARIANT_A = "A"
VARIANT_B = "B"
VARIANTS = (VARIANT_A, VARIANT_B)

# Tone identity (kept for forward compatibility — A and B currently
# resolve to a fixed tone pair: A=neutral, B=selling).
TONE_NEUTRAL = "neutral"
TONE_SELLING = "selling"

# Status values for the scripts.status column (Phase 8 expanded set).
STATUS_READY = "ready"
STATUS_BLOCKED = "compliance_blocked"
STATUS_DRAFT = "draft"

# Compliance level → script.status
COMPLIANCE_TO_STATUS = {
    "ok": STATUS_READY,
    "warn": STATUS_READY,
    "block": STATUS_BLOCKED,
    "error": STATUS_BLOCKED,
}

# Roles that can promote a compliance_blocked row to draft.
SAVE_DRAFT_ROLES = ("admin", "product")

# Type alias: LLM callable contract. Tests pass a fake; production
# would pass a real HTTP-backed LLM.
LLMCall = Callable[[str, str], str]


# ============================================================ Helpers

def _conn(db_path: Optional[Path] = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or DB_PATH), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _escape_html(s: Optional[str]) -> str:
    """Local HTML escape for the dispatcher's outgoing cards.

    Same rules as telegram_bot.escape_html / telegram_commands._escape_html;
    duplicated intentionally so this module is self-contained.
    """
    if s is None:
        return ""
    return (
        s.replace("&", "&amp;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
         .replace('"', "&quot;")
    )


def _truncate(s: Optional[str], limit: int = 160) -> str:
    if not s:
        return ""
    s = str(s).replace("\n", " ").strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _serialize_flags(compliance: dict) -> str:
    """Serialize compliance flags into a JSON string for storage."""
    flags = compliance.get("flags") or []
    try:
        return json.dumps(flags, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return json.dumps([])


def _serialize_suggestions(compliance: dict) -> str:
    """Serialize compliance suggestions into a JSON string for storage."""
    suggestions = compliance.get("suggestions") or []
    try:
        return json.dumps(suggestions, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return json.dumps([])


# ============================================================ LLM stub

def stub_llm_call(system_prompt: str, user_prompt: str) -> str:
    """Default placeholder LLM.

    Returns plausible HTML for the two variants so the rest of the
    pipeline can be exercised end-to-end without a real model. The
    function signature is the LLM contract; production code should
    replace it with a real HTTP-backed LLM by passing
    ``llm_call=...`` to ``generate_scripts``.

    The stub detects variant + tone hints in the prompt text and
    produces distinguishable HTML. It does NOT call any network
    resource and does NOT use real product data — every call returns
    a deterministic-ish placeholder. This is intentional: the goal
    here is to validate the pipeline, not to generate marketing copy.
    """
    user = user_prompt or ""
    is_selling = "selling" in user.lower() or "B:" in user or "Variant B" in user
    title = "Информационная справка" if not is_selling else "Активное предложение"
    bank = ""
    product = ""
    # Best-effort keyword extraction from the prompt. The stub
    # intentionally tolerates unknown keys (no exception).
    for marker in ("Банк: ", "Bank: "):
        if marker in user:
            tail = user.split(marker, 1)[1]
            bank = tail.split("\n", 1)[0].strip()[:80]
            break
    for marker in ("Продукт: ", "Product: "):
        if marker in user:
            tail = user.split(marker, 1)[1]
            product = tail.split("\n", 1)[0].strip()[:80]
            break
    body_a = (
        f"<b>ℹ️ { _escape_html(title or 'Справка') }</b>\n\n"
        f"🏦 Банк: <i>{_escape_html(bank) or '—'}</i>\n"
        f"📦 Продукт: <i>{_escape_html(product) or '—'}</i>\n\n"
        "По продукту действуют стандартные условия обслуживания. "
        "Актуальные ставки и комиссии — в личном кабинете или "
        "у менеджера. Никаких специальных обещаний доходности."
    )
    body_b = (
        f"<b>🎯 { _escape_html(title or 'Предложение') }</b>\n\n"
        f"🏦 Банк: <i>{_escape_html(bank) or '—'}</i>\n"
        f"📦 Продукт: <i>{_escape_html(product) or '—'}</i>\n\n"
        "Узнайте подробности у менеджера — подберём оптимальные "
        "условия под ваш профиль. Доступны стандартные параметры "
        "обслуживания без специальных обещаний."
    )
    return body_a if not is_selling else body_b


# ============================================================ LLM prompts

def _build_prompt(variant: str, tone: str, bank: str,
                  product_name: str, *, event_id: Optional[int]) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) for one variant.

    The tone is derived from the variant when not provided (A=neutral,
    B=selling). The event_id is included when present so the LLM can
    tailor the script to the triggering event.
    """
    if variant not in VARIANTS:
        raise ValueError(f"variant must be one of {VARIANTS}; got {variant!r}")
    if tone not in (TONE_NEUTRAL, TONE_SELLING):
        raise ValueError(f"tone must be neutral or selling; got {tone!r}")
    system_prompt = (
        "Ты — ассистент банковского продукта. Пиши короткий "
        "Telegram-совместимый HTML-скрипт для команды продаж. "
        "Никогда не обещай гарантированную доходность и не используй "
        "юридически обязывающих формулировок."
    )
    lines = [
        f"Variant {variant}",
        f"Tone: {tone}",
        f"Банк: {bank}",
        f"Продукт: {product_name}",
    ]
    if event_id is not None:
        lines.append(f"Triggering event_id: {int(event_id)}")
    lines.append("")
    lines.append(
        "Верни ТОЛЬКО HTML (без обрамляющих блоков), готовый к "
        "отправке в Telegram parse_mode='HTML'."
    )
    user_prompt = "\n".join(lines)
    return system_prompt, user_prompt


# ============================================================ Dataclasses

@dataclass(frozen=True)
class ScriptVariant:
    variant: str           # 'A' or 'B'
    tone: str              # 'neutral' or 'selling'
    html_body: str
    compliance_level: str  # 'ok' | 'warn' | 'block' | 'error'
    compliance_flags: list[dict]
    compliance_suggestions: list[str]
    status: str            # 'ready' | 'compliance_blocked' | 'draft'
    script_id: Optional[int] = None  # populated after persistence

    def to_dict(self) -> dict:
        return {
            "variant": self.variant,
            "tone": self.tone,
            "html_body": self.html_body,
            "compliance_level": self.compliance_level,
            "compliance_flags": list(self.compliance_flags),
            "compliance_suggestions": list(self.compliance_suggestions),
            "status": self.status,
            "script_id": self.script_id,
        }


@dataclass(frozen=True)
class ScriptResult:
    bank: str
    product_id: Optional[int]
    product_name: str
    event_id: Optional[int]
    variants: dict  # {A: ScriptVariant, B: ScriptVariant}
    saved_ids: dict  # {A: int|None, B: int|None}
    llm_calls: int   # 0 = idempotency hit, 1 = one variant regenerated, 2 = cold

    def to_dict(self) -> dict:
        return {
            "bank": self.bank,
            "product_id": self.product_id,
            "product_name": self.product_name,
            "event_id": self.event_id,
            "variants": {k: v.to_dict() for k, v in self.variants.items()},
            "saved_ids": dict(self.saved_ids),
            "llm_calls": int(self.llm_calls),
        }


# ============================================================ DB ops

def lookup_existing_scripts(
    product_id: Optional[int],
    event_id: Optional[int],
    db_path: Optional[Path] = None,
) -> dict:
    """Return existing variant rows for this (product_id, event_id).

    Output: ``{A: dict|None, B: dict|None}``. ``event_id is None`` is
    treated as "manual" and matches rows with ``event_id IS NULL``.
    Rows with status 'compliance_blocked' or 'ready' or 'draft' all
    count — they are persisted and we should not regenerate.

    If ``product_id`` is None, returns ``{A: None, B: None}`` because
    free-form scripts have no idempotency key.
    """
    if product_id is None:
        return {VARIANT_A: None, VARIANT_B: None}
    conn = _conn(db_path)
    try:
        if event_id is None:
            cur = conn.execute(
                """SELECT id, variant, tone, html_body, compliance_level,
                          compliance_flags, compliance_suggestions, status,
                          bank, product_id, event_id, created_by_telegram_id
                     FROM scripts
                    WHERE product_id = ?
                      AND event_id IS NULL
                      AND variant IN ('A', 'B')""",
                (int(product_id),),
            )
        else:
            cur = conn.execute(
                """SELECT id, variant, tone, html_body, compliance_level,
                          compliance_flags, compliance_suggestions, status,
                          bank, product_id, event_id, created_by_telegram_id
                     FROM scripts
                    WHERE product_id = ?
                      AND event_id = ?
                      AND variant IN ('A', 'B')""",
                (int(product_id), int(event_id)),
            )
        out = {VARIANT_A: None, VARIANT_B: None}
        for row in cur.fetchall():
            d = dict(row)
            v = d.get("variant")
            if v in out:
                out[v] = d
        return out
    finally:
        conn.close()


def _persist_variant(
    *,
    variant: str,
    tone: str,
    bank: str,
    product_id: Optional[int],
    event_id: Optional[int],
    html_body: str,
    compliance_level: str,
    compliance_flags_json: str,
    compliance_suggestions_json: str,
    status: str,
    created_by_telegram_id: Optional[int],
    db_path: Optional[Path] = None,
) -> int:
    """INSERT one script row and return its id.

    The caller is responsible for the partial-unique constraint:
    ``(product_id, event_id, variant)`` for triggered scripts and
    ``(product_id, variant)`` for manual scripts. The idempotency
    check (``lookup_existing_scripts``) is performed BEFORE this
    function is called.
    """
    title = f"Script {variant} for {bank} · {product_id or 'manual'}"
    content = html_body  # legacy column; new dispatcher reads html_body
    now = _now_iso()
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            """INSERT INTO scripts
                   (title, content, version, status,
                    created_by, approved_by, trigger_event,
                    created_at, updated_at,
                    variant, tone, bank, product_id, event_id,
                    html_body, compliance_level,
                    compliance_flags, compliance_suggestions,
                    created_by_telegram_id)
               VALUES (?, ?, 1, ?, NULL, NULL, ?, ?, ?,
                       ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                title,
                content,
                status,
                f"variant_{variant}",
                now,
                now,
                variant,
                tone,
                bank,
                product_id,
                event_id,
                html_body,
                compliance_level,
                compliance_flags_json,
                compliance_suggestions_json,
                created_by_telegram_id,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _row_to_variant(row: dict) -> ScriptVariant:
    """Build a ScriptVariant from a DB row (already loaded)."""
    flags_raw = row.get("compliance_flags") or "[]"
    suggestions_raw = row.get("compliance_suggestions") or "[]"
    try:
        flags = json.loads(flags_raw)
    except (TypeError, ValueError):
        flags = []
    try:
        suggestions = json.loads(suggestions_raw)
    except (TypeError, ValueError):
        suggestions = []
    return ScriptVariant(
        variant=row.get("variant") or "",
        tone=row.get("tone") or "",
        html_body=row.get("html_body") or row.get("content") or "",
        compliance_level=row.get("compliance_level") or "ok",
        compliance_flags=list(flags),
        compliance_suggestions=list(suggestions),
        status=row.get("status") or STATUS_READY,
        script_id=int(row["id"]) if row.get("id") is not None else None,
    )


# ============================================================ Top-level

def generate_scripts(
    bank: str,
    product_name: str,
    *,
    tone: str = TONE_NEUTRAL,
    event_id: Optional[int] = None,
    product_id: Optional[int] = None,
    llm_call: Optional[LLMCall] = None,
    created_by_telegram_id: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> ScriptResult:
    """Render both A/B variants for one bank·product, compliance-gated.

    Idempotency: if BOTH variants already exist (any non-empty status),
    return the persisted rows WITHOUT invoking the LLM. If only one
    variant exists (e.g. cold-cache or partial run), generate ONLY
    the missing variant to honor the UNIQUE constraint and minimize
    LLM spend.

    Returns a ``ScriptResult`` with ``llm_calls`` reflecting the number
    of fresh LLM invocations made (0, 1, or 2).
    """
    if not bank or not isinstance(bank, str):
        raise ValueError("bank must be a non-empty string")
    if not product_name or not isinstance(product_name, str):
        raise ValueError("product_name must be a non-empty string")
    if llm_call is None:
        llm_call = stub_llm_call

    existing = lookup_existing_scripts(product_id, event_id, db_path=db_path)
    variants: dict = {}
    saved_ids: dict = {VARIANT_A: None, VARIANT_B: None}
    llm_calls = 0

    for variant, tone_for_variant in (
        (VARIANT_A, TONE_NEUTRAL),
        (VARIANT_B, TONE_SELLING),
    ):
        row = existing.get(variant)
        if row:
            variants[variant] = _row_to_variant(row)
            saved_ids[variant] = int(row["id"])
            continue
        # Cold path: render + compliance gate + persist
        system_prompt, user_prompt = _build_prompt(
            variant, tone_for_variant, bank, product_name,
            event_id=event_id,
        )
        try:
            html_body = llm_call(system_prompt, user_prompt)
        except Exception as exc:  # noqa: BLE001 — propagate as compliance error
            html_body = (
                f"<i>(ошибка LLM: {_escape_html(str(exc))})</i>"
            )
            compliance_level = "error"
            compliance = {
                "level": "error",
                "flags": [],
                "suggestions": [],
            }
        else:
            llm_calls += 1
            compliance = _compliance_text(html_body, db_path=db_path)
            compliance_level = compliance.get("level") or "error"
        status = COMPLIANCE_TO_STATUS.get(compliance_level, STATUS_BLOCKED)
        script_id: Optional[int] = None
        # Persist all variants (ready/warn/block). The status column
        # tells the dispatcher what to render and whether to expose a
        # SAVE_DRAFT button.
        script_id = _persist_variant(
            variant=variant,
            tone=tone_for_variant,
            bank=bank,
            product_id=product_id,
            event_id=event_id,
            html_body=html_body,
            compliance_level=compliance_level,
            compliance_flags_json=_serialize_flags(compliance),
            compliance_suggestions_json=_serialize_suggestions(compliance),
            status=status,
            created_by_telegram_id=created_by_telegram_id,
            db_path=db_path,
        )
        saved_ids[variant] = script_id
        variants[variant] = ScriptVariant(
            variant=variant,
            tone=tone_for_variant,
            html_body=html_body,
            compliance_level=compliance_level,
            compliance_flags=list(compliance.get("flags") or []),
            compliance_suggestions=list(compliance.get("suggestions") or []),
            status=status,
            script_id=script_id,
        )

    return ScriptResult(
        bank=bank,
        product_id=product_id,
        product_name=product_name,
        event_id=event_id,
        variants=variants,
        saved_ids=saved_ids,
        llm_calls=llm_calls,
    )


def save_draft(script_id: int, db_path: Optional[Path] = None) -> dict:
    """Promote a persisted script row to status='draft'.

    Idempotent: if the row is already 'draft', returns without
    touching the DB. Admin/product-only enforcement happens at the
    handler layer (RBAC); this function does not consult telegram_users.

    Returns ``{"id": int, "status": "draft"}``. Raises ``ValueError``
    if the row does not exist.
    """
    if not isinstance(script_id, int) or script_id <= 0:
        raise ValueError("script_id must be a positive int")
    conn = _conn(db_path)
    try:
        cur = conn.execute(
            "SELECT id, status FROM scripts WHERE id = ?", (int(script_id),)
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(f"script {script_id} not found")
        if row["status"] == STATUS_DRAFT:
            return {"id": int(row["id"]), "status": STATUS_DRAFT}
        conn.execute(
            "UPDATE scripts SET status = ?, updated_at = ? WHERE id = ?",
            (STATUS_DRAFT, _now_iso(), int(script_id)),
        )
        conn.commit()
        return {"id": int(row["id"]), "status": STATUS_DRAFT}
    finally:
        conn.close()


# ============================================================ Formatting helpers

def compliance_badge(level: str) -> str:
    """Map compliance level → Telegram-friendly HTML badge."""
    return {
        "ok": "✅ ok",
        "warn": "⚠️ warn",
        "block": "🚫 block",
        "error": "❌ error",
    }.get(level, f"ℹ️ {level}")


def format_variant_card(v: ScriptVariant, *, show_save_draft: bool = False) -> str:
    """Render one variant as HTML for the /script dispatch.

    Block variants include flags + suggestions and a SAVE_DRAFT hint
    inline (the dispatcher decides whether to attach the actual
    inline-keyboard button via ``show_save_draft``).
    """
    badge = compliance_badge(v.compliance_level)
    parts = [
        f"<b>📜 Variant { _escape_html(v.variant) }</b> "
        f"<i>({_escape_html(v.tone)})</i> — {badge}",
        f"Статус: <b>{_escape_html(v.status)}</b>",
        "",
        v.html_body,
    ]
    if v.compliance_level in ("block", "error") and v.compliance_flags:
        parts.append("")
        parts.append("<b>🚩 Флаги:</b>")
        for flag in v.compliance_flags[:5]:
            cat = _escape_html(flag.get("category") or "")
            fid = _escape_html(flag.get("id") or "?")
            msg = _escape_html(_truncate(flag.get("message"), 140))
            parts.append(f"\n• <i>{cat}</i> <b>{fid}</b>: {msg}")
        if len(v.compliance_flags) > 5:
            parts.append(f"\n<i>… и ещё {len(v.compliance_flags) - 5}.</i>")
    if v.compliance_suggestions:
        parts.append("")
        parts.append("<b>💡 Подсказки:</b>")
        for s in v.compliance_suggestions[:5]:
            parts.append(f"\n• <i>{_escape_html(_truncate(s, 180))}</i>")
    if show_save_draft and v.status == STATUS_BLOCKED:
        parts.append(
            f"\n\n<i>Доступно admin/product: SAVE_DRAFT:{int(v.script_id or 0)}</i>"
        )
    return "\n".join(parts)


def format_script_overview(result: ScriptResult, *,
                           show_save_draft: bool = False) -> str:
    """Top-level header for the /script response."""
    parts = [
        f"<b>📜 Скрипты для {_escape_html(result.bank)} · "
        f"{_escape_html(result.product_name)}</b>",
    ]
    if result.product_id is not None:
        parts.append(f"🆔 product_id: <code>{int(result.product_id)}</code>")
    if result.event_id is not None:
        parts.append(f"⚡ event_id: <code>{int(result.event_id)}</code>")
    parts.append(f"🤖 LLM-вызовов: <b>{int(result.llm_calls)}</b>")
    return "\n".join(parts)


# ============================================================ Inline keyboards

SCRIPT_PICK_PREFIX = "SCRIPT_PICK:"
SAVE_DRAFT_PREFIX = "SAVE_DRAFT:"
MAX_SCRIPT_AMBIGUOUS_KEYBOARD = 8


def format_script_ambiguous_keyboard(matches) -> dict:
    """Inline keyboard for /script with >1 product matches.

    ``matches`` is a list of objects with ``.product_id``, ``.bank``,
    ``.product_name`` (the ``RateMatch`` dataclass from
    telegram_commands satisfies this duck-type; we don't import it to
    keep the module independent).
    """
    rows: list[list[dict]] = []
    for m in matches[:MAX_SCRIPT_AMBIGUOUS_KEYBOARD]:
        bank_short = _truncate(getattr(m, "bank", "") or "", 18)
        name_short = _truncate(getattr(m, "product_name", "") or "", 22)
        label = f"{bank_short} · {name_short}"
        pid = int(getattr(m, "product_id"))
        rows.append([{
            "text": label,
            "callback_data": f"{SCRIPT_PICK_PREFIX}{pid}",
        }])
    return {"inline_keyboard": rows}


def format_save_draft_keyboard(script_id: int) -> dict:
    """Inline keyboard carrying the SAVE_DRAFT action for one variant."""
    return {"inline_keyboard": [[{
        "text": "📝 SAVE_DRAFT (admin/product)",
        "callback_data": f"{SAVE_DRAFT_PREFIX}{int(script_id)}",
    }]]}