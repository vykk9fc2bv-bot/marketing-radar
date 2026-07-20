"""Marketing Radar — Phase 9 role-targeted push notifications.

Pure-func dispatcher that turns the daily pipeline output (events,
opportunities, win-back actions, compliance blocks) into Telegram push
messages routed by role, with idempotency at the DB level.

Public surface:

  classify_event_to_kind(event_row)       — event_type → notification_kind
  recipients_for(notification_kind, ...)  — routing matrix → telegram_id list
  build_message(kind, item_row)           — {text, buttons}
  should_digest(items, threshold=10)      — bool
  format_digest(kind, items, date, role)  — {text, buttons}
  dispatch(kind, event_row, transport_send=...) — single-item path
  dispatch_digest(kind, items, date, transport_send=...) — digest path
  telegram_bot_id_for_kind(kind)          — bot identity (one bot for now)
  cumulative_for_date(date)               — orchestrator: gather + dispatch

All outbound delivery goes through ``transport_send`` — a callable
``(chat_id, text, **kwargs) -> dict`` injected by the caller. Tests use
an in-memory recorder; the daily_chain wires ``TelegramTransport.send_message``
in production.

Dedup contract: UNIQUE INDEX ``idx_event_notif_dedup(event_id, notification_kind,
telegram_id)``. Every dispatch INSERTs first and only sends on success; an
existing row short-circuits the send. Status is 'sent' / 'skipped' / 'failed'
/ 'digest'; failure rows still record the error string for forensics.
"""
from __future__ import annotations

import argparse  # noqa: E402  (used inside main)
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from app.config import BASE_DIR, APP_VERSION

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"

# ============================================================ Constants

# The full set of kinds the schema CHECK constraint allows.
NOTIFICATION_KINDS = (
    "rate_hike",
    "rate_cut",
    "new_product",
    "product_discontinued",
    "negative_sentiment_spike",
    "opportunity_T30",
    "opportunity_T14",
    "opportunity_T7",
    "promo_ending",
    "win_back",
    "compliance_block",
    # Sprint 45 #1 — per-event winner-push for Lite A/B. ``event_id`` is the
    # audit_log row id written by app.main.lite_ab_set_winner; the UNIQUE
    # dedup index (event_id, notification_kind, telegram_id) prevents a
    # second push for the same winner-set event.
    "lite_ab_winner",
)

# Routing matrix: each kind lists the roles whose active users receive it.
# Admin is intentionally explicit per kind (not "admin gets everything"),
# so a 4×11 = 44-case test can verify exact membership. Production
# monitoring wants admin in the loop on every actionable item; we keep
# it in every matrix row accordingly.
ROUTING_MATRIX: dict[str, tuple[str, ...]] = {
    "rate_hike": ("admin", "product", "marketing"),
    "rate_cut": ("admin", "product", "marketing"),
    "new_product": ("admin", "product", "marketing"),
    "product_discontinued": ("admin", "product"),
    "negative_sentiment_spike": ("admin", "marketing"),
    "opportunity_T30": ("admin", "product", "marketing"),
    "opportunity_T14": ("admin", "product", "marketing"),
    "opportunity_T7": ("admin", "product", "sales", "marketing"),
    "promo_ending": ("admin", "sales", "marketing"),
    "win_back": ("admin", "sales"),
    "compliance_block": ("admin",),
    # Sprint 45 #1: same 3-role audience as new_product / rate_hike —
    # a winner-set is an actionable decision that product (own the variant)
    # and marketing (track A/B outcomes) both need to see.
    "lite_ab_winner": ("admin", "product", "marketing"),
}

# Maps event_detector.event_type → notification_kind. Single-item path uses this.
EVENT_TYPE_TO_KIND: dict[str, str] = {
    "rate_hike": "rate_hike",
    "rate_cut": "rate_cut",
    "new_product_launched": "new_product",
    "product_discontinued": "product_discontinued",
    "cashback_changed": "new_product",  # taxonomy: cashback tweaks are new-product-ish
    "promo_ending_soon": "promo_ending",
    "negative_sentiment_spike": "negative_sentiment_spike",
}

# Pseudo-event-id namespaces (always negative to avoid collision with real
# positive events.id). Used by digest + opportunity/win_back/compliance rows.
NEG_PROMO = -1_000_000
NEG_WINBACK = -2_000_000
NEG_SCRIPT = -3_000_000
NEG_DIGEST_BASE = -9_000_000_000

# Telegram HTML helpers — re-use the same escaping the dispatcher uses.
DEFAULT_TRANSPORT_SENDER_NAME = "radar"

# The daily owner brief is one four-message batch, not one message per event.
# These keys are also the stable idempotency dimensions for the brief outbox.
DAILY_BRIEF_MESSAGE_KINDS: tuple[tuple[str, str], ...] = (
    ("msg1", "changes"),
    ("msg2", "reviews"),
    ("msg3", "opportunities"),
    ("msg4", "scripts"),
)
DAILY_BRIEF_RECIPIENT_ROLES = ("admin",)
DAILY_BRIEF_STATUS_VALUES = (
    "pending", "sent", "simulated", "failed", "send_unknown", "skipped",
)


# ============================================================ Pure helpers


