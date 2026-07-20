# Phase 2 — Telegram field reports (text-only)

Marketing Radar Phase 2 extends the existing single Telegram polling loop. It
captures free text from a registered role, asks the sender to classify it with
an inline keyboard, and places the result in a review queue. It does **not**
change the product catalogue automatically.

## Scope

- Text message → `field_reports` row with `awaiting_category` status.
- Category callback → the same row with `pending_review` status.
- Categories: `competitor_signal`, `rate_change`, `promotion`, `script_issue`.
- Voice message → `voice_logged` row with Telegram `file_id`; transcription is
  deliberately not implemented in this text-only phase.
- Admin `/reports [status|category] [limit]` inspection, capped at 20 rows.
- `daily_chain` receives a read-only `field_reports` summary step.

## Identity and idempotency

`telegram_updates.update_id` remains the transport-level polling idempotency
key. A field report has its own domain identity:

- `source_update_id` identifies the originating message update and is unique.
- `(telegram_id, chat_id, message_id)` is a second unique guard for a message.
- A category `callback_query` has a different update id and can only update
  the originating report; it cannot create another report.
- The callback handler resolves the sender again and requires ownership of the
  report. Unknown or inactive users cannot mutate it.

## Status contract

| Type | Status | Meaning |
|---|---|---|
| `text` | `awaiting_category` | Saved, waiting for the sender's category button |
| `text` | `pending_review` | Category selected; human review is still required |
| `voice` | `voice_logged` | File metadata retained; no transcription worker exists yet |

Voice is terminal for this phase rather than a fake pending queue. A future
transcription phase can add an explicit transition without changing the text
report contract.

## Files

- `data/_migrate_phase7_field_reports.py` — idempotent schema migration.
- `app/services/field_reports.py` — persistence, category transition, admin
  query, and daily summary service.
- `app/services/telegram_transport.py` — promotes message/voice fields in the
  normalized `Update` object.
- `app/services/telegram_bot.py` — category keyboard, callback path, text and
  voice dispatch, `/reports`.
- `app/services/daily_chain.py` — additive read-only summary step.
- `tests/test_field_reports_phase2.py` — migration, RBAC, callback ownership,
  duplicate message, voice degradation, admin query, and summary tests.

## Apply and verify

```bash
python data/_migrate_phase7_field_reports.py --json
python -m unittest discover -s tests -p 'test_field_reports_phase2.py' -v
python -m unittest discover -s tests -v
python -m app.services.telegram_bot
```

The polling daemon must have only one active instance for the bot token. A
second `getUpdates` process receives Telegram HTTP 409; stop the old process
before replacing it with the custody-managed daemon.

## Explicitly deferred

- Whisper or any other voice transcription provider.
- `/rate`, `/alert`, `/script`, `/compliance` command implementations.
- Automatic product-catalog updates from a field report.
- Role-targeted push notifications and T-30/T-14/T-7 delivery.
