# AUDIT REPORT — Bosogo, 10 декабря 2026

Объект аудита: публичный репозиторий `fixixmixix/Bosogo`, `main` = `775168d`, плюс публичное демо `https://divisive-dairy-pointing.ngrok-free.dev`.
Основа: регламент SmartNomad (PDF), Bosogo 4.0 Master Specification.
Тесты запускались на PostgreSQL 17 в Docker Compose (стек `bosogo-audit`).

## Статусы функций

| Функция | Статус | Доказательство |
|---|---|---|
| Витрина, цена будни/выходные, 30-мин HOLD | IMPLEMENTED & VERIFIED | `test_simultaneous_applications_save_only_one_hold`, `test_expired_hold_releases_dates`; снаружи витрина 200 |
| Ручное подтверждение предоплаты, остаток, залог, возвраты | IMPLEMENTED & VERIFIED | `test_prepayment_updates_status_and_balance_once`, `test_partial_payments_track_balance_and_reject_replays_or_overpayment`, `test_deposit_operations_reconcile...` |
| Выезд → задача уборки → Telegram | IMPLEMENTED & VERIFIED | `test_checkout_notices_and_telegram_callback`, `test_dashboard_completes_cleaning_once_while_telegram_is_unavailable` |
| Resource / ResourceReservation, exclusion constraint | IMPLEMENTED & VERIFIED | миграция `0008` (`btree_gist`), `test_expiry_releases_both_slots_and_confirmed_exclusion_holds_in_postgres` |
| Promise Engine: выполнимость, причины, альтернативы | IMPLEMENTED & VERIFIED | `test_busy_service_rolls_back_entire_order_and_offers_a_real_alternative`, `test_ranking_finds_nearest_available_window...` |
| Readiness / критический путь смотрителя | IMPLEMENTED & VERIFIED | `test_cleaner_load_respects_deadlines...`, `test_overrunning_task_pauses_forecast...` |
| Evidence (TTL, фото, сброс после инцидента) | IMPLEMENTED & VERIFIED | `test_photo_policy_requires_valid_photo...`, `test_incident_and_expiration_require_fresh_check_without_duplicates` |
| Failure Propagation | IMPLEMENTED & VERIFIED | `test_shared_sauna_outage_links_both_bookings_and_invalidates_evidence` |
| Recovery с согласием гостя | IMPLEMENTED & VERIFIED | `test_outage_replacement_requires_consent_and_rechecks_availability`, `test_guest_accepts_only_the_current_offer_for_their_booking` |
| Паспорт гостя по подписанной ссылке | IMPLEMENTED & VERIFIED | `test_guest_passport_shows_live_statuses_with_a_time_limited_link` |
| Telegram: смотритель, /outage, /ready, дедупликация | IMPLEMENTED & VERIFIED (с имитацией Bot API) | `test_staff_reports_assigned_resource_from_telegram_once`, `test_incident_notice_deduplicates...` |
| Импорт iCal с защитой от SSRF | IMPLEMENTED & VERIFIED | `test_rejects_mixed_public_and_private_dns_answers`, `test_pins_the_connection_and_does_not_follow_redirects` |
| Прогноз погоды MET Norway | IMPLEMENTED & VERIFIED, изолирован от бронирования | `test_cottage_weather_caches_provider_data_without_changing_booking` |
| Telegram-бот в публичном демо | CANNOT VERIFY | бот работает в другом стеке с другой базой (см. A-03) |
| Интерфейс на кыргызском | NOT IMPLEMENTED | `LANGUAGE_CODE = "ru"`, нет каталога `locale` |
| AI Copilot | NOT IMPLEMENTED (осознанно, P2) | спецификация §10 |

## Проблемы

