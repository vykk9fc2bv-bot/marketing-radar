# Маркетинговый радар — Project Results

Автономный ИИ-агент для конкурентной разведки в банковских продуктах: ежедневно собирает изменения ставок и продуктов конкурентов, сопоставляет их с макро- и регуляторным контекстом, предлагает контрдействия, проверяет формулировки на compliance и доставляет результат в Web и Telegram.

---

## TL;DR

- **Что:** локальный MVP-агент для мониторинга банковских продуктов и подготовки ответных коммуникаций с проверкой compliance.
- **Для кого:** розничные и SMB-команды банка, которым нужно реагировать на действия конкурентов в течение дня, а не квартала.
- **Где работает:** 5 банков в активном каталоге (СберБанк, Альфа-Банк, ВТБ, Т-Банк, ЕОБ) + 10 банков в реестре мониторинга.
- **Ключевая фича:** замкнутый цикл «сигнал → оценка значимости → контрдействие → compliance pre-check → доставка ответственному по роли» с полным audit-trail.

---

## Проблема

Команды продаж и продуктовой аналитики в банках видят изменения тарифов и условий конкурентов постфактум — на ежемесячных сводках, когда окно реакции уже закрыто. Существующие коммерческие дашборды либо слишком дороги, либо дают поток данных без приоритизации и без учёта российской compliance-специфики (ФЗ-230, ФЗ-152, ФЗ-115, указания ЦБ).

## Решение

«Маркетинговый радар» закрывает цикл от обнаружения изменения до согласованного черновика ответа за один день:

1. Мониторинг 5 банков и агрегаторов в автоматическом режиме;
2. Event-детектор связывает сигнал с категорией продукта и историей;
3. Генератор сценариев создаёт варианты контрдействия (Lite A/B);
4. Детерминированный compliance-движок на 54 правилах проверяет формулировки до отправки;
5. Telegram-бот доставляет результат ответственному сотруднику по роли (admin / product / sales / marketing);
6. Все решения и ответы — в audit-trail с возможностью CSV/XLSX/PDF-выгрузки.

---

## Ключевые возможности

Все цифры — live-данные SQLite `marketing_radar.db` (снимок 2026-07-20):

- **Каталог 207 продуктов** в 5 банках с разбивкой retail/SMB: СберБанк (49), Альфа-Банк (50), ВТБ (51), Т-Банк (49), ЕОБ (8).
- **226 зафиксированных изменений** продуктов (ставки, тарифы, номинации) с provenance и diff-метаданными.
- **237 событий** в event detector: 5 типов (`rate_hike`, `rate_cut`, `new_product_launched`, `product_discontinued`, `promo_ending_soon`) с мажоритарной приоритизацией.
- **97 sentiment-сигналов** и **40 отзывов** конкурентов для оценки рыночного контекста.
- **17 промо-кампаний** с lifecycle (monitoring → T-30 → T-14 → T-7 → win-back) и **10 win-back действий**.
- **28 Lite A/B симуляций** с разметкой вариантов A/B, tone и compliance-уровнем.
- **62 шаблона скриптов** в workflow `draft → review → approved → published` с двусторонней Telegram-интеграцией.
- **12 регуляторных публикаций** ЦБ/ФАС и **3 макро-индикатора** (ключевая ставка + FX) для контекста алертов.
- **275 записей audit-trail** с action-типизацией (script_created, lite_ab_winner_set, source_chain_selection, synthetic_event_inserted и др.).
- **Telegram-бот в проде:** 4 роли (admin, product, sales, marketing), supervised poller под `launchd`, 33 live push-доставки по 6 типам уведомлений (`promo_ending`, `rate_hike`, `negative_sentiment_spike`, `lite_ab_winner`, `win_back`, `opportunity_T30`).
- **Web SPA из 22 сервер-rendered страниц** с адаптивной desktop/mobile вёрсткой (matrix, products, compare, opportunities, alerts, reviews, scripts, audit, regulatory, settings, rules, users).
- **Compliance pre-check** на 54 детерминированных правилах, выход хранится в `scripts.compliance_level` и `compliance_flags`.

---

## Архитектура

Четыре слоя с явной границей ответственности:

