# 12 обезличенных примеров: вход → выход

Источник: live SQLite. Примеров: **12**; банков: **4**; PII-free: **12/12**.

## 1. source_change_to_alert · `change-707`

**Вход:** Альфа-Банк · deposits · Макс. ставка по вкладу EUR (На срок до 90 дней)

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 707, "event_row": 250, "alert_row": 74}`

## 2. source_change_to_alert · `change-706`

**Вход:** Альфа-Банк · deposits · Макс. ставка по вкладу EUR (На срок свыше 1 года)

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 706, "event_row": 251, "alert_row": 73}`

## 3. source_change_to_alert · `change-705`

**Вход:** Альфа-Банк · business_credits · Карта «Альфа-Бизнес Кредит» (корпоративная кредитная)

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 705, "event_row": 252, "alert_row": 72}`

## 4. source_change_to_alert · `change-804`

**Вход:** ВТБ · rko · Автоматическое пополнение Счета для проведения и учета операций, совершаемых с использованием Карт

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 804, "event_row": 204, "alert_row": 171}`

## 5. source_change_to_alert · `change-803`

**Вход:** ВТБ · rko · Копия выписки, дубликат выписки, выдаваемые клиенту на бумажном носителе

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 803, "event_row": 205, "alert_row": 170}`

## 6. source_change_to_alert · `change-802`

**Вход:** ВТБ · rko · при обороте до 50 000 рублей (включительно) в мес.

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 802, "event_row": 206, "alert_row": 169}`

## 7. source_change_to_alert · `change-631`

**Вход:** СберБанк · deposits · Лучший % (в конце срока)

**Выход:** new_product_launched; severity/status: info

**Evidence:** `{"change_row": 631, "event_row": 16, "alert_row": 1}`

## 8. source_change_to_alert · `change-856`

**Вход:** Т-Банк · rko · Тариф РКО «Профессиональный» — обслуживание счёта

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 856, "event_row": 201, "alert_row": 223}`

## 9. source_change_to_alert · `change-855`

**Вход:** Т-Банк · rko · Тариф РКО «Простой» — обслуживание счёта

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 855, "event_row": 202, "alert_row": 222}`

## 10. source_change_to_alert · `change-854`

**Вход:** Т-Банк · rko · Тариф РКО «Продвинутый» — обслуживание счёта

**Выход:** product_discontinued; severity/status: warning

**Evidence:** `{"change_row": 854, "event_row": 203, "alert_row": 221}`

## 11. opportunity_to_winback · `campaign-5-action-66`

**Вход:** Альфа-Банк · cashback · Кэшбэк до 30% в Calzedonia

**Выход:** retention_call_list; severity/status: proposed

**Evidence:** `{"campaign_row": 5, "win_back_action_row": 66}`

## 12. strategy_ranking · `lite-ab-25`

**Вход:** Sprint31 live A/B · active copy triggers more compliance flags · {'text': 'Уважаемый клиент, ставки обновились.'}

**Выход:** scores 1.0/0.5499999999999999; severity/status: warn

**Evidence:** `{"lite_ab_row": 25, "created_at": "2026-07-19 17:52:50"}`
