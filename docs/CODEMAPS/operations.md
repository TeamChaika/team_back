# Запуск, публикация и диагностика

Проверено 2026-10-03 по коду, CI и Timeweb API. [Карта модулей](../PROJECT_MAP.md).

## Dashboard в Coolify

Контроллер выпуска установлен на узле отдельно от приложения. Образ API исключает
`ops/rolling` из контекста сборки. Обновление API или интерфейса сохраняет установленный
`/opt/chaika-rolling/release.py`. Перед отдельным обновлением контроллера запустите в Linux
`python -m pytest -q tests/test_rolling_release.py`. Сверьте `git show HEAD:ops/rolling/release.py | sha256sum`
в проверенной ревизии с `sha256sum /opt/chaika-rolling/release.py` на узле. Если суммы
различаются, сначала разберите изменения. Не копируйте контроллер из старой сборки API.

Для выпуска API нужна сборка с поддержкой `CHAIKA_RUNTIME_ROLE=stage`.
Перед переключением проверьте, что процесс в этом режиме не запускает фоновые задачи.
Добавление файлов контроллера в ветку само по себе такую поддержку не даёт.

[Инструкция выпуска и отката](../../ops/rolling/README.md) описывает переключение
между HTTP-процессами с одним постоянным планировщиком и одним приватным сборщиком.
Сверяйте версию, принимающую запросы, через `release.py status`. Успешная сборка
Coolify сама по себе не подтверждает переключение. Обновления
только интерфейса меняют ссылку на сборку без перезагрузки Nginx. Для 5xx
сверяйте время и порт в журнале `chaika_edge` с внешними проверками HTTPS.
Если контроллер занят, `sync` ждёт до 5 секунд. При записи `Sync deferred`
проверку выполнит следующий запуск таймера. Для подтверждения выпуска сверяйте SHA.

## Историческая конфигурация Timeweb

| Компонент | Репозиторий / ветка | Timeweb App | Публичный адрес |
| --- | --- | --- | --- |
| Frontend | `TeamChaika/team_front`, `chaikaiiko` | `254029`, FrontEnd Site | `https://dashboard.chaika.team` |
| Backend | `TeamChaika/team_back`, `chaikaiiko` | `254031`, Back Site | `https://xx.chaika.team/api` |

У обоих приложений включён автодеплой. Последние подтверждённые успешные версии при составлении карты: frontend `1cf12c3`, backend `e8ef0a1`. Это датированный снимок, не закреплённая версия для следующих выпусков.

## Процессы и точки входа

