# Project Proposal ↔ Project Results

**Дата среза:** 20.07.2026 (подготовка Project Results)  
**Метод:** повторная сверка с нуля по submitted deck, текущему коду, live SQLite, FastAPI route inventory, процессам и тестам. Предыдущие readiness-таблицы не использовались как доказательство.

## Шкала доказательности

- **I — implemented:** код/схема/тест существует.
- **G — integrated:** результат проходит через следующий durable seam (БД, API, очередь, transport или audit), а не заканчивается функцией.
- **L — live-operable:** surface работает в текущем runtime без ручной подмены результата; внешняя credential/input-зависимость раскрыта.
- **E — evidence-ready:** есть обезличенное доказательство для комиссии: test, row id, route, export или artifact.
- `✓` — подтверждено; `△` — частично/с оговоркой; `—` — не подтверждено.

## 1. Web SPA — 14 обещаний

| # | Обещание proposal | I | G | L | E | Доказательство / оговорка |
|---:|---|:---:|:---:|:---:|:---:|---|
| 1 | Дашборд и матрица «конкуренты × продукты» | ✓ | ✓ | ✓ | ✓ | `/matrix`, `/api/matrix`, live HTTP test |
| 2 | Карточки конкурентов и история ставок | ✓ | ✓ | ✓ | ✓ | product history routes + 226 changes |
| 3 | Наши продукты vs конкуренты | ✓ | ✓ | ✓ | ✓ | `/compare`, `/api/compare`, live HTTP test |
| 4 | Лента алертов | ✓ | ✓ | ✓ | ✓ | `/alerts`, 223 alerts |
| 5 | Workflow утверждения драфтов | ✓ | ✓ | ✓ | ✓ | draft→review→approved→published, live HTTP test |
| 6 | Отзывы конкурентов / sentiment | ✓ | ✓ | ✓ | ✓ | `/reviews`, 40 reviews, 71 sentiment signals |
| 7 | Регуляторные публикации | ✓ | ✓ | ✓ | ✓ | `/regulatory`, 12 publications |
| 8 | Макро-плашка | ✓ | ✓ | ✓ | ✓ | CBR key rate + FX, 3 indicators |
| 9 | Audit journal + PDF/Excel | ✓ | ✓ | ✓ | ✓ | CSV/XLSX/PDF export live tests |
| 10 | Эффективность рекомендаций | ✓ | ✓ | ✓ | ✓ | `/effectiveness`, shape verified live |
| 11 | Opportunity Windows | ✓ | ✓ | ✓ | ✓ | 5 campaigns + T/win-back lifecycle + 5 actions |
| 12 | Lite A/B | ✓ | ✓ | ✓ | ✓ | 24 simulations, live workflow test |
| 13 | Admin-раздел | ✓ | ✓ | ✓ | ✓ | users/rules/settings/CSV routes |
| 14 | Адаптивная desktop/mobile вёрстка | ✓ | ✓ | △ | ✓ | responsive CSS exists; final mobile browser capture is owner checklist |

**Итог Web:** 13 live/evidence-ready полностью, 1 — evidence-ready по коду, но требует финального mobile capture.

## 2. Telegram — 9 обещаний

| # | Обещание proposal | I | G | L | E | Доказательство / оговорка |
|---:|---|:---:|:---:|:---:|:---:|---|
| 1 | Уведомления об изменениях конкурентов | ✓ | ✓ | ✓ | ✓ | 62 delivery rows, 16 event notifications |
| 2 | Уведомления о регуляторных публикациях | ✓ | ✓ | △ | △ | routing surface есть; отдельного live delivery evidence нет |
| 3 | Уведомления о массовом негативе | ✓ | ✓ | △ | △ | sentiment feed работает; live mass-negative push не зафиксирован |
| 4 | Приём от полевых: текст / голос | ✓ | ✓ | △ | △ | `/report` text прошёл; voice: 0 incoming updates и 0 STT credentials |
| 5 | `/status`, `/alerts`, `/drafts` | ✓ | ✓ | △ | △ | фактический UX использует `/rate`, `/alert`, `/script`, `/compliance`, `/report`; aliases не совпадают буквально |
| 6 | Inline-кнопки быстрых действий | ✓ | ✓ | ✓ | ✓ | callback integration tests + live deliveries |
| 7 | Telegram ID + роль | ✓ | ✓ | ✓ | ✓ | 2 live users, role history, 4-role model |
| 8 | T-30/14/7 alerts | ✓ | ✓ | △ | △ | lifecycle/actions есть; отдельного live Telegram delivery evidence нет |
| 9 | Lite A/B choice alert | ✓ | ✓ | △ | △ | simulation+winner работают; отдельный live push не доказан |

**Итог Telegram:** 3 полностью live/evidence-ready; 6 интегрированы, но требуют отдельного live push или exact UX evidence. Голос — единственный owner/credential blocker.

## 3. Backend-agent — 14 обещаний

