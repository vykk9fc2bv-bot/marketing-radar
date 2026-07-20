"""Marketing Radar — Phase 6 Telegram bot dispatcher.

Routes incoming updates to handler functions. Telegram's BOT API
constrains us in two important ways we honor here:

- Every text response is at most 4096 chars (chunk_text() below).
- HTML parse_mode requires escaping `<`, `>`, `&`, `"`. Any user-
  controlled string we put in a reply goes through escape_html().

Phase 1 handlers:
- /start      role-picker on first contact; existing user → /whoami
- /help       short bilingual help
- /whoami     prints role + registration timestamp + telegram_id
- /switch     role-swapping with the safety logic in telegram_auth
- /status     admin-only operational summary (DB row counts + cron /next)

Each handler is pure(ish): it takes (update, ctx) and returns the
bot-outbound Messages + callback acks to send. The outer loop in
`run_daemon` is responsible for delivering them via the transport.
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import BASE_DIR  # noqa: E402
from app.services.telegram_auth import (  # noqa: E402
    AdminDowngradeConfirmError,
    AuthError,
    InvalidInviteCodeError,
    InvalidRoleError,
    UnknownUserError,
    SWITCH_CONFIRM_PHRASE,
    VALID_ROLES,
    register,
    resolve,
    switch_role,
)
from app.services.telegram_credentials import (  # noqa: E402
    BotTokenMissing,
    redact_invite_code,
    redact_token,
    require_token,
)
from app.services.telegram_transport import (  # noqa: E402
    TelegramTransport,
    Update,
    log_delivery,
    mark_update_processed,
    record_update,
)
from app.services.telegram_runtime import (  # noqa: E402
    PollerAlreadyRunning,
    PollerLease,
)
from app.services.field_reports import (  # noqa: E402
    CATEGORIES,
    CATEGORY_LABELS,
    REPORT_STATUSES,
    FieldReportError,
    InvalidCategoryError,
    ReportAccessError,
    ReportNotFoundError,
    categorize_report,
    create_text_logged_report,
    create_text_report,
    create_voice_report,
    list_reports,
)
from app.services import telegram_commands as tc  # noqa: E402
from app.services import script_rewriter as sr  # noqa: E402

DB_PATH = BASE_DIR / "data" / "marketing_radar.db"

LOG = logging.getLogger("marketing_radar.telegram_bot")
LOG.setLevel(logging.INFO)

MAX_MESSAGE_CHARS = 4096
PICKER_PREFIX = "PICK:"
REPORT_PREFIX = "REPORT:"
ROLE_BUTTONS = (("admin", "👑 Admin"),
                ("product", "🛠 Продукт"),
                ("sales", "💼 Продажи"),
                ("marketing", "📣 Маркетинг"))


# ============================================================ Markdown / HTML

def escape_html(s: Optional[str]) -> str:
    """Escape a string for Telegram HTML parse_mode.

    Keeps the four characters that HTML mode actually cares about. All
    user-supplied strings (full_name, text input, etc.) MUST pass
    through this before being rendered into a reply.
    """
    if s is None:
        return ""
    return (
        s.replace("&", "&amp;")
         .replace("<", "&lt;")
         .replace(">", "&gt;")
         .replace('"', "&quot;")
    )


def chunk_text(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split a long message into Telegram-sized chunks, preserving paragraphs.

    Telegram's Bot API rejects `sendMessage` bodies over `limit` chars.
    We split on paragraph boundaries; if a single paragraph exceeds
    `limit`, we hard-split at `limit`. No chunk is empty.
    """
    if text is None:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    rest = text
    while rest and len(rest) > limit:
        cut = rest.rfind("\n\n", 0, limit)
        if cut < 1:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return [c for c in chunks if c]


# ============================================================ Keyboards

def role_picker_keyboard() -> dict:
    """Inline keyboard for first-time /start: 4 buttons in 2x2."""
    rows = []
    for i in range(0, len(ROLE_BUTTONS), 2):
        row = []
        for role, label in ROLE_BUTTONS[i:i + 2]:
            row.append({
                "text": label,
                "callback_data": f"{PICKER_PREFIX}{role}",
            })
        rows.append(row)
    return {"inline_keyboard": rows}


def field_report_category_keyboard(report_id: int) -> dict:
    """Inline category picker for one persisted text report."""
    rows = []
    labels = (
        ("competitor_signal", "🏦 Конкурентный сигнал"),
        ("rate_change", "📈 Изменение ставки"),
        ("promotion", "🎁 Промо"),
        ("script_issue", "📝 Проблема со скриптом"),
    )
    for i in range(0, len(labels), 2):
        rows.append([
            {"text": label, "callback_data": f"{REPORT_PREFIX}{report_id}:{category}"}
            for category, label in labels[i:i + 2]
        ])
    return {"inline_keyboard": rows}


def _report_category_callback(update: Update, ctx: BotCtx) -> bool:
    """Apply a category callback with an ownership and role re-check."""
    if not update.callback_data or not update.callback_data.startswith(REPORT_PREFIX):
        return False
    callback_id = update.raw.get("callback_query", {}).get("id")
    try:
        payload = update.callback_data[len(REPORT_PREFIX):]
        report_id_text, category = payload.split(":", 1)
        report_id = int(report_id_text)
        user = resolve(update.telegram_id, db_path=ctx.db_path)
        if user is None or not user.is_active:
            if update.chat_id is not None:
                ctx.send(update.chat_id, "Сначала /start.")
            return True
        report = categorize_report(
            report_id,
            user.telegram_id,
            category,
            db_path=ctx.db_path,
        )
        label = CATEGORY_LABELS.get(report["category"], report["category"])
        if update.chat_id is not None:
            ctx.send(
                update.chat_id,
                f"✅ Сигнал <b>#{report['id']}</b> сохранён в очереди проверки.\n"
                f"Категория: <b>{escape_html(label)}</b>\n"
                "Каталог продуктов автоматически не изменён.",
            )
    except (ValueError, FieldReportError) as exc:
        if update.chat_id is not None:
            ctx.send(update.chat_id, f"⚠️ Не удалось сохранить категорию: {escape_html(str(exc))}")
    finally:
        if callback_id:
            ctx.ack_callback(callback_id)
    return True


def switch_role_keyboard(current_role: str) -> dict:
    """Inline keyboard for /switch — picks new role, current highlighted."""
    rows = []
    for i in range(0, len(ROLE_BUTTONS), 2):
        row = []
        for role, label in ROLE_PREFIX_FOR_SWITCH(ROLE_BUTTONS, i, current_role):
            row.append({
                "text": label,
                "callback_data": f"SWITCH:{role}",
            })
        rows.append(row)
    return {"inline_keyboard": rows}


def ROLE_PREFIX_FOR_SWITCH(buttons, offset, current_role):
    """Helper: yields (role, label) with current_role visually marked."""
    out = []
    for role, label in buttons[offset:offset + 2]:
        suffix = " (текущая)" if role == current_role else ""
        out.append((role, f"{label}{suffix}"))
    return out


# ============================================================ Bot context

