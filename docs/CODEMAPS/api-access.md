# API, доступ и пользовательские функции

Срез: 2026-10-03, Git `7c48c412d5f8c225af34c99193206507fae4f0f1`. Здесь указаны связи по коду, а не состояние production.

Публичный процесс: [main.py](../../main.py) экспортирует [app/portal.py](../../app/portal.py); [app/serve.py](../../app/serve.py) запускает приложение на `PORT`. `/api/health` подтверждает только жизнь HTTP-процесса.

| Задача | Файлы и путь вызова |
| --- | --- |
| Вход/сессия | [app/portal.py](../../app/portal.py) `/api/auth/*` → [app/web/auth.py](../../app/web/auth.py) → Supabase Auth; профиль проверяется через [app/web/repository.py](../../app/web/repository.py) |
| Забытый пароль | `/api/auth/recovery/*` → [password_recovery.py](../../app/web/password_recovery.py); только ранее привязанный Telegram, одноразовый хешированный токен, admin Auth password update с отзывом сессий. [Контракт и выпуск](../telegram-password-recovery.md) |
| Временный пароль | [password_policy.py](../../app/web/password_policy.py) закрывает рабочие разделы до смены пароля. Вход и минимальный профиль для смены пароля доступны и без ресторанов. `Repository.changing_password` снимает флаг только после подтверждения Auth под блокировкой записи. [Правила для новых и существующих аккаунтов](../password-change.md) |
| Сброс владельцем | `POST /api/management/accounts/{user_id}/reset-password` и поимённый признак `can_reset_password` в каталоге. Права, повторный вход владельца и журнал проверяются в [employee_passwords.py](../../app/web/employee_passwords.py). [Порядок восстановления доступа](../password-change.md#сброс-владельцем-сети) |
| Мой профиль | `/api/profile/*` → [app/web/profile.py](../../app/web/profile.py): смена пароля через повторный вход того же пользователя и Supabase `PUT /user`; Telegram → [telegram_link.py](../../app/documents/telegram_link.py). Доступ всем активным аккаунтам через `portal_access`, без требования аналитических разделов. Origin и лимиты проверяются для записи; идентификатор только из сессии |
| Выбор ресторанов | `access` в [app/portal.py](../../app/portal.py) → `Repository.scope` → `chaika.web_users`, `web_department_access`, `corporate_nodes`, `stores`, `rms_bindings`; `Scope.ids` ограничивает доступные подразделения |
| Разделы | [app/web/permissions.py](../../app/web/permissions.py) задаёт `sections_for`/`require_section`/`section_for_path`; права проверяются на API, включая режим «только документы» |
| Смена сейчас | `GET /api/shift-now` использует текущую сессию primary и право `sales` на разрешённые подразделения целиком. `/api/me.shift_now_enabled` управляет видимостью в меню. [Маршрут](../../app/web/shift_now.py) · [Контракт](../shift-now.md) |
| Telegram Mini App «Смена сейчас» | `POST /api/shift-now/telegram/{session,snapshot}` проверяет подписанный вход Telegram и действующие права Dashboard. Ответ содержит агрегаты разрешённых заведений. [Маршруты](../../app/web/telegram_shift.py) · [Контракт](../shift-now.md#telegram-mini-app) |
| Управление dashboard | `/api/management/*` → [app/web/administration.py](../../app/web/administration.py); `require_admin` и аудит прав портала; это не назначение складских прав документов |
| Сотрудники iiko | `/api/employees*` → [app/web/employees.py](../../app/web/employees.py) `EmployeeEditor` → [employee_write.py](../../app/integrations/iiko/employee_write.py); при спорном ответе используется сохранённый запрос и `reconcile` |
| Депозиты | `/api/deposits/*` → [app/web/deposits.py](../../app/web/deposits.py) → отдельный pay API с пользовательским Bearer; доступ к заведениям проверяет upstream. Dashboard не хранит копию депозитов |
| Помощник | `/api/assistant/messages` → [app/web/assistant_store.py](../../app/web/assistant_store.py) резервирует лимит/диалог → [app/web/assistant.py](../../app/web/assistant.py) вызывает ограниченные `Scope` инструменты и модель → сохраняет ответ/источники |
| Сводка владельца | `GET /api/assistant/briefing` → [assistant_briefing.py](../../app/web/assistant_briefing.py). Требуются основной Dashboard, доступ владельца к финансовому отчёту и раздел «Обзор». Ответ приватный, без кеширования и вызова ИИ. [Правила доступа к отчётам](../timeweb-ai.md#анализ-бизнеса). |
| ИИ-помощник основного Dashboard | `GET` и `POST /api/management/integrations/timeweb` → [assistant_integration.py](../../app/web/assistant_integration.py). Только владелец сети с правом управления. Проверка Origin и повторная проверка роли в транзакции. Настройки читаются для каждого запроса к `/api/assistant/status` и `/api/assistant/messages`. [Порядок выпуска](../timeweb-ai.md). |

`Repository.connection` открывает аналитические запросы `READ ONLY`. Запись идёт через отдельные модули: управление профилями, редактирование сотрудников, диалоги помощника, нативные документы и upstream депозитов. Права `portal_documents_grant` не выводятся из `Scope.store_ids`; их карта — [documents.md](documents.md).

Схемы: [portal_and_olap.sql](../../supabase/migrations/20260911013009_chaika_portal_and_olap.sql) создаёт профиль/назначения; [portal_administration.sql](../../supabase/migrations/20260928143000_portal_administration.sql) разрешает администрирование; [deposit_portal_role.sql](../../supabase/migrations/20260928094000_deposit_portal_role.sql) добавляет роль депозитов; [purchase_assistant.sql](../../supabase/migrations/20260914194141_purchase_assistant.sql) хранит диалоги; [employee_editing.sql](../../supabase/migrations/20260915233000_employee_editing.sql) хранит изменения сотрудников.

Тесты по границе: [test_portal.py](../../tests/test_portal.py), [test_document_only_scope.py](../../tests/test_document_only_scope.py), [test_web_auth_resilience.py](../../tests/test_web_auth_resilience.py), [test_deposits.py](../../tests/test_deposits.py), [test_employee_editing.py](../../tests/test_employee_editing.py).

## Выбранные склады

[Единый предел по складам](../warehouse-access.md): `warehouse_scope_mode` и
`web_warehouse_access` сужают прежние права; `Scope.unrestricted` не допускается
для selected. Account API сохраняет предел при отсутствии новых полей в старом
клиенте. `/api/me` возвращает warehouse_scope и warehouse_capabilities. Разделы
без проверенной складской привязки закрывает `require_warehouse_section`,
включая прямые запросы к деталям, экспорту и командам.

## Настройки операций

### Прибыли и убытки

В основном Dashboard `GET /api/me` сообщает уровень `profit_loss_access`.
Владелец получает отчёт по доступным ему заведениям. В управлении сотрудниками
право `profit-loss` открывает менеджеру свой журнал, а `profit-loss-accounting`
открывает бухгалтерии журнал всех авторов назначенных заведений. Складской доступ
ограничивает видимость целого заведения и закрывает финансовый раздел.

Журнал, исправления, отмены и история доступны под `/api/profit-loss/expenses`.
`GET /api/profit-loss/categories` отдаёт действующие статьи с постоянным кодом.
`GET /api/profit-loss/catalog` открывает владельцу и бухгалтерии списки для управления.
`POST /catalog/categories` и `POST /catalog/approvers` под этим же префиксом создают записи.
`PATCH /catalog/categories/{code}` и `PATCH /catalog/approvers/{id}` проверяют `revision`
и сохраняют название, назначения согласующего и флаг `archived`. Так же можно восстановить запись.
Статьи общие для сети. Для изменения общего согласующего нужен доступ ко всем заведениям;
при ограниченном доступе бухгалтер может изменять только согласующих, все назначения которых
входят в его доступ. Архивные записи сохраняют ссылки из журнала. Расходы и распределения
сохраняют `category_name` на момент выбора статьи. [Справочники](../../app/web/finance_catalog.py).
`GET /api/profit-loss/approvers` возвращает справочник согласующих доступных заведений.
Согласующие с `available_to_all` доступны в каждом таком заведении.
Прямой расход принимает `approver_id`. Распределение принимает `parts[].approver_id`
для каждого выбранного заведения, включая отложенный счёт. При наличии назначений
согласующий обязателен при сохранении. Сервер проверяет принадлежность к заведению
и сохраняет выбранное имя в расходе, доле и истории. Смена имени в справочнике
сохраняет историческую подпись. Это отметка автора записи о согласовании.
Владелец читает `/api/profit-loss/report` за выбранный период и заведения.
Отчёт объединяет дневные данные iiko по продажам и действующие расходы по дате расхода.
При неполной загрузке журнал сохраняет доступные расходы, а полный итог ждёт загрузки.
Сегодняшний расчёт предварительный.
Для дня без строк продаж нулевой оборот требует подтверждения, что iiko охватил
конкретное заведение. В таком периоде начисленная аренда всё равно уменьшает результат.
См. [маршруты](../../app/web/finance_routes.py), [журнал](../../app/web/finance_ledger.py)
и [проверки доступа и расчёта](../../tests/test_profit_loss_api.py).

Общие расходы: `POST /api/profit-loss/allocations/preview` рассчитывает доли;
`POST /allocations`, `GET/PATCH /allocations/{id}` и `POST /allocations/{id}/cancel`
создают, читают, исправляют и отменяют группу через
[finance_allocations.py](../../app/web/finance_allocations.py). Эти маршруты,
включая предварительный расчёт, доступны только бухгалтерии и владельцу.
Группа читается и изменяется только при доступе ко всем её заведениям;
частичная строка журнала не даёт доступа к чужим долям. Выбранное в фильтре журнала
заведение не сужает фактические права на группу: проверяется весь выданный список
доступных заведений. POST/PATCH требуют Origin,
исправление/отмена — текущую revision; повтор создания использует request_id.

Бухгалтер и владелец могут распределить действующий прямой расход любого автора через
`POST /api/profit-loss/expenses/{expense_id}/allocate`. Команда принимает текущую
ревизию исходного расхода, UUID запроса и поля распределения. Исходная запись
остаётся в журнале со статусом `converted` и событием `convert` в истории.
В одной транзакции её сумма исключается из прямых расходов и учитывается
в долях заведений либо в отложенном счёте сети. Автор исходной записи сохраняется,
а история фиксирует сотрудника, который выполнил операцию. Доступ к полной группе
учитывает исходное заведение и всех участников. Распределение расхода закрытого
заведения сохраняет его реквизиты и допускает только действующие заведения назначения.

[finance_allocation_math.py](../../app/web/finance_allocation_math.py) проверяет
минимум два разных заведения. В режиме `equal` сумма распределяется поровну.
В режиме `percent` положительные `parts[].weight` задают проценты с точностью до
12 знаков после запятой и в сумме должны давать ровно 100. В режиме `amount`
положительные `parts[].amount` задают точные суммы в рублях и копейках и
должны в сумме равняться расходу. Эти суммы входят в проверку повтора запроса.
Поддерживаются также ранее сохранённые методы `weights` (десятичные веса) и
`revenue` (сохранённая выручка месяца даты расхода). При равных остатках
копейку получает меньший UUID; положительный вес, округлённый до нулевой суммы,
отклоняется. Подтверждённая нулевая выручка даёт нулевую долю без денежной записи
в журнале; если выручка всех участников нулевая, нужен другой способ. Для revenue месяц должен
закончиться, покрытие каждого дня и заведения должно быть полным, без замороженных
или внутридневных данных и расхождений выручки. Недоступные данные дают 422 с
предложением ручного распределения или повторения позднее. Бухгалтерии возвращаются
только относительные веса и расход, исходная выручка и прибыль не раскрываются.
Для расчётных методов переданные `parts[].amount` подтверждают preview и дают 409
при изменении сумм. Повтор уже сохранённого request_id не требует нового расчёта.
Расчёт при записи использует соединение текущей транзакции журнала; повторное
получение соединения из пула при удерживаемых блокировках не требуется.
`GET /api/profit-loss/allocations/{id}/history` читает историю группы с теми же
правами на все заведения.

`method=pending` сохраняет общий счёт без расчёта и дочерних расходов;
`parts` задают круг заведений, суммы и веса долей отсутствуют.
`GET /api/profit-loss/allocations/pending?start=&end=` возвращает доступные целиком
отложенные группы с пагинацией. Позднее PATCH распределяет этот же счёт, сохраняя
его дату расхода и оплаты из переданной формы. Ledger включает `pending_expenses`
один раз в отчёт всей действующей сети, не приписывая их отдельным точкам.
Владелец получает `direct_expenses`, `allocated_expenses`, `pending_expenses`,
`operating_profit_before_allocation = gross_profit - direct_expenses` и
`operating_profit = gross_profit - expenses` с учётом распределённых и применимых
отложенных расходов. При неполных продажах оба результата остаются неизвестными,
а журнал и суммы расходов доступны. Проверки API и точности:
[test_finance_allocation_api.py](../../tests/test_finance_allocation_api.py).

### Синхронизация iiko

`GET /api/me` возвращает `departments[].sync_enabled` для каждого доступного пользователю заведения. Страница «Продажи» использует признак для выбора заведений в отчёте за текущий день. Сервер проверяет действующую политику при запросе данных iiko.

Для больших списков `sync_only=true` выбирает синхронизируемые заведения в пределах прав пользователя на GET-маршрутах `/api/overview`, `/api/sales/{kind}`, `/api/purchase-prices` и `/api/purchase-prices/history`. Пустой набор даёт 423, сочетание с явным `department_id` даёт 422. При автоматическом выборе `include_archived=false` исключает архивные заведения и их склады также при чтении истории. Обзор по умолчанию исключает архив. Остальные перечисленные маршруты по умолчанию включают его.

`GET/POST /api/management/operation-settings` использует действующий admin + Origin guard; SaaS — свою analytics-схему и текущего owner/member actor. Правила revision, аудит и HTTP423 при активной синхронизации: [контракт](../operation-settings.md).
