# Деплой Noema в Amvera

Конфигурация использует Docker с Python 3.12: [amvera.yml](amvera.yml) собирает
[Dockerfile](Dockerfile), который устанавливает Python-зависимости, Chromium и
его системные библиотеки и запускает `bot.py`. SQLite, вложения и рабочие данные пишутся
в `/data`. Эта директория Amvera не затирается при пересборке.

## Перед первым запуском

1. Создайте проект Python в Amvera и подключите этот Git-репозиторий.
2. В разделе переменных окружения задайте `TELEGRAM_BOT_TOKEN` и
   `OPENROUTER_API_KEY`. Для Mini App задайте публичный HTTPS origin в
   `QUICK_ACTIONS_BASE_URL`. Не загружайте `.env` и не коммитьте ключи.
3. Production voice использует `BATCH_STT_MODEL` и
   `BATCH_STT_TIMEOUT_SEC`. Существующий `STT_MODEL` поддерживается только
   как compatibility alias на один релиз и должен быть заменён новым именем.
4. `MISTRAL_API_KEY`, `MISTRAL_REALTIME_MODEL` и
   `MISTRAL_CLIENT_SESSIONS_URL` нужны только для admin-only Experimental
   Realtime Beta. Обычный tap-to-talk от них не зависит.
5. Полный перечень и статусы переменных — в [ENV_AUDIT.md](ENV_AUDIT.md).
6. Разверните проект. После первого успешного запуска, если переносится
   существующая память, загрузите `noema_test.sqlite3` в раздел **Data**
   Amvera как `/data/noema_test.sqlite3` и перезапустите приложение.

## PDF и JavaScript research reader

`internet_read` читает HTML или PDF; `render_js=true` включает Chromium только
на время конкретного запроса. Для PDF используйте `page` начиная с 1, затем
`next_page`; для длинного текста — `next_offset` на той же странице. Максимум
12000 символов за ответ. Скан без текстового слоя возвращает `pdf_no_text`;
авторизация, обход капч и OCR этим инструментом не выполняются.

Читатель запускается отдельным процессом без ключей бота и `DATA_DIR` в
окружении. Одновременно допускается один читатель: 30 секунд и 512 МиБ RSS
на всё дерево процессов. При превышении бюджета оно завершается. Chromium
запускается с sandbox на Linux; в root-контейнере worker понижает UID/GID до
65534. Если платформа запрещает Chromium sandbox/user namespaces, чтение JS
вернёт `browser_sandbox_unavailable`; отключать sandbox для обхода ошибки не следует.
Альтернатива для такого хостинга — операторский изолированный Chromium CDP
service в `NOEMA_RESEARCH_BROWSER_CDP_URL`. Endpoint задаётся только в secrets
хостинга, не моделью. Noema создаёт пустой browser context и закрывает его после
чтения; сервис не получает API-ключи бота и не должен иметь доступ к `/data`.
Он должен требовать аутентификацию и ограничивать доступ к внутренним сетям.
Этот patch сервис не создаёт и тарифы/платежи не меняет.

Перед переводом production на Docker нужна staging-сборка и проверка:

1. Сохранить backup постоянного `/data`; убедиться, что новый контейнер видит ту
   же базу, а не пустой локальный файл. Не заменять существующие ключи шифрования.
2. Собрать generated production tree с `scripts/build_deploy_tree.py` и Docker
   image именно из него. Образ содержит Chromium заранее; скачивания браузера
   при старте бота нет.
3. Проверить `/healthz`, Telegram-меню, обычный ответ и доступ к людям/истории.
4. Через `internet_read` проверить HTML, текстовый PDF и JS-страницу. Проверить
   `browser_unavailable` и resource diagnostics, если Chromium не стартует.
5. Проверить ресурсный тариф: 512 МиБ — бюджет только reader, дополнительно
   нужна память бота. Рекомендуемый начальный размер для совместного запуска —
   не менее 1 ГиБ с дальнейшей проверкой реального пикового RSS. Тариф этот patch
   автоматически не меняет.

На тарифе 512 МиБ локальный JS-рендеринг не запускается и возвращает
`browser_memory_unavailable`; для него нужен настроенный внешний CDP service.
Для PDF/HTML бюджет читателя уменьшается по доступной памяти cgroup с резервом
для бота. Превышение бюджета останавливает worker, не запускает повторные
попытки и не переводит проект на платный тариф автоматически.