@dataclass
class BotCtx:
    """Per-update runtime context. Carries the transport + db path."""
    transport: TelegramTransport
    db_path: Path = DB_PATH
    # Statistics — handy for /status and unit tests
    counters: dict = field(default_factory=lambda: {
        "received": 0,
        "skipped_duplicate": 0,
        "processed": 0,
        "errors": 0,
    })

    def send(self, chat_id: int, text: str, *, parse_mode: str = "HTML",
             reply_markup: Optional[dict] = None) -> list[dict]:
        """Send a (possibly chunked) message to `chat_id`.

        Returns the list of Telegram API responses (one per chunk).
        Each response goes through `log_delivery()` so the DB has an
        outbound audit record. NEVER logs the response body verbatim
        (which can echo user payloads from the bot's prior turn but
        not the token — but we still keep the log volume bounded).
        """
        if chat_id is None or text is None:
            return []
        pieces = chunk_text(text, limit=MAX_MESSAGE_CHARS)
        results: list[dict] = []
        for piece in pieces:
            body = self.transport.send_message(
                chat_id=int(chat_id),
                text=piece,
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
            results.append(body)
            log_delivery(
                telegram_id=int(chat_id),
                kind="send_message",
                payload_hash=str(hash(piece)),
                update_id=None,
                status="sent" if body.get("ok") else "failed",
                error=body.get("description") if not body.get("ok") else None,
                db_path=self.db_path,
            )
            # The reply_markup only makes sense on the LAST chunk —
            # Telegram ignores extra markup on subsequent chunks.
            reply_markup = None
        return results

    def ack_callback(self, callback_id: str) -> None:
        body = self.transport.answer_callback_query(callback_id)
        log_delivery(
            telegram_id=0,  # callback id doesn't carry telegram id directly
            kind="answer_callback",
            payload_hash=str(hash(callback_id)),
            update_id=None,
            status="sent" if body.get("ok") else "failed",
            error=body.get("description") if not body.get("ok") else None,
            db_path=self.db_path,
        )

    def bump(self, key: str, by: int = 1) -> None:
        self.counters[key] = self.counters.get(key, 0) + by


# ============================================================ Handlers

WELCOME_NEW = """\
<b>👋 Привет! Это «Маркетинговый радар»</b>

Бот следит за банками-конкурентами (Сбер, Т‑Банк, ВТБ, Альфа, \
Енисейский) и помогает твоей команде быстро реагировать на их шаги.

<b>Что я делаю</b>
• Каждое утро в 04:00 присылаю дайджест: что изменилось у конкурентов, \
какие отзывы оставляют клиенты, какие акции скоро заканчиваются
• Ловлю важные события — повышение ставок, новые продукты, отмена кешбэка — \
и присылаю уведомления по твоей роли
• По запросу генерирую скрипт продаж под текущую ситуацию на рынке
• Проверяю тексты на комплаенс (ФЗ‑230, ФЗ‑152, требования ЦБ)

<b>Команды</b>
• <code>/rate</code> — сравнить ставки конкурентов и открыть карточку продукта
• <code>/alert</code> — настроить, о каких событиях сообщать
• <code>/script</code> — сгенерировать скрипт продаж под изменения рынка
• <code>/compliance</code> — проверить текст на соответствие закону
• <code>/report</code> <i>текст</i> — оставить комментарий полевого сотрудника; \
бот сам прогоняет комплаенс и фиксирует вердикт (✅ ok / ⚠️ warn / 🚫 block)
• Голосовое сообщение → расшифровка через GigaChat SaluteSpeech (или OpenAI, \
если GigaChat недоступен); ответ придёт с пометкой провайдера и комплаенс‑флагом
• <code>/whoami</code> <code>/switch</code> <code>/help</code> — роль и подсказки

Выбери свою роль кнопкой ниже — и поехали.
"""

WELCOME_ADMIN_HINT = """\
Ты выбрал <b>admin</b>. Эта роль требует invite code — пришли его \
следующим сообщением (одно число/слово, мы проверим атомарно).
"""


def _role_label(role: str) -> str:
    for r, label in ROLE_BUTTONS:
        if r == role:
            return label.split(" ", 1)[1] if " " in label else label
    return role


def handle_start(update: Update, ctx: BotCtx) -> None:
    """First /start from a user. Show role picker if unknown."""
    if update.telegram_id is None or update.chat_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is not None:
        # Already registered. Send /whoami card + role badge.
        body = (
            f"<b>👋 С возвращением</b>\n\n"
            f"🆔 telegram_id: <code>{user.telegram_id}</code>\n"
            f"🎭 Роль: {_role_label(user.role)} ({user.role})\n"
            f"📅 Зарегистрирован: {user.created_at or '—'}\n"
            f"🔄 Активность: {'OK' if user.is_active else 'disabled'}\n\n"
            f"<i>Используй /switch чтобы сменить роль, /help для команд.</i>"
        )
        ctx.send(update.chat_id, body)
        return
    # Unknown user — show role picker.
    ctx.send(update.chat_id, WELCOME_NEW, reply_markup=role_picker_keyboard())


def handle_role_pick(update: Update, ctx: BotCtx) -> None:
    """callback_query on a role button → register or invite prompt.

    Defensive behavior (Sprint 39 hardening):
    - ack_callback runs in finally so the Telegram spinner stops even on errors.
    - If register() fails because the user already exists, fall back to
      switch_role() instead of returning an error.
    """
    callback_id = (update.raw.get("callback_query") or {}).get("id")
    try:
        if update.telegram_id is None or update.chat_id is None:
            return
        if not update.callback_data or not update.callback_data.startswith(PICKER_PREFIX):
            return
        chosen = update.callback_data[len(PICKER_PREFIX):]
        if chosen not in VALID_ROLES:
            ctx.send(update.chat_id, "Unknown role.")
            return
        if chosen == "admin":
            # Admin needs invite code — prompt for it.
            ctx.send(update.chat_id, WELCOME_ADMIN_HINT)
            # We do NOT register yet — we'll finish on the next text message
            # via handle_text_after_pick(). To distinguish, we record a tiny
            # hint in telegram_users by inserting a NONE row? No: simpler to
            # keep an in-process pending set per bot process. For Phase 1,
            # the user just sends /start-admin <code> in one message.
            return
        # Non-admin: register immediately.
        try:
            u = register(
                telegram_id=update.telegram_id,
                role=chosen,
                username=(update.raw.get("callback_query") or {}).get("from", {}).get("username"),
                full_name=(update.raw.get("callback_query") or {}).get("from", {}).get("first_name"),
                db_path=ctx.db_path,
            )
        except AuthError as e:
            # Fallback: if register() rejected because user already exists,
            # switch_role() to the chosen role instead of leaving the user
            # with a stuck spinner and a confusing error message.
            err_text = str(e)
            if "already registered" in err_text.lower() or "switch_role" in err_text.lower():
                try:
                    u = switch_role(
                        telegram_id=update.telegram_id,
                        new_role=chosen,
                        db_path=ctx.db_path,
                    )
                    ctx.send(update.chat_id,
                             f"🔄 Ты уже зарегистрирован — переключил роль на "
                             f"{_role_label(chosen)}.\n\n" + _whoami_card(u))
                    return
                except AuthError as inner:
                    ctx.send(update.chat_id,
                             f"⚠️ Не получилось переключить роль: {escape_html(str(inner))}")
                    return
            ctx.send(update.chat_id, f"⚠️ Не получилось зарегистрировать: {escape_html(err_text)}")
            return
        ctx.send(update.chat_id, _whoami_card(u, just_registered=True))
    finally:
        # Best-effort ack — stops the Telegram spinner regardless of outcome.
        if callback_id:
            ctx.ack_callback(callback_id)


def handle_admin_invite_text(update: Update, ctx: BotCtx) -> bool:
    """If the user just typed a string and we know they want admin,
    try to consume the invite.

    Returns True if this update was consumed as an admin invite.
    Returns False if it should be processed normally (e.g. as a /help).
    """
    if update.telegram_id is None or update.chat_id is None or not update.text:
        return False
    # We trigger this ONLY if there's no existing user and the text
    # doesn't look like a bot command.
    if update.text.startswith("/"):
        return False
    if resolve(update.telegram_id, db_path=ctx.db_path) is not None:
        # Already registered — let the normal text path handle it.
        return False
    # Try as admin invite.
    code = update.text.strip()
    try:
        u = register(
            telegram_id=update.telegram_id,
            role="admin",
            username=update.raw.get("message", {}).get("from", {}).get("username"),
            full_name=update.raw.get("message", {}).get("from", {}).get("first_name"),
            invite_code=code,
            db_path=ctx.db_path,
        )
    except InvalidInviteCodeError as e:
        ctx.send(update.chat_id,
                 f"⚠️ Invite code не подошёл: {escape_html(str(e))}")
        return True
    except AuthError as e:
        ctx.send(update.chat_id, f"⚠️ Не получилось: {escape_html(str(e))}")
        return True
    ctx.send(update.chat_id, _whoami_card(u, just_registered=True))
    return True


def _whoami_card(user, just_registered: bool = False) -> str:
    badge = (
        f"✅ <b>Готово</b>, вы зарегистрированы как "
        f"{_role_label(user.role)}.\n\n"
        if just_registered
        else ""
    )
    return (
        f"{badge}"
        f"🆔 telegram_id: <code>{user.telegram_id}</code>\n"
        f"🎭 Роль: {_role_label(user.role)} ({user.role})\n"
        f"📅 Зарегистрирован: {user.created_at or '—'}\n"
        f"🔄 Последнее обновление: {user.updated_at or '—'}\n"
        f"⚙️ Активность: {'OK' if user.is_active else 'disabled'}"
    )


def handle_whoami(update: Update, ctx: BotCtx) -> None:
    if update.chat_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path) if update.telegram_id else None
    if user is None:
        ctx.send(
            update.chat_id,
            "ℹ️ Ты ещё не зарегистрирован. Нажми /start чтобы выбрать роль.",
        )
        return
    ctx.send(update.chat_id, _whoami_card(user))