def escape_html(text: str) -> str:
    """Mirror telegram_bot.escape_html. Independent copy keeps this module
    import-safe for tests that do not pull the dispatcher."""
    if text is None:
        return ""
    return (
        str(text).replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def chunk_text(text: str, *, limit: int = 4000) -> list[str]:
    """Telegram safe-length chunking. The bot's chunk_text preserves more
    structure; for Phase 9 plain-text blocks this is enough."""
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    return [text[i : i + limit] for i in range(0, len(text), limit)]


def classify_event_to_kind(event_row: dict[str, Any] | sqlite3.Row) -> str:
    """Map an events-table row → notification_kind.

    Unknown event_types return "" (empty string). The caller treats that
    as "no notification" rather than raising — the daily chain must never
    halt because a detector added a new event_type without notification.

    Accepts both sqlite3.Row and plain dict; for Row we read via subscript
    because Row has no .get(). None is also accepted as a graceful
    no-op input.
    """
    if event_row is None:
        return ""
    et: Any = ""
    if isinstance(event_row, dict):
        et = event_row.get("event_type") or ""
    else:
        # sqlite3.Row is a tuple subclass; subscript works for both Row and
        # bare tuples (when the query uses row_factory). .get() does not.
        try:
            et = event_row["event_type"]
        except (KeyError, IndexError, TypeError):
            et = ""
    return EVENT_TYPE_TO_KIND.get(str(et), "")


def recipients_for(
    notification_kind: str,
    *,
    db_path: str | Path = DB_PATH,
    roles_override: Optional[Iterable[str]] = None,
) -> list[sqlite3.Row]:
    """Resolve recipients for ``notification_kind``.

    Returns rows with ``telegram_id`` + ``role`` fields. Uses the
    ``telegram_auth.list_active_users_by_roles`` allowlist + the
    ``ROUTING_MATRIX`` here. ``roles_override`` exists for tests.
    """
    from app.services.telegram_auth import list_active_users_by_roles

    if notification_kind not in ROUTING_MATRIX:
        return []
    matrix_roles = set(ROUTING_MATRIX[notification_kind])
    if roles_override is not None:
        # Override is an INTERSECTION filter — it narrows the role set but
        # never widens past the routing matrix. That keeps override safe for
        # production digest loops (one role at a time) while preventing an
        # accidental "send everything to marketing" footgun.
        roles = tuple(r for r in roles_override if r in matrix_roles)
    else:
        roles = ROUTING_MATRIX[notification_kind]
    if not roles:
        return []
    users = list_active_users_by_roles(list(roles), db_path=db_path)
    # Materialise as plain dicts — sqlite3.Row is a tuple subclass and its
    # constructor does not accept a single dict argument; using dicts keeps
    # the downstream code (`r["telegram_id"]`, `r["role"]`) uniform across
    # the codebase and avoids the 2-arg Row() trap.
    return [
        {
            "telegram_id": int(u.telegram_id),
            "role": u.role,
            "username": u.username,
            "full_name": u.full_name,
        }
        for u in users
    ]


def build_message(
    notification_kind: str,
    item_row: dict[str, Any] | sqlite3.Row,
    *,
    db_path: str | Path = DB_PATH,
) -> dict[str, Any]:
    """Render a single-item push message + (optional) inline buttons.

    Returns ``{"text": str, "buttons": list[dict], "summary": str}``.

    For ``negative_sentiment_spike`` the message is enriched with a
    'themes + snippets' tail sourced from ``sentiment_signals`` rows in
    the event's [anchor_date - lookback_days, anchor_date] window for the
    same bank — the metric-only line is a useful alert but tells the
    recipient nothing about WHAT customers actually wrote. ``db_path``
    is opt-in for tests; production callers leave it unset.
    """
    d = dict(item_row) if isinstance(item_row, sqlite3.Row) else item_row or {}
    bank = (d.get("bank") or d.get("competitor_bank") or "").strip()
    product = (d.get("product_name") or d.get("product_type") or "").strip()
    severity = (d.get("severity") or "info").lower()
    raw_message = (d.get("message") or "").strip()
    icon = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}.get(severity, "ℹ️")

    # Telegram limits outbound text to 4096 chars. Truncate each component
    # proportionally so the final card stays under the limit even when
    # bank/product/message are all adversarial 5000-char strings.
    MAX_TEXT_LEN = 4096
    # Rough budget split: title 80, bank 80, product 80, message gets the rest.
    TITLE_BUDGET = 80
    BANK_BUDGET = 80
    PRODUCT_BUDGET = 80
    if len(bank) > BANK_BUDGET:
        bank = bank[: max(0, BANK_BUDGET - 1)] + "…"
    if len(product) > PRODUCT_BUDGET:
        product = product[: max(0, PRODUCT_BUDGET - 1)] + "…"
    msg_budget = max(
        0,
        MAX_TEXT_LEN - TITLE_BUDGET - len(bank) - len(product),
    )
    if len(raw_message) > msg_budget:
        raw_message = raw_message[: max(0, msg_budget - 1)] + "…"

    title_map = {
        "rate_hike": f"{icon} Повышение ставки",
        "rate_cut": f"{icon} Снижение ставки",
        "new_product": f"{icon} Новый продукт",
        "product_discontinued": f"{icon} Продукт снят",
        "negative_sentiment_spike": f"{icon} Всплеск негативных отзывов",
        "opportunity_T30": f"{icon} Окно возможностей: T-30",
        "opportunity_T14": f"{icon} Окно возможностей: T-14",
        "opportunity_T7": f"{icon} Окно возможностей: T-7 (срочно)",
        "promo_ending": f"{icon} Акция заканчивается",
        "win_back": f"{icon} Win-back окно",
        "compliance_block": f"🚫 Compliance-блок",
        # Sprint 45 #1: per-event winner-push for Lite A/B.
        "lite_ab_winner": f"{icon} Lite A/B: выбран winner",
    }
    title = title_map.get(notification_kind, f"{icon} Уведомление")

    parts: list[str] = [title]
    if bank:
        parts.append(f"<b>{escape_html(bank)}</b>")
    if product:
        parts.append(escape_html(product))
    if raw_message:
        parts.append(escape_html(raw_message))
    text = "\n".join(p for p in parts if p)

    buttons: list[dict] = []
    if notification_kind in {"opportunity_T30", "opportunity_T14", "opportunity_T7"}:
        buttons.append({"text": "📋 Скрипты", "callback_data": _callback_data("SCRIPT", bank)})
        buttons.append({"text": "📊 История", "callback_data": _callback_data("RATE", bank)})
    elif notification_kind in {"rate_hike", "rate_cut", "new_product", "product_discontinued"}:
        buttons.append({"text": "📊 Подробнее", "callback_data": _callback_data("RATE", bank)})
    elif notification_kind == "promo_ending":
        buttons.append({"text": "🎯 Win-back", "callback_data": _callback_data("SCRIPT", bank)})
    elif notification_kind == "compliance_block":
        buttons.append({"text": "📜 Скрипт", "callback_data": _callback_data("SCRIPT", bank)})

    summary = title.split(" ", 1)[-1] if title else notification_kind

    # Sprint 45 #2: enrich negative_sentiment_spike with the actual review
    # themes + snippets so the recipient sees WHAT customers wrote, not
    # only the metric. Helper degrades silently on a missing table,
    # malformed anchor_date, or empty window — metric-only stays useful.
    if notification_kind == "negative_sentiment_spike" and bank:
        payload: dict[str, Any] = {}
        payload_raw = d.get("payload_json")
        if payload_raw:
            try:
                payload = (
                    json.loads(payload_raw)
                    if isinstance(payload_raw, str)
                    else dict(payload_raw)
                )
            except (json.JSONDecodeError, TypeError, ValueError):
                payload = {}
        try:
            lookback_days = int(payload.get("lookback_days") or 7)
        except (TypeError, ValueError):
            lookback_days = 7
        anchor_date = str(d.get("anchor_date") or "")
        themes_block = _format_negative_sentiment_themes(
            bank,
            anchor_date,
            lookback_days,
            db_path=db_path,
        )
        if themes_block:
            separator = "" if text.endswith("\n") else "\n"
            text = text + separator + themes_block
            if len(text) > MAX_TEXT_LEN:
                # Defensive cap: themes_block is bounded (3 titles + 2
                # snippets) but a malicious or pathological bank/product
                # combination could still push us over Telegram's 4096.
                text = text[: max(0, MAX_TEXT_LEN - 1)] + "…"

    return {"text": text, "buttons": buttons, "summary": summary}


