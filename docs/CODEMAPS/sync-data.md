# Сбор iiko, фоновые задания и данные

## Складские проводки для аналитики

Внутренний POST `/api/v1/reads/stock` требует loopback, ключ синхронизации, отпечаток источника и непустой список складов. [Обработчик](../../app/api/routes/shared_reports.py) формирует только фиксированный отчёт TRANSACTIONS и срезы balance/stores на 23:59:59 предыдущего и последнего дня. Источник данных один и тот же. Параметры, сеансы, права и рабочие документы iiko при запросе отчёта не изменяются.

[Месячный кэш](../../app/services/stock_inventory.py) содержит проведённые INVENTORY_CORRECTION, без черновиков, истории пересчётов и актов без проводок. Хранится в приватном томе `.local/inventory-v1` отдельно для источника. Месяцы заменяются атомарно. Для рейтинга возвращаются только разрешённые склады и даты. У текущего месяца срок актуальности час, у остальных сутки. При ошибке устаревшие месяцы не выдаются за актуальные. Для конкретного товара проводки всегда запрашиваются напрямую.

Ежедневный `low_markup` в 09:00 готовит XLSX по продажам до скидок за предыдущий
учётный день и отправляет в настроенный чат заведения. Источник —
`app/low_markup_report.py`, журнал доставки — `app/low_markup_delivery.py`.
[Настройки, формула и выпуск](../low-markup-reports.md).

Для закупок [планировщик](../../app/scheduler.py) запускает `purchase_morning` в 09:00
МСК и `purchase_history` каждый час в :35. [Сбор остатков](../../app/purchase_stock_capture.py)
использует штатную публикацию `store_balances`. [Пересчёт после поздних приходов,
проверки и ограничения](../purchase-stock.md).

Срез: 2026-10-03, Git `7c48c412d5f8c225af34c99193206507fae4f0f1`. Публичный портал — [app/serve.py](../../app/serve.py) → [app/portal.py](../../app/portal.py). Приватный сборщик — отдельный [app/main.py](../../app/main.py): [app/api/router.py](../../app/api/router.py) → `app/api/routes/*` → [app/api/dependencies.py](../../app/api/dependencies.py) → `app/services/*` → [app/integrations/iiko/client.py](../../app/integrations/iiko/client.py). Контракт ответа расположен в `app/schemas/*`.

