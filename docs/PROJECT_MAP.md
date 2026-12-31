# Карта backend Chaika Team

[Инвентаризации](../app/web/inventory_routes.py) — чтение владельцем через GET /api/inventories, /expense, /product и /export. [Расчёт](../app/web/inventory_model.py) в копейках и тысячных применяется к снимку проведённых корректировок [сборщика](../app/services/stock_inventory.py). Зачёт только внутри заведения, отдела, товара и единицы. Расход считается отдельно по себестоимости продаж и проведённым списаниям складов с корректировками. При недоступной оценке долю не вычисляем. [ИИ](../app/web/inventory_assistant.py) и [Excel](../app/web/inventory_export.py) используют общий [сервис](../app/web/inventory_service.py). Проверки в [tests/test_inventories.py](../tests/test_inventories.py).

Складской баланс владельца в ИИ-помощнике описан в [карте аналитики](CODEMAPS/analytics.md). [Проводки и независимые остатки](../app/services/stock_ledger.py) и [синхронизация инвентаризаций](../app/services/stock_inventory.py) используют общий сборщик iiko.

Срез кода: **2026-10-03**, Git `7c48c412d5f8c225af34c99193206507fae4f0f1`.
Карта помогает выбрать нужный модуль; она не подтверждает текущую конфигурацию production.