def _callback_data(action: str, value: str = "") -> str:
    """Build callback data inside Telegram's 64 UTF-8 byte hard limit."""
    prefix = f"CMD:{action}:"
    room = max(0, 64 - len(prefix.encode("utf-8")))
    out = ""
    used = 0
    for char in str(value or ""):
        width = len(char.encode("utf-8"))
        if used + width > room:
            break
        out += char
        used += width
    return prefix + out


def should_digest(items: list[Any], threshold: int = 10) -> bool:
    """Return True when more than ``threshold`` items would push at once.

    Default threshold is 10: a single-digit burst is fine per-item; double-
    digit floods collapse into a digest.
    """
    return len(items or []) > threshold


def format_digest(
    notification_kind: str,
    items: list[Any],
    date: str,
    role: str,
    *,
    featured_product_id: Optional[int] = None,
) -> dict[str, Any]:
    """Build a digest card: top-3 items + '+N других' summary line.

    ``featured_product_id`` — when provided, the digest button opens the
    real product card via ``RATE_PICK:<product_id>`` (a callback the bot
    already handles). When None (CLI dry-run with fake items, or no
    product resolvable from the digest), no action button is rendered.
    """
    if not items:
        return {"text": "", "buttons": [], "summary": notification_kind}

    title_map = {
        "rate_hike": "📈 Повышения ставок",
        "rate_cut": "📉 Снижения ставок",
        "new_product": "🆕 Новые продукты",
        "product_discontinued": "🚫 Снятые продукты",
        "negative_sentiment_spike": "😟 Всплески негатива",
        "opportunity_T30": "🎯 Окна T-30",
        "opportunity_T14": "🎯 Окна T-14",
        "opportunity_T7": "🚨 Окна T-7 (срочно)",
        "promo_ending": "⏳ Завершающиеся акции",
        "win_back": "📞 Win-back окна",
        "compliance_block": "🚫 Compliance-блоки",
    }
    head = title_map.get(notification_kind, f"📰 {notification_kind}")
    head_full = f"{head} · {date} · role={role} · всего {len(items)}"

    top = items[:3]
    rest = len(items) - len(top)

    lines: list[str] = [escape_html(head_full), ""]
    for idx, it in enumerate(top, start=1):
        d = dict(it) if isinstance(it, sqlite3.Row) else (it or {})
        bank = (d.get("bank") or d.get("competitor_bank") or "").strip()
        product = (d.get("product_name") or d.get("product_type") or "").strip()
        message = (d.get("message") or "").strip()
        head_line = f"{idx}. {escape_html(bank)}" + (f" · {escape_html(product)}" if product else "")
        lines.append(head_line)
        if message:
            lines.append(f"   <i>{escape_html(message[:160])}</i>")
    if rest > 0:
        lines.append("")
        lines.append(f"…и ещё <b>+{rest}</b> других. Полный список по запросу.")

    text = "\n".join(lines)
    buttons: list[dict[str, str]] = []
    if featured_product_id is not None:
        # Working callback: opens the real product card in chat.
        # RATE_PICK_PREFIX is the contract owned by telegram_commands.
        buttons.append(
            {
                "text": "📊 Открыть карточку",
                "callback_data": f"RATE_PICK:{int(featured_product_id)}",
            }
        )
    return {"text": text, "buttons": buttons, "summary": head}


def _resolve_featured_product_id(
    conn: sqlite3.Connection,
    items: list[Any],
) -> Optional[int]:
    """Pick the first digest item that resolves to a real products.id.

    Returns None when no item carries a resolvable product (e.g. digest
    lists bank-only signal rows, or the matching product has since been
    removed from the catalog). Caller omits the action button in that case
    so we never advertise a callback that would dead-end.
    """
    if not items:
        return None
    for it in items:
        d = dict(it) if isinstance(it, sqlite3.Row) else (it or {})
        bank = (d.get("bank") or d.get("competitor_bank") or "").strip()
        product_name = (d.get("product_name") or d.get("product_type") or "").strip()
        if not bank or not product_name:
            continue
        try:
            row = conn.execute(
                "SELECT id FROM products WHERE bank_name = ? AND product_name = ? "
                "ORDER BY id LIMIT 1",
                (bank, product_name),
            ).fetchone()
        except sqlite3.Error:
            continue
        if row and row["id"] is not None:
            return int(row["id"])
    return None