def handle_help(update: Update, ctx: BotCtx) -> None:
    if update.chat_id is None:
        return
    body = (
        "<b>📚 Команды «Маркетинговый радар» бота</b>\n\n"
        "/start — выбрать роль (первый раз) или карточка профиля\n"
        "/whoami — текущая роль и регистрационные данные\n"
        "/switch — сменить роль (admin → не-admin требует подтверждения)\n"
        "/help   — эта справка\n"
        "/status — <i>(admin) оперативная сводка pipeline/poller</i>\n"
        "/alerts [банк] [severity] [offset] — alias для /alert\n"
        "/drafts &lt;банк|продукт&gt; — alias для /script\n"
        "/reports [status|category] [limit] — <i>(admin) field reports</i>\n\n"
        "Любой текст после регистрации создаёт field report: бот попросит "
        "выбрать категорию. Голос сохраняется как voice_logged без "
        "автоматической расшифровки в text-only фазе.\n\n"
        "<b>Phase 3 (без LLM, ~$0):</b>\n"
        "/rate &lt;банк|продукт&gt; — текущая ставка + краткая история\n"
        "/alert [банк] [severity] [offset] — последние события с пагинацией\n"
        "/compliance &lt;текст&gt; — pre-check по 54 правилам (legal/regulatory/brand)\n"
        "/script &lt;банк|продукт&gt; — Variant A (нейтральный) + Variant B "
        "(продающий), каждый с compliance pre-check. Block → SAVE_DRAFT "
        "(admin/product). Idempotency: повторный /script возвращает "
        "сохранённые варианты без нового LLM-вызова.\n"
    )
    ctx.send(update.chat_id, body)


def handle_switch(update: Update, ctx: BotCtx) -> None:
    if update.chat_id is None or update.telegram_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None:
        ctx.send(update.chat_id, "Сначала /start.")
        return
    ctx.send(
        update.chat_id,
        f"Текущая роль: <b>{user.role}</b>. Выбери новую:",
        reply_markup=switch_role_keyboard(user.role),
    )


def handle_switch_pick(update: Update, ctx: BotCtx) -> None:
    """callback on a /switch button."""
    if update.telegram_id is None or update.chat_id is None:
        return
    if not update.callback_data or not update.callback_data.startswith("SWITCH:"):
        return
    new_role = update.callback_data[len("SWITCH:"):]
    if new_role not in VALID_ROLES:
        return
    try:
        u = switch_role(int(update.telegram_id), new_role, db_path=ctx.db_path)
    except AdminDowngradeConfirmError as e:
        ctx.send(
            update.chat_id,
            f"⚠️ Смена admin → non-admin требует подтверждения. "
            f"Пришли команду:\n<code>/switch confirm {new_role} {SWITCH_CONFIRM_PHRASE}</code>",
        )
        if update.raw.get("callback_query", {}).get("id"):
            ctx.ack_callback(update.raw["callback_query"]["id"])
        return
    except AuthError as e:
        ctx.send(update.chat_id, f"⚠️ Не получилось: {escape_html(str(e))}")
        return
    ctx.send(update.chat_id, _whoami_card(u))
    if update.raw.get("callback_query", {}).get("id"):
        ctx.ack_callback(update.raw["callback_query"]["id"])


def handle_switch_confirm_text(update: Update, ctx: BotCtx) -> bool:
    """Handle text-based confirmation for admin downgrade.

    Format: "/switch confirm <role> CONFIRM_DROP_ADMIN".
    Returns True if handled (so the generic text path doesn't double-fire).
    """
    if update.telegram_id is None or update.chat_id is None or not update.text:
        return False
    if not update.text.lower().startswith("/switch confirm"):
        return False
    parts = update.text.split()
    # Expected: /switch confirm <role> CONFIRM_DROP_ADMIN
    if len(parts) != 4:
        ctx.send(
            update.chat_id,
            "Формат: <code>/switch confirm &lt;role&gt; "
            f"{SWITCH_CONFIRM_PHRASE}</code>",
        )
        return True
    _, _, new_role, phrase = parts
    if new_role not in VALID_ROLES or phrase != SWITCH_CONFIRM_PHRASE:
        ctx.send(update.chat_id, "Неверная роль или confirmation phrase.")
        return True
    try:
        u = switch_role(
            int(update.telegram_id),
            new_role,
            confirm=phrase,
            db_path=ctx.db_path,
        )
    except AuthError as e:
        ctx.send(update.chat_id, f"⚠️ Не получилось: {escape_html(str(e))}")
        return True
    ctx.send(update.chat_id, _whoami_card(u))
    return True


def handle_status(update: Update, ctx: BotCtx) -> None:
    """Admin-only operational summary."""
    if update.chat_id is None or update.telegram_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None:
        ctx.send(update.chat_id, "Сначала /start.")
        return
    if user.role != "admin":
        ctx.send(update.chat_id, "⚠️ /status доступен только admin.")
        return
    conn = sqlite3.connect(str(ctx.db_path), timeout=5)
    try:
        n_users = conn.execute("SELECT COUNT(*) FROM telegram_users").fetchone()[0]
        n_updates = conn.execute("SELECT COUNT(*) FROM telegram_updates").fetchone()[0]
        n_open_invites = conn.execute(
            "SELECT COUNT(*) FROM telegram_invite_codes WHERE used_at IS NULL"
        ).fetchone()[0]
        try:
            n_field_reports = conn.execute(
                "SELECT COUNT(*) FROM field_reports"
            ).fetchone()[0]
        except sqlite3.OperationalError:
            # Phase 2 migration may be applied immediately after the bot
            # binary is deployed; keep the Phase 1 status command usable.
            n_field_reports = 0
    finally:
        conn.close()
    body = (
        "<b>📊 Оперативная сводка</b>\n\n"
        f"👥 Зарегистрировано: <b>{n_users}</b>\n"
        f"📨 Обработано updates: <b>{n_updates}</b>\n"
        f"🔑 Open admin invites: <b>{n_open_invites}</b>\n"
        f"📝 Field reports: <b>{n_field_reports}</b>\n"
        f"📞 Polling: <i>live</i>\n"
    )
    ctx.send(update.chat_id, body)


