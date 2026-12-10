# FIXES IMPLEMENTED — 10 декабря 2026

| Что | Файлы | Зачем | Проверка |
|---|---|---|---|
| Раздел «Хронология разработки» (KG/RU): старт вечером 8 декабря, перезаписанные даты коммитов | `README.md` | Честное соответствие правилам вместо сокрытия (A-01) | Слито в `main` (PR #2). Организаторам отправлено письмо |
| Короткая сводка для жюри: описание, демо, стек, запуск, тесты, возможности | `README.md` | Регламент требует README с описанием, стеком и инструкцией запуска (A-08) | Просмотр README |
| Правила совместной работы Codex и Claude Code | `AGENTS.md`, `CLAUDE.md`, `docs/HANDOFF.md` | Агенты передают задачи без пересылки сообщений человеком | Слито в `main` (PR #3) |
| Тесты сценария «отмена владельцем» | `bookings/test_audit_scenarios.py` | Не было проверки, что отмена освобождает дом и баню для новой брони и что чужой владелец не может отменить (A-13) | 2 теста, OK |
| Переключение публичного демо с урезанного preview на полное приложение | вне репо (стек `bosogo-ngrok-demo`, сделал Codex) | Заявка давала 405, кабинет 404 (A-04) | Снаружи: витрина 200, `/healthz` 200, вход 200, POST без токена 403, с токеном 400 |
| Материалы для сдачи | `docs/hackathon/*.md` | Отчёт, оценка, остаток работ, сценарий демо, ответы жюри, чек-лист | — |

## Прогоны тестов

| Когда | Код | Команда | Результат |
|---|---|---|---|
| 10.12, ~21:30 | `54ab33a` (публичный `main` до слияний) | `manage.py check`; `makemigrations --check --dry-run`; `manage.py test --parallel 4` | без ошибок; без изменений; 128 тестов OK |
| 10.12, ~23:00 | ветка `docs/audit-reports` | `manage.py test bookings.test_audit_scenarios` | 2 теста OK |
| 10.12, ~23:40 | ветка `docs/audit-reports` | `manage.py test --parallel 4` | 130 тестов OK |
| 10.12 | ветка `docs/audit-reports` | `pip-audit -r requirements.txt` | NOT RUN: не завершился за 5 минут в контейнере, остановлен |
| 11.12 | ветка `feat/kyrgyz-guest-ui` (PR #5) | `manage.py test --parallel 4`; `makemigrations --check --dry-run` | 137 тестов OK; без изменений |
| 11.12 | ветка `test/load-and-audit` | `manage.py test bookings.test_load` | 2 теста OK за 24 с: 100 одновременных заявок на одни даты → 1 резерв и 99 отказов; 100 заявок на один слот бани из 5 домиков → 1 резерв |
| 11.12 | ветка `test/load-and-audit` | `pip-audit 2.10.1 -r requirements.txt` в `python:3.13-slim` | No known vulnerabilities found |
| 11.12 | `main` `4d087b1` (PR #7) | `manage.py test --parallel 4`; CI GitHub Actions `tests` | 140 тестов OK; CI success |
| 11.12 | ветка `fix/kyrgyz-passport-gaps` | `manage.py test --parallel 4` | 141 тест OK; новый тест проверяет, что все статусы готовности и виды услуг в паспорте переведены |
| 11.12 | ветка `chore/codex-journals` | `manage.py test --parallel 4` | 141 тест OK; даты на кыргызских страницах в виде «11-декабрь 2026-ж.» |
| 11.12 | ветка `fix/kyrgyz-sweep` | `manage.py test --parallel 4` | 142 теста OK; все причины отказа Promise Engine переведены, тест это проверяет |
| 11.12 | `main` `4d087b1`, чистый стек `bosogo-offline-check` | сценарий `OFFLINE_DEMO.md`: `up --build --wait`, `seed_demo`, `seed_bosogo_demo` | `/healthz`, витрина и вход — 200; стек удалён |

Ошибок в коде бронирования, Promise Engine, платежей и изоляции организаций аудит не нашёл. Основные исправления касались сдачи, демо и документации.