def _format_negative_sentiment_themes(
    bank: str,
    anchor_date: str,
    lookback_days: int,
    *,
    db_path: str | Path = DB_PATH,
    max_themes: int = 3,
    max_snippets: int = 2,
    snippet_chars: int = 110,
) -> str:
    """Render a 'themes + snippets' tail block for ``negative_sentiment_spike``.

    Pulls the most-negative ``sentiment_signals`` rows in the window
    ``[anchor_date - lookback_days, anchor_date]`` for ``bank`` and renders
    a deterministic tail:

      • a "Темы жалоб:" line listing the top-N review titles
        (sorted by ``sentiment_score ASC`` for negativity, then
        ``COALESCE(published_at, fetched_at) DESC`` for stability when
        scores tie — the same row order every run);
      • a "Что пишут:" line with up to ``max_snippets`` short snippets
        trimmed to ``snippet_chars``, each tagged with its numeric
        sentiment score.

    Returns "" when bank / anchor_date is empty, the date is malformed,
    no signals match the window, or the signals table is unreadable.
    The caller (build_message) keeps the metric-only tail in that case
    so a degraded environment never breaks the alert delivery path.
    """
    if not bank or not anchor_date:
        return ""
    try:
        target = datetime.strptime(anchor_date, "%Y-%m-%d").date()
    except ValueError:
        return ""
    lookback = max(1, int(lookback_days))
    cutoff_iso = (target - timedelta(days=lookback)).isoformat()
    upper_iso = f"{anchor_date}T23:59:59"

    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT title, signal_text, sentiment_score
              FROM sentiment_signals
             WHERE bank_name = ?
               AND sentiment_label = 'negative'
               AND signal_type = 'review'
               AND date(COALESCE(published_at, fetched_at)) >= date(?)
               AND date(COALESCE(published_at, fetched_at)) <= date(?)
             ORDER BY sentiment_score ASC,
                      COALESCE(published_at, fetched_at) DESC
             LIMIT ?
            """,
            (bank, cutoff_iso, upper_iso, max(max_themes, max_snippets)),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()

    if not rows:
        return ""

    themes: list[str] = []
    snippets: list[str] = []
    seen_titles: set[str] = set()
    for r in rows:
        title = (r["title"] or "").strip()
        if (
            title
            and title not in seen_titles
            and len(themes) < max_themes
        ):
            themes.append(title)
            seen_titles.add(title)
        snip = (r["signal_text"] or "").strip().replace("\n", " ")
        if snip and len(snippets) < max_snippets:
            if len(snip) > snippet_chars:
                snip = snip[: max(0, snippet_chars - 1)] + "…"
            try:
                score_str = f"{float(r['sentiment_score']):+.2f}"
            except (TypeError, ValueError):
                score_str = "?"
            snippets.append(f"«{escape_html(snip)}» (sentiment {score_str})")

    lines: list[str] = []
    if themes:
        lines.append("")
        lines.append("Темы жалоб:")
        for t in themes:
            lines.append(f"• {escape_html(t)}")
    if snippets:
        lines.append("")
        lines.append("Что пишут:")
        for s in snippets:
            lines.append(f"— {s}")
    return "\n".join(lines)


def telegram_bot_id_for_kind(notification_kind: str) -> str:
    """Identity of the Telegram bot that delivers this notification.

    Phase 9 ships ONE bot for the Radar — kind-based sharding is a
    future phase. ``DEFAULT_TRANSPORT_SENDER_NAME`` is the single
    identity recorded in audit; tests assert this contract.
    """
    return DEFAULT_TRANSPORT_SENDER_NAME


# ============================================================ Pseudo-id helpers


def _digest_event_id(kind: str, date: str, role: str) -> int:
    """Stable negative pseudo-id for digest rows.

    Always < NEG_DIGEST_BASE so it lives in a clearly-namespaced negative
    range distinct from real positive event_ids and from the opportunity/
    win_back/script pseudo-namespaces (which start at NEG_PROMO).
    """
    payload = f"{kind}|{date}|{role}".encode()
    h = hashlib.sha256(payload).hexdigest()
    n = int(h[:13], 16) % 1_000_000_000
    return NEG_DIGEST_BASE - n  # -9_000_000_000 - n; always negative


def _promo_event_id(promo_id: int) -> int:
    return NEG_PROMO - int(promo_id)


def _winback_event_id(action_id: int) -> int:
    return NEG_WINBACK - int(action_id)


def _script_event_id(script_id: int) -> int:
    return NEG_SCRIPT - int(script_id)


# ============================================================ DB helpers


def _connect(db_path: str | Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_notifications_table(conn: sqlite3.Connection) -> None:
    """Create telegram_event_notifications if absent (defense in depth).

    The canonical schema lives in data/_migrate_phase9_event_notifications.py.
    This is a fallback so the module never crashes on a fresh install.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telegram_event_notifications (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id            INTEGER NOT NULL,
            notification_kind   TEXT NOT NULL
                                  CHECK (notification_kind IN (
                                      'rate_hike', 'rate_cut', 'new_product',
                                      'product_discontinued',
                                      'negative_sentiment_spike',
                                      'opportunity_T30', 'opportunity_T14',
                                      'opportunity_T7',
                                      'promo_ending', 'win_back',
                                      'compliance_block',
                                      'lite_ab_winner'
                                  )),
            telegram_id         INTEGER NOT NULL,
            message_id          INTEGER,
            role                TEXT,
            sent_at             TEXT DEFAULT (datetime('now')),
            status              TEXT DEFAULT 'pending'
                                  CHECK (status IN (
                                      'sent', 'skipped', 'failed', 'digest',
                                      'simulated', 'pending', 'send_unknown',
                                      'suppressed'
                                  )),
            error               TEXT
        )
        """
    )
    conn.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_event_notif_dedup
               ON telegram_event_notifications(event_id, notification_kind, telegram_id)"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_event_notif_kind_time
               ON telegram_event_notifications(notification_kind, sent_at DESC)"""
    )


def _transport_mode(transport_send: Callable[..., dict]) -> str:
    """Return ``live`` unless the injected sender explicitly marks simulation."""
    return str(getattr(transport_send, "delivery_mode", "live"))


def _claim_delivery(
    conn: sqlite3.Connection,
    event_id: int,
    kind: str,
    telegram_id: int,
    role: str,
    *,
    mode: str,
) -> Optional[str]:
    """Atomically reserve one dedup tuple before network I/O.

    A simulated row is the only state that live delivery may upgrade.  The
    gated UPDATE is the race boundary: two overlapping live runs cannot both
    turn the same simulation into ``pending``.
    """
    initial_status = "simulated" if mode == "simulated" else "pending"
    cur = conn.execute(
        """INSERT OR IGNORE INTO telegram_event_notifications
               (event_id, notification_kind, telegram_id, role, status, error)
           VALUES (?, ?, ?, ?, ?, NULL)""",
        (int(event_id), kind, int(telegram_id), role, initial_status),
    )
    if cur.rowcount == 1:
        conn.commit()
        return initial_status
    if mode == "live":
        cur = conn.execute(
            """UPDATE telegram_event_notifications
                  SET status = 'pending', message_id = NULL, error = NULL,
                      role = ?, sent_at = datetime('now')
                WHERE event_id = ? AND notification_kind = ? AND telegram_id = ?
                  AND status = 'simulated'""",
            (role, int(event_id), kind, int(telegram_id)),
        )
        if cur.rowcount == 1:
            conn.commit()
            return "pending"
    conn.commit()
    return None