def _parse_reports_args(text: str) -> tuple[Optional[str], Optional[str], int]:
    """Parse the bounded admin syntax: /reports [status|category] [limit]."""
    parts = text.split()[1:]
    status = None
    category = None
    limit = 20
    for part in parts:
        if part.isdigit():
            limit = max(1, min(int(part), 20))
        elif part in REPORT_STATUSES:
            status = part
        elif part in CATEGORIES:
            category = part
        else:
            raise FieldReportError("используй status/category из /help")
    if status and category:
        raise FieldReportError("выбери либо status, либо category")
    return status, category, limit


def handle_reports(update: Update, ctx: BotCtx) -> None:
    """Admin-only bounded report inspection."""
    if update.chat_id is None or update.telegram_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None:
        ctx.send(update.chat_id, "Сначала /start.")
        return
    if user.role != "admin":
        ctx.send(update.chat_id, "⚠️ /reports доступен только admin.")
        return
    try:
        status, category, limit = _parse_reports_args(update.text or "")
        result = list_reports(
            status=status,
            category=category,
            limit=limit,
            db_path=ctx.db_path,
        )
    except FieldReportError as exc:
        ctx.send(update.chat_id, f"⚠️ Формат /reports: {escape_html(str(exc))}")
        return
    if not result["items"]:
        ctx.send(update.chat_id, "📝 Field reports пока нет.")
        return
    lines = [f"<b>📝 Field reports: {result['total']}</b>"]
    for item in result["items"]:
        category_label = CATEGORY_LABELS.get(item["category"], "без категории")
        preview = item["content_text"] or f"voice file_id: {item['voice_file_id']}"
        preview = escape_html(preview.replace("\n", " ")[:240])
        lines.append(
            f"\n<b>#{item['id']}</b> · {escape_html(item['status'])} · "
            f"{escape_html(category_label)}\n"
            f"role={escape_html(item['author_role'])}, "
            f"telegram_id={item['telegram_id']}\n{preview}"
        )
    ctx.send(update.chat_id, "\n".join(lines))


def handle_field_text(update: Update, ctx: BotCtx) -> bool:
    """Capture free text from a registered user and request a category."""
    if update.chat_id is None or update.telegram_id is None or not update.text:
        return False
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None or not user.is_active:
        return False
    try:
        report, created = create_text_report(update, user, db_path=ctx.db_path)
    except FieldReportError as exc:
        ctx.send(update.chat_id, f"⚠️ Не удалось принять сигнал: {escape_html(str(exc))}")
        return True
    if created:
        prefix = "✅ Сигнал принят."
    else:
        prefix = "ℹ️ Этот сигнал уже принят."
    ctx.send(
        update.chat_id,
        f"{prefix} Выбери категорию для field report <b>#{report['id']}</b>:",
        reply_markup=field_report_category_keyboard(report["id"]),
    )
    return True


# Sprint 42: separator between the original Phase 2 free-text path and the
# new /report command. /report is the canonical field-employee comment path;
# it bypasses the awaiting_category flow because compliance is the only
# structural decision the bot needs to make on a free-form comment.
REPORT_HINT = (
    "💡 Пришли <code>/report</code> и текст одним сообщением, "
    "например:\n<code>/report Клиент жалуется на долгое одобрение ипотеки</code>"
)


