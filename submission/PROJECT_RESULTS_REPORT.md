# Project Results — Маркетинговый радар

## 1. Резюме MVP

Маркетинговый радар превращает открытые продуктовые изменения банков из разрозненных страниц и PDF в управляемую цепочку решения:

```text
источник → нормализация → change/event → контекст → контрдействие
→ Lite A/B → compliance → роль/Telegram/Web → audit → feedback
```

На срезе Project Results live SQLite содержит 204 продукта, 226 изменений, 223 события и 223 алерта, 40 отзывов, 71 sentiment-сигнал, 12 регуляторных публикаций, 5 промо-кампаний, 5 win-back действий, 24 Lite A/B симуляции и 193+ audit rows. FastAPI экспонирует 75 routes. Supervised Telegram poller работает отдельным single-owner процессом.

## 2. Что является работой Ouroboros / ГигаАгента

Ouroboros — не чат поверх базы. Он является исполняющим контуром, который:

1. планирует и последовательно вызывает источники и парсеры;
2. выбирает fallback, когда источник недоступен или неполон;
3. приводит неоднородные входы к общей модели продукта/изменения;
4. запускает детектор, macro/regulatory/sentiment контекст и decision modules;
5. формирует action drafts, Lite A/B и compliance verdict;
6. маршрутизирует по ролям в Web/Telegram;
7. оставляет доказуемый audit trail и принимает field feedback;
8. fail-soft продолжает core pipeline, если внешний LLM/WAF недоступен.

Без агента это были бы отдельные парсеры, таблицы и страницы. Ценность возникает в автономном выборе следующего шага и закрытии seam между данными, решением, доставкой и обратной связью.

## 3. Полный end-to-end сценарий

**Вход:** в открытом источнике конкурента появляется новый продукт или меняется условие.  
**Обработка:** source-attributed parser создаёт `product_change`; detector классифицирует событие и severity; агент добавляет macro/regulatory/sentiment context; action layer готовит варианты; compliance проверяет текст.  
**Выход:** алерт появляется в Web и ролевом Telegram; пользователь открывает карточку, выбирает вариант и утверждает draft; audit сохраняет actor/action/target/time.  
**Обратная связь:** результат и полевая информация поступают в feedback/report surfaces.

## 4. Подтверждённая работоспособность

- 28/28 live HTTP сценариев Phase 2–5 проходят на текущем uvicorn;
- полная unittest regression запускается одной командой;
- Web workflow реально создаёт, согласует, публикует и отклоняет scripts;
- CSV/XLSX/PDF audit export проходит live;
- matrix/compare/effectiveness/Lite A/B проверены live;
- Telegram poller PID проверен и supervised restart уже проходил;
- durable DB seam подтверждает 62+ deliveries и 36 updates;
- fresh bootstrap fail-closed без явного admin password; существующая БД не зависит от env.

## 5. Результаты на 12 реальных примерах

К Project Results приложена корзина из 12 source-attributed изменений четырёх банков. Каждый пример содержит:

- вход: bank/category/product/change/old/new/source/date;
- выход detector: event id/type/severity/message;
- выход delivery: alert id/severity/message;
- ссылки на live SQLite row ids;
- проверку полноты source→event→alert.

Корзина собрана из live DB, без клиентских данных и без ручного придумывания output. Итоговые quality metrics генерируются воспроизводимым скриптом в `submission/EVIDENCE_BASKET.json`.

## 6. Безопасность и ограничения

- hardcoded credentials удалены из runtime bootstrap, миграции, live tests, probe helper и README;
- токены/ключи не входят в Project Results и не выводятся в evidence;
- новые материалы не содержат имён участников, Telegram ID, chat ID или customer data;
- WAF не обходится: PDF/CDN/aggregator/manual fallback помечаются источником;
- compliance pre-check не заменяет юриста;
- человек утверждает и публикует; автоматической коммуникации клиентам нет;
- voice/LLM live зависит от явной локальной credential-конфигурации;
- CRM и телефония не подключены в MVP.

## 7. Стабильность

- SQLite работает в WAL и с `busy_timeout=5000`;
- migrations и incoming Telegram updates идемпотентны;
- poller использует single-owner lock и supervised restart;
- external feed failures fail-soft и фиксируются как status/error;
- нет бесконечных циклов в verification paths;
- live tests выполняются примерно за секунды, а не минуты;
- voice verifier возвращает typed blocker, если input/credential отсутствует.

## 8. Proposal vs Result

Строгая сверка 41 обещания вынесена в `PROPOSAL_VS_RESULT.md`:

- 29 fully live/evidence-ready;
- 11 integrated, но с неполным live evidence или literal divergence;
- 1 code-only в текущем credential state;
- 0 полностью отсутствующих code surfaces.

## 9. Следующий этап

1. подключить approved LLM/STT credential через internal secret storage;
2. записать один live voice round-trip;
3. наполнить feedback outcomes результатами пилота;
4. привести schedule/command aliases к literal proposal или обновить UX spec;
5. подключить internal repository, SberChat/CRM only after IB approval;
6. провести pilot quality calibration на расширенной test basket.

## 10. Состав Project Results

- `Marketing_Radar_Project_Results.pptx/.pdf` — презентация результата;
- `Marketing_Radar_Project_Results_Report.pdf` — этот отчёт;
- `PROPOSAL_VS_RESULT.md/.pdf` — proposal ↔ fact;
- `EVIDENCE_BASKET.json/.pdf` — ≥10 обезличенных примеров;
- `Marketing_Radar_Case.xlsx` — заполненный шаблон организатора;
- `DEMO_SCRIPT.md/.pdf` — сценарий видео <3 минут;
- `SECURITY_STABILITY.md/.pdf` — безопасность и stability;
- `SUBMISSION_CHECKLIST.md` — owner-only финальные действия;
- `evidence_manifest.json` — provenance, commands, hashes, blockers.

Репозиторий и видео не публикуются автоматически: ссылки добавляет владелец после явного решения.