def _finalize_delivery(
    conn: sqlite3.Connection,
    event_id: int,
    kind: str,
    telegram_id: int,
    *,
    status: str,
    message_id: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    conn.execute(
        """UPDATE telegram_event_notifications
              SET status = ?, message_id = ?, error = ?
            WHERE event_id = ? AND notification_kind = ? AND telegram_id = ?
              AND status = 'pending'""",
        (status, message_id, error, int(event_id), kind, int(telegram_id)),
    )
    conn.commit()


def mark_stale_pending_unknown(
    conn: sqlite3.Connection,
    *,
    older_than_minutes: int = 10,
) -> int:
    """Make interrupted live claims visible and terminal, never auto-retry."""
    cur = conn.execute(
        """UPDATE telegram_event_notifications
              SET status = 'send_unknown',
                  error = COALESCE(error, 'stale_pending_after_interrupted_send')
            WHERE status = 'pending'
              AND sent_at < datetime('now', ?)""",
        (f"-{max(1, int(older_than_minutes))} minutes",),
    )
    conn.commit()
    return int(cur.rowcount)


def _existing_dedup_row(
    conn: sqlite3.Connection,
    event_id: int,
    kind: str,
    telegram_id: int,
) -> Optional[sqlite3.Row]:
    cur = conn.execute(
        """SELECT status, message_id, error, sent_at
             FROM telegram_event_notifications
            WHERE event_id = ? AND notification_kind = ? AND telegram_id = ?""",
        (int(event_id), kind, int(telegram_id)),
    )
    return cur.fetchone()


# ============================================================ Daily owner brief


def _ensure_daily_brief_table(conn: sqlite3.Connection) -> None:
    """Create the four-message brief outbox without changing Phase 9 schema.

    ``telegram_event_notifications`` has a frozen CHECK list for event kinds;
    the brief is a different delivery contract, so it gets its own narrow
    table and a unique (date, message kind, recipient) gate.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS telegram_daily_brief_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            brief_date TEXT NOT NULL,
            message_kind TEXT NOT NULL CHECK (
                message_kind IN ('changes', 'reviews', 'opportunities', 'scripts')
            ),
            telegram_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            message_id INTEGER,
            status TEXT NOT NULL CHECK (
                status IN ('pending', 'sent', 'simulated', 'failed',
                           'send_unknown', 'skipped')
            ),
            sent_at TEXT DEFAULT (datetime('now')),
            error TEXT,
            UNIQUE (brief_date, message_kind, telegram_id)
        )
        """
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_daily_brief_delivery_time
           ON telegram_daily_brief_deliveries(brief_date, sent_at DESC)"""
    )
    conn.commit()


def _claim_daily_brief(
    conn: sqlite3.Connection,
    brief_date: str,
    message_kind: str,
    recipient: dict[str, Any],
    payload_hash: str,
    *,
    mode: str,
) -> Optional[str]:
    """Claim one brief slot; a repeated run cannot duplicate a send."""
    telegram_id = int(recipient["telegram_id"])
    role = str(recipient.get("role") or "admin")
    initial = "simulated" if mode == "simulated" else "pending"
    cur = conn.execute(
        """INSERT OR IGNORE INTO telegram_daily_brief_deliveries
           (brief_date, message_kind, telegram_id, role, payload_hash, status)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (brief_date, message_kind, telegram_id, role, payload_hash, initial),
    )
    if cur.rowcount == 1:
        conn.commit()
        return initial

    # A dry-run may be promoted to the first real send without adding a row.
    if mode == "live":
        cur = conn.execute(
            """UPDATE telegram_daily_brief_deliveries
                  SET role = ?, payload_hash = ?, status = 'pending',
                      message_id = NULL, error = NULL, sent_at = datetime('now')
                WHERE brief_date = ? AND message_kind = ? AND telegram_id = ?
                  AND status IN ('simulated', 'failed')""",
            (role, payload_hash, brief_date, message_kind, telegram_id),
        )
        if cur.rowcount == 1:
            conn.commit()
            return "pending"
    conn.commit()
    return None


