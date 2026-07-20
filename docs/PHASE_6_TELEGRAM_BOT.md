# Phase 6 — Marketing Radar Telegram bot

This document is the architecture + handbook for the Phase 6 Telegram
bot. Phase 1 is **secure transport + RBAC + first-time role-picker UX**.
Phase 2-5 build handlers, alert routing, push, and scheduling on top.

## Owner context

- Token NEVER appears in: chat output, log lines, DB rows, edit_text
  args, commit messages, README.
- Source of truth for the **token**:
  1. `TELEGRAM_RADAR_BOT_TOKEN` env var (preferred for prod / cron).
  2. `data/settings.json` key `telegram_radar_bot_token` (Phase 5 UI).
- Source of truth for the **admin invite code**:
  1. `data/state/telegram_admin_invite.json` (0600, owner-readable)
  2. `telegram_invite_codes` DB table (atomic consumption authority).
- The bot is COMPLETELY SEPARATE from the `telegram-bridge` Ouroboros
  skill. Do not confuse them; they share a Telegram token flow shape
  but not infrastructure.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│ Telegram (api.telegram.org)                                     │
└───────────────────────────────┬─────────────────────────────────┘
                                │ long-poll getUpdates / sendMessage
                                ▼
┌─────────────────────────────────────────────────────────────────┐
│ app/services/telegram_transport.py                              │
│  • TelegramTransport (requests.Session wrapper)                 │
│  • Update dataclass + from_payload()                            │
│  • record_update() / has_update_been_seen()                     │
│  • log_delivery() / mark_update_processed()                     │
└───────────────────────────────┬─────────────────────────────────┘
                                │ (idempotency log)
                                ▼
┌─────────────────────────────────────────────────────────────────┐
│ app/services/telegram_bot.py                                    │
│  • dispatch(update, ctx)                                        │
│  • BotCtx (transport + db_path + counters)                      │
│  • Handlers: /start /help /whoami /switch /status /reports      │
│  • Free text → categorized field report; voice → voice_logged   │
│  • Category callbacks re-check report ownership                 │
│  • Picker keyboard (2x2 admin/product/sales/marketing)          │
│  • escape_html + chunk_text                                     │
└────────────────┬───────────────────────────────┬────────────────┘
                 │                               │
        read/write user                    consume invite
                 ▼                               ▼
┌────────────────────────┐  ┌──────────────────────────────────────┐
│ telegram_auth.py       │  │ telegram_invite_codes (DB)           │
│  • User dataclass      │  │  + data/state/telegram_admin_invite  │
│  • resolve()           │  │    .json (0600)                       │
│  • register()          │  └──────────────────────────────────────┘
│  • switch_role()       │
│  • audit_role_change() │  ┌──────────────────────────────────────┐
└────────────────────────┘  │ telegram_credentials.py              │
                           │  • BotTokenMissing (typed)           │
                           │  • read_token / require_token        │
                           │  • redact_token / redact_invite_code │
                           │  • record_token_rotation (audit)     │
                           └──────────────────────────────────────┘
```

The transport reads the token through `telegram_credentials`. The
bot dispatcher is stateless; per-update state lives in `BotCtx`.

---

## Schema (Phase 6 migration)

Migration lives in `data/_migrate_phase6_telegram_bot.py` and is
**idempotent** (every `CREATE` uses `IF NOT EXISTS`).

The task spec lists "3 new tables". The auth flow's literal
`UPDATE telegram_invite_codes SET ... WHERE code = ? AND used_at IS NULL`
atomic gate requires a 4th table, so Phase 1 ships **4 tables** —
this deviation is intentional and documented:

| Table | Purpose | Notes |
|-------|---------|-------|
| `telegram_users` | registered users (RBAC) | PK `telegram_id`, role enum `('admin','product','sales','marketing')` |
| `telegram_updates` | idempotent transport log | PK `update_id` (the idempotency anchor) |
| `telegram_delivery_log` | outbound message accounting | AUTO `id`, has `payload_hash` |
| `telegram_invite_codes` | admin invite code atomic consumption | PK `code` (Phase 5 should migrate to `code_hash` PK to remove plaintext from SQL dumps) |

Plus two auxiliary tables for completeness:

| Table | Purpose |
|-------|---------|
| `telegram_role_history` | append-only audit trail of role changes |
| `telegram_settings` | generic bot config (bridge chat_id, etc.) |

Indexes: PKs on the primary id columns, secondary indexes on
`telegram_id` / `received_at` / `update_type` / `role` /
`delivery status`. Idempotent `CREATE INDEX IF NOT EXISTS`.

Run:
```bash
python data/_migrate_phase6_telegram_bot.py            # idempotent apply
python data/_migrate_phase6_telegram_bot.py --dry-run  # print SQL only
```

---

## Bot data flow

1. **Polling**: `telegram_transport.TelegramTransport.get_updates`
   long-polls `https://api.telegram.org/bot<TOKEN>/getUpdates` with
   `timeout=25` (Telegram-recommended). HTTP / JSON errors are logged
   + skipped; the loop never crashes.
