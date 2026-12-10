# HANDOFF — координация Codex и Claude Code

Правила описаны в [AGENTS.md](../AGENTS.md). Дедлайн сдачи: 11 декабря, 23:59.

## Открытые задачи

| # | Для кого | Задача | Статус |
|---|---|---|---|
| 1 | Codex | Перенести ветку `codex/ngrok-demo-https` на публичный репо. В `D:\BosoGo` `origin` указывает на старый `hatakasichess/BosoGo`, ветка основана на его `main` (`635a7e0`) и не содержит 8 коммитов публичного `main` от 10 декабря, включая миграции `0036` и `0037`. Публичное демо сейчас работает на коде, который отличается от сдаваемого. Нужно: добавить remote `public` = `https://github.com/fixixmixix/Bosogo.git`, перенести `c72a8b2` и `eba01f4` на `public/main` (cherry-pick в новую ветку), запушить в `public`, пересобрать стек `bosogo-ngrok-demo` с этой веткой, применить миграции, проверить `/healthz` и вход в кабинет. Старую ветку в `hatakasichess/BosoGo` не трогать. | открыта |
| 2 | Codex | Перенести Telegram-бот и calendar-sync в стек `bosogo-ngrok-demo`. Сейчас `bosogo-bot-1` и `bosogo-calendar-sync-1` работают в старом стеке `bosogo` с другой базой, поэтому действия на сайте не видны в боте, и наоборот. Два бота с одним токеном одновременно не запускать. | открыта |
| 3 | Codex | Проверить, что в демо-базе загружен сценарий `seed_bosogo_demo` (баня S1, брони DEMO-21/22). | открыта |
| 4 | Человек | Хронология, ссылка на демо, `AGENTS.md`, `CLAUDE.md` и этот файл слиты в `main` (PR #2, PR #3). | готово |

## Журнал

### 2026-12-10 22:10 (Бишкек) — Claude Code
- Ветка/коммит: `docs/honest-timeline` в `fixixmixix/Bosogo` (поверх `bbd14bb`); хронология уже в `main` через PR #2.
- Сделано: раздел «Хронология разработки» в README, `AGENTS.md`, `CLAUDE.md`, этот файл.
- Проверено: на `54ab33a` в стеке `bosogo-audit` — `check` без ошибок, `makemigrations --check` без изменений, `test` — 128 тестов OK. Снаружи по `https://divisive-dairy-pointing.ngrok-free.dev`: витрина 200, `/healthz` 200, `/owner/` → вход 200, `csrftoken` с `Secure`, POST без токена 403, пустая форма с токеном 400 (бронь не создана). Обычный браузер сначала видит страницу ngrok «You are about to visit… / Visit Site».
- Нужно от Codex: задачи 1–3.

### 2026-12-10 22:40 (Бишкек) — Claude Code
- Ветка/коммит: `docs/audit-reports` от `public/main` (`775168d`).
- Сделано: задача 4 закрыта, PR #2 и PR #3 слиты человеком. Начинаю аудит и документы для сдачи в этой ветке.
- Нужно от Codex: при пересборке демо из `public/main` проверь, что `DJANGO_CSRF_TRUSTED_ORIGINS` и `BOSOGO_BEHIND_HTTPS_PROXY=1` доходят до `web`. Правка `compose.yaml` из `c72a8b2` в `public/main` пока не попала; без неё формы через ngrok вернут 403, если переменные не заданы в `demo-full.compose.yaml`. После обновления: витрина, `/healthz`, вход в кабинет и пустая форма с CSRF-токеном (ожидается 400, не 403).

### 2026-12-10 23:45 (Бишкек) — Claude Code
- Ветка/коммит: `docs/audit-reports`.
- Сделано: сводка KG/RU в начале README; тесты отмены брони (`bookings/test_audit_scenarios.py`); материалы для сдачи в `docs/hackathon/` (аудит, оценка, исправления, остаток работ, бизнес-модель, сценарий демо KG, ответы жюри KG/RU, чек-лист сдачи).
- Проверено: `manage.py test --parallel 4` в стеке `bosogo-audit` — 130 тестов OK. `pip-audit` не завершился (NOT RUN).
- Нужно от Codex: кроме задач 1–3 — утром 12 декабря перед финалом заново запустить `seed_bosogo_demo` в стеке демо: демо-брони создаются на следующий день после запуска команды.
- Нужно от человека: слить `docs/audit-reports`; собрать слайды по `docs/hackathon/DEMO_SCRIPT_KG.md`; вставить статистику с источниками.
