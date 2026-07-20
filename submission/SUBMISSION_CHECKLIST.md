# Final Submission Checklist

## Готово локально

- [x] Project Results report
- [x] Proposal ↔ Result matrix с четырьмя уровнями доказательности
- [x] 12 real anonymized input→output examples
- [x] Project Results deck PPTX/PDF
- [x] Filled organizer case XLSX (кроме owner fields)
- [x] Demo script <3 minutes + recording checklist
- [x] Security & Stability note
- [x] README с 4 шагами старта, без credentials
- [x] 28/28 live HTTP tests green
- [x] Evidence manifest + SHA-256

## Owner-only — обязательно до отправки

- [ ] В `Marketing_Radar_Case.xlsx` заполнить ТБ и ГОСБ.
- [ ] Создать/выбрать **public или internal repository** и вставить `REPOSITORY_URL`.
- [ ] Перед repo upload исключить runtime data/settings/logs/DB/backups/locks.
- [ ] Записать narrated MP4 по `DEMO_SCRIPT.md`, проверить длительность <3:00.
- [ ] Загрузить видео и вставить `DEMO_VIDEO_URL` либо приложить MP4.
- [ ] Сделать один mobile screenshot для responsive evidence.
- [ ] Если есть approved STT credential: настроить локально, отправить voice, получить verifier=`solved`; иначе убрать live voice claim.
- [ ] Просмотреть PDF/JPG: нет имён участников и персональных данных.
- [ ] Проверить, что ссылки доступны из корпоративного контура без login wall.
- [ ] Отправляет только капитан команды на адрес организатора до официального deadline.

## Рекомендуемый состав письма

1. `Marketing_Radar_Project_Results.pdf`
2. `Marketing_Radar_Project_Results_Report.pdf`
3. `Marketing_Radar_Evidence_12_Examples.pdf`
4. `Marketing_Radar_Case.xlsx`
5. ссылка на repository
6. MP4 или ссылка на demo
7. опционально `Marketing_Radar_Security_Stability.pdf`

## Запрещено прикладывать

- `data/settings.json`;
- `marketing_radar.db` и backups;
- Telegram/LLM credentials;
- logs с IDs;
- admin-password files;
- raw отзывы с полными именами;
- материалы с персональными данными участников.