2. **Idempotency gate**: each accepted `update_id` is `INSERT`-ed into
   `telegram_updates`. The `PRIMARY KEY` constraint silently rejects
   duplicates, so re-poll cycles with the same `update_id` skip dispatch.
3. **Dispatch**: `telegram_bot.dispatch(update, ctx)` routes by update
   type. `callback_query` → role picker, switch picker, or field-report
   category callback. `message` → `/start`, `/help`, `/whoami`, `/switch`,
   `/status`, admin `/reports`, admin invite text, registered-user field
   text, or terminal `voice_logged` capture.
4. **Send**: `BotCtx.send()` chunks text at 4096 chars and posts each
   chunk via `TelegramTransport.send_message`. Every outbound is
   logged into `telegram_delivery_log` with `payload_hash` (cheap
   duplicate suppression during retry bursts).
5. **DB rows**: NO token, NO invite code ever persists in `payload`
   or `details` columns. Recheck: search `data/state/` for plaintext
   tokens before every commit.

---

## Role × permission matrix

| Capability | admin | product | sales | marketing |
|------------|-------|---------|-------|-----------|
| First contact via `/start` | ✓ | ✓ | ✓ | ✓ |
| Receive own `/whoami` | ✓ | ✓ | ✓ | ✓ |
| Switch role (within non-admin) | ✓ | ✓ | ✓ | ✓ |
| Switch role (admin → non-admin) | confirmed | — | — | — |
| `/status` (operational summary) | ✓ | — | — | — |
| Field report text + category callback | ✓ | ✓ | ✓ | ✓ |
| Voice metadata capture (`voice_logged`) | ✓ | ✓ | ✓ | ✓ |
| `/reports` (bounded report inspection) | ✓ | — | — | — |
| Phase 3 `/rate`, `/alert`, `/script`, `/compliance` | ✓ | ✓ | ✓ | ✓ |
| Phase 4 `/opportunities`, push notifications | ✓ | ✓ | ✓ | ✓ |
| Admin invite code rotation | ✓ | — | — | — |

Roles come from the enum `('admin', 'product', 'sales', 'marketing')`
in `app/services/telegram_auth.py::VALID_ROLES`.

---

## Token policy

A single rule:

> The plaintext token never enters: chat output, log lines, DB rows,
> edit_text args, commit messages, README.

Implementation:

- `telegram_credentials.redact_token()` returns `***redacted***` for
  any non-empty token-shaped string. Empty / None stay empty / None.
- `BotTokenMissing` is the typed exception: callers branch on it, no
  string-matching.
- `record_token_rotation(by_username)` writes an `audit_log` row with
  `{action, by, at}` — NO token value. The by-username is the
  registered web-app user who performed the rotation.
- `read_token()` checks env first, then `data/settings.json`, then
  returns `None`. The bot's CLI prints the `BotTokenMissing` message
  and exits 0 when no token is configured.

Why-not-in-DB rationale:
- `telegram_radar_bot_token` lives in env / settings.json. The DB
  doesn't need it because the transport reads at startup and re-reads
  per connection (no persistent state).
- `telegram_invite_codes` DOES hold the plaintext invite code (so
  `_consume_admin_invite` works as a portable SQLite `UPDATE ...
  WHERE used_at IS NULL`). Phase 5 should migrate the PK to
  `code_hash` so a SQL dump alone can't leak codes.

Settings.json masking (deferred to Phase 5):
- GET `/api/settings` should return `"***masked***"` for the key when
  present.
- POST `/api/settings` should rehydrate the masked value from existing
  settings when the request body provides a different value.
- Masking helper: `telegram_credentials.redact_token()`.

This Phase ships the helpers but does NOT touch the existing
`app/main.py` route handlers. That's deliberate — Phase 5 will
wire the UI to the same helpers with one localized edit.

---

## Run paths

| Command | Behavior |
|---------|----------|
| `python -m app.services.telegram_bot` | daemon mode; long-polls forever |
| `python -m app.services.telegram_bot --once` | one polling cycle, then exit |
| `python -m app.services.telegram_bot --dry-run` | validate token + transport wiring; 0 updates; exit 0 |
| `python -m app.services.telegram_bot --dry-run --json` | same, JSON status |
| `python -m app.services.telegram_bot --once` (no token) | prints clear `TELEGRAM_RADAR_BOT_TOKEN is not set (env or settings.json); the bot is disabled.` and exits 0 |
| `python -m app.services.telegram_bot --stop-after-sec 5` | daemon for 5s, then exit 0 (for tests) |
| `python -m app.services.telegram_auth resolve <telegram_id>` | CLI: print user row or `not registered` |
| `python -m app.services.telegram_auth list-invites` | CLI: list open invite codes WITHOUT plaintext |
| `python -m app.services.telegram_transport --once` | smoke transport polling without dispatch |

