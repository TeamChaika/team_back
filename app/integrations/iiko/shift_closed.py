"""Read closed orders for an explicit iiko accounting day from SALES OLAP."""

import hashlib
import json
import math
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import UUID

from app.integrations.iiko.shift_sources import NoRedirect, nonempty_text, table_number
from app.schemas.iiko_cash_shifts import CashShift
from app.services.shared_reports import ShiftReports

DAY_FIELD = "OpenDate.Typed"
DEPARTMENT_FIELD = "Department.Id"
ORDER_ID_FIELD = "UniqOrderId.Id"
ORDER_NUMBER_FIELD = "OrderNum"
NET_FIELD = "DishDiscountSumInt"
DISCOUNT_FIELD = "DiscountSum"
DISH_FIELD = "DishName"
ROW_FIELDS = (DAY_FIELD, DEPARTMENT_FIELD, ORDER_ID_FIELD, ORDER_NUMBER_FIELD)
DELETION_FIELDS = ("DeletedWithWriteoff", "OrderDeleted")
FIELD_TYPES_WITH_TIME = {"DATETIME", "TIMESTAMP"}
CLOSE_FIELD_NAMES = {"время закрытия", "время закрытия заказа", "closing time", "order close time"}
ORDER_DIMENSIONS = {
    "table": ("TableNum", {"номер стола", "стол", "table number"}),
    "hall": ("RestaurantSection", {"отделение", "зал", "restaurant section", "hall"}),
    "waiter": ("OrderWaiter.Name", {"официант заказа", "order waiter", "order waiter name"}),
}
MAX_REPORT_ROWS = 20_000
CASH_SHIFT_LOOKBACK_DAYS = 6
CASH_SHIFT_BUDGET_SECONDS = 5
CASH_SHIFT_REQUEST_TIMEOUT_SECONDS = 2
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~+/=-]{1,512}")
DATETIME_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}.*")


class ClosedOrdersError(RuntimeError):
    """A reporting failure safe to send to the local page."""