| Данные/процесс | Где начать |
| --- | --- |
| Опрос расписания в «Статусе данных» | `GET /api/status?view=schedule` возвращает `scheduled` с теми же правами и состояниями ручного запуска, что и полный `GET /api/status`. Оба ответа сохраняют результат ручного запуска. `manual.failure_resolved` отмечает ошибку, после которой успешно завершился плановый запуск той же задачи. Запрос с `view=schedule` пропускает историю RMS, кассовых смен, заданий и исходных снимков. [Обработчик](../../app/portal.py) и [запросы статуса](../../app/web/repository.py). |
| Подключения и лицензия iiko | [app/services/iiko_auth.py](../../app/services/iiko_auth.py), [app/services/iiko_connections.py](../../app/services/iiko_connections.py); приватный маршрут [iiko_connections.py](../../app/api/routes/iiko_connections.py) |
| Общая сессия для отчётов и заданий | [Приватные маршруты](../../app/api/routes/shared_reports.py), [клиенты OLAP](../../app/services/shared_reports.py), [завершение чтения](../../app/services/read_completion.py), [порядок работы](../iiko-read-sessions.md) |
| Структура и RAW | [app/sync_references.py](../../app/sync_references.py): `configured_sources`, `reference_lock`, `append_snapshot`, `corporate_nodes`, `stores`, `rms_bindings` |
| Payload RAW в S3 | [app/snapshot_archive.py](../../app/snapshot_archive.py): verified upload + envelope reader; `sync_references.append_snapshot`, `sync_inventory.restore_snapshots`; [контракт и backfill](../snapshot-archive.md) |
| Номенклатура (:40 каждый час) и отдельные техкарты (05:00) | [app/sync_inventory.py](../../app/sync_inventory.py) → `products`, `assembly_charts`, `assembly_chart_items/scopes` |
| Накладные/списания/перемещения | [app/sync_invoices.py](../../app/sync_invoices.py), [app/sync_outgoing.py](../../app/sync_outgoing.py), [app/sync_transfers.py](../../app/sync_transfers.py), [app/sync_writeoffs.py](../../app/sync_writeoffs.py) → документы и позиции `chaika.*` |
| OLAP-история | [app/sync_sales_history.py](../../app/sync_sales_history.py) → [app/import_sales_review.py](../../app/import_sales_review.py) → `sales_report_sets/days/reports/rows`; публикация дня учитывает проверку и покрытие |
| Смены и остатки | [app/sync_cash_shifts.py](../../app/sync_cash_shifts.py), [app/sync_cash_shift_history.py](../../app/sync_cash_shift_history.py), [app/sync_store_balances.py](../../app/sync_store_balances.py), [app/sync_counteragent_balances.py](../../app/sync_counteragent_balances.py) |
| Сотрудники/справочники | [app/sync_employees.py](../../app/sync_employees.py), [app/sync_employee_roles.py](../../app/sync_employee_roles.py), [app/sync_dictionaries.py](../../app/sync_dictionaries.py), [app/sync_accounts.py](../../app/sync_accounts.py) |
| События RMS | [app/sync_events.py](../../app/sync_events.py), [app/sync_event_history.py](../../app/sync_event_history.py), [app/event_storage.py](../../app/event_storage.py) → версии, наблюдения и дни событий |
| Фильтры показателей | [app/sync_indicator_filters.py](../../app/sync_indicator_filters.py) сохраняет варианты отдельно от онлайн-запросов показателей; аналитическая карта — [analytics.md](analytics.md) |
| Cron | [app/scheduler.py](../../app/scheduler.py) при включённом `sync_enabled` запускается порталом, поднимает loopback-сборщик, выбирает слоты и пишет `chaika.scheduled_sync_runs`. Обычный повтор через 5 минут. |
| Документы по расписанию | [app/document_schedule.py](../../app/document_schedule.py) сохраняет в `chaika.scheduled_sync_runs.document_progress` результат по дате и виду документа. При отказе экспорта, включая ошибки внутри ответа HTTP 200, остальные виды и даты продолжают загружаться. [Классификатор](../../app/integrations/iiko/document_conflict.py) при 409 распознаёт явный отказ в доступе в начале ответа. Передаётся только код из фиксированного списка, текст iiko не сохраняется. Для HTTP 409 при чтении документов повтор через 6 часов. Неуспешная дата остаётся в очереди истории и за пределами 60 дней. Сбой подключения, блокировки или завершения сессии прерывает проход. После прохода планировщик проверяет готовность цен даже при частичном результате. |
| Ручной запуск задачи расписания | `/api/status/sync/{job}/run` в [app/portal.py](../../app/portal.py) → [Repository.manual_sync/status](../../app/web/repository.py) → [app/manual_sync.py](../../app/manual_sync.py); durable очередь, общий 10-минутный лимит, heartbeat; исполняет существующий scheduler между cron-задачами. [Контракт и выпуск](../scheduled-sync.md#ручной-запуск-отдельных-задач), [миграция](../../supabase/migrations/20261004120000_manual_scheduled_sync.sql) |
| Ручной refresh | [app/api/routes/sync_jobs.py](../../app/api/routes/sync_jobs.py) → [app/services/sync_jobs.py](../../app/services/sync_jobs.py) → [app/sync_refresh.py](../../app/sync_refresh.py); manifest 60-дневного запроса в `.local/sync`, отдельно от таблицы cron |

Миграции `supabase/migrations/*`: [reference_sync.sql](../../supabase/migrations/20260910171101_chaika_reference_sync.sql) задаёт RAW/RLS и опорные таблицы; [inventory_sync.sql](../../supabase/migrations/20260910172520_chaika_inventory_sync.sql) — товары, техкарты, документы; [portal_and_olap.sql](../../supabase/migrations/20260911013009_chaika_portal_and_olap.sql) — OLAP; [scheduled_sync.sql](../../supabase/migrations/20260915123000_scheduled_sync.sql) — cron; [indicator_filters.sql](../../supabase/migrations/20260918190000_indicator_filters.sql) — варианты фильтров. Схема нативных документов отдельна: [documents.md](documents.md).

[CI](../../.github/workflows/ci.yml) запускает Ruff, изолированный PostgreSQL через [prepare_test_database.py](../../tools/prepare_test_database.py), pytest и smoke контейнера. [Dockerfile](../../Dockerfile) собирает публичный портал. Операционные точки входа и ограничения размещения — [operations.md](operations.md). Тесты синхронизации: [test_reference_sync.py](../../tests/test_reference_sync.py), [test_sales_import.py](../../tests/test_sales_import.py), [test_scheduler.py](../../tests/test_scheduler.py), [test_sync_jobs.py](../../tests/test_sync_jobs.py).

## Область синхронизации компании · 16.10.2026

`app/operation_settings.py` хранит выбор заведений, `app/sync_scope.py` применяет
его в загрузчиках и при публикации. `all` означает все заведения; `selected: []`
явно останавливает все данные заведений и возвращает успешный `skipped` с причиной,
не создавая покрытие дней. Отсутствующая миграция закрывает сбор, без fallback на `all`.
Проверка действует для scheduler, ручного refresh, CLI, импорта SALES и tenant initial sync.

Физический список источников остаётся отдельным: выключенный RMS не опрашивается,
но `configured` и подтверждённая привязка к заведению сохраняются. Если активный
RMS внезапно сообщает отключённое/неизвестное заведение, `sync_blocked` останавливает
его события, сохраняя старую привязку для доступа к истории. Повторная проверка
справочников снимает блокировку только после подтверждения разрешённой привязки. Chain может
вернуть общий RAW; неизменяемый исходный ответ остаётся аудиторским свидетельством,
а публикация исключает данные отключённых заведений. Общие каталоги товаров,
сотрудников, счетов и техкарт продолжают обновляться. Неизвестная принадлежность
склада/кассы при выбранной области не разрешает запись.

Накладная, списание и перемещение публикуются целиком: все склады документа,
его прежняя принадлежность и внутренний контрагент должны входить в разрешённую
область. Перемещение между активным и отключённым складом остаётся прежним целиком.
Это предотвращает одностороннее обновление и перенос выключенного документа
в активный склад. Старые строки и позиции не помечаются отсутствующими.

Глобальные указатели SALES, кассовых смен и остатков сохраняют отключённые строки
только внутри прежнего дня/учётного timestamp. Копия сохраняет `origin_report_id`
или `origin_snapshot_id`; повторная копия сохраняет первоначальный источник.
Новый день не получает выдуманные старые продажи/смены. Для остатков чтение выбирает
последний сохранённый timestamp каждого отключённого склада и возвращает его дату,
время исходного наблюдения и `frozen`; значения не переносятся на новый timestamp.
`covered_store_ids` включает нулевое наблюдение склада: пустой полный отчёт не
заменяется более старым ненулевым остатком. При повторном включении прежнее
покрытие видно до первого нового сбора.
Кассовое представление и SALES-строки возвращают исходное время наблюдения.
Частичная область отмечена в counts/checks, не используется как полное покрытие
при повторном включении. Фильтры показателей при частичной области сохраняют
прежнюю общую контрольную дату; после включения пропущенный интервал будет собран.
Область фильтра фиксируется до запроса и сверяется под lock перед публикацией.
Изменение настроек синхронизации требует того же advisory
lock, что и сбор, поэтому настройки не переключаются посередине публикации.

Проверки: `tests/test_sync_scope.py` — отключение/повторное включение, сохранение
значений и происхождения, следующий день, внутренние перемещения, перенос документа,
сохранение RMS-привязки; `tests/test_tenant_sync_postgres.py` в SaaS — две реальные
изолированные схемы, одинаковые UUID и независимый выбор заведений.

С 25.10.2026 `scheduler.JOBS` содержит отдельные `products` и `assembly_charts`.
`sync_inventory.JOB_RESOURCES` ограничивает запросы, публикацию и восстановление
ресурсами выбранной задачи. `inventory` оставлен для полного CLI/bootstrap и ранее
принятых запросов. Миграция `20261025010000_inventory_jobs.sql` расширяет CHECK задач.
`Repository.status` и frontend показывают независимые строки автоматически;
`documents.catalog_sync.refresh_after_inventory` вызывается после `products`,
а `purchase_impact_precompute.source_revision` учитывает обе публикации.

`catalog_retention.prune_previous_catalog` после commit убирает только заменённый
локальный products/groups-файл с подтверждённой S3-копией; `current.json`, текущий
файл, история БД и S3 сохраняются. Непроверенные старые файлы остаются на месте.

## Ожидание общей блокировки iiko

[Планировщик](../../app/scheduler.py) включает `sync_lock_scope` для плановых задач.
[Общая реализация](../../app/sync_references.py) до 15 секунд проверяет доступ каждые
250 мс на одном соединении в autocommit. Пока задача ждёт, новые читатели могут
продолжать работу. Остановка прерывает ожидание. Журнал при первом конфликте
фиксирует код задания и известное приложение либо категорию владельца блокировки.

- Лимит действует на отдельный вход в блокировку. Для продаж и кассовых смен
  это недельная часть, для документов — дата, для событий — проверка источников
  и день RMS, для справочников — каждый этап, для остатков — каждый снимок.
- У номенклатуры, техкарт и денежных балансов ожидание предшествует загрузке.
  У фильтров показателей после чтения OLAP блокировка для публикации берётся
  отдельно с последующей сверкой области доступа. Для отчёта по наценкам ожидание
  действует при получении данных. Правила отправки и журнал доставки сохранены.
- При долгом конфликте сохраняется `sync_already_running` и обычный повтор через
  пять минут. Дополнительного повтора всего вызова из-за этой блокировки внутри
  планового задания нет. Сетевые повторы RMS и отсрочка на шесть часов при
  HTTP 409 экспорта документов остаются самостоятельными механизмами.
- Ручные и CLI-запуски, запросы сайта, выбор единственного планировщика,
  блокировки рассылок и подготовки цен сохраняют прежнее поведение.

Проверки в [test_scheduled_locks.py](../../tests/test_scheduled_locks.py)
и [test_catalog_lock.py](../../tests/test_catalog_lock.py).