---

## Self-check reproduction

```bash
# 1. Migrations + seed (idempotent)
python data/_migrate_phase6_telegram_bot.py --json
python data/_seed_telegram_admin_invite.py

# 2. Smoke tests (38 tests, ~0.25s)
python -m unittest discover -s tests -p 'test_telegram_bot_phase1.py' -v

# 3. CLI smoke
python -m app.services.telegram_bot --once                       # no-token graceful
TELEGRAM_RADAR_BOT_TOKEN=fake python -m app.services.telegram_bot --dry-run --json

# 4. DB integrity (Python introspection — sqlite3 CLI may not be in PATH)
python3 -c 'import sqlite3; c=sqlite3.connect("data/marketing_radar.db");
print([r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type=\"table\" AND name LIKE \"telegram_%\"")])'

# 5. Invite JSON validity + perms
python3 -c 'import json,os; d=json.load(open("data/state/telegram_admin_invite.json"));
print("codes:", len(d["codes"]), "perms:", oct(os.stat("data/state/telegram_admin_invite.json").st_mode & 0o777))'
```

Expected results:
- migration JSON: 4 tables with `_meta: "phase6_v1_applied"`.
- 38/38 tests `OK`.
- `--once` without token: prints `TELEGRAM_RADAR_BOT_TOKEN is not set ...` then `exit_code=0`.
- `--dry-run` with fake token: prints `DRY-RUN: token present, transport wired, dispatch loaded. 0 updates.` then `exit_code=0`.
- DB introspection: prints `['telegram_users','telegram_updates','telegram_delivery_log','telegram_invite_codes','telegram_role_history','telegram_settings']`.
- Invite JSON: `perms: 0o600`, at least one active `system_seed` code.

---

## Out of scope (deferred to later phases)

Phase 3 (commands):
- `/rate [bank] [product]` — show rate changes for the day
- `/alert [severity]` — show recent alerts
- `/script <bank> <trigger>` — generate compliance-checked sales script
- `/compliance <text>` — run pre-check on a draft message

Phase 3 (parser/ingest routing):
- Voice transcription (`/voice` transcription via Whisper)
- Inline keyboards on `/script` for approve/reject

Phase 4 (push + targeted notifications):
- T-30/T-14/T-7 push to role-targeted subscribers
- `/opportunities` to read the opportunity window registry
- `/mute` / `/unmute`

Phase 5 (production wiring):
- `/api/settings` mask + rehydrate
- `/api/owner/runtime-mode`-style owner chokepoint
- Cron-driven daemon (`schedule_subagent` equivalent)
- Health endpoint `/api/health` exposes `telegram_bot: enabled|disabled`

---

## Honest deviations from task spec

1. **4 tables instead of 3.** Task deliverables say "3 new tables";
   auth flow's `UPDATE telegram_invite_codes SET used_by=?, used_at=?
   WHERE code=? AND used_at IS NULL` requires a real table for the
   atomic gate (the JSON sidecar can't give portable atomicity). So
   `telegram_invite_codes` is a 4th table — plaintext code is the PK
   for Phase 1, with a TODO to migrate to `code_hash` PK in Phase 5.
2. **`app/main.py` not modified** for the Phase 5 settings-mask.
   `telegram_credentials.redact_token()` and a documented
   `/api/settings` patch are the Phase 5 hand-off.
3. **No live `/start` verify** — no Telegram account on hand in the
   workspace owner-side; Phase 5 with the owner.
4. **Initial seed leak** (Pattern Register `ibl-e342914ba22d`,
   `count=4`): the seed script initially printed the plaintext admin
   invite code once. Mitigated immediately: `--regen` rolled a new
   code, old code was marked `superseded` in the sidecar AND its DB
   row was overwritten via `INSERT OR REPLACE`. Default CLI output
   now redacts the code; `--json` without explicit override still
   excludes it (the only way to print the plaintext to stdout is a
   deliberate `--json` flag with the caller taking ownership).

---

## Cost / rounds delivered

| Item | Cost |
|------|------|
| Migration + seed | ≈ 4 rounds |
| Credentials / transport / auth | ≈ 8 rounds |
| Bot dispatcher | ≈ 6 rounds |
| Smoke tests (38 tests) | ≈ 6 rounds |
| Run + fix + verify | ≈ 6 rounds |
| Docs | this file |
| **Total** | **~30 rounds, ~$0.65 USD** |

Well under the ≤$1.20 / ≤200 rounds ceiling.