def read_closed_day(
    day: date,
    settings,
    departments: dict[UUID, str],
    *,
    cash_registers: dict[UUID, tuple[UUID, frozenset[tuple[UUID, int]]]] | None = None,
) -> list[dict]:
    if type(day) is not date or day == date.max:
        raise ClosedOrdersError("Укажите учётный день iiko в формате ГГГГ-ММ-ДД.")
    if not departments:
        raise ClosedOrdersError("Неизвестное заведение.")
    if not settings.iiko_configured:
        raise ClosedOrdersError("Источник закрытых заказов iikoServer не настроен.")

    base = str(settings.iiko_base_url).rstrip("/")
    try:
        url = urlsplit(base)
        supported_url = (
            url.scheme == "https"
            and url.hostname
            and url.path == "/resto/api"
            and url.username is None
            and url.password is None
            and not url.query
            and not url.fragment
        )
    except ValueError:
        supported_url = False
    if not supported_url:
        raise ClosedOrdersError("Укажите HTTPS-адрес iikoServer с окончанием /resto/api.")

    shared = getattr(settings, "iiko_shared_read_sessions", False)
    if shared:
        client = ShiftReports(settings)
        token = None
    else:
        # iikoServer expects a SHA-1 password digest as a protocol field.
        digest = hashlib.sha1(
            settings.iiko_password.get_secret_value().encode(), usedforsecurity=False
        ).hexdigest()
        client = build_opener(ProxyHandler({}), NoRedirect)
        auth = _request(
            client,
            base,
            "auth",
            "Вход в iikoServer",
            params={
                "login": settings.iiko_login,
                "pass": digest,
            },
            limit=4096,
        )
        token = auth.decode("utf-8", errors="replace").strip()
        if not TOKEN_PATTERN.fullmatch(token):
            raise ClosedOrdersError("iikoServer вернул нераспознанную сессию.")

    snapshots = None
    try:
        metadata = _read_json(
            _request(
                client,
                base,
                "v2/reports/olap/columns",
                "Поля отчёта iikoServer",
                params={"reportType": "SALES"},
                token=token,
                limit=4 * 1024 * 1024,
            )
        )
        close_field, include_dishes = _report_fields(metadata)
        query = _report_query(day, close_field, include_dishes, departments)
        report = _read_json(
            _request(
                client,
                base,
                "v2/reports/olap",
                "Отчёт iikoServer",
                token=token,
                document=query,
                timeout=20,
                limit=16 * 1024 * 1024,
            )
        )
        snapshots = _normalize_report(report, day, close_field, include_dishes, departments)
        discount_column = metadata.get(DISCOUNT_FIELD)
        if (
            any(snapshot["orders"] for snapshot in snapshots)
            and isinstance(discount_column, dict)
            and discount_column.get("aggregationAllowed") is True
        ):
            discount_query = {
                **query,
                "groupByRowFields": [DAY_FIELD, DEPARTMENT_FIELD, ORDER_ID_FIELD, close_field],
                "aggregateFields": [DISCOUNT_FIELD],
            }
            try:
                discount_report = _read_json(
                    _request(
                        client,
                        base,
                        "v2/reports/olap",
                        "Скидки iikoServer",
                        token=token,
                        document=discount_query,
                        timeout=20,
                        limit=16 * 1024 * 1024,
                    )
                )
                totals = _discount_totals(discount_report, day, close_field, snapshots, departments)
            except ClosedOrdersError:
                # Preserve the verified orders if the supplemental report is unavailable.
                pass
            else:
                for snapshot in snapshots:
                    snapshot["discountTotal"] = totals[snapshot["source"]]
        dimensions = _dimension_fields(metadata)
        if dimensions and any(snapshot["orders"] for snapshot in snapshots):
            dimension_query = {
                **query,
                "groupByRowFields": [
                    DAY_FIELD,
                    DEPARTMENT_FIELD,
                    ORDER_ID_FIELD,
                    close_field,
                    *dimensions.values(),
                ],
                "aggregateFields": [],
            }
            try:
                dimension_report = _read_json(
                    _request(
                        client,
                        base,
                        "v2/reports/olap",
                        "Столы, залы и официанты iikoServer",
                        token=token,
                        document=dimension_query,
                        timeout=20,
                        limit=16 * 1024 * 1024,
                    )
                )
                _apply_dimensions(
                    dimension_report, day, close_field, snapshots, dimensions, departments
                )
            except ClosedOrdersError:
                # The dimensions may be unavailable even when the orders are complete.
                pass
        if cash_registers:
            deadline = monotonic() + CASH_SHIFT_BUDGET_SECONDS
            by_source = {snapshot["source"]: snapshot for snapshot in snapshots}
            for department, (group, registers) in cash_registers.items():
                source = departments.get(department)
                if source is None or not registers:
                    continue
                timeout = min(CASH_SHIFT_REQUEST_TIMEOUT_SECONDS, deadline - monotonic())
                if timeout <= 0:
                    break
                try:
                    closed = _cash_shift_closed(
                        client, base, token, day, department, group, registers, timeout=timeout
                    )
                except (ClosedOrdersError, ValueError):
                    continue  # This outlet's status is independent of the report and other outlets.
                if closed is not None:
                    by_source[source]["cashShiftClosed"] = closed
    finally:
        if shared:
            client.close()
        else:
            try:
                confirmed = _request(
                    client,
                    base,
                    "logout",
                    "Выход из iikoServer",
                    token=token,
                    timeout=5,
                    limit=4096,
                )
                if confirmed.decode("utf-8", errors="replace").strip() not in {
                    token,
                    f"Connection released: {token}",
                }:
                    raise ClosedOrdersError("iikoServer не подтвердил выход из сессии.")
            except ClosedOrdersError:
                if snapshots is not None:
                    raise

    return snapshots


