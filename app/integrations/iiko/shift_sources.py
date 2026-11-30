"""Read normalized «Смена сейчас» snapshots from configured iikoFront tills."""

import json
import math
import time
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)
from uuid import UUID

SOURCES = ("Italiaof2", "POS5", "POS-W10", "POS-TERIYAKI", "POS-PANORAMA")
# Setting, request header, and whether missing credentials hide the configured source.
# POS5 retains its existing visible error when its secret is absent.
TUNNEL_AUTH = {
    "POS5": ("pos5_tunnel_secret", "X-Chaika-Pos5-Key", False),
    "POS-W10": ("pos_w10_tunnel_secret", "X-Chaika-Pos-W10-Key", True),
    "POS-TERIYAKI": ("pos_teriyaki_tunnel_secret", "X-Chaika-Pos-Teriyaki-Key", True),
    "POS-PANORAMA": ("pos_panorama_tunnel_secret", "X-Chaika-Pos-Panorama-Key", True),
}
IIKO_MODULE_ID = 2050
PAGE_SIZE = 50
MAX_PAGES = 20
READ_WINDOW_SECONDS = 8
REQUEST_TIMEOUT_SECONDS = 3.5
LOGOUT_TIMEOUT_SECONDS = 2
MAX_PAGE_BYTES = 8 * 1024 * 1024
OPEN_STATUSES = {0: "New", 1: "Bill", "New": "New", "Bill": "Bill"}