Docker-сборка: `Dockerfile` → `requirements-linux.lock` (Linux amd64 / Python 3.12,
полные pins и официальные PyPI SHA256) → HTTPS index Tsinghua с обязательной
проверкой hashes и wheels-only. Прямые зависимости остаются в `requirements.txt`;
новый lock должен входить в whitelist `.dockerignore`.
[Подготовка и проверки сборки](../timeweb.md#зависимости-docker-сборки).

| Что | Где искать |
| --- | --- |
| Публичный HTTP-процесс | [app/serve.py](../../app/serve.py) → `app.portal:app`; `PORT`, по умолчанию 8000, один worker |
| Инициализация БД, Auth, фоновых задач | [app/portal.py](../../app/portal.py), `create_portal` / `lifespan` |
| Синхронизации по расписанию | [app/scheduler.py](../../app/scheduler.py), `JOBS`, `run_job`; включаются через `CHAIKA_SYNC_ENABLED` |
| Технический API iiko | [app/main.py](../../app/main.py); планировщик использует `127.0.0.1:8010`, не публиковать вместо портала |
| Документы, Telegram и справочники документов | [app/documents/worker.py](../../app/documents/worker.py); запуск `python -m app.documents.worker` |
| Контроль дочернего worker | [app/documents/runtime.py](../../app/documents/runtime.py); флаги `CHAIKA_WEB_DOCUMENTS_ENABLED`, `CHAIKA_DOCUMENTS_NATIVE_ENABLED`, `CHAIKA_DOCUMENTS_WORKER_ENABLED` |

Worker может работать отдельно от HTTP-приложения. При правках Telegram, отправки или восстановления очереди установить **фактическое место запуска и версию worker**: успешный деплой API не доказывает обновление отдельного процесса. Эта карта не подтверждает текущий хост worker. Не запускать второй старый polling-бот поверх нового.

### Восстановление каталогов документов

После успешной загрузки `inventory` планировщик вызывает
`app/documents/catalog_sync.py`: обновляет каталоги под общей блокировкой worker
через отдельное подключение документов. Ошибка или занятая блокировка завершают
задание ошибкой; зелёный статус больше не означает обновление только аналитической
номенклатуры. Ручное задание при занятости нужно повторить, плановое повторяется
штатно. `python -m app.documents.worker --refresh-catalogs` обновляет только
справочники, без запуска очередей. После трёх подряд `PoolTimeout` или
`TooManyRequests` основной цикл worker завершает процесс для перезапуска штатным
supervisor / Docker restart policy. Неопределённые отправки остаются в `unknown`.

Временная операторская проверка архива: `CHAIKA_ARCHIVE_VERIFY_SNAPSHOT_IDS`
содержит ровно два разных UUID через запятую: один external и один inline снимок
`chaika.raw_snapshots`. По умолчанию проверка выключена. Перед `uvicorn.run`
[app/archive_verify.py](../../app/archive_verify.py) читает их по одному в binary
режиме через readonly PostgreSQL-соединение (connect 10s, statement 10s, lock 2s)
и фактический `load_snapshot_payload`; разрешён только S3 scope `chaika`.
Записей в PostgreSQL/S3 нет. При ошибке HTTP не запускается; stdout содержит только
`CHAIKA_ARCHIVE_VERIFY` и фиксированный JSON-код без текста исключения.
Успех содержит UUID/SHA/размер проверенных снимков, UTC-время начала проверки,
PID/UID и SHA файлов `snapshot_archive.py`, `sync_inventory.py`, `sync_references.py`,
`web/indicators.py`; payload, DSN и S3-ключи не выводятся. Commit сопоставляют
по CI/образу/deploy metadata, а не доверяют переменной окружения. После получения
доказательства удалить временную переменную: проверка зависит от доступности S3
и может задержать startup до сетевых timeout/retry. Тесты: `tests/test_archive_verify.py`.

## Конфигурация и схема

- Основные настройки: [app/core/config.py](../../app/core/config.py), web/cookies/CORS: [app/web/settings.py](../../app/web/settings.py), документы: [app/documents/config.py](../../app/documents/config.py).
- Образцы переменных: корневой `.env.example` и `.env.assistant.example`. Читать только необходимые параметры; не выводить токены, пароли и DSN в отчёты/карты.
- Аналитические миграции: [supabase/migrations](../../supabase/migrations); документы: [migrations/documents](../../migrations/documents). Production-миграции применяются отдельно от CI и автодеплоя.
- Не применять [tools/prepare_test_database.py](../../tools/prepare_test_database.py) к рабочей БД: он предназначен для пустой тестовой схемы на loopback.
- [ops/portal/Caddyfile](../../ops/portal/Caddyfile) — вариант для собственного reverse proxy, не доказательство использования Caddy в текущем Timeweb App.

## Проверки и выпуск

1. Проверить рабочую папку, remote, незакоммиченные изменения и актуальную `origin/chaikaiiko`.
2. Изменить только целевой модуль; выполнить связанные тесты. Backend: `python -m pytest …`, `python -m ruff check app tests tools main.py`. Frontend: `npm test`, `npm run build`.
3. [Backend CI](../../.github/workflows/ci.yml) использует изолированный PostgreSQL, Ruff, pytest и Docker smoke test. Не использовать рабочую БД как тестовую.
4. Публиковать через ветку `codex/...` и PR в `chaikaiiko`. Проверить CI именно для нужного SHA; не делать force push общей ветки.
5. После merge дождаться Timeweb deploy со статусом `success` и совпадающим SHA, затем проверить основной сценарий в браузере. HTTP 200 отдельно не доказывает работоспособность согласования или Telegram.
6. Для изменений схемы или отдельного worker проверить и эти части выпуска. Секреты, базы, рабочие выгрузки и `.local` в Git не добавлять.

## Симптом → первая проверка

| Симптом | Куда идти |
| --- | --- |
| `Could not import module main`, порт не найден | `app/serve.py`, [docs/timeweb.md](../timeweb.md), команда запуска и `PORT` текущего приложения |
| `PoolTimeout`, попытка подключения к локальному socket | Подключение БД из контейнера, имя нужной переменной; не увеличивать timeout вместо проверки адреса |
| `Failed to fetch`, вход не работает | `src/api.ts` frontend → Origin/CORS/cookies в `app/portal.py`, `app/web/settings.py` → Supabase Auth |
| Пустые / устаревшие показатели | Дата и scope запроса → источник `live_sales` или `indicators` → кэш/очередь → iiko; [расписания](../scheduled-sync.md) |
| Нет новых исторических данных | `app/scheduler.py`, статус сохранённых запусков, соответствующий `app/sync_*.py` |
| Согласовали, iiko не получил | `app/documents/dispatch.py`, статус задачи и heartbeat worker; `unknown` требует сверки, а не слепого повтора |
| Telegram не приходит / старое оформление | `app/documents/telegram.py`, версия реально работающего worker, права адресата, задачи уведомлений |
| Кнопка недоступна конкретному сотруднику | Раздел и активность профиля → складские actions или отдельные права pay; роль owner не заменяет эти проверки |
| Git обновлён, сайт прежний | SHA merge → SHA успешного Timeweb deploy → загруженный frontend asset / API; отдельно версия worker |

Подробные инструкции: [документы и очередь](../documents.md), [Timeweb](../timeweb.md), [домены](../domains.md), [расписания](../scheduled-sync.md), [агент Timeweb](../timeweb-ai.md).

## Коммерческие накладные

`app/commercial_invoices/` включается отдельно флагами `CHAIKA_DOCUMENTS_COMMERCIAL_ENABLED` и `CHAIKA_DOCUMENTS_COMMERCIAL_SUBMIT_ENABLED` у API и фактического worker. Нужны миграция documents/0008, закрытый `CHAIKA_DOCUMENTS_COMMERCIAL_SELLER_JSON`, свежие каталоги и явные складские права. [Контракт, состояния и проверка](../commercial-invoices.md). Отключение submit останавливает новые отправки; неизвестный исход разрешается только чтением и сверкой.

## Предел доступа по складам и новые контрагенты

Перед выпуском кода применить добавочные миграции в порядке: `supabase/migrations/20261007120000_warehouse_access.sql`, `migrations/documents/0009_commercial_counterparties.sql`, `0010_global_warehouse_scope.sql`. Сначала сохранить резервную копию схем `chaika` и `chaika_iiko_documents` и закрытой конфигурации. Обновить API и отдельный worker до открытия выбора складов в интерфейсе: старый worker не знает нового предела. Существующие аккаунты получают режим `all`, прежние разрешения сохраняются; выбранные склады миграцией не назначаются.

Создание контрагентов дополнительно включается `CHAIKA_DOCUMENTS_COMMERCIAL_COUNTERPARTY_CREATE_ENABLED=true` у API и worker. Право создания назначается отдельно, по умолчанию отсутствует у всех. Миграция 0009 нужна новому коду даже при выключенном флаге. Не выполнять пробные записи в живом iiko ради проверки релиза; синтетическая проверка очереди не подтверждает принятие первого реального контрагента.

После назначения режима `selected` нельзя откатывать API или worker на код без складской проверки, пока ограниченные аккаунты активны. Добавочные таблицы при откате кода сохранять. Неподдерживаемые складские отчёты должны оставаться закрытыми; см. [точные границы доступа](../warehouse-access.md).

## Выбор заведений и рабочих складов

До backend/worker применить analytics `20261016123000_operation_settings.sql`, затем documents `0011_operation_settings.sql`; SaaS — tenant migration из manifest. [Порядок выпуска и ограничения отката](../operation-settings.md). Настройка не запускает обмен; проверьте GET/POST и следующий запуск с выбранным scope.

## Разделение номенклатуры и техкарт · 25.10.2026

Перед новым scheduler/API применить `20261025010000_inventory_jobs.sql` к основной
аналитической схеме. В статусе проверять `products` (:40 каждый час) и
`assembly_charts` (05:00 ежедневно) отдельно. Обновление frontend не требуется:
названия, расписание и ручные кнопки приходят из `/api/status`.
После products проверить также каталог документов; ошибка его обновления должна
дать ошибку задачи. Старый `inventory` остаётся допустимым для bootstrap и очереди
до выпуска. Отдельный documents worker этим выпуском не заменяется.