def _cash_shift_closed(
    client, base, token, day, department, group, registers, *, now=None, timeout=5
):
    now = now or datetime.now(timezone(timedelta(hours=3))).replace(tzinfo=None)
    today = now.date()
    oldest = today - timedelta(days=CASH_SHIFT_LOOKBACK_DAYS)
    rows = _read_json(
        _request(
            client,
            base,
            "v2/cashshifts/list",
            "Кассовая смена iikoServer",
            params={
                "openDateFrom": str(oldest),
                "openDateTo": str(today),
                "status": "ANY",
                "revisionFrom": "-1",
                "departmentId": str(department),
                "groupId": str(group),
            },
            token=token,
            timeout=timeout,
            limit=512 * 1024,
        )
    )
    if not isinstance(rows, list) or not rows:
        return None
    shifts = [CashShift.model_validate(row) for row in rows]
    clock_limit = now + timedelta(seconds=30)
    if len({shift.id for shift in shifts}) != len(shifts) or any(
        not oldest <= shift.open_date.date() <= today
        or shift.open_date > clock_limit
        or (shift.close_date is not None and not shift.open_date <= shift.close_date <= clock_limit)
        for shift in shifts
    ):
        return None
    if any(
        shift.close_date is None and (shift.point_of_sale_id, shift.cash_reg_number) in registers
        for shift in shifts
    ):
        return False
    if {(shift.point_of_sale_id, shift.cash_reg_number) for shift in shifts} != registers:
        return None
    boundary = datetime.combine(day, time(8))
    return (
        True
        if any(shift.close_date is not None and shift.close_date >= boundary for shift in shifts)
        else None
    )


def _request(
    client, base, endpoint, label, *, params=None, token=None, document=None, timeout=8, limit
):
    if isinstance(client, ShiftReports):
        try:
            return client.read(
                endpoint, params=params, document=document, timeout=timeout, limit=limit
            )
        except Exception:
            raise ClosedOrdersError(f"{label}: не удалось прочитать ответ.") from None
    suffix = f"?{urlencode(params)}" if params else ""
    accept = "*/*" if endpoint in {"auth", "logout"} else "application/json"
    headers = {"Accept": accept}
    body = None
    if token is not None:
        headers["Cookie"] = f"key={token}"
    if document is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(document).encode()

    try:
        request = Request(f"{base}/{endpoint}{suffix}", headers=headers, data=body)
        with client.open(request, timeout=timeout) as response:
            raw = response.read(limit + 1)
    except HTTPError as error:
        error.close()
        raise ClosedOrdersError(f"{label}: HTTP {error.code}.") from None
    except TimeoutError:
        raise ClosedOrdersError(f"{label}: превышено время ожидания.") from None
    except URLError as error:
        reason = (
            "превышено время ожидания"
            if isinstance(error.reason, TimeoutError)
            else "нет соединения"
        )
        raise ClosedOrdersError(f"{label}: {reason}.") from None
    except (HTTPException, OSError, ValueError):
        raise ClosedOrdersError(f"{label}: не удалось прочитать ответ.") from None

    if len(raw) > limit:
        raise ClosedOrdersError(f"{label}: ответ превышает допустимый размер.")
    return raw


def _unique_json_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def _read_json(raw):
    try:
        return json.loads(raw, parse_float=Decimal, object_pairs_hook=_unique_json_fields)
    except (ValueError, RecursionError):
        raise ClosedOrdersError("iikoServer вернул некорректный JSON отчёта.") from None


def _report_fields(metadata):
    if not isinstance(metadata, dict):
        raise ClosedOrdersError("iikoServer вернул нераспознанные поля отчёта SALES.")

    def allowed(key, flag):
        column = metadata.get(key)
        return isinstance(column, dict) and column.get(flag) is True

    if (
        not all(allowed(key, "groupingAllowed") for key in ROW_FIELDS)
        or not all(
            allowed(key, "filteringAllowed")
            for key in (DAY_FIELD, DEPARTMENT_FIELD, *DELETION_FIELDS)
        )
        or not allowed(NET_FIELD, "aggregationAllowed")
    ):
        raise ClosedOrdersError("В отчёте SALES нет обязательных полей для закрытых заказов.")

    close_fields = []
    for key, column in metadata.items():
        if not allowed(key, "groupingAllowed"):
            continue
        name = str(column.get("name", "")).strip().casefold()
        field_type = str(column.get("type", "")).upper().replace("_", "")
        if field_type in FIELD_TYPES_WITH_TIME and (
            key == "CloseTime" or name in CLOSE_FIELD_NAMES
        ):
            close_fields.append(key)

    if "CloseTime" in close_fields:
        close_field = "CloseTime"
    elif len(close_fields) == 1:
        close_field = close_fields[0]
    else:
        raise ClosedOrdersError(
            "В отчёте SALES нет однозначного поля даты и времени закрытия заказа."
        )
    return close_field, allowed(DISH_FIELD, "groupingAllowed")


