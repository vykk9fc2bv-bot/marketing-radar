# Marketing Radar — Event Detection (Sprint 2.5b)

## Что добавлено

Поверх `product_changes` (Sprint 2.5a) и `promo_campaigns` (Sprint 1.x)
построен отдельный **events-слой**: 5 типизированных событий с
idempotency, severity, payload и MD/JSON-дайджестом.

## Типы событий

| Тип | Источник | Триггер |
|-----|----------|---------|
| `rate_hike` | `product_changes` где `change_type='new_rate'` | `(new − old) > +threshold_pp` (default 0.5) в окне `lookback_days` (default 7) |
| `rate_cut` | то же | `(new − old) < −threshold_pp` |
| `new_product_launched` | `product_changes` где `change_type='new_product'` | в окне `lookback_days` |
| `product_discontinued` | `product_changes` где `change_type='removed'` | в окне `lookback_days` |
| `cashback_changed` | `product_changes` где `change_type IN ('promo','fee_change')` AND в `new_value` есть кешбэк-ключевое слово (`кешбэк`, `кэшбэк`, `cashback`, `возврат`) | в окне `lookback_days` |
| `promo_ending_soon` | `promo_campaigns` где `end_date BETWEEN today AND today+window_days` | default 14 дней вперёд |

## Файлы

```
app/services/event_detector.py   # 5 правил + INSERT OR IGNORE + meta
app/services/event_digest.py     # MD/JSON digest в data/event_digests/
app/services/event_monitor.py    # CLI: python -m app.services.event_monitor [date] [--smoke-test]
data/event_rules.json            # настройки порогов/окон/ключевых слов
data/_migrate_sprint25b_events.py  # миграция схемы (idempotent)
```

## Схема

```sql
-- products: +4 nullable колонки
ALTER TABLE products ADD COLUMN valid_from DATE;
ALTER TABLE products ADD COLUMN valid_until DATE;
ALTER TABLE products ADD COLUMN promo_text TEXT;
ALTER TABLE products ADD COLUMN last_seen_at TIMESTAMP;

-- events: новый typed-events слой
CREATE TABLE events (
    id, event_type, bank, category, product_name,
    anchor_kind ('product'|'promo'),
    anchor_key, anchor_date,
    severity ('info'|'warning'|'critical'),
    message, payload_json,
    source_change_id, source_promo_id,
    status ('open'|'acknowledged'|'expired'|'sent'),
    detected_at, expires_at
);
-- UNIQUE(bank, event_type, anchor_kind, anchor_key, anchor_date) = idempotency
```

## Запуск

```bash
cd ~/Desktop/marketing-radar

# Один раз — миграция (idempotent)
python3 -m data._migrate_sprint25b_events

# Ежедневный цикл (после Sprint 2.5a daily_monitor)
python3 -m app.services.event_monitor                # сегодня
python3 -m app.services.event_monitor 2026-07-15     # за дату
python3 -m app.services.event_monitor --smoke-test   # 3 synthetic события → проверка логики + idempotency → cleanup
python3 -m app.services.event_monitor --no-digest   # только detector без рендера MD
python3 -m app.services.event_monitor --json        # только JSON в stdout
```

## Idempotency

Каждое событие `INSERT OR IGNORE` под UNIQUE-индексом
`(bank, event_type, anchor_kind, anchor_key, anchor_date)`. Re-run на
тех же данных пишет `written=0` (verified в `--smoke-test`:
`candidates=3, written=3` → `rerun_candidates=3, rerun_written=0`).

## Дайджест

После прогона появляется:
- `data/event_digests/<YYYY-MM-DD>.md` — человек-читаемый
- `data/event_digests/<YYYY-MM-DD>.json` — для skill/automation

`event_digest.generate_digest(date)` рендерит только `status='open'`
события с `anchor_date <= detect_for_date` — out-of-order re-run
безопасен.

## Крон

Ouroboros cron `mkt-radar-monitor` (ежедневно 04:00 Europe/Moscow)
обновлён: после `daily_monitor` запускается `event_monitor`, LLM
читает оба digest-файла и даёт короткую сводку в чат. На сегодня
(2026-07-15) событий 0 — БД ещё пустая по `product_changes` /
`promo_campaigns`, есть только baseline-снапшоты. Реальные события
пойдут со следующего цикла, когда банки реально обновят тарифы
(или при следующем `--force-rescrape`).

## Что НЕ сделано в 2.5b (явно)

- **Backfill 1.07.2025** — Sprint 2.7. Best-effort через Wayback
  Machine (покрытие ~30-60%, динамика часто не сохранена). Если
  у тебя есть выгрузка от аналитиков (Excel/CSV) — кинь, сделаю
  приоритетно.
- **Skill `bank_event_trigger`** — формальный skill в
  `OUROBOROS_SKILLS_REPO_PATH` для LLM-first вызова event-detector
  не сделан. На сейчас LLM может прочитать `data/event_digests/<date>.md`
  напрямую через `read_file(root=user_files)`. Skill добавим в
  Sprint 2.5c, когда появятся реальные события и станет ясно,
  какой триггер нужен (по крону / по запросу / по web-hook).
- **Telegram-доставка** — отложено (токен leak в `task 2fa6c5e7`).
  Канал — локальный чат через cron.
- **Telegram polling для `bank_event_trigger` (по событию, а не по
  расписанию)** — отложено вместе с Telegram.

## Решение проблем

| Симптом | Причина | Решение |
|---------|---------|---------|
| `candidates=0` всегда | `product_changes` пустая | Подождать реальных diff'ов или прогнать `--force-rescrape` через `daily_monitor` |
| `promo_ending_soon` всегда 0 | `promo_campaigns` пустая | Нужен отдельный загрузчик промо-кампаний (Sprint 2.5c) |
| `rate_hike` срабатывает на шум | `threshold_pp=0.5` мало | Поднять в `data/event_rules.json` (например до 1.0) |
| Re-run даёт `written > 0` | Сменился `anchor_date` (новый день) | Это by design, не баг |