| # | Обещание proposal | I | G | L | E | Доказательство / оговорка |
|---:|---|:---:|:---:|:---:|:---:|---|
| 1 | Daily cron 09:00 МСК | ✓ | ✓ | ✓ | △ | реальный schedule: 04:00 Europe/Moscow, не буквально 09:00 |
| 2 | Парсер 5 банков | ✓ | ✓ | ✓ | ✓ | 204 products; Sber/Alfa/VTB/T-Bank/EOD surfaces |
| 3 | LLM-нормализация | ✓ | △ | — | △ | optional path есть; текущих LLM/STT credentials для этого проекта нет |
| 4 | Детектор значимости | ✓ | ✓ | ✓ | ✓ | 223 linked events |
| 5 | Alert generator + routing | ✓ | ✓ | ✓ | ✓ | 223 alerts + deliveries |
| 6 | Draft generator: 3–5 вариантов + риски | ✓ | ✓ | △ | △ | scripts и variants есть; не вся генерация live-LLM |
| 7 | Script Rewriter | ✓ | ✓ | ✓ | ✓ | workflow + Telegram cards + compliance |
| 8 | Sentiment + RSS | ✓ | ✓ | ✓ | ✓ | 71 signals, 12 regulatory rows |
| 9 | Promo Lifecycle | ✓ | ✓ | ✓ | ✓ | 5 campaigns, stages persisted |
| 10 | Win-Back Detector | ✓ | ✓ | ✓ | ✓ | 5 actions, event links |
| 11 | Strategy Simulator Lite A/B | ✓ | ✓ | ✓ | ✓ | 24 simulations, winner path tested |
| 12 | Compliance pre-check | ✓ | ✓ | ✓ | ✓ | 54 rules; output stored and exposed |
| 13 | Feedback loop | ✓ | ✓ | △ | △ | API/table/grooming есть, `feedback_log=0` — нет accumulated outcome evidence |
| 14 | SQLite WAL + JSON audit | ✓ | ✓ | ✓ | ✓ | WAL/busy timeout + 193+ audit rows |

**Итог Backend:** 11 полностью live/evidence-ready; 2 частично live (draft LLM, feedback); 1 code-only в текущем credential state (LLM normalization).

## 4. Роли — 4 обещания

| Роль | I | G | L | E | Факт |
|---|:---:|:---:|:---:|:---:|---|
| Admin | ✓ | ✓ | ✓ | ✓ | full live HTTP workflow |
| Product | ✓ | ✓ | △ | △ | role/API/Telegram routing есть; отдельный current-user live session не снят |
| Sales | ✓ | ✓ | ✓ | ✓ | RBAC allow/deny tested live |
| Marketing | ✓ | ✓ | △ | △ | role/API/Telegram routing есть; отдельный current-user live session не снят |

## Строгий сводный результат

Из 41 именованного обещания (14 Web + 9 Telegram + 14 Backend + 4 роли):

- **29** — полностью live-operable и evidence-ready;
- **11** — реализованы и интегрированы, но требуют отдельного live evidence или имеют буквальное расхождение с proposal;
- **1** — implemented, но не live-operable в текущем credential state (LLM normalization);
- **0** — полностью отсутствующих code surfaces.

Это не «100% готовность». Самый сильный факт — сквозная data→decision→delivery архитектура и большой live data trail. Самый слабый — внешнезависимые LLM/voice функции и недособранные Telegram evidence rows.

## Что изменилось относительно Proposal

### Лучше плана

- добавлен реальный audit export PDF/XLSX/CSV;
- реализован supervised Telegram poller с single-owner lease;
- появился source-attributed fallback/Wayback слой;
- compliance — 54 воспроизводимых правила, а не только LLM prompt;
- 75 FastAPI routes и отдельные admin/verification surfaces;
- реальные данные: 204 products, 226 changes, 223 events/alerts.

### Иначе, чем обещано

- cron работает в 04:00, proposal называл 09:00;
- Telegram command names эволюционировали;
- Lite A/B — deterministic decision support, не production A/B на клиентах;
- WAF-защищённые источники обслуживаются через PDF/CDN/aggregator/manual fallback, без обхода CAPTCHA;
- LLM зависит от локальной credential-конфигурации, а core detection/compliance не останавливаются без неё.

### Не подтверждено live

- реальное voice round-trip;
- отдельные regulatory/mass-negative/T-stage/Lite-A/B Telegram pushes;
- outcome-filled feedback loop;
- final mobile recording;
- repo/video links (owner-only).

## Приоритет перед отправкой

1. Вставить ссылку на public/internal repo и MP4 — только владелец.
2. Записать 170-секундный demo по готовому сценарию.
3. Если есть одобренный STT credential — отправить один voice и запустить verifier; иначе не включать voice как live факт.
4. Выполнить final mobile capture.
5. Не обещать CRM, телефонию и production LLM autonomy как реализованные.