```
┌──────────────────────────────────────────────────────────────────────┐
│  1. DATA SOURCES                                                       │
│  ────────────────                                                     │
│  • Банковские сайты (PDF/HTML): Сбер, Альфа, ВТБ, Т-Банк, ЕОБ        │
│  • Агрегаторы: sravni.ru (Next.js __NEXT_DATA__)                      │
│  • RSS: ЦБ (ключевая ставка, валюты), ФАС, sravni.ru news             │
│  • Макро: CBR key rate, USD/RUB, EUR/RUB                              │
│  • Полевая информация: Telegram-команды /report и /voice              │
└──────────────────────────────────────────────────────────────────────┘
                              │ ingest, parse, normalize
                              ▼
┌──────────────────────────────────────────────────────────────────────┐
│  2. BACKEND (FastAPI + SQLite WAL)                                     │
│  ────────────────────────────────                                     │
│  • 41 service-модуль: parser/detector/event/brief/compliance/lifecycle │
│  • Event detector (5 типов) → приоритет → контрдействие              │
│  • Compliance pre-check (54 правила, детерминированный)                │
│  • Daily chain orchestrator: source → daily → events → rss →          │
│    lifecycle → win_back → notif → brief                               │
│  • SQLite WAL + busy_timeout=5000ms, идемпотентные миграции            │
│  • Audit trail: 275 записей, action-типизация, JSON details           │
└──────────────────────────────────────────────────────────────────────┘
                              │ JSON API + Jinja2 templates
                              ▼
┌──────────────────────────────────────────────────────────────────────┐
│  3. WEB SPA (vanilla JS + Jinja2, server-rendered)                     │
│  ──────────────────────────────────────────────                       │
│  • 22 шаблона: dashboard, matrix, products, compare, opportunities,    │
│    alerts, reviews, scripts, audit, regulatory, rules, users, …       │
│  • 76 FastAPI routes, адаптивная desktop/mobile вёрстка                │
│  • CSV / XLSX / PDF export для audit и отчётов                         │
│  • Без сборки: vanilla JS, без npm-зависимостей                        │
└──────────────────────────────────────────────────────────────────────┘
                              │ supervised launchd poller
                              ▼
┌──────────────────────────────────────────────────────────────────────┐
│  4. TELEGRAM (bot + supervised poller)                                 │
│  ──────────────────────────────────                                   │
│  • 4 роли: admin / product / sales / marketing                         │
│  • Утренний бриф: 4 сообщения (changes / reviews / opportunities /     │
│    scripts), ролевая маршрутизация                                    │
│  • Inline-кнопки, callback-роутинг, idempotency по update_id           │
│  • Voice pipeline: file → STT chain → compliance → БД                 │
│  • Audit-trail каждой команды и каждой доставки                        │
└──────────────────────────────────────────────────────────────────────┘
```

---

## Технологический стек

| Слой | Технология | Причина выбора |
|---|---|---|
| Backend | Python 3 + FastAPI + uvicorn | Async, type hints, быстрая локальная разработка, низкий порог входа для аудита кода |
| Storage | SQLite (WAL, `busy_timeout=5000`) | Достаточен для MVP-масштаба (сотни записей/день), zero-ops, файл-в-репо для воспроизводимости |
| Templates | Jinja2 (server-rendered) | Без build-pipeline — соответствует требованию «аудитируемость», снижает dependency surface |
| Frontend | Vanilla JS + CSS | Без npm/TS/build — мгновенная загрузка, прямой путь к DOM для отладки |
| Telegram | `python-telegram-bot` + `launchd` | Production-grade polling, supervised restart на macOS |
| Парсинг | `beautifulsoup4`, `pdfplumber`, `requests`, `aiosqlite` | Стандартные, аудитируемые; Playwright — только для JS-heavy страниц |
| Аутентификация | `bcrypt` + `HttpOnly` cookie | Сопротивление XSS, проверенный стандарт |
| Отчёты | `reportlab` (PDF), `openpyxl` (XLSX), CSV | Без серверного рендеринга офисных документов, всё в Python |
| Voice STT | `openai` SDK или `gigachat` | Цепочка провайдеров с graceful degradation при отсутствии credentials |

---

## Установка и запуск

```bash
# 1. Клонирование
cd ~
git clone <repository-url> marketing-radar
cd marketing-radar

# 2. Виртуальное окружение
python3 -m venv .venv
source .venv/bin/activate

# 3. Зависимости
pip install -r requirements.txt

# 4. Только для первой пустой БД — задать пароль администратора
export MARKETING_RADAR_BOOTSTRAP_ADMIN_PASSWORD='<set-locally>'

# 5. Запуск
python run.py
# → http://127.0.0.1:8800/login

# 6. (Опционально) Telegram-бот
# Один supervised poller под launchd:
#   ~/Library/LaunchAgents/com.marketing-radar.telegram-bot.plist
# Ручной запуск: python -m app.services.telegram_bot
```

**Ежедневный мониторинг (cron):** `0 4 * * *` Europe/Moscow — `daily_chain` orchestrator запускает полный 7-шаговый пайплайн (source → daily → events → rss → lifecycle → win_back → brief) с автоматической Telegram-доставкой результатов.