def handle_report_command(update: Update, ctx: BotCtx) -> bool:
    """Sprint 42 — `/report <text>` direct-comment command.

    Pipeline:
      1. Strip the `/report ` prefix; empty body → friendly hint, no DB row.
      2. INSERT field_reports row with status='text_logged' + run
         compliance_check_text() on the body.
      3. UPDATE the same row with compliance_level + flags + suggestions.
      4. INSERT audit_log row (action='text_report_logged', details JSON).
      5. Reply with a compact verdict line — never echo the body back.

    Pattern ibl-e342914ba22d: Telegram bot token is NEVER echoed.
    """
    if update.chat_id is None or update.telegram_id is None or not update.text:
        return False
    raw = update.text.strip()
    if not (raw == "/report" or raw.startswith("/report@")):
        if raw.lower().startswith("/report "):
            body = raw[len("/report "):].strip()
        elif raw.lower().startswith("/report\t"):
            body = raw[len("/report"):].lstrip()
        else:
            return False
    else:
        body = ""
    if not body:
        ctx.send(update.chat_id, REPORT_HINT)
        return True
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None or not user.is_active:
        ctx.send(update.chat_id, "Сначала /start.")
        return True

    # Compliance verdict on the body. `check_text` raises ValueError on
    # pathological inputs (empty / >100k); we already trimmed body so the
    # only failure mode is degenerate content we accept as 'skipped'.
    from app.services.compliance_check import check_text

    try:
        compliance = check_text(body)
    except Exception as exc:  # noqa: BLE001 — compliance is advisory here
        LOG.warning("compliance_check failed in /report: %s", type(exc).__name__)
        compliance = {"level": "skipped", "flags": [], "suggestions": []}

    try:
        report, created = create_text_logged_report(
            update, user, body,
            compliance=compliance,
            transcription_provider="text",
            db_path=ctx.db_path,
        )
    except FieldReportError as exc:
        ctx.send(
            update.chat_id,
            f"⚠️ Не удалось сохранить комментарий: {escape_html(str(exc))}",
        )
        return True

    # Audit: action='text_report_logged', entity_type='field_report',
    # entity_id=row.id, details JSON carries telegram_id/role/username/body_len.
    try:
        conn = sqlite3.connect(str(ctx.db_path), timeout=5)
        try:
            conn.execute(
                """INSERT INTO audit_log
                   (user_id, action, entity_type, entity_id, details, created_at)
                   VALUES (?, ?, ?, ?, ?, datetime('now'))""",
                (
                    int(update.telegram_id),
                    "text_report_logged",
                    "field_report",
                    int(report["id"]),
                    json.dumps(
                        {
                            "telegram_id": int(update.telegram_id),
                            "role": user.role,
                            "username": user.username or "",
                            "compliance_level": compliance.get("level"),
                            "body_len": len(body),
                            "transcription_provider": "text",
                            "report_id": int(report["id"]),
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        # audit_log table missing or schema drift — observability, not
        # system-of-record. Never crash the user-visible reply on it.
        LOG.warning("audit_log insert failed for /report: %s", type(exc).__name__)

    level = str(compliance.get("level") or "skipped").lower()
    icon = {
        "ok": "✅",
        "warn": "⚠️",
        "block": "🚫",
        "skipped": "ℹ️",
        "error": "ℹ️",
    }.get(level, "ℹ️")
    verb = {
        "ok": "ok",
        "warn": "warn",
        "block": "block",
        "skipped": "пропущен",
        "error": "пропущен",
    }.get(level, "пропущен")
    flag_count = len(compliance.get("flags") or [])
    ctx.send(
        update.chat_id,
        f"{icon} Комментарий <b>#{report['id']}</b> записан · "
        f"комплаенс: <b>{escape_html(verb)}</b> · "
        f"{len(body)} символов · {flag_count} флаг(ов)",
    )
    return True


def handle_voice(update: Update, ctx: BotCtx) -> bool:
    """Sprint 38/42 — Transcribe voice messages through the STT provider chain.

    Pipeline:
        1. create_voice_report (idempotent on update_id) — keeps Phase 7
           field_reports contracts intact (voice rows still 'voice_logged').
        2. download bytes via TelegramTransport.get_file.
        3. transcribe_voice() chain (gpt-4o-transcribe -> whisper-1 ->
           gigachat:salute-speech). The GigaChat step is the Sprint 42
           fallback that uses GIGACHAT_CREDENTIALS from env / settings.json.
        4. compliance_check_text() on the transcript (54 rules ФЗ-230/152/115).
        5. persist to voice_transcriptions (parallel table) + audit_log entry.
        6. reply in Telegram with the transcript and the compliance badge.

    Honest failure: when ALL providers are unavailable the chain returns a
    typed `provider_unavailable` / `no_credential` envelope. We tell the
    user honestly ("расшифровка недоступна") without ever promising a
    transcript we don't have, and without echoing the missing API key.
    Pattern ibl-e342914ba22d: tokens never appear in chat / logs / edit args.
    """
    if update.chat_id is None or update.telegram_id is None or not update.voice_file_id:
        return False
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None or not user.is_active:
        ctx.send(update.chat_id, "Сначала /start.")
        return True
    try:
        report, created = create_voice_report(update, user, db_path=ctx.db_path)
    except FieldReportError as exc:
        ctx.send(update.chat_id, f"⚠️ Не удалось сохранить голосовой сигнал: {escape_html(str(exc))}")
        return True
    state = "записан" if created else "уже был записан"

    # Lazy imports keep the module surface small + isolate circular risk.
    from app.services.voice_transcription import (
        ENGINE_OPENAI_PRIMARY,
        ENGINE_OPENAI_SECONDARY,
        KIND_NO_CREDENTIAL,
        transcribe_voice,
        persist_transcription,
        record_audit_log_entry,
    )

    audio_bytes: Optional[bytes] = None
    download_error: Optional[str] = None
    transport = getattr(ctx, "transport", None)
    if transport is not None and hasattr(transport, "get_file"):
        try:
            audio_bytes = transport.get_file(update.voice_file_id)
        except Exception as exc:  # noqa: BLE001
            download_error = type(exc).__name__
    if audio_bytes is None:
        record_audit_log_entry(
            db_path=ctx.db_path,
            actor_telegram_id=user.telegram_id,
            actor_role=user.role,
            action="voice_transcription_download_failed",
            payload={
                "message_id": update.message_id,
                "update_id": update.update_id,
                "voice_file_id": update.voice_file_id,
                "error_kind": "download_failed",
                "error_detail": download_error or "no_transport",
            },
        )
        ctx.send(
            update.chat_id,
            f"🎙 Голосовой сигнал #{report['id']} {state}, "
            "но скачать файл не удалось. Пришли текстом, если нужна проверка.",
        )
        return True

    result = transcribe_voice(
        audio_bytes,
        mime_type="audio/ogg",
        language="ru",
    )
    error_kind = (result.get("error") or {}).get("kind") if result.get("error") else None
    engine_used = result.get("engine_used", "") or ""
    compliance_status = result.get("compliance_status", "error")
    transcript = (result.get("transcript") or "").strip()

    # Sprint 42: stamp the provider onto field_reports.transcription_provider
    # so the audit trail is complete in one row (no JOIN required to know
    # which engine produced a given voice_logged entry).
    try:
        conn_provider = sqlite3.connect(str(ctx.db_path), timeout=5)
        try:
            conn_provider.execute(
                "UPDATE field_reports SET transcription_provider = ? WHERE id = ?",
                (engine_used or "unavailable", int(report["id"])),
            )
            conn_provider.commit()
        finally:
            conn_provider.close()
    except sqlite3.OperationalError as exc:  # noqa: BLE001
        LOG.warning("transcription_provider update failed: %s", type(exc).__name__)

    # Persist outcome to voice_transcriptions (UNIQUE on telegram_id+message_id).
    persist_outcome: dict = {}
    try:
        persist_outcome = persist_transcription(
            db_path=ctx.db_path,
            telegram_id=user.telegram_id,
            chat_id=update.chat_id,
            message_id=update.message_id,
            update_id=update.update_id,
            voice_file_id=update.voice_file_id,
            voice_duration=update.voice_duration,
            voice_mime="audio/ogg",
            language="ru",
            result=result,
        )
    except Exception as exc:  # noqa: BLE001 — persist failure must not crash handler
        LOG.warning("voice_transcription persist failed: %s", type(exc).__name__)

    record_audit_log_entry(
        db_path=ctx.db_path,
        actor_telegram_id=user.telegram_id,
        actor_role=user.role,
        action="voice_transcription_succeeded" if transcript else "voice_transcription_failed",
        payload={
            "message_id": update.message_id,
            "update_id": update.update_id,
            "voice_file_id": update.voice_file_id,
            "engine_used": engine_used or "unavailable",
            "engine_used_actual": engine_used or "unavailable",
            "latency_ms": result.get("latency_ms", 0),
            "compliance_status": compliance_status,
            "compliance_flags": result.get("compliance_flags", []),
            "error_kind": error_kind or "",
            "transcript_len": len(transcript),
        },
    )

    if not transcript:
        # Honest failure path — never claim a transcript we don't have.
        if error_kind == KIND_NO_CREDENTIAL:
            ctx.send(
                update.chat_id,
                f"🎙 Голосовой сигнал #{report['id']} {state}. "
                "Расшифровка недоступна: STT-провайдер не сконфигурирован. "
                "Пришли этот сигнал текстом, если нужна проверка сейчас.",
            )
        else:
            ctx.send(
                update.chat_id,
                f"🎙 Голосовой сигнал #{report['id']} {state}. "
                f"Не удалось расшифровать ({error_kind or 'unknown'}). "
                "Пришли этот сигнал текстом, если нужна проверка сейчас.",
            )
        return True

    # Compliance-gated reply.
    if compliance_status == "block":
        flags = result.get("compliance_flags", [])
        flags_str = ", ".join(flags) if flags else "без детализации"
        ctx.send(
            update.chat_id,
            f"🚫 Голос #{report['id']} расшифрован, но compliance блок: {flags_str}. "
            "Сигнал НЕ сохранён как content. Пришли переформулировку текстом.",
        )
        return True

    icon = "✅" if compliance_status == "ok" else "⚠️"
    preview = transcript if len(transcript) <= 700 else transcript[:700] + "…"
    ctx.send(
        update.chat_id,
        f"🎙 Голос #{report['id']} {icon} {compliance_status} (engine: {engine_used}).\n"
        f"<i>{escape_html(preview)}</i>",
    )
    return True


# ============================================================ Phase 3A commands

def _parse_args_after_command(text: str) -> str:
    """Return the substring after the first whitespace in a /command line."""
    if not text:
        return ""
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def handle_rate(update: Update, ctx: BotCtx) -> None:
    """/rate <bank|product> — show current rate + short history.

    Open to every registered role (admin/product/sales/marketing).
    Returns the rate card for a single match; the disambiguation
    keyboard for N>1 matches; a polite "не найдено" for 0; a usage
    hint when no query is supplied.
    """
    if update.chat_id is None or update.telegram_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None:
        ctx.send(update.chat_id, "Сначала /start.")
        return
    if not user.is_active:
        ctx.send(update.chat_id, "⚠️ Аккаунт деактивирован. /start чтобы перерегистрироваться.")
        return

    query = _parse_args_after_command(update.text or "")
    if not query:
        ctx.send(
            update.chat_id,
            "ℹ️ <b>/rate &lt;банк или название продукта&gt;</b>\n\n"
            "Примеры:\n"
            "• <code>/rate ВТБ</code>\n"
            "• <code>/rate СмартВклад</code>\n"
            "• <code>/rate Альфа-Банк вклад</code>",
        )
        return

    matches = tc.lookup_rate(query, db_path=ctx.db_path)
    if len(matches) == 1:
        ctx.send(update.chat_id, tc.format_rate_card(matches[0], db_path=ctx.db_path))
        return
    if len(matches) > 1:
        ctx.send(
            update.chat_id,
            tc.format_rate_ambiguous(matches),
            reply_markup=tc.format_rate_ambiguous_keyboard(matches),
        )
        return
    ctx.send(
        update.chat_id,
        f"🔎 По запросу <i>{escape_html(query)}</i> ничего не нашёл.\n"
        "Попробуй короче или по-другому.",
    )


def _rate_pick_callback(update: Update, ctx: BotCtx) -> bool:
    """Handle RATE_PICK:<product_id> inline-button taps."""
    if not update.callback_data or not update.callback_data.startswith(
        tc.RATE_PICK_PREFIX,
    ):
        return False
    if update.chat_id is None or update.telegram_id is None:
        return False
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None or not user.is_active:
        if update.chat_id is not None:
            ctx.send(update.chat_id, "Сначала /start.")
        callback_id = update.raw.get("callback_query", {}).get("id")
        if callback_id:
            ctx.ack_callback(callback_id)
        return True
    raw_id = update.callback_data[len(tc.RATE_PICK_PREFIX):]
    try:
        product_id = int(raw_id)
    except ValueError:
        if update.chat_id is not None:
            ctx.send(update.chat_id, "⚠️ Битый идентификатор продукта.")
        callback_id = update.raw.get("callback_query", {}).get("id")
        if callback_id:
            ctx.ack_callback(callback_id)
        return True
    # Re-run lookup for this exact product_id to render its card.
    chosen = tc._product_by_id(product_id, db_path=ctx.db_path)
    if chosen is None:
        # The product was deleted between match and tap. Honest answer.
        if update.chat_id is not None:
            ctx.send(
                update.chat_id,
                "⚠️ Этот продукт больше не в каталоге. "
                "Попробуй /rate заново.",
            )
    elif update.chat_id is not None:
        ctx.send(update.chat_id, tc.format_rate_card(chosen, db_path=ctx.db_path))
    callback_id = update.raw.get("callback_query", {}).get("id")
    if callback_id:
        ctx.ack_callback(callback_id)
    return True


def handle_alert(update: Update, ctx: BotCtx) -> None:
    """/alert [bank] [severity] [offset] — recent events, role-aware.

    Accepts optional ``bank`` (LIKE), ``severity`` (info|warning|critical),
    and ``offset`` (positive integer for pagination). All four roles
    see the same alerts in Phase 3A; role-based visibility is
    reserved for Phase 3B+ via the ``role`` arg of ``recent_alerts``.
    """
    if update.chat_id is None or update.telegram_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None:
        ctx.send(update.chat_id, "Сначала /start.")
        return
    if not user.is_active:
        ctx.send(update.chat_id, "⚠️ Аккаунт деактивирован.")
        return

    args = _parse_args_after_command(update.text or "").split()
    bank = None
    severity = None
    offset = 0
    for part in args:
        if part.isdigit():
            try:
                offset = max(0, int(part))
            except ValueError:
                offset = 0
        elif part.lower() in tc.VALID_SEVERITIES:
            severity = part.lower()
        elif part:  # treat as bank fragment
            bank = part

    result = tc.recent_alerts(
        bank=bank,
        severity=severity,
        role=user.role,
        limit=tc.MAX_ALERTS_PER_PAGE,
        offset=offset,
        db_path=ctx.db_path,
    )
    if not result["items"] and offset == 0:
        ctx.send(
            update.chat_id,
            f"📨 Алертов пока нет"
            f"{' для банка ' + escape_html(bank) if bank else ''}"
            f"{' / severity ' + escape_html(severity) if severity else ''}.",
        )
        return
    if not result["items"]:
        ctx.send(
            update.chat_id,
            f"ℹ️ Больше алертов нет (offset={offset}). "
            f"Всего: {int(result['total'])}.",
        )
        return
    ctx.send(
        update.chat_id,
        tc.format_alerts_overview(result, bank=bank, severity=severity),
    )


def handle_compliance(update: Update, ctx: BotCtx) -> None:
    """/compliance <text> — 54-rule deterministic pre-check."""
    if update.chat_id is None or update.telegram_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None:
        ctx.send(update.chat_id, "Сначала /start.")
        return
    if not user.is_active:
        ctx.send(update.chat_id, "⚠️ Аккаунт деактивирован.")
        return
    text = _parse_args_after_command(update.text or "")
    if not text:
        ctx.send(
            update.chat_id,
            "ℹ️ <b>/compliance &lt;текст для проверки&gt;</b>\n\n"
            "Пример:\n"
            "• <code>/compliance Гарантированная доходность 30% годовых без риска</code>",
        )
        return
    result = tc.compliance_check_text(text, db_path=ctx.db_path)
    ctx.send(update.chat_id, tc.format_compliance_card(result))


# ============================================================ Phase 3B commands

def _dispatch_script_result(
    update: Update,
    ctx: BotCtx,
    result: sr.ScriptResult,
    user_role: str,
) -> None:
    """Render a ScriptResult across two messages: header + variant cards.

    Block variants get an inline SAVE_DRAFT button when the caller is
    admin/product (everyone sees the rendered card; only those roles
    see the actionable button).
    """
    header = sr.format_script_overview(result)
    ctx.send(update.chat_id, header)

    can_save_draft = user_role in sr.SAVE_DRAFT_ROLES
    for variant_key in (sr.VARIANT_A, sr.VARIANT_B):
        v = result.variants.get(variant_key)
        if v is None:
            continue
        show_button = (
            v.status == sr.STATUS_BLOCKED
            and v.script_id is not None
            and can_save_draft
        )
        body = sr.format_variant_card(v, show_save_draft=show_button)
        if show_button:
            ctx.send(
                update.chat_id,
                body,
                reply_markup=sr.format_save_draft_keyboard(v.script_id),
            )
        else:
            ctx.send(update.chat_id, body)


def handle_script(update: Update, ctx: BotCtx) -> None:
    """/script <bank|product> — generate A/B variants, compliance-gated.

    Open to every registered role (admin/product/sales/marketing).
    Save_draft button is rendered only for admin/product.
    """
    if update.chat_id is None or update.telegram_id is None:
        return
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None:
        ctx.send(update.chat_id, "Сначала /start.")
        return
    if not user.is_active:
        ctx.send(update.chat_id, "⚠️ Аккаунт деактивирован.")
        return

    query = _parse_args_after_command(update.text or "")
    if not query:
        ctx.send(
            update.chat_id,
            "ℹ️ <b>/script &lt;банк или название продукта&gt;</b>\n\n"
            "Генерирует два варианта:\n"
            "• <b>Variant A</b> — нейтральная справка\n"
            "• <b>Variant B</b> — активное предложение\n\n"
            "Каждый вариант проходит compliance pre-check; "
            "🚫 block → не сохраняется как ready, можно "
            "сохранить как draft (admin/product).\n\n"
            "Примеры:\n"
            "• <code>/script ВТБ</code>\n"
            "• <code>/script СмартВклад</code>",
        )
        return

    matches = tc.lookup_rate(query, db_path=ctx.db_path)
    if not matches:
        ctx.send(
            update.chat_id,
            f"🔎 По запросу <i>{escape_html(query)}</i> ничего не нашёл. "
            "Попробуй короче или по-другому.",
        )
        return
    if len(matches) > 1:
        # Disambiguation via inline keyboard — no silent first-result.
        ctx.send(
            update.chat_id,
            f"🔎 Найдено <b>{len(matches)}</b> совпадений — выбери "
            "продукт для генерации скриптов:",
            reply_markup=sr.format_script_ambiguous_keyboard(matches),
        )
        return

    chosen = matches[0]
    result = sr.generate_scripts(
        bank=chosen.bank,
        product_name=chosen.product_name,
        product_id=int(chosen.product_id),
        event_id=None,
        created_by_telegram_id=int(update.telegram_id),
        db_path=ctx.db_path,
    )
    _dispatch_script_result(update, ctx, result, user.role)


def _script_pick_callback(update: Update, ctx: BotCtx) -> bool:
    """Handle SCRIPT_PICK:<product_id> inline-button taps.

    Same ownership check as _rate_pick_callback. The product_id is
    resolved via ``_product_by_id`` (shared with /rate) so we get a
    bank_name and product_name to feed the rewriter.
    """
    if not update.callback_data or not update.callback_data.startswith(
        sr.SCRIPT_PICK_PREFIX,
    ):
        return False
    if update.chat_id is None or update.telegram_id is None:
        return False
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None or not user.is_active:
        if update.chat_id is not None:
            ctx.send(update.chat_id, "Сначала /start.")
        callback_id = update.raw.get("callback_query", {}).get("id")
        if callback_id:
            ctx.ack_callback(callback_id)
        return True

    raw_id = update.callback_data[len(sr.SCRIPT_PICK_PREFIX):]
    try:
        product_id = int(raw_id)
    except ValueError:
        if update.chat_id is not None:
            ctx.send(update.chat_id, "⚠️ Битый идентификатор продукта.")
        callback_id = update.raw.get("callback_query", {}).get("id")
        if callback_id:
            ctx.ack_callback(callback_id)
        return True

    chosen = tc._product_by_id(product_id, db_path=ctx.db_path)
    if chosen is None:
        if update.chat_id is not None:
            ctx.send(
                update.chat_id,
                "⚠️ Этот продукт больше не в каталоге. "
                "Попробуй /script заново.",
            )
    else:
        result = sr.generate_scripts(
            bank=chosen.bank,
            product_name=chosen.product_name,
            product_id=int(chosen.product_id),
            event_id=None,
            created_by_telegram_id=int(update.telegram_id),
            db_path=ctx.db_path,
        )
        _dispatch_script_result(update, ctx, result, user.role)
    callback_id = update.raw.get("callback_query", {}).get("id")
    if callback_id:
        ctx.ack_callback(callback_id)
    return True


def _save_draft_callback(update: Update, ctx: BotCtx) -> bool:
    """Handle SAVE_DRAFT:<script_id> inline-button taps.

    RBAC: only admin/product can promote a compliance_blocked row to
    status='draft'. Other roles see an honest 'forbidden' reply; the
    button is hidden from them in the first place but defense in depth
    keeps the handler safe if a stale callback arrives.
    """
    if not update.callback_data or not update.callback_data.startswith(
        sr.SAVE_DRAFT_PREFIX,
    ):
        return False
    if update.chat_id is None or update.telegram_id is None:
        return False
    user = resolve(update.telegram_id, db_path=ctx.db_path)
    if user is None or not user.is_active:
        if update.chat_id is not None:
            ctx.send(update.chat_id, "Сначала /start.")
        callback_id = update.raw.get("callback_query", {}).get("id")
        if callback_id:
            ctx.ack_callback(callback_id)
        return True

    if user.role not in sr.SAVE_DRAFT_ROLES:
        if update.chat_id is not None:
            ctx.send(
                update.chat_id,
                "⚠️ SAVE_DRAFT доступен только admin/product.",
            )
        callback_id = update.raw.get("callback_query", {}).get("id")
        if callback_id:
            ctx.ack_callback(callback_id)
        return True

    raw_id = update.callback_data[len(sr.SAVE_DRAFT_PREFIX):]
    try:
        script_id = int(raw_id)
    except ValueError:
        if update.chat_id is not None:
            ctx.send(update.chat_id, "⚠️ Битый идентификатор скрипта.")
        callback_id = update.raw.get("callback_query", {}).get("id")
        if callback_id:
            ctx.ack_callback(callback_id)
        return True

    try:
        result = sr.save_draft(script_id, db_path=ctx.db_path)
    except ValueError as exc:
        if update.chat_id is not None:
            ctx.send(
                update.chat_id,
                f"⚠️ Не удалось сохранить draft: {escape_html(str(exc))}",
            )
        callback_id = update.raw.get("callback_query", {}).get("id")
        if callback_id:
            ctx.ack_callback(callback_id)
        return True

    if update.chat_id is not None:
        ctx.send(
            update.chat_id,
            f"📝 Скрипт <b>#{int(result['id'])}</b> сохранён как draft. "
            "Можно редактировать в Web UI.",
        )
    callback_id = update.raw.get("callback_query", {}).get("id")
    if callback_id:
        ctx.ack_callback(callback_id)
    return True


# ============================================================ Notification callbacks

NOTIFICATION_COMMAND_PREFIX = "CMD:"


def _notification_command_callback(update: Update, ctx: BotCtx) -> None:
    """Turn a short outbound-notification callback into an existing command."""
    callback_id = update.raw.get("callback_query", {}).get("id")
    if callback_id:
        ctx.ack_callback(callback_id)
    data = str(update.callback_data or "")
    payload = data[len(NOTIFICATION_COMMAND_PREFIX):]
    action, _, value = payload.partition(":")
    command_map = {
        "RATE": "/rate",
        "SCRIPT": "/script",
        "ALERT": "/alert",
    }
    command = command_map.get(action)
    if not command:
        return
    text = f"{command} {value}".strip()
    synthetic = replace(
        update,
        update_type="message",
        text=text,
        callback_data=None,
    )
    if action == "RATE":
        handle_rate(synthetic, ctx)
    elif action == "SCRIPT":
        handle_script(synthetic, ctx)
    else:
        handle_alert(synthetic, ctx)


# ============================================================ Dispatcher

PROPOSAL_COMMAND_ALIASES = {
    "/status": "/status",
    "/alerts": "/alert",
    "/drafts": "/script",
}


def _normalize_proposal_command(update: Update) -> Update:
    """Map proposal command names to the existing canonical handlers.

    Arguments and Telegram's optional ``@bot`` suffix are preserved.  Keeping
    this normalization at the dispatcher boundary means aliases cannot drift
    from the real /alert, /script, and /status implementations.
    """
    text = (update.text or "").strip()
    if not text:
        return update
    parts = text.split(maxsplit=1)
    command, separator, mention = parts[0].partition("@")
    canonical = PROPOSAL_COMMAND_ALIASES.get(command.lower())
    if canonical is None:
        return update
    normalized = canonical + (f"@{mention}" if separator else "")
    if len(parts) == 2:
        normalized += f" {parts[1]}"
    return replace(update, text=normalized)


def dispatch(update: Update, ctx: BotCtx) -> None:
    """Top-level dispatcher. Idempotent: unknown updates are ignored."""
    ctx.bump("received")
    if not update.update_id:
        return
    # 1) Callback queries (role picker / switch picker / report category).
    if update.update_type == "callback_query" and update.callback_data:
        cd = update.callback_data
        if cd.startswith(PICKER_PREFIX):
            handle_role_pick(update, ctx)
            return
        if cd.startswith("SWITCH:"):
            handle_switch_pick(update, ctx)
            return
        if cd.startswith(REPORT_PREFIX):
            _report_category_callback(update, ctx)
            return
        if cd.startswith(tc.RATE_PICK_PREFIX):
            _rate_pick_callback(update, ctx)
            return
        if cd.startswith(sr.SCRIPT_PICK_PREFIX):
            _script_pick_callback(update, ctx)
            return
        if cd.startswith(sr.SAVE_DRAFT_PREFIX):
            _save_draft_callback(update, ctx)
            return
        if cd.startswith(NOTIFICATION_COMMAND_PREFIX):
            _notification_command_callback(update, ctx)
            return
        # Ack an unknown callback so the spinner stops.
        if update.raw.get("callback_query", {}).get("id"):
            ctx.ack_callback(update.raw["callback_query"]["id"])
        return

    # 2) Message updates: voice is a first-class, terminal Phase 2 path.
    if update.update_type != "message":
        return
    if update.voice_file_id:
        handle_voice(update, ctx)
        return
    if not update.text:
        return

    update = _normalize_proposal_command(update)
    text = update.text or ""
    if text == "/start" or text.startswith("/start@"):
        handle_start(update, ctx)
        return
    if text == "/help" or text.startswith("/help@"):
        handle_help(update, ctx)
        return
    if text == "/whoami" or text.startswith("/whoami@"):
        handle_whoami(update, ctx)
        return
    if text == "/status" or text.startswith("/status@"):
        handle_status(update, ctx)
        return
    if text == "/reports" or text.startswith("/reports ") or text.startswith("/reports@"):
        handle_reports(update, ctx)
        return
    if text == "/switch" or text.startswith("/switch@"):
        handle_switch(update, ctx)
        return
    # Phase 3A commands
    if text == "/rate" or text.startswith("/rate ") or text.startswith("/rate@"):
        handle_rate(update, ctx)
        return
    if text == "/alert" or text.startswith("/alert ") or text.startswith("/alert@"):
        handle_alert(update, ctx)
        return
    if text == "/compliance" or text.startswith("/compliance ") or text.startswith("/compliance@"):
        handle_compliance(update, ctx)
        return
    # Phase 3B command
    if text == "/script" or text.startswith("/script ") or text.startswith("/script@"):
        handle_script(update, ctx)
        return
    # Sprint 42: /report <text> direct-comment command.
    if (
        text == "/report"
        or text.startswith("/report ")
        or text.startswith("/report\t")
        or text.startswith("/report@")
    ):
        handle_report_command(update, ctx)
        return
    if text.lower().startswith("/switch confirm"):
        if handle_switch_confirm_text(update, ctx):
            return
    # 3) Admin invite text (only if not yet registered).
    if handle_admin_invite_text(update, ctx):
        return
    # 4) Registered users' free text becomes a field report.
    if handle_field_text(update, ctx):
        return
    # 5) Unknown user/text. Don't echo data — just a polite nudge.
    if update.chat_id is not None:
        ctx.send(update.chat_id, "Не понял. /help для списка команд.")


# ============================================================ Run loop

def run_daemon(*, stop_after_sec: Optional[float] = None) -> int:
    """Run the one permitted long-poll owner.

    The atomic lease is acquired before any Telegram call, so a duplicate
    process exits without racing ``getUpdates``.  The owner also removes a
    stale webhook (without dropping pending updates) before polling.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    try:
        lease = PollerLease().acquire()
    except PollerAlreadyRunning as exc:
        LOG.warning("telegram_bot poller already running (pid=%s); exiting", exc.pid)
        return 0

    try:
        try:
            token = require_token()
        except BotTokenMissing as exc:
            print(exc)
            return 0

        transport = TelegramTransport(token=token)
        polling_mode = transport.ensure_polling_mode()
        if not polling_mode.get("ok"):
            LOG.error(
                "telegram polling preflight failed at %s; refusing getUpdates loop",
                polling_mode.get("stage", "unknown"),
            )
            return 1
        if polling_mode.get("webhook_was_configured"):
            LOG.info("removed existing Telegram webhook; pending updates preserved")

        ctx = BotCtx(transport=transport)
        LOG.info("telegram_bot daemon started (single poller, token present)")
        offset: Optional[int] = None
        started = time.monotonic()
        while True:
            if stop_after_sec is not None and time.monotonic() - started > stop_after_sec:
                return 0
            updates, next_offset = transport.poll_once(offset=offset)
            if updates:
                for update in updates:
                    recorded = record_update(update)
                    if not recorded:
                        ctx.bump("skipped_duplicate")
                        continue
                    try:
                        dispatch(update, ctx)
                        mark_update_processed(update.update_id, result="ok")
                        ctx.bump("processed")
                    except Exception as exc:
                        LOG.warning("dispatch raised: %s", type(exc).__name__)
                        mark_update_processed(update.update_id, error=str(exc)[:200])
                        ctx.bump("errors")
                offset = next_offset
            time.sleep(transport._poll_interval_sec)
    finally:
        lease.release()


# ============================================================ CLI

def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m app.services.telegram_bot",
        description="Marketing Radar — Phase 6 bot dispatcher.",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Process one polling batch and exit (uses token if set, "
             "else exit 0 with a clear message).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Smoke / fake-mode: never calls the Telegram API; "
             "returns 0 immediately if any token-shaped value is present.",
    )
    p.add_argument(
        "--stop-after-sec",
        type=float,
        default=None,
        help="Stop the daemon after N wall-clock seconds (used by tests).",
    )
    p.add_argument("--json", action="store_true", help="JSON status output")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_parser().parse_args(argv)

    if args.dry_run:
        # Dry-run: validate auth + transport wiring without real network.
        try:
            token = require_token()
        except BotTokenMissing:
            print("DRY-RUN: no token configured. Bot would exit 0.")
            return 0
        transport = TelegramTransport(token=token)
        ctx = BotCtx(transport=transport)
        # 0 updates — just confirm the wiring loads.
        if args.json:
            print(json.dumps({"ok": True, "dry_run": True, "updates": 0,
                              "token_present": True}, ensure_ascii=False))
        else:
            print("DRY-RUN: token present, transport wired, dispatch loaded. 0 updates.")
        return 0

    if args.once:
        try:
            lease = PollerLease().acquire()
        except PollerAlreadyRunning as exc:
            if args.json:
                print(json.dumps({
                    "ok": False,
                    "mode": "once",
                    "reason": "poller_already_running",
                    "pid": exc.pid,
                }, ensure_ascii=False))
            else:
                print(f"once: poller already running (pid={exc.pid})")
            return 0
        try:
            try:
                token = require_token()
            except BotTokenMissing as exc:
                print(exc)
                return 0
            transport = TelegramTransport(token=token)
            preflight = transport.ensure_polling_mode()
            if not preflight.get("ok"):
                print("once: polling preflight failed")
                return 1
            ctx = BotCtx(transport=transport)
            updates, _ = transport.poll_once()
            processed = 0
            for update in updates:
                recorded = record_update(update)
                if not recorded:
                    continue
                try:
                    dispatch(update, ctx)
                    mark_update_processed(update.update_id, result="ok")
                    processed += 1
                except Exception as exc:
                    LOG.warning("dispatch raised: %s", type(exc).__name__)
                    mark_update_processed(update.update_id, error=str(exc)[:200])
            if args.json:
                print(json.dumps({
                    "ok": True,
                    "mode": "once",
                    "polled": len(updates),
                    "processed": processed,
                }, ensure_ascii=False))
            else:
                print(f"once: polled={len(updates)}, processed={processed}")
            return 0
        finally:
            lease.release()

    # Default: daemon.
    return run_daemon(stop_after_sec=args.stop_after_sec)


if __name__ == "__main__":
    raise SystemExit(main())
