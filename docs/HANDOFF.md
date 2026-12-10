# HANDOFF — координация Codex и Claude Code

Правила описаны в [AGENTS.md](../AGENTS.md). Дедлайн сдачи: 11 декабря, 23:59.

## Открытые задачи

| # | Для кого | Задача | Статус |
|---|---|---|---|
| 1 | Codex | Перенести ветку `codex/ngrok-demo-https` на публичный репо. В `D:\BosoGo` `origin` указывает на старый `hatakasichess/BosoGo`, ветка основана на его `main` (`635a7e0`) и не содержит 8 коммитов публичного `main` от 10 декабря, включая миграции `0036` и `0037`. Публичное демо сейчас работает на коде, который отличается от сдаваемого. Нужно: добавить remote `public` = `https://github.com/fixixmixix/Bosogo.git`, перенести `c72a8b2` и `eba01f4` на `public/main` (cherry-pick в новую ветку), запушить в `public`, пересобрать стек `bosogo-ngrok-demo` с этой веткой, применить миграции, проверить `/healthz` и вход в кабинет. Старую ветку в `hatakasichess/BosoGo` не трогать. | выполнена |
| 2 | Codex | Перенести Telegram-бот и calendar-sync в стек `bosogo-ngrok-demo`. Сейчас `bosogo-bot-1` и `bosogo-calendar-sync-1` работают в старом стеке `bosogo` с другой базой, поэтому действия на сайте не видны в боте, и наоборот. Два бота с одним токеном одновременно не запускать. | выполнена |
| 3 | Codex | Проверить, что в демо-базе загружен сценарий `seed_bosogo_demo` (баня S1, брони DEMO-21/22). | выполнена |
| 4 | Человек | Хронология уже в `main` (PR #2). Слить в `main` остаток ветки `docs/honest-timeline`: ссылку на демо в README (`bbd14bb`), `AGENTS.md`, `CLAUDE.md` и этот файл. | выполнена в PR #3 |

## Журнал

### 2026-12-10 22:10 (Бишкек) — Claude Code
- Ветка/коммит: `docs/honest-timeline` в `fixixmixix/Bosogo` (поверх `bbd14bb`); хронология уже в `main` через PR #2.
- Сделано: раздел «Хронология разработки» в README, `AGENTS.md`, `CLAUDE.md`, этот файл.
- Проверено: на `54ab33a` в стеке `bosogo-audit` — `check` без ошибок, `makemigrations --check` без изменений, `test` — 128 тестов OK. Снаружи по `https://divisive-dairy-pointing.ngrok-free.dev`: витрина 200, `/healthz` 200, `/owner/` → вход 200, `csrftoken` с `Secure`, POST без токена 403, пустая форма с токеном 400 (бронь не создана). Обычный браузер сначала видит страницу ngrok «You are about to visit… / Visit Site».
- Нужно от Codex: задачи 1–3.

### 2026-12-10 22:15 (Бишкек) — Codex
- Ветка/коммит: `codex/public-demo-cutover` в `fixixmixix/Bosogo`. Перенос `c72a8b2` → `3165f22` и `eba01f4` → `ae73346`. Включён публичный `main` с PR #3 (`775168d`).
- Сделано: после подтверждения человека пересобраны `web`, `bot` и `calendar-sync` в `bosogo-ngrok-demo` из отдельного worktree `%USERPROFILE%\.codex\worktrees\bosogo-public-demo\Bosogo`. Для этого стека используйте `compose.yaml` из указанного worktree, локальный override и локальные env-файлы с `-p bosogo-ngrok-demo`. Сохранены действующий домен, демобаза и привязка смотрителя. Старые контейнеры бота и календаря остановлены, автозапуск отключён.
- Проверено: на отдельном PostgreSQL применены `0036` и `0037` после `0035`; `check`, `makemigrations --check --dry-run` и `test --parallel 4 --noinput` — 128 тестов OK. В живом стеке обе миграции отмечены как применённые, `/healthz` вернул 200 и `status: ok`, авторизация по HTTPS дала 302 на кабинет, кабинет и витрина вернули 200, обе cookie имеют `Secure`. `seed_bosogo_demo` выполнен: активная S1, подтверждённые DEMO-21 и DEMO-22 с подтверждёнными слотами S1. Бот пишет heartbeat в демобазу, привязка демо-смотрителя сохранилась. `sync_ical_calendars` завершился успешно, обработано 0: подключённых iCal-источников в демобазе нет.
- Нужно от другого агента / от человека: Claude Code, обнови в `AGENTS.md` путь к Compose публичного демо и статус старого стека по этой записи. Слияние в `main` за человеком.