## Команды iPhone

Голосовой trigger `action` с действием `note` использует общий
`stream_agent_response`, как Telegram и Mini App: semantic mode/owner gate,
ограниченный контекст, история и fallback совпадают. `double`/`triple` выполняют
явно назначенные быстрые действия (например, завершить ближайшую задачу или
показать план), а Share Sheet остаётся входом существующего ingestion pipeline.
Старые токены и URL endpoint не меняются. Для сетевых повторов Shortcut может
передавать `request_id`: UUID создаётся один раз на запуск и сохраняется при
повторной отправке. Сервер привязывает его к аутентифицированному владельцу и
устройству. Без UUID старые команды работают, но разные HTTP-запросы считаются
разными запусками. Для semantic writes с одинаковым ID сохраняется существующая
защита от повторного исполнения; legacy fallback не обещает такой гарантии.

Формат конфигурации: [Amvera Docker](https://docs.amvera.ru/applications/configuration/docker.html).
Зависимости и sandbox Chromium: [Playwright Docker](https://playwright.dev/python/docs/docker).

## Semantic-core release candidate (default-off)

The deploy-tree manifest includes the semantic-core modules required by the
existing `bot.py` imports and the default-off shadow path. The release does
not enable semantic execution.

1. In Amvera environment variables, set `SEMANTIC_RUNTIME_MODE=off` and leave
   `SEMANTIC_CANARY_USER_IDS` empty. Do not use `safe_write` or `full`.
2. To publish the reviewed `feature/semantic-core` source without merging it
   into `master`, run **Publish clean deploy branch** manually in GitHub
   Actions and select that branch/ref. The workflow builds the audited tree
   and records the selected source SHA in the linear `deploy` history.
3. Before switching Amvera, back up `/data/noema_test.sqlite3`. The process
   runs `init_db()` before Telegram polling and HTTP startup; it creates the
   `semantic_executions` table and its `(chat_id, request_id)` index if absent.
4. Deploy the resulting `deploy` branch in Amvera. Verify `NOEMA STARTED`,
   `DATA: /data`, normal legacy text reply, Mini App `/healthz`, and that the
   database contains `semantic_executions`. No semantic canary action is part
   of this release smoke check.

### Rollback

For any semantic concern, set `SEMANTIC_RUNTIME_MODE=off`, clear
`SEMANTIC_CANARY_USER_IDS`, and restart the service. The regular legacy stream
remains the active path. This rollback does not delete legacy code, user data,
or `semantic_executions` receipts.

### Approved global semantic rollout

For a reviewed rollout to every authenticated/trusted Telegram or signed Mini
App owner, set exactly:

```text
SEMANTIC_RUNTIME_MODE=full
SEMANTIC_CANARY_USER_IDS=*
```

`*` is global only when it is the entire trimmed value. Mixed values such as
`1,*` or `*,2` do not enable everyone; only valid numeric IDs in those values
remain allowlisted. `off` is always the global kill switch. Do not use this
setting for anonymous or unauthenticated traffic.

## Восстановление существующей памяти

Перед загрузкой базы остановите приложение. В разделе **Repository → Data**
загрузите локальный `noema_test.sqlite3` с тем же именем, подтвердите замену
пустого серверного файла и запустите деплой снова. В этой одной базе хранятся
заметки, люди, задачи, расходы, история и универсальная память.

## Проверка после деплоя

- В логах есть `NOEMA STARTED` и путь `/data` используется для базы.
- `/start` отвечает клавиатурой из шести основных пунктов.
- `⚙️ Настройки → 🧠 Модель`: выбор меняет следующий LLM-запрос без рестарта.
- Отправьте длинный ответ и Markdown: звёздочки не видны, текст приходит
  несколькими целыми сообщениями.

Amvera рекомендует хранить изменяемые данные в постоянном `/data`, а для
Python-бота указывать `requirements.txt` и файл входа. См. официальные
[инструкции для Telegram-бота](https://docs.amvera.ru/general/examples/python-tgbot.html)
и [описание Python-конфигурации](https://docs.amvera.ru/applications/environments/python-pip.html).
