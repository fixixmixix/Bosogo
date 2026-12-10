# HANDOFF — координация Codex и Claude Code

Правила описаны в [AGENTS.md](../AGENTS.md). Дедлайн сдачи: 11 декабря, 23:59.

## Открытые задачи

| # | Для кого | Задача | Статус |
|---|---|---|---|
| 1 | Codex | Перенести ветку `codex/ngrok-demo-https` на публичный репо. В `D:\BosoGo` `origin` указывает на старый `hatakasichess/BosoGo`, ветка основана на его `main` (`635a7e0`) и не содержит 8 коммитов публичного `main` от 10 декабря, включая миграции `0036` и `0037`. Публичное демо сейчас работает на коде, который отличается от сдаваемого. Нужно: добавить remote `public` = `https://github.com/fixixmixix/Bosogo.git`, перенести `c72a8b2` и `eba01f4` на `public/main` (cherry-pick в новую ветку), запушить в `public`, пересобрать стек `bosogo-ngrok-demo` с этой веткой, применить миграции, проверить `/healthz` и вход в кабинет. Старую ветку в `hatakasichess/BosoGo` не трогать. | открыта |
| 2 | Codex | Перенести Telegram-бот и calendar-sync в стек `bosogo-ngrok-demo`. Сейчас `bosogo-bot-1` и `bosogo-calendar-sync-1` работают в старом стеке `bosogo` с другой базой, поэтому действия на сайте не видны в боте, и наоборот. Два бота с одним токеном одновременно не запускать. | открыта |
| 3 | Codex | Проверить, что в демо-базе загружен сценарий `seed_bosogo_demo` (баня S1, брони DEMO-21/22). | открыта |
| 4 | Человек | Хронология уже в `main` (PR #2). Слить в `main` остаток ветки `docs/honest-timeline`: ссылку на демо в README (`bbd14bb`), `AGENTS.md`, `CLAUDE.md` и этот файл. | ждёт человека |

## Журнал

### 2026-12-10 22:10 (Бишкек) — Claude Code
- Ветка/коммит: `docs/honest-timeline` в `fixixmixix/Bosogo` (поверх `bbd14bb`); хронология уже в `main` через PR #2.
- Сделано: раздел «Хронология разработки» в README, `AGENTS.md`, `CLAUDE.md`, этот файл.
- Проверено: на `54ab33a` в стеке `bosogo-audit` — `check` без ошибок, `makemigrations --check` без изменений, `test` — 128 тестов OK. Снаружи по `https://divisive-dairy-pointing.ngrok-free.dev`: витрина 200, `/healthz` 200, `/owner/` → вход 200, `csrftoken` с `Secure`, POST без токена 403, пустая форма с токеном 400 (бронь не создана). Обычный браузер сначала видит страницу ngrok «You are about to visit… / Visit Site».
- Нужно от Codex: задачи 1–3.