class SourceReadError(RuntimeError):
    """A source failure safe to display in the local interface."""

    def __init__(self, source, stage, reason, *, retryable=False):
        self.source = source
        self.stage = stage
        self.retryable = retryable
        super().__init__(f"{source}, {stage} · {reason}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def source_configuration(settings):
    """Fail closed on incomplete, duplicate or unsafe primary-only outlet settings."""
    result = {}
    for source in SOURCES:
        auth = TUNNEL_AUTH.get(source)
        if auth is not None:
            secret_setting, _, hide_if_missing = auth
            if hide_if_missing and not getattr(settings, secret_setting).get_secret_value():
                continue
        prefix = f"shift_now_{source.lower().replace('-', '_')}"
        base = getattr(settings, prefix + "_url", "")
        department = getattr(settings, prefix + "_department_id", None)
        try:
            url = urlsplit(base)
            valid = (
                url.scheme == "https"
                and url.hostname
                and url.path == "/api"
                and url.username is None
                and url.password is None
                and not url.query
                and not url.fragment
                and url.port in (None, 443)
            )
        except ValueError:
            valid = False
        if not valid or not department:
            continue
        result[source] = (base, department)
    if len({item[1] for item in result.values()}) != len(result) or len(
        {item[0] for item in result.values()}
    ) != len(result):
        return {}
    return result


def read_snapshot(source: str, settings) -> dict:
    """Read a complete open-order snapshot and release the temporary license session."""
    configuration = source_configuration(settings)
    if source not in configuration:
        raise SourceReadError(source, "настройка", "неизвестная касса")

    base_headers = {"Accept": "application/json"}
    if source in TUNNEL_AUTH:
        secret_setting, header, _ = TUNNEL_AUTH[source]
        secret = getattr(settings, secret_setting).get_secret_value()
        if not secret:
            raise SourceReadError(source, "настройка", "ключ доступа не задан")
        base_headers[header] = secret

    cookies = CookieJar()
    client = build_opener(ProxyHandler({}), NoRedirect, HTTPCookieProcessor(cookies))
    deadline = time.monotonic() + READ_WINDOW_SECONDS
    login_accepted = False
    session_key = None

    def request(path, stage, method="GET", *, read_body=True, timeout=None):
        nonlocal login_accepted
        if timeout is None:
            timeout = min(REQUEST_TIMEOUT_SECONDS, deadline - time.monotonic())
        if timeout <= 0:
            raise SourceReadError(source, stage, "истекло время ожидания")

        headers = base_headers.copy()
        if session_key and not any(cookie.name.lower() == "key" for cookie in cookies):
            headers["Cookie"] = f"key={session_key}"
        req = Request(
            configuration[source][0] + path,
            headers=headers,
            method=method,
            data=b"" if method == "POST" else None,
        )
        try:
            with client.open(req, timeout=timeout) as response:
                if method == "POST":
                    login_accepted = True
                if not read_body:
                    return b""
                body = response.read(MAX_PAGE_BYTES + 1)
                if len(body) > MAX_PAGE_BYTES:
                    raise SourceReadError(source, stage, "ответ кассы слишком большой")
                return body
        except HTTPError as error:
            error.close()
            raise SourceReadError(
                source, stage, f"HTTP {error.code}", retryable=error.code in {502, 503, 504}
            ) from None
        except TimeoutError:
            raise SourceReadError(source, stage, "истекло время ожидания", retryable=True) from None
        except URLError as error:
            reason = (
                "истекло время ожидания"
                if isinstance(error.reason, TimeoutError)
                else "нет соединения с кассой"
            )
            raise SourceReadError(source, stage, reason, retryable=True) from None
        except (HTTPException, OSError, ValueError):
            raise SourceReadError(source, stage, "не удалось прочитать ответ кассы") from None

    orders = None
    try:
        login = request(f"/login/{IIKO_MODULE_ID}", "вход", method="POST")
        try:
            session_key = str(UUID(str(json.loads(login)).strip()))
        except (ValueError, TypeError):
            # Some versions set the session as a cookie rather than a JSON body.
            pass
        orders = read_orders(source, request)
        apply_halls(orders, request)
        checked_at = datetime.now(timezone(timedelta(hours=3))).isoformat(timespec="seconds")
    finally:
        if login_accepted:
            try:
                close_session(request, session_key)
            except SourceReadError:
                if orders is not None:
                    raise

    return {
        "source": source,
        "asOf": checked_at,
        "complete": True,
        "orders": orders,
        # The HTTP DTO has no dedicated discount amount for open orders.
        "discountTotal": None if orders else 0,
    }


def close_session(request, session_key):
    try:
        request("/logout", "выход", read_body=False, timeout=LOGOUT_TIMEOUT_SECONDS)
    except SourceReadError as error:
        if error.retryable:
            path = "/logout"
        elif session_key:
            path = f"/logout/{session_key}"
        else:
            raise
        request(path, "выход", read_body=False, timeout=LOGOUT_TIMEOUT_SECONDS)


def read_orders(source, request):
    orders = {}
    for offset in range(0, PAGE_SIZE * MAX_PAGES, PAGE_SIZE):
        query = urlencode(
            {
                "$filter": "(Status eq 'New' or Status eq 'Bill')",
                "$top": PAGE_SIZE,
                "$skip": offset,
            }
        )
        path = f"/orders?{query}"
        try:
            body = request(path, "чтение заказов")
        except SourceReadError as error:
            if not error.retryable:
                raise
            body = request(path, "чтение заказов")
        try:
            envelope = json.loads(body)
            rows = envelope.get("value") if isinstance(envelope, dict) else envelope
            if not isinstance(rows, list):
                raise ValueError("Expected an order list")
            before = len(orders)
            for row in rows:
                order = normalize_order(row)
                if order is not None:
                    orders[order["id"]] = order
        except (AttributeError, TypeError, ValueError):
            raise SourceReadError(
                source, "чтение заказов", "неизвестный формат ответа кассы"
            ) from None

        if len(rows) < PAGE_SIZE:
            return list(orders.values())
        if len(orders) == before:
            break

    raise SourceReadError(source, "чтение заказов", "получен неполный список заказов")


def value(row, *keys):
    return next((row[key] for key in keys if row.get(key) is not None), None)


def number(raw):
    if type(raw) is int or (type(raw) is float and math.isfinite(raw)):
        return raw
    return None


def table_number(raw):
    if isinstance(raw, list):
        raw = next(iter(raw), None)
    if isinstance(raw, dict):
        raw = value(raw, "Number", "TableNumber", "TableNum")
    if isinstance(raw, str) and raw.strip().isdecimal():
        return int(raw.strip())
    if type(raw) is int or (type(raw) is float and raw.is_integer()):
        return int(raw)
    return None


def nonempty_text(raw):
    return (raw.strip() or None) if isinstance(raw, str) else None


def apply_halls(orders, request):
    if not any(order["table"] is not None for order in orders):
        return
    try:
        payload = json.loads(request("/sections", "чтение залов"))
    except (SourceReadError, ValueError, RecursionError):
        return
    if isinstance(payload, dict):
        if payload.get("@odata.nextLink") or payload.get("odata.nextLink"):
            return
        payload = payload.get("value")
    if not isinstance(payload, list):
        return

    by_table = {}
    for section in payload:
        if not isinstance(section, dict) or not isinstance(section.get("Tables"), list):
            return
        hall = nonempty_text(section.get("Name"))
        for row in section["Tables"]:
            table = table_number(row)
            if table is not None:
                by_table.setdefault(table, set()).add(hall)

    for order in orders:
        matches = by_table.get(order["table"])
        if matches and len(matches) == 1:
            order["hall"] = next(iter(matches))


def normalize_item(row, with_modifiers=False):
    item = {
        "name": row.get("Name") or "Без названия",
        "quantity": number(row.get("Amount")),
        "unitPrice": number(row.get("Price")),
        "sum": number(row.get("Cost")),
        "deleted": bool(row.get("Deleted")),
    }
    if with_modifiers:
        item["modifiers"] = [
            normalize_item(mod) for mod in row.get("Modifiers") or [] if isinstance(mod, dict)
        ]
    return item


def normalize_order(row):
    status = OPEN_STATUSES.get(row.get("Status"))
    if status is None:
        return None

    order_number = value(row, "Number", "OrderNumber")
    identity = value(row, "Id", "OrderId") or order_number
    if identity is None:
        raise ValueError("Missing order identifier")

    for key in ("TableNum", "TableNumbers", "TableNumber", "Table"):
        table = table_number(row.get(key))
        if table is not None:
            break

    guests = row.get("Guests")
    guest_count = number(value(row, "EstimatedGuestsCount", "GuestCount", "GuestsCount"))
    if guest_count is None and isinstance(guests, list):
        guest_count = len(guests)

    return {
        "id": str(identity),
        "number": order_number,
        "table": table,
        "hall": None,
        "status": status,
        "kind": "banquet"
        if row.get("IsBanquetOrder")
        else "delivery"
        if row.get("IsDeliveryOrder")
        else "hall",
        "openedAt": value(row, "OpenTime", "OpenedAt", "OpeningTime"),
        "billAt": row.get("BillTime"),
        "guests": guest_count,
        "waiter": nonempty_text(row.get("WaiterName")),
        "total": number(row.get("ResultSum")),
        "paid": number(row.get("ProcessedPaymentsSum")),
        "items": [
            normalize_item(item, with_modifiers=True)
            for guest in guests or []
            if isinstance(guest, dict)
            for item in guest.get("Items") or []
            if isinstance(item, dict)
        ],
    }
