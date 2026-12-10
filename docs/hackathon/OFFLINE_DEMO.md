# Офлайн-демо на случай сбоя интернета или ngrok

Если на финале не откроется публичная ссылка, демо можно показать с ноутбука без интернета. Нужен Docker Desktop и заранее собранный образ.

Проверено 11 декабря на чистом стеке: сборка, `seed_demo`, `seed_bosogo_demo`, затем `/healthz`, витрина `/cottages/chon-kemin/` и вход `/owner/login/` вернули 200.

## Заранее, с интернетом (вечер 11 декабря)

1. Склонировать репозиторий и перейти в папку:

   ```powershell
   git clone https://github.com/fixixmixix/Bosogo.git; cd Bosogo
   ```

2. Создать файл `.env` рядом с `compose.yaml`. Пароль владельца придумать новый, не личный:

   ```
   BOSOGO_PORT=8073
   BOSOGO_DEMO_OWNER_PASSWORD=<пароль для показа>
   DJANGO_SECRET_KEY=<любая длинная случайная строка>
   ```

3. Собрать и запустить. Это скачает образы Python и PostgreSQL, поэтому нужен интернет:

   ```powershell
   docker compose up -d --build --wait
   ```

4. Загрузить демо-данные:

   ```powershell
   docker compose exec web python manage.py seed_demo
   docker compose exec web python manage.py seed_bosogo_demo
   ```

5. Открыть http://127.0.0.1:8073/cottages/chon-kemin/ и http://127.0.0.1:8073/owner/ (логин `bosogo-owner`, пароль из `.env`). Пройти сценарий демо один раз.

## На финале, без интернета

```powershell
docker compose up -d --wait
docker compose exec web python manage.py seed_bosogo_demo
```

`seed_bosogo_demo` ставит демо-брони на завтрашний день, поэтому его повторяют утром в день показа. Telegram-бот без интернета не работает: этот шаг сценария показывать на видео.

## Что сказать жюри

«Интернет подвёл, показываем тот же код локально на ноутбуке. Публичная ссылка: https://divisive-dairy-pointing.ngrok-free.dev».

## После показа

```powershell
docker compose down
```

Команда `docker compose down -v` удалит и базу. Запускать её только если демо-данные больше не нужны.