def _finalize_daily_brief(
    conn: sqlite3.Connection,
    brief_date: str,
    message_kind: str,
    telegram_id: int,
    *,
    status: str,
    message_id: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    conn.execute(
        """UPDATE telegram_daily_brief_deliveries
              SET status = ?, message_id = ?, error = ?, sent_at = datetime('now')
            WHERE brief_date = ? AND message_kind = ? AND telegram_id = ?
              AND status IN ('pending', 'simulated')""",
        (status, message_id, error, brief_date, message_kind, int(telegram_id)),
    )
    conn.commit()


def _log_daily_brief_delivery(
    *,
    telegram_id: int,
    message_kind: str,
    payload_hash: str,
    status: str,
    error: Optional[str],
    db_path: str | Path,
) -> None:
    """Mirror successful/failed outbound sends into the transport audit log."""
    try:
        from app.services.telegram_transport import log_delivery
        log_delivery(
            telegram_id=telegram_id,
            kind="send_message",
            payload_hash=payload_hash,
            update_id=None,
            status=status,
            error=error,
            db_path=Path(db_path),
        )
    except (sqlite3.OperationalError, OSError):
        # Delivery audit is observational; the brief outbox remains the source
        # of truth for idempotency and outcome when an old DB lacks the log.
        return


def dispatch_daily_brief(
    date: str,
    *,
    transport_send: Callable[..., dict],
    db_path: str | Path = DB_PATH,
    brief: Optional[dict[str, Any]] = None,
    recipients_override: Optional[Iterable[dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Send exactly four owner-brief messages through the existing transport.

    The default recipient is the active admin allowlist. ``brief`` and
    ``recipients_override`` are injection points for deterministic tests; the
    production daily chain leaves both unset.
    """
    if brief is None:
        from app.services.daily_brief import build_daily_brief
        brief = build_daily_brief(date, db_path)
    missing = [key for key, _ in DAILY_BRIEF_MESSAGE_KINDS if key not in brief]
    if missing:
        return {"date": date, "status": "error", "error": f"missing brief keys: {missing}"}

    mode = _transport_mode(transport_send)
    recipients = (
        list(recipients_override)
        if recipients_override is not None
        else recipients_for(
            "rate_hike", db_path=db_path,
            roles_override=DAILY_BRIEF_RECIPIENT_ROLES,
        )
    )
    conn = _connect(db_path)
    deliveries: list[dict[str, Any]] = []
    try:
        _ensure_daily_brief_table(conn)
        for key, message_kind in DAILY_BRIEF_MESSAGE_KINDS:
            card = brief[key] or {}
            text = str(card.get("text") or "")
            payload_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            for recipient in recipients:
                telegram_id = int(recipient["telegram_id"])
                role = str(recipient.get("role") or "admin")
                claim = _claim_daily_brief(
                    conn, date, message_kind, recipient, payload_hash, mode=mode,
                )
                if claim is None:
                    deliveries.append({
                        "message_kind": message_kind, "telegram_id": telegram_id,
                        "status": "skipped",
                    })
                    continue
                final_status = claim
                message_id: Optional[int] = None
                error: Optional[str] = None
                try:
                    buttons = card.get("buttons") or []
                    reply_markup = None
                    if buttons:
                        reply_markup = {
                            "inline_keyboard": [
                                buttons[i : i + 2]
                                for i in range(0, len(buttons), 2)
                            ]
                        }
                    response = transport_send(
                        chat_id=telegram_id, text=text, parse_mode="HTML",
                        reply_markup=reply_markup,
                    )
                    if not bool(response and response.get("ok")):
                        error = str(
                            (response or {}).get("description")
                            or (response or {}).get("error")
                            or "unknown"
                        )[:200]
                        final_status = "failed"
                    else:
                        result = response.get("result")
                        if isinstance(result, dict):
                            message_id = result.get("message_id")
                        final_status = "simulated" if mode == "simulated" else "sent"
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"[:200]
                    final_status = "send_unknown"
                _finalize_daily_brief(
                    conn, date, message_kind, telegram_id,
                    status=final_status, message_id=message_id, error=error,
                )
                _log_daily_brief_delivery(
                    telegram_id=telegram_id, message_kind=message_kind,
                    payload_hash=payload_hash, status=final_status,
                    error=error, db_path=db_path,
                )
                deliveries.append({
                    "message_kind": message_kind, "telegram_id": telegram_id,
                    "role": role, "status": final_status,
                    "message_id": message_id, "error": error,
                    "summary": card.get("summary", ""),
                })
    finally:
        conn.close()

    status_counts = {
        status: sum(1 for d in deliveries if d["status"] == status)
        for status in ("sent", "simulated", "skipped", "failed", "send_unknown")
    }
    return {
        "date": date,
        "status": "degraded" if status_counts["failed"] or status_counts["send_unknown"] else "ok",
        "delivery_mode": mode,
        "message_count": len(DAILY_BRIEF_MESSAGE_KINDS),
        "recipients_total": len(recipients),
        "status_counts": status_counts,
        "message_summaries": [
            {"message_kind": kind, "summary": brief[key].get("summary", "")}
            for key, kind in DAILY_BRIEF_MESSAGE_KINDS
        ],
        "deliveries": deliveries,
    }


# ============================================================ Dispatch


def dispatch(
    notification_kind: str,
    event_id: int,
    item_row: dict[str, Any] | sqlite3.Row,
    *,
    transport_send: Callable[..., dict],
    db_path: str | Path = DB_PATH,
    roles_override: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Send one item per recipient with an atomic outbox claim."""
    if notification_kind not in NOTIFICATION_KINDS:
        return {"kind": notification_kind, "error": "unknown_kind"}

    message = build_message(notification_kind, item_row)
    mode = _transport_mode(transport_send)
    conn = _connect(db_path)
    try:
        _ensure_notifications_table(conn)
        mark_stale_pending_unknown(conn)
        recipients = recipients_for(
            notification_kind,
            db_path=db_path,
            roles_override=roles_override,
        )
        sent: list[int] = []
        simulated: list[int] = []
        skipped: list[int] = []
        failed: list[int] = []
        send_unknown: list[int] = []
        message_ids: dict[int, Optional[int]] = {}
        errors: dict[int, str] = {}

        reply_markup = None
        if message["buttons"]:
            reply_markup = {
                "inline_keyboard": [
                    [b for b in message["buttons"][i : i + 2]]
                    for i in range(0, len(message["buttons"]), 2)
                ]
            }

        for r in recipients:
            tid = int(r["telegram_id"])
            role = r["role"]
            claim = _claim_delivery(
                conn,
                event_id,
                notification_kind,
                tid,
                role,
                mode=mode,
            )
            if claim is None:
                skipped.append(tid)
                continue
            if claim == "simulated":
                transport_send(
                    chat_id=tid,
                    text=message["text"],
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
                simulated.append(tid)
                continue

            try:
                chunks = chunk_text(message["text"]) or [""]
                live_ok = True
                for index, chunk in enumerate(chunks):
                    resp = transport_send(
                        chat_id=tid,
                        text=chunk,
                        parse_mode="HTML",
                        reply_markup=reply_markup if index == 0 else None,
                    )
                    if not bool(resp and resp.get("ok")):
                        err = (
                            (resp or {}).get("description")
                            or (resp or {}).get("error")
                            or "unknown"
                        )
                        errors[tid] = str(err)[:200]
                        description = str((resp or {}).get("description") or "")
                        ambiguous = (
                            (resp or {}).get("error") == "transport_error"
                            and (not description or "transport" in description.lower())
                        )
                        final_status = "send_unknown" if ambiguous else "failed"
                        _finalize_delivery(
                            conn,
                            event_id,
                            notification_kind,
                            tid,
                            status=final_status,
                            error=errors[tid],
                        )
                        (send_unknown if ambiguous else failed).append(tid)
                        live_ok = False
                        break
                    result = resp.get("result")
                    if isinstance(result, dict):
                        message_ids[tid] = result.get("message_id")
                if live_ok:
                    _finalize_delivery(
                        conn,
                        event_id,
                        notification_kind,
                        tid,
                        status="sent",
                        message_id=message_ids.get(tid),
                    )
                    sent.append(tid)
            except Exception as exc:  # network outcome may be ambiguous
                errors[tid] = f"{type(exc).__name__}: {exc}"[:200]
                _finalize_delivery(
                    conn,
                    event_id,
                    notification_kind,
                    tid,
                    status="send_unknown",
                    error=errors[tid],
                )
                send_unknown.append(tid)
    finally:
        conn.close()

    return {
        "kind": notification_kind,
        "event_id": event_id,
        "delivery_mode": mode,
        "recipients_total": len(recipients),
        "sent": sent,
        "simulated": simulated,
        "skipped": skipped,
        "failed": failed,
        "send_unknown": send_unknown,
        "message_ids": message_ids,
        "errors": errors,
        "summary": message["summary"],
    }


def dispatch_digest(
    notification_kind: str,
    items: list[Any],
    date: str,
    *,
    transport_send: Callable[..., dict],
    db_path: str | Path = DB_PATH,
    roles_override: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Send one digest per (kind, date, role) through the same outbox."""
    if notification_kind not in NOTIFICATION_KINDS:
        return {"kind": notification_kind, "error": "unknown_kind"}
    if not items:
        return {"kind": notification_kind, "items": 0, "digests": []}

    mode = _transport_mode(transport_send)
    conn = _connect(db_path)
    try:
        _ensure_notifications_table(conn)
        mark_stale_pending_unknown(conn)
        roles = (
            tuple(roles_override)
            if roles_override is not None
            else ROUTING_MATRIX[notification_kind]
        )
        digests: list[dict[str, Any]] = []
        for role in roles:
            digest_id = _digest_event_id(notification_kind, date, role)
            featured_pid = _resolve_featured_product_id(conn, items)
            card = format_digest(
                notification_kind, items, date, role,
                featured_product_id=featured_pid,
            )
            recipients = recipients_for(
                notification_kind,
                db_path=db_path,
                roles_override=[role],
            )
            sent_tids: list[int] = []
            simulated_tids: list[int] = []
            skipped_tids: list[int] = []
            failed_tids: list[int] = []
            unknown_tids: list[int] = []
            for r in recipients:
                tid = int(r["telegram_id"])
                claim = _claim_delivery(
                    conn,
                    digest_id,
                    notification_kind,
                    tid,
                    role,
                    mode=mode,
                )
                if claim is None:
                    skipped_tids.append(tid)
                    continue
                reply_markup = None
                if card["buttons"]:
                    reply_markup = {"inline_keyboard": [card["buttons"][:2]]}
                if claim == "simulated":
                    transport_send(
                        chat_id=tid,
                        text=card["text"],
                        parse_mode="HTML",
                        reply_markup=reply_markup,
                    )
                    simulated_tids.append(tid)
                    continue
                try:
                    resp = transport_send(
                        chat_id=tid,
                        text=card["text"],
                        parse_mode="HTML",
                        reply_markup=reply_markup,
                    )
                    if not bool(resp and resp.get("ok")):
                        err = (
                            (resp or {}).get("description")
                            or (resp or {}).get("error")
                            or "unknown"
                        )
                        description = str((resp or {}).get("description") or "")
                        ambiguous = (
                            (resp or {}).get("error") == "transport_error"
                            and (not description or "transport" in description.lower())
                        )
                        final_status = "send_unknown" if ambiguous else "failed"
                        _finalize_delivery(
                            conn,
                            digest_id,
                            notification_kind,
                            tid,
                            status=final_status,
                            error=str(err)[:200],
                        )
                        (unknown_tids if ambiguous else failed_tids).append(tid)
                        continue
                    result = resp.get("result")
                    msg_id = result.get("message_id") if isinstance(result, dict) else None
                    _finalize_delivery(
                        conn,
                        digest_id,
                        notification_kind,
                        tid,
                        status="digest",
                        message_id=msg_id,
                    )
                    sent_tids.append(tid)
                except Exception as exc:
                    _finalize_delivery(
                        conn,
                        digest_id,
                        notification_kind,
                        tid,
                        status="send_unknown",
                        error=f"{type(exc).__name__}: {exc}"[:200],
                    )
                    unknown_tids.append(tid)
            digests.append({
                "role": role,
                "digest_event_id": digest_id,
                "delivery_mode": mode,
                "sent": sent_tids,
                "simulated": simulated_tids,
                "skipped": skipped_tids,
                "failed": failed_tids,
                "send_unknown": unknown_tids,
                "items_in_digest": len(items),
            })
    finally:
        conn.close()

    return {
        "kind": notification_kind,
        "date": date,
        "delivery_mode": mode,
        "items": len(items),
        "digests": digests,
    }


# ============================================================ Item loaders


def _load_events_for_date(date: str, db_path: str | Path = DB_PATH) -> list[sqlite3.Row]:
    """Return events detected on or before ``date`` with status='open'.

    Window: the events the detector wrote today + the last 6 days (so a
    T-14 → T-7 transition still fires). Daily_chain owns the 'today'
    boundary; we read what's there.
    """
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            """SELECT id, event_type, bank, category, product_name, anchor_kind,
                      anchor_key, anchor_date, severity, message, payload_json,
                      source_change_id, source_promo_id
                 FROM events
                WHERE status = 'open'
                  AND anchor_date <= ?
                  AND anchor_date >= date(?, '-7 days')
                ORDER BY id DESC""",
            (date, date),
        )
        return list(cur.fetchall())
    finally:
        conn.close()


def _load_opportunities_for_date(
    date: str, db_path: str | Path = DB_PATH
) -> dict[str, list[sqlite3.Row]]:
    """Group promo_campaigns by notification_kind based on current stage.

    Returns ``{'opportunity_T30': [...], 'opportunity_T14': [...], ...}``.
    """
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
            # The SELECT aliases competitor_bank AS bank, so the row dict
            # only exposes 'bank'. Use that consistently for downstream
            # build_message() calls (which also accept competitor_bank).
            # We build a plain dict here rather than sqlite3.Row because
            # Row's constructor takes (values_tuple, cursor_description),
            # not a single dict — using a dict is simpler and the
            # downstream .get() / ["key"] accessors work uniformly.
            row_dict = {
                **{k: row[k] for k in row.keys()},
                "message": (
                    f"{row['bank']} · {row['product_type']} · "
                    f"{row['product_name'] or ''} · до {row['end_date']}"
                ),
            }
            grouped[kind].append(row_dict)
        return grouped
    finally:
        conn.close()


def _load_win_back_for_date(
    date: str, db_path: str | Path = DB_PATH
) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
    """Return (win_back_items, promo_ending_items) for the date."""
    conn = _connect(db_path)
    try:
        win_rows = list(conn.execute(
            """SELECT w.id, w.campaign_id, w.action_type, w.action_date,
                      w.status AS w_status, p.competitor_bank AS bank,
                      p.product_type, p.product_name, p.end_date,
                      p.stage
                 FROM win_back_actions w
                 JOIN promo_campaigns p ON p.id = w.campaign_id
                WHERE w.action_date = ?
                  AND w.action_type = 'retention_call_list'""",
            (date,),
        ).fetchall())
        promo_rows = list(conn.execute(
            """SELECT id, competitor_bank AS bank, product_type, product_name,
                      end_date, stage
                 FROM promo_campaigns
                WHERE end_date = ?
                  AND COALESCE(status, 'active') != 'archived'""",
            (date,),
        ).fetchall())
        win_items = [
            {
                **{k: r[k] for k in r.keys()},
                "message": (
                    f"{r['bank']} · {r['product_type']} · "
                    f"{r['product_name'] or ''} · сбор win-back списка"
                ),
                "severity": "warning",
            }
            for r in win_rows
        ]
        promo_items = [
            {
                **{k: r[k] for k in r.keys()},
                "message": (
                    f"{r['bank']} · {r['product_type']} · "
                    f"{r['product_name'] or ''} · акция заканчивается {r['end_date']}"
                ),
                "severity": "warning",
            }
            for r in promo_rows
        ]
        return win_items, promo_items
    finally:
        conn.close()


def _load_compliance_blocks_for_date(
    date: str, db_path: str | Path = DB_PATH
) -> list[sqlite3.Row]:
    """Return scripts with compliance_level='block' created on date."""
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            """SELECT id, bank, product_id, event_id, compliance_level,
                      compliance_flags, compliance_suggestions, html_body,
                      created_at
                 FROM scripts
                WHERE compliance_level = 'block'
                  AND substr(created_at, 1, 10) = ?""",
            (date,),
        )
        return [
            {
                **{k: r[k] for k in r.keys()},
                "message": (
                    f"{r['bank'] or 'Bank?'} · скрипт #{r['id']} заблокирован "
                    f"compliance-проверкой"
                ),
                "severity": "critical",
            }
            for r in cur.fetchall()
        ]
    except sqlite3.OperationalError:
        # Older installations may not yet have the scripts table.
        return []
    finally:
        conn.close()


# ============================================================ Orchestrator


def cumulative_for_date(
    date: str,
    *,
    transport_send: Callable[..., dict],
    db_path: str | Path = DB_PATH,
    allowed_kinds: Optional[Iterable[str]] = None,
) -> dict[str, Any]:
    """Gather and dispatch the date's notifications.

    ``allowed_kinds`` is a bounded operational canary filter.  Normal cron
    calls leave it unset and process the complete routing matrix.
    """
    selected = set(allowed_kinds or NOTIFICATION_KINDS)
    unknown_kinds = selected.difference(NOTIFICATION_KINDS)
    if unknown_kinds:
        raise ValueError(f"unknown notification kinds: {sorted(unknown_kinds)}")

    by_kind: dict[str, list[Any]] = {k: [] for k in NOTIFICATION_KINDS}

    for ev in _load_events_for_date(date, db_path=db_path):
        kind = classify_event_to_kind(ev)
        if kind:
            by_kind[kind].append(ev)

    for kind, rows in _load_opportunities_for_date(date, db_path=db_path).items():
        by_kind[kind].extend(rows)

    win_items, promo_items = _load_win_back_for_date(date, db_path=db_path)
    by_kind["win_back"].extend(win_items)
    by_kind["promo_ending"].extend(promo_items)
    by_kind["compliance_block"].extend(
        _load_compliance_blocks_for_date(date, db_path=db_path)
    )

    dispatch_results: dict[str, dict[str, Any]] = {}
    for kind, items in by_kind.items():
        if kind not in selected or not items:
            continue
        if should_digest(items):
            res = dispatch_digest(
                kind,
                items,
                date,
                transport_send=transport_send,
                db_path=db_path,
            )
        else:
            res = _dispatch_each(
                kind,
                items,
                date,
                transport_send=transport_send,
                db_path=db_path,
            )
        dispatch_results[kind] = res

    selected_items = {k: v for k, v in by_kind.items() if k in selected and v}
    total_items = sum(len(v) for v in selected_items.values())
    total_sent = 0
    total_simulated = 0
    total_skipped = 0
    total_failed = 0
    total_send_unknown = 0
    for result in dispatch_results.values():
        if "digests" in result:
            rows = result["digests"]
        else:
            rows = [result]
        for row in rows:
            total_sent += len(row.get("sent", []))
            total_simulated += len(row.get("simulated", []))
            total_skipped += len(row.get("skipped", []))
            total_failed += len(row.get("failed", []))
            total_send_unknown += len(row.get("send_unknown", []))

    mode = _transport_mode(transport_send)
    status = "degraded" if total_failed or total_send_unknown else "ok"
    return {
        "date": date,
        "status": status,
        "app_version": APP_VERSION,
        "delivery_mode": mode,
        "allowed_kinds": sorted(selected),
        "items_by_kind": {k: len(v) for k, v in selected_items.items()},
        "total_items": total_items,
        "total_sent": total_sent,
        "total_simulated": total_simulated,
        "total_skipped": total_skipped,
        "total_failed": total_failed,
        "total_send_unknown": total_send_unknown,
        "dispatch": dispatch_results,
    }


def _dispatch_each(
    kind: str,
    items: list[Any],
    date: str,
    *,
    transport_send: Callable[..., dict],
    db_path: str | Path = DB_PATH,
) -> dict[str, Any]:
    """Dispatch non-digest path item-by-item, mapping each row to its
    canonical pseudo-event-id and dispatching one message per recipient."""
    sent: list[int] = []
    simulated: list[int] = []
    skipped: list[int] = []
    failed: list[int] = []
    send_unknown: list[int] = []
    by_event: list[dict[str, Any]] = []

    for item in items:
        d = dict(item) if isinstance(item, sqlite3.Row) else (item or {})
        # Decide pseudo-id from the source table signal.
        if "promo_event_id" in d:
            event_id = int(d["promo_event_id"])
        elif "id" in d and (kind == "compliance_block"):
            event_id = _script_event_id(d["id"])
        elif "id" in d and (kind == "win_back"):
            event_id = _winback_event_id(d["id"])
        elif "id" in d and kind.startswith("opportunity_"):
            event_id = _promo_event_id(d["id"])
        else:
            event_id = int(d.get("id") or 0)
        res = dispatch(
            kind, event_id, d,
            transport_send=transport_send,
            db_path=db_path,
        )
        sent.extend(res.get("sent", []))
        simulated.extend(res.get("simulated", []))
        skipped.extend(res.get("skipped", []))
        failed.extend(res.get("failed", []))
        send_unknown.extend(res.get("send_unknown", []))
        by_event.append({
            "event_id": event_id,
            "sent": res.get("sent", []),
            "simulated": res.get("simulated", []),
            "skipped": res.get("skipped", []),
            "failed": res.get("failed", []),
            "send_unknown": res.get("send_unknown", []),
        })
    return {
        "kind": kind,
        "delivery_mode": _transport_mode(transport_send),
        "items": len(items),
        "sent": sent,
        "simulated": simulated,
        "skipped": skipped,
        "failed": failed,
        "send_unknown": send_unknown,
        "by_event": by_event,
    }


# ============================================================ CLI


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.services.telegram_notifications",
        description="Marketing Radar — Phase 9 role-targeted push dispatcher.",
    )
    p.add_argument("date", nargs="?", default=None,
                   help="Date in YYYY-MM-DD (default: today)")
    p.add_argument("--once", action="store_true",
                   help="Run cumulative_for_date once with the fake transport")
    p.add_argument("--digest-sample", action="store_true",
                   help="Print one example digest card per kind (no DB writes)")
    p.add_argument("--json", action="store_true", help="JSON-only output")
    return p


def _fake_transport_send(*, chat_id: int, text: str, **_kwargs: Any) -> dict:
    """Test/dry-run transport. Returns a Telegram-shaped success body.

    Critically: never makes a network call. Useful for verifying the
    dedup + recipient-routing logic without spinning up the real bot.
    """
    return {
        "ok": True,
        "result": {
            "chat_id": int(chat_id),
            "message_id": 1,
            "text": text[:50],
        },
    }


_fake_transport_send.delivery_mode = "simulated"


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    target_date = args.date or datetime.now().strftime("%Y-%m-%d")

    if args.digest_sample:
        sample_items = [{"bank": f"Bank-{i}", "product_name": f"Product {i}",
                         "message": f"sample {i}"} for i in range(12)]
        for kind in NOTIFICATION_KINDS:
            card = format_digest(kind, sample_items, target_date, "admin")
            print(json.dumps({"kind": kind, "text_preview": card["text"][:200],
                              "buttons": card["buttons"]},
                             ensure_ascii=False, indent=2))
        return 0

    if args.once:
        result = cumulative_for_date(target_date, transport_send=_fake_transport_send)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "ok" else 1

    _build_parser().print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())