**Регрессионное тестирование:**

```bash
# Полная локальная регрессия (последний verified run: 530/530 OK, Sprint 47)
python3 -m unittest discover -s tests -p 'test_*.py'

# Live HTTP smoke (28 сценариев; использует подписанные сессии без чтения паролей)
python3 -m unittest discover -s tests -p 'test_sprint31_phase25.py' -v
```

---

## Структура репозитория

```
marketing-radar/
├── app/
│   ├── main.py              # FastAPI entrypoint (76 routes)
│   ├── database.py          # SQLite WAL, busy_timeout=5000
│   ├── config.py            # Runtime config + env loading
│   ├── monitor.py           # Сбор данных по расписанию
│   ├── parser_pdf.py        # Банковские PDF-парсеры
│   └── services/            # 41 service-модуль
│       ├── daily_chain.py           # 7-шаговый orchestrator
│       ├── event_detector.py        # 5 типов событий
│       ├── compliance_check.py      # 54 правила
│       ├── lifecycle_engine.py      # T-30/T-14/T-7/win-back
│       ├── script_rewriter.py       # Генератор сценариев
│       ├── telegram_bot.py          # Bot dispatch (1783 строк)
│       ├── telegram_notifications.py# 1660 строк, ролевой routing
│       ├── matrix_view.py           # Банк × продукт матрица
│       └── … (33 других)
├── templates/               # 22 Jinja2-шаблона Web SPA
├── static/                  # CSS + vanilla JS
├── data/                    # SQLite DB, миграции, runtime
│   ├── marketing_radar.db   # Live DB (не в git)
│   ├── _migrate_*.py        # Идемпотентные миграции (sprint38…sprint45)
│   └── settings.json        # Роли, Telegram token (не в git)
├── tests/                   # 34 файла, 66 test classes
├── scripts/                 # verification helpers
├── docs/                    # handoff-документы
├── submission/              # пакет Project Results
├── requirements.txt
└── run.py                   # bootstrap + uvicorn
```

---

## Текущий статус MVP

**Срез 2026-07-20 по `submission/PROPOSAL_VS_RESULT.md` и live SQLite.**

| Поверхность | Из обещанного | ✓✓ live + evidence | △△ частично / с оговоркой |
|---|---:|---:|---:|
| Web SPA (14 пунктов) | 14 | 13 | 1 (финальный mobile browser capture — owner checklist) |
| Telegram (9 пунктов) | 9 | 8 | 1 (voice — нужен `OPENAI_API_KEY` или `GIGACHAT_CREDENTIALS`) |
| Backend-agent (14 пунктов) | 14 | 11 | 3 (live-LLM нормализация, draft LLM, accumulated feedback) |
| Роли (4 роли) | 4 | 2 (admin, sales) | 2 (product, marketing — Telegram routing live, отдельный user session не снят) |
| **Итого** | **41** | **34** | **7** |

**Live-показатели (verified 2026-07-20):**