| # | Проблема | Серьёзность | Критерий | Доказательство | Исправление | Статус |
|---|---|---|---|---|---|---|
| A-01 | Работа начата вечером 8 декабря (15 коммитов), при переносе в новый репо даты коммитов перезаписаны | P0 | Правила | `git log`: 32 коммита в 18:57 с шагом 1 с; исходный репо — 15 коммитов до 00:00 9 дек. по Бишкеку | Письмо организаторам; раздел «Хронология разработки» в README. Историю не переписывали | Исправлено, ждём ответа организаторов |
| A-02 | Публичное демо собрано из старого репо, без 8 коммитов публичного `main` от 10 декабря (миграции `0036`, `0037`) | P0 | Реализация | `D:\BosoGo` `origin` = `hatakasichess/BosoGo`, ветка `codex/ngrok-demo-https` не содержит `public/main` | Пересобрать демо из `public/main` (HANDOFF, задача 1, Codex) | В работе у Codex |
| A-03 | Telegram-бот и calendar-sync работают со старой базой `bosogo`, не с демо | P0, если бот в демо | Реализация | `bosogo-bot-1` в сети `bosogo_default`, веб демо в `bosogo-ngrok-demo_default` | Перенести бот в стек демо (HANDOFF, задача 2, Codex) | В работе у Codex |
| A-04 | Первая ссылка (Cloudflare Quick Tunnel и первая версия ngrok) вела на урезанный preview: заявка 405, кабинет 404 | P0 | Реализация | проверка curl 10.12 | ngrok переключён на `web:8000` | Исправлено, проверено снаружи |
| A-05 | `compose.yaml` в `main` не передаёт `DJANGO_CSRF_TRUSTED_ORIGINS` и `BOSOGO_BEHIND_HTTPS_PROXY` | P1 | Реализация | правка `c72a8b2` есть только в старом репо | Перенести вместе с задачей 1 | В работе у Codex |
| A-06 | Нет презентации (7–10 слайдов, кыргызский) | P0 | Презентация / правила | в репо нет | Структура и текст — `DEMO_SCRIPT_KG.md`; слайды собрать команде | Частично |
| A-07 | Интерфейс только на русском, язык хакатона — кыргызский | P1 | UX, презентация | `config/settings.py` `LANGUAGE_CODE = "ru"` | Минимум: кыргызский перевод витрины и паспорта гостя через Django i18n | Открыто |
| A-08 | README 47 КБ на русском, без короткой сводки для жюри | P1 | Правила (README) | — | Добавлена сводка KG/RU: описание, стек, демо, запуск, тесты | Исправлено |
| A-09 | В демо обычный браузер видит страницу ngrok «Visit Site» | P2 | UX демо | curl с браузерным User-Agent | Пометка в README; платный тариф ngrok или свой домен | Смягчено |
| A-10 | Демо зависит от одного ноутбука (Docker + ngrok) | P1 | Реализация | — | Отключить сон, держать зарядку, иметь видеозапись демо как резерв | Открыто |
| A-11 | `/admin/` открыт в интернете | P2 | Безопасность | `config/urls.py` | Сильный пароль суперпользователя или убрать `/admin/` из демо | Открыто |
| A-12 | В `compose.yaml` есть значения по умолчанию для `DJANGO_SECRET_KEY` и пароля БД | P1 | Безопасность | `compose.yaml` | Задать свои значения в `.env` демо (Codex) | Проверить у Codex |
| A-13 | Не было теста «владелец отменяет бронь → слоты свободны для новой брони» | P2 | Реализация | поиск по тестам | `bookings/test_audit_scenarios.py` (2 теста) | Исправлено |
| A-14 | Нет подтверждённой статистики проблемы и рынка | P0 для 40 баллов | Идея, презентация | регламент требует статистику | Взять данные из официальных источников (Нацстатком КР, Министерство туризма) и указать источник на слайде | Открыто, нужен человек |
| A-15 | Внутренние документы ссылаются на старые названия (`hatakasichess/BozUy`, «SmartNomad Hackathon. Концепция…») | P3 | Правила (прозрачность) | `docs/ARCHITECTURE.md:38`, `docs/ROADMAP.md:5` | В начало `ARCHITECTURE.md` добавлено фактическое состояние; Tailwind, HTMX и Railway помечены как план, который не реализовали | Исправлено |

## Проверка безопасности (что смотрели)

- Изоляция организаций: все выборки идут через членство (`management_memberships`), чужая бронь → 404 (`test_login_and_scope_exclude_other_organizations`, новый `test_owner_of_another_organization_cannot_cancel`).
- CSRF: включён; снаружи POST без токена → 403, с токеном → 400 (форма), cookie `Secure`.
- XSS: нет `|safe`, `mark_safe`, `autoescape off`.
- SQL: только ORM и параметризованные запросы (`pg_advisory_xact_lock(%s)`).
- SSRF при импорте iCal: только HTTPS, запрет приватных адресов, без редиректов, закреплённое соединение.
- Фото: только JPEG до 2 МБ, хранятся в БД, выдаются только владельцу/менеджеру 30 дней, команда очистки.
- Паспорт гостя: подписанный токен 7 дней, `no-store`, `noindex`, без телефона гостя и внутренних заметок.
- Rate limit: 20 POST/мин с IP (/64 для IPv6), не более 3 активных HOLD и 8 HOLD в минуту на телефон.
- Секреты: в истории публичного репо не найдены токены Telegram, GitHub, Sentry DSN.
- Проверено 11 декабря: `pip-audit` — известных уязвимостей в зависимостях нет; 100 одновременных заявок на одни даты и на один слот бани дают ровно один резерв (`bookings/test_load.py`). `pip-audit` добавлен в CI.