def _report_query(day, close_field, include_dishes, departments):
    fields = [*ROW_FIELDS, close_field]
    if include_dishes:
        fields.append(DISH_FIELD)

    # DateRange filters the date dimension; midnight is the date label, not an accounting cutoff.
    return {
        "reportType": "SALES",
        "buildSummary": False,
        "groupByRowFields": fields,
        "groupByColFields": [],
        "aggregateFields": [NET_FIELD],
        "filters": {
            DAY_FIELD: {
                "filterType": "DateRange",
                "periodType": "CUSTOM",
                "from": f"{day.isoformat()}T00:00:00.000",
                "to": f"{(day + timedelta(days=1)).isoformat()}T00:00:00.000",
                "includeLow": True,
                "includeHigh": False,
            },
            DEPARTMENT_FIELD: {
                "filterType": "IncludeValues",
                "values": [str(key) for key in departments],
            },
            **{
                key: {"filterType": "IncludeValues", "values": ["NOT_DELETED"]}
                for key in DELETION_FIELDS
            },
        },
    }


def _dimension_fields(metadata):
    groupable = {
        key: str(column.get("name", "")).strip().casefold()
        for key, column in metadata.items()
        if isinstance(column, dict) and column.get("groupingAllowed") is True
    }
    fields = {}
    for dimension, (preferred, names) in ORDER_DIMENSIONS.items():
        if preferred in groupable:
            fields[dimension] = preferred
            continue
        alternatives = [key for key, name in groupable.items() if name in names]
        if len(alternatives) == 1:
            fields[dimension] = alternatives[0]
    return fields


def _amount(value):
    if value is None:
        return None
    if type(value) not in (int, Decimal, str):
        raise ValueError("Invalid amount")
    amount = Decimal(value)
    if not amount.is_finite():
        raise ValueError("Invalid amount")
    return amount


def _json_amount(value):
    if value is None:
        return None
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Invalid amount")
    return result


def _report_rows(report):
    if (
        not isinstance(report, dict)
        or report.get("summary") != []
        or not isinstance(report.get("data"), list)
    ):
        raise ClosedOrdersError("iikoServer вернул неполный или нераспознанный отчёт SALES.")
    if len(report["data"]) > MAX_REPORT_ROWS:
        raise ClosedOrdersError("В отчёте iikoServer больше 20 000 строк за выбранный день.")
    return report["data"]


def _closed_order_key(row, day_label, close_field, departments):
    department = UUID(row[DEPARTMENT_FIELD])
    if row[DAY_FIELD] != day_label or department not in departments:
        raise ClosedOrdersError("iikoServer вернул строки за другой учётный день или заведение.")
    closed_at = row[close_field]
    if closed_at is None or closed_at == "":
        return None
    if not isinstance(closed_at, str) or not DATETIME_PATTERN.fullmatch(closed_at):
        raise ValueError("Invalid closing timestamp")
    return (
        departments[department],
        str(UUID(row[ORDER_ID_FIELD])),
        datetime.fromisoformat(closed_at).isoformat(),
    )


