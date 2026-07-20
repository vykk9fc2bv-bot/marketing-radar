# Security & Stability Note

## Security

- В коде Project Results нет hardcoded runtime passwords, API keys или bot tokens.
- Fresh bootstrap создаёт admin только при явном `MARKETING_RADAR_BOOTSTRAP_ADMIN_PASSWORD`; существующая БД не требует env при restart/import.
- Live HTTP tests выпускают signed session через production contract и не читают пароль.
- Project Results исключает `data/settings.json`, live DB, logs, locks, backups и credential-like files.
- Telegram token не входит в argv, audit payload, chat output или artifacts.
- API использует RBAC; sensitive admin actions требуют admin session.
- В MVP нет customer PII и банковской тайны; отзывы обезличиваются.
- CAPTCHA/WAF не обходятся.
- Compliance — pre-check; юрист и product owner остаются финальным gate.
- Public/internal repository создаёт или разрешает только владелец.

## Stability

- SQLite: WAL + `busy_timeout=5000` + foreign keys.
- Миграции и monitor imports идемпотентны.
- Telegram: update-id idempotency, poller lease, one active supervised process.
- External sources fail-soft; error фиксируется, основной цикл не стирается.
- Full regression запускается стандартным unittest discovery.
- 28 live Phase 2–5 cases проходят без ошибок и без embedded credentials.
- Voice verifier typed: `solved`, `blocked_with_evidence` или `best_effort`; пустой input не становится PASS.

## Disclosed gaps

1. Нет live incoming voice и approved STT credential на момент среза.
2. LLM normalization не live-operable без credential; deterministic core продолжает работать.
3. Feedback loop реализован, но outcome rows ещё не накоплены.
4. Mobile surface требует финального screenshot/recording.
5. Public/internal repo link и MP4 — owner-only действия.