- Каталог: 207 продуктов, 5 активных банков, 10 в реестре мониторинга.
- Изменения: 226, события: 237, sentiment: 97, отзывы: 40.
- Lifecycle: 17 кампаний, 10 win-back действий, 28 Lite A/B симуляций.
- Compliance: 62 шаблона скриптов с workflow, 54 правила в движке.
- Telegram: 33 отправки по 6 типам уведомлений, 75 строк delivery-log, 2 live-пользователя (admin + marketing).
- Audit: 275 записей с action-типизацией.
- Регрессия: 530/530 OK (Sprint 47 #1, 2026-07-20).
- Миграции: 5+ идемпотентных, последняя `sprint45_lite_ab_winner` (2026-07-20).

**Известные ограничения MVP:**

- △ Часть банковских сайтов защищена WAF/Cloudflare — для них используются открытые PDF/CDN или aggregator cross-validation, manual seed для отдельных страниц.
- △△ Voice STT live-smoke требует входящего Telegram voice update + настроенного STT-провайдера (сейчас `voice_transcriptions=0` — credential blocker).
- △ Live LLM-нормализация: optional path в коде есть, но без активного провайдера для этого проекта.
- △ Mobile browser capture: код адаптивной вёрстки есть, финальный скриншот через Playwright — owner checklist.

---

## Что в этой заявке

Пакет Project Results в `~/Ouroboros/Deliverables/Marketing_Radar_Project_Results/`:

| Файл | Назначение |
|---|---|
| `README.md` | Этот документ — структура, стек, verified numbers, запуск. |
| `Marketing_Radar_Project_Results_v2.pptx` | 12-слайдовая презентация результатов (красная тема). |
| `Marketing_Radar_Project_Results_v3_green.pptx` | 12-слайдовая презентация результатов (зелёная тема). |
| `Marketing_Radar_Beyond_and_Roadmap.pptx` | Что реализовано сверх proposal + roadmap развития. |
| `Marketing_Radar_Test_Basket.pptx` | Подтверждение работы прототипа на тестовой корзине (input/output/QA). |
| `PROPOSAL_VS_RESULT.md` | Честная сверка 41 обещания с текущим состоянием (34 ✓✓ + 7 △△). |
| `PROJECT_RESULTS_REPORT.md` | Развёрнутый письменный отчёт по результатам. |
| `SECURITY_STABILITY.md` | Безопасность и стабильность runtime. |
| `SUBMISSION_CHECKLIST.md` | Чеклист отправки в комиссию. |
| `EVIDENCE_BASKET.md` + `evidence_manifest.json` | Обезличенные примеры «вход → выход» с sha256. |
| `SPRINT43_1_TELEGRAM_EVIDENCE.md`, `SPRINT43_2_TELEGRAM_EVIDENCE.md` | Live Telegram push evidence (msg_id 87-98, 118-119). |
| `00_READ_ME_FIRST.txt`, `PACKAGE_README.txt`, `DEMO_SCRIPT.md` | Навигация по пакету и сценарий демо-видео (<3 минут). |
| `Marketing_Radar_Demo_Script.pdf`, `Marketing_Radar_Project_Results.pdf`, `Marketing_Radar_Evidence_12_Examples.pdf` | PDF-зеркала для удобства комиссии. |
| `Marketing_Radar_Project_Results_preview.html` | Браузерный preview презентации. |
| `Marketing_Radar_Security_Stability.pdf`, `Marketing_Radar_Proposal_vs_Result.pdf`, `Marketing_Radar_Project_Results_Report.pdf`, `Marketing_Radar_Project_Results_v2.pdf` | PDF-зеркала сопроводительных документов. |

---

## Roadmap

### NEXT (Sprint 48 — Sprint 52, ближайшие итерации)

- Voice STT live-smoke после получения `OPENAI_API_KEY` или `GIGACHAT_CREDENTIALS` — закроет Telegram △△ #4 (голос).
- Расширение каталога ЕОБ (ставки на landing-страницах через Playwright), 5+ продуктов в категориях с конкретными числами.
- Live-LLM нормализация в `event_detector` (опциональный путь, без regress существующего deterministic-пути).
- Mobile browser screenshot evidence для Web SPA #14 (закроет последний △).
- Effect measurement: связать Lite A/B winner-push с downstream-метриками (сбор обратной связи от sales).

### VISION (3–6 месяцев)

- Перенос боевого развёртывания из локального в закрытый периметр банка (CRM-интеграция, SSO, HTTPS-only).
- Расширение compliance-движка с 54 до 100+ правил, разметка по категориям ФЗ / указаний ЦБ.
- ML-модель sentiment-классификации на собранных 97+ сигналах (сейчас детерминированный движок).
- Кросс-банковский benchmark эффективности контрдействий (A/B на реальных скриптах продаж).

### LATER (6–12 месяцев)

- A/B-тест на реальных клиентах с автоматическим uplift-измерением (требует CRM integration).
- Мультиязычность: ru + en интерфейс и Telegram-ответы.
- Публичный репозиторий с sanitized data fixtures (без реальных банковских данных).
- Расширение на смежные вертикали (страхование, брокерские услуги, e-commerce).

---

## Автор и контакты

Проект «Маркетинговый радар» подготовлен для Sber AI Hack.

- **Автор:** Брагин Дмитрий (`dimabragin`), Новосибирск.
- **Назначение:** заявка на хакатон Sber AI Hack, трек «AI для банковского сектора».
- **Контакт для комиссии:** см. `00_READ_ME_FIRST.txt` в пакете Project Results (заполняется владельцем перед отправкой).
- **Демо-видео:** записывается владельцем по `DEMO_SCRIPT.md`, целевая длительность 2:50 (hard < 3:00).
- **Репозиторий:** публичная ссылка добавляется владельцем перед отправкой (`00_READ_ME_FIRST.txt`).

Проект развивается итеративно: код в `/Users/dimabragin/marketing-radar/`, пакет Project Results в `~/Ouroboros/Deliverables/Marketing_Radar_Project_Results/`. Все метрики в этом README верифицированы против live SQLite `marketing_radar.db` (снимок 2026-07-20) и `submission/PROPOSAL_VS_RESULT.md`.