def _normalize_report(report, day, close_field, include_dishes, departments):
    rows = _report_rows(report)

    grouped, seen = {}, set()
    day_label = day.isoformat()
    try:
        with localcontext() as context:
            context.prec = 70
            for row in rows:
                key = _closed_order_key(row, day_label, close_field, departments)
                if key is None:
                    continue
                source, identity, closed_at = key
                number = row[ORDER_NUMBER_FIELD]
                if type(number) is not int or number < 1:
                    raise ValueError("Invalid order number")
                dish = row[DISH_FIELD] if include_dishes else None
                if dish is not None and not isinstance(dish, str):
                    raise ValueError("Invalid dish name")
                if (identity, dish) in seen:
                    raise ValueError("Duplicate slice")
                seen.add((identity, dish))

                previous = grouped.get(identity)
                if previous is None:
                    entry = {
                        "id": identity,
                        "number": number,
                        "closedAt": closed_at,
                        "status": "Closed",
                        "openedAt": None,
                        "billAt": None,
                        "table": None,
                        "hall": None,
                        "kind": None,
                        "guests": None,
                        "waiter": None,
                        "paid": None,
                        "total": Decimal(0),
                        "items": [],
                    }
                    grouped[identity] = (source, entry)
                else:
                    previous_source, entry = previous
                    if (
                        previous_source != source
                        or entry["number"] != number
                        or entry["closedAt"] != closed_at
                    ):
                        raise ValueError("Conflicting rows for one order")

                amount = _amount(row[NET_FIELD])
                entry["total"] = (
                    entry["total"] + amount
                    if entry["total"] is not None and amount is not None
                    else None
                )
                if dish:
                    entry["items"].append(
                        {
                            "name": dish,
                            "quantity": None,
                            "unitPrice": None,
                            "sum": _json_amount(amount),
                            "deleted": False,
                            "modifiers": [],
                        }
                    )

        orders_by_source = {source: [] for source in departments.values()}
        for source, order in grouped.values():
            order["total"] = _json_amount(order["total"])
            orders_by_source[source].append(order)
    except (AttributeError, InvalidOperation, KeyError, OverflowError, TypeError, ValueError):
        raise ClosedOrdersError("iikoServer вернул некорректные строки закрытых заказов.") from None

    received = datetime.now(timezone(timedelta(hours=3))).isoformat(timespec="seconds")
    return [
        {
            "source": source,
            "day": day_label,
            "asOf": received,
            "complete": True,
            "orders": orders,
            "discountTotal": None if orders else 0,
        }
        for source, orders in orders_by_source.items()
    ]


def _discount_totals(report, day, close_field, snapshots, departments):
    """Return venue totals and attach order discounts where coverage is complete."""
    rows = _report_rows(report)
    expected = {
        snapshot["source"]: {(order["id"], order["closedAt"]) for order in snapshot["orders"]}
        for snapshot in snapshots
    }
    found = {source: {} for source in expected}
    duplicates = set()
    day_label = day.isoformat()
    try:
        for row in rows:
            key = _closed_order_key(row, day_label, close_field, departments)
            if key is None:
                continue
            source, identity, closed_at = key
            order_key = (identity, closed_at)
            if order_key in found[source]:
                duplicates.add(source)
            found[source][order_key] = _amount(row.get(DISCOUNT_FIELD))

        totals = dict.fromkeys(expected)
        verified = {}
        with localcontext() as context:
            context.prec = 70
            for source, amounts in found.items():
                if (
                    source not in duplicates
                    and amounts.keys() == expected[source]
                    and None not in amounts.values()
                ):
                    totals[source] = _json_amount(sum(amounts.values(), Decimal(0)))
                    verified[source] = {
                        key: _json_amount(amount) for key, amount in amounts.items()
                    }

        for snapshot in snapshots:
            discounts = verified.get(snapshot["source"], {})
            for order in snapshot["orders"]:
                key = (order["id"], order["closedAt"])
                if key in discounts:
                    order["discount"] = discounts[key]
                else:
                    order.pop("discount", None)
        return totals
    except (AttributeError, InvalidOperation, KeyError, OverflowError, TypeError, ValueError):
        raise ClosedOrdersError(
            "iikoServer вернул некорректные суммы скидок закрытых заказов."
        ) from None


def _apply_dimensions(report, day, close_field, snapshots, dimensions, departments):
    """Attach an unambiguous order dimension from a matching report for the same day."""
    found = {snapshot["source"]: {} for snapshot in snapshots}
    day_label = day.isoformat()
    try:
        for row in _report_rows(report):
            key = _closed_order_key(row, day_label, close_field, departments)
            if key is None:
                continue
            source, identity, closed_at = key
            values = found[source].setdefault(
                (identity, closed_at), {name: set() for name in dimensions}
            )
            for name, field in dimensions.items():
                normalize = table_number if name == "table" else nonempty_text
                values[name].add(normalize(row[field]))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ClosedOrdersError(
            "iikoServer вернул некорректные данные столов, залов и официантов."
        ) from None

    for snapshot in snapshots:
        values = found[snapshot["source"]]
        orders = {(order["id"], order["closedAt"]): order for order in snapshot["orders"]}
        if values.keys() == orders.keys():
            for key, order in orders.items():
                for name, candidates in values[key].items():
                    order[name] = next(iter(candidates)) if len(candidates) == 1 else None