| Задача | Тематическая карта | Первый файл |
| --- | --- | --- |
| Вход, сессия, рестораны, разделы | [API и доступ](CODEMAPS/api-access.md) | [app/portal.py](../app/portal.py) |
| Мой профиль, свой пароль, подключить Telegram | [API и доступ](CODEMAPS/api-access.md) | [app/web/profile.py](../app/web/profile.py), [app/documents/telegram_link.py](../app/documents/telegram_link.py) |
| Восстановление через Telegram | [Сценарий и выпуск](telegram-password-recovery.md) | [app/web/password_recovery.py](../app/web/password_recovery.py), [app/documents/password_recovery.py](../app/documents/password_recovery.py) |
| Сброс пароля сотрудника владельцем Dashboard | [Выдача и проверка результата](password-change.md#сброс-владельцем-сети) | [app/web/employee_passwords.py](../app/web/employee_passwords.py), [app/web/administration.py](../app/web/administration.py) |
| Обязательная смена временного пароля | [Порядок выпуска и маркировка пользователей](password-change.md) | [app/web/password_policy.py](../app/web/password_policy.py), зависимости доступа в [app/portal.py](../app/portal.py) |
| Единый предел по выбранным складам | [Контракт, миграции и выпуск](warehouse-access.md) | `app/web/repository.py::Scope`, `administration.py`, `permissions.py`, `app/documents/policy.py` |
| Права пользователей dashboard | [API и доступ](CODEMAPS/api-access.md) | [app/web/administration.py](../app/web/administration.py) |
| Прибыли и убытки заведений | [Права и маршруты](CODEMAPS/api-access.md) | [Отчёт владельца](../app/web/finance_routes.py), [журнал расходов](../app/web/finance_ledger.py), [общие счета сети и распределение](../app/web/finance_allocations.py) |
| Рассылка закупок в Telegram | [Запуск и хранение квитанций](CODEMAPS/operations.md) | [Настройки каналов](../app/web/purchase_digest.py), [отправка](../app/purchase_digest_delivery.py), [отбор накладных и Excel](../app/purchase_digest_report.py) |
| Сотрудники iiko, создание и сверка | [API и доступ](CODEMAPS/api-access.md) | [app/web/employees.py](../app/web/employees.py) |
| Депозиты и права заведений | [API и доступ](CODEMAPS/api-access.md) | [app/web/deposits.py](../app/web/deposits.py) |
| Помощник и история диалогов | [API и доступ](CODEMAPS/api-access.md) | [app/web/assistant.py](../app/web/assistant.py) |
| Итоги, отклонения и рекомендации | [Формат ответов](../app/web/assistant_answers.py) | [Проведённые списания, доля выручки и сравнение](../app/web/assistant_writeoffs.py) |
| Периоды помощника и динамика выручки | [Завершённые дни, данные iiko и подбор периода](../app/web/assistant_periods.py) | [Вклад заведений и итог по сети](../app/web/assistant_sales.py) |
| Закупки товара за период в ИИ-помощнике | [Поиск товара](../app/web/assistant_product_search.py), [суммы и получатели](../app/web/assistant_procurement.py) | [Ответ по накладным](../app/web/assistant_purchase_answer.py), [правила](timeweb-ai.md#закупки-товара-за-период) |
| Сводка владельца и шесть направлений анализа | [Права, методика и проверка](timeweb-ai.md#анализ-бизнеса) | [Приоритеты](../app/web/assistant_briefing.py), [закупки](../app/web/assistant_warehouse.py), [финансы, официанты и смена](../app/web/assistant_business.py), [документы](../app/web/assistant_documents.py) |
| Управление агентом Timeweb владельцем сети | [Настройка и первый выпуск](timeweb-ai.md) | [app/web/assistant_integration.py](../app/web/assistant_integration.py) |
| Продажи, обзор, сегодняшние данные | [Аналитика](CODEMAPS/analytics.md) | [app/web/live_sales.py](../app/web/live_sales.py); складская история — [app/web/warehouse_sales.py](../app/web/warehouse_sales.py) |
| Смена сейчас | [Контракт и включение](shift-now.md) | [app/web/shift_now.py](../app/web/shift_now.py) проверяет права `sales` и закрытие кассовых смен в доступных подразделениях. [Хранилище](../app/web/shift_last_known.py) сохраняет и пакетно читает последние агрегаты iikoFront при первом открытии |
| Telegram Mini App «Смена сейчас» | [Запуск и доступ](shift-now.md#telegram-mini-app) | [Команды бота](../app/documents/telegram_shift.py), [API сводки](../app/web/telegram_shift.py) |
| Home Assistant: агрегаты отображаемого дня одного ресторана | [Контракт и включение](home-assistant-bridge.md) | [app/web/ha_bridge.py](../app/web/ha_bridge.py); до09:00вчера, с09:00сегодня; отдельный M2M GET |
| Тепловая карта кухни | [Аналитика](CODEMAPS/analytics.md#тепловая-карта-кухни) | [app/web/kitchen_heatmap.py](../app/web/kitchen_heatmap.py), `GET /api/sales/kitchen/heatmap` |
| Показатели и их фильтры | [Аналитика](CODEMAPS/analytics.md), [фоновый кэш](indicator-cache.md) | [app/web/indicators.py](../app/web/indicators.py), [app/web/indicator_cache.py](../app/web/indicator_cache.py) |
| Закупочная цена, поставки через юрлица и недельное влияние | [Аналитика](CODEMAPS/analytics.md) · [Снимки остатков](purchase-stock.md) | [По складам](../app/web/warehouse_purchases.py), [сравнение для сайта и Excel](../app/purchase_comparison.py), [по сети](../app/web/purchase_prices.py), [общая сверка](../app/purchase_receipt_matching.sql), [недельное влияние](../app/web/purchase_impact.py) |
| Аналитические списки документов/остатков/событий | [Аналитика](CODEMAPS/analytics.md) | [app/web/repository.py](../app/web/repository.py) |
| Приход в iiko, реализация и счёт PDF | [Контракт и запуск](commercial-invoices.md) | `app/commercial_invoices/`, `app/web/commercial_invoices.py`; отдельные права, миграция documents/0008 |
| Создать внешнего покупателя/поставщика | [Контракт создания](commercial-invoices.md#создание-внешнего-контрагента) | `counterparties.py`, `counterparty_dispatch.py`, `counterparty_transport.py` в `app/commercial_invoices/`; миграция documents/0009, отдельное право и флаг, неизвестный результат проверяется только GET |
| Нативные накладные, списания, согласование | [Документы](CODEMAPS/documents.md) | [app/documents/workflow.py](../app/documents/workflow.py) |
| Складские права и Telegram документов | [Документы](CODEMAPS/documents.md) | [app/documents/policy.py](../app/documents/policy.py) |
| Очередь документов и сверка `unknown` | [Документы](CODEMAPS/documents.md) | [app/documents/dispatch.py](../app/documents/dispatch.py) |
| Приватный API iiko и загрузчики | [Сбор и данные](CODEMAPS/sync-data.md) | [app/main.py](../app/main.py) |
| Общие сессии чтения iikoServer и восстановление после сбоя входа | [Порядок работы](iiko-read-sessions.md) | [app/services/iiko_auth.py](../app/services/iiko_auth.py) |
| Архив RAW iiko в S3, backfill и восстановление | [Архив снимков](snapshot-archive.md) | `app/snapshot_archive.py`, `tools/archive_snapshots.py`; UUID/FK и бизнес-таблицы остаются в PostgreSQL |
| История OLAP и PostgreSQL | [Сбор и данные](CODEMAPS/sync-data.md) | [app/sync_sales_history.py](../app/sync_sales_history.py) |
| Плановые задания, почасовая номенклатура и отдельные техкарты | [Сбор и данные](CODEMAPS/sync-data.md) | [app/scheduler.py](../app/scheduler.py) |
| Ежедневная наценка ниже 150% в Telegram | [Контракт](low-markup-reports.md) | `app/low_markup_report.py`, `app/low_markup_delivery.py`, `app/web/low_markup_reports.py`; за вчера, 09:00, явный чат каждого заведения |
| Миграции, тесты, CI | [Сбор и данные](CODEMAPS/sync-data.md) | [.github/workflows/ci.yml](../.github/workflows/ci.yml) |
| Runtime, выпуск, эксплуатационные проверки | [Операции](CODEMAPS/operations.md) | [app/serve.py](../app/serve.py) |

## Три процесса, которые нельзя смешивать

Для раздельного выпуска Dashboard см. [автоматическую проверку истории Git, CI и переключение версий](../ops/rolling/README.md).
Роль `CHAIKA_RUNTIME_ROLE` задаёт [режим процесса](../app/runtime_roles.py).
В режиме `worker` с `CHAIKA_EXTERNAL_COLLECTOR=1` сборщик обслуживается отдельно.

1. Публичный HTTP-портал: [main.py](../main.py) экспортирует
   [app/portal.py](../app/portal.py); [app/serve.py](../app/serve.py)
   запускает его на `PORT`.
2. Планировщик: [app/scheduler.py](../app/scheduler.py) при включённой
   синхронизации поднимает локальный приватный сборщик [app/main.py](../app/main.py)
   и выполняет задания по слотам.
3. Нативные документы: [app/documents/worker.py](../app/documents/worker.py)
   обрабатывает отдельную очередь iiko и Telegram; [app/documents/runtime.py](../app/documents/runtime.py)
   может контролировать процесс при включённых флагах.

Наличие этих процессов в коде не доказывает их фактический запуск на сервере.
После планового и ручного задания `inventory` scheduler вызывает
`app/documents/catalog_sync.py::refresh_after_inventory`: отдельные `DocumentSettings`
определяют БД и источник iiko документов. Обновляются нативный и включённый коммерческий
каталоги (GET), без обработки очередей и Telegram; общий lock document worker защищает
от пересечения со старым процессом. Занятый lock или ошибка каталога завершают задание
ошибкой с безопасным кодом и допускают штатный retry. Отключённые документы пропускаются.
`/api/health` проверяет только HTTP-процесс. Для внешних интеграций и очереди
нужны отдельные проверки из тематических карт.

## Выбор заведений и рабочих складов

Основной Dashboard использует компактные режимы чтения существующих API.
`/api/overview?view=trend` возвращает динамику выбранного шага,
`/api/purchase-prices?kind=warehouse&view=top_increases` — пять наибольших удорожаний партий в рублях
в доступной выборке, `/api/status?view=schedule` — текущее состояние заданий.
По умолчанию эти маршруты возвращают полный отчёт.

[Синхронизация и склады](operation-settings.md) — настройки администратора, API/БД, границы истории и прямого OLAP, порядок выпуска.

### Поддержка и диагностика · 16.10.2026

`app/support/{models,store,capture,routes}.py`, primary `app/portal.py`, central
`app/saas_admin/server.py`; [контракт и включение](support-stage-one.md).
Отдельная PostgreSQL-схема support, session_user RLS для отдельной primary роли,
проверенные tenant/owner сессии в gateway. Кнопка обращения независима от бизнес-модулей;
свои обращения, общая очередь владельца, аудит статусов, ограниченная диагностика
без URL/headers/body/текста исключений. Миграция `20261016170000_support_stage_one.sql`.
Фоновые ошибки — `app/support_background.py` и центральный `app/saas_admin/support_monitor.py`;
границы и фактический выпуск проверять по release записи.

### Архив заведений в аналитике · 19.10.2026

`GET/POST /api/management/venue-archives` — административная настройка видимости в
`operation_settings.analytics.archived_department_ids`; общая ревизия и аудит.
`app/web/sync_policy.py::analytics_department_ids` и
`Repository.analytics_scope` сужают «Обзор» и «Показатели» по умолчанию.
История доступна с `include_archived=true`; права, обмен и документы не меняются.
[Контракт и проверки](venue-archive.md).

## Обновление от 29 декабря 2026

- В «Обзоре» параметр `compare=yoy` сравнивает даты с прошлым годом. Оба периода отдельно ограничиваются текущими правами, в том числе в `app/web/warehouse_sales.py`.
- `GET /api/action-center` собирает доступные задачи из `app/web/action_center.py`. Очередь документов учитывает права нативного профиля и склада.
- `GET /api/plans` и `POST /api/management/plans` обслуживает `app/web/plans.py`. Для выручки с планом сравниваются одни и те же заведения и дни с подтверждённым покрытием. Изменения доступны администратору с доступом к обзору и заведению.
- `GET /api/menu-engineering` использует отчёты по блюдам в `app/web/menu_engineering.py`. Требуются продажи и доступ на уровне заведения.
- Аналитические инструменты в `app/web/assistant.py` применяют права профиля к каждому запросу. Существующие диалоги о закупках сохраняют свой режим.
- Настройки и предварительный просмотр `/api/management/anomaly-alerts` находятся в `app/web/anomaly_alerts.py`. За отправку отвечает `app/anomaly_alerts.py`. [Порядок выпуска](CODEMAPS/operations.md).
