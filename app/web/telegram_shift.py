"""Separate Telegram credentials can read only the current authorized shift aggregates."""

import hashlib
import math
import time
from collections import deque
from datetime import UTC, datetime
from threading import Lock
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.documents import telegram_mini_auth as credentials
from app.documents.service import DocumentService
from app.documents.telegram_shift import PRIMARY_ORIGIN, available
from app.web.password_policy import require_personal_password
from app.web.permissions import require_section
from app.web.shift_now import INTERVAL, MAX_AGE, MOSCOW, closed_accounting_day
from app.web.warehouse_analytics import require_department_report


class WindowLimiter:
    """Bound both attempts per actor and the number of remembered actors."""

    def __init__(self, maximum, *, window=300, capacity=1024, clock=time.monotonic):
        self.maximum, self.window, self.capacity, self.clock = maximum, window, capacity, clock
        self.entries, self.lock = {}, Lock()

    def check(self, actor):
        key = hashlib.sha256(str(actor).encode()).digest()
        with self.lock:
            now = self.clock()
            for stale in [
                key for key, values in self.entries.items() if values[-1] <= now - self.window
            ]:
                del self.entries[stale]
            if key not in self.entries and len(self.entries) >= self.capacity:
                raise HTTPException(429, "Слишком много запросов. Повторите позже.")
            values = self.entries.setdefault(key, deque())
            while values and values[0] <= now - self.window:
                values.popleft()
            if len(values) >= self.maximum:
                raise HTTPException(429, "Слишком много запросов. Повторите позже.")
            values.append(now)


async def read_credential(request, field):
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json"
        or request.headers.get("content-encoding", "identity") != "identity"
    ):
        raise HTTPException(415, "Требуется JSON.")
    limit = 20000 if field == "initData" else 2048
    length = request.headers.get("content-length")
    if length is not None and (
        len(length) > 10 or not length.isascii() or not length.isdecimal() or int(length) > limit
    ):
        raise HTTPException(413, "Запрос слишком большой.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "Запрос слишком большой.")
        body.extend(chunk)
    try:
        payload = credentials.strict_json(body.decode("utf-8"))
        if (
            not isinstance(payload, dict)
            or set(payload) != {field}
            or not isinstance(payload[field], str)
        ):
            raise ValueError("invalid_body")
        value = payload[field]
        if not 1 <= len(value) <= (credentials.MAX_INIT_SIZE if field == "initData" else 1090):
            raise ValueError("invalid_size")
        return value
    except (ValueError, UnicodeError, RecursionError):
        raise HTTPException(422, "Проверьте формат запроса.") from None


def finite(value):
    return type(value) in (int, float) and abs(value) <= 2**53 - 1 and math.isfinite(value)


def sum_values(values):
    if not all(finite(value) for value in values):
        return None
    try:
        total = math.fsum(values)
        return total if finite(total) else None
    except (ValueError, OverflowError):
        return None


def observed(value):
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        result = datetime.fromisoformat(value)
        return result if result.tzinfo is not None else result.replace(tzinfo=MOSCOW)
    except ValueError:
        return None


def mode_snapshot(payload, source, mode, day, now):
    group = payload if mode == "open" else payload.get("closedDay") or {}
    state = group.get("sources", {}).get(source, {})
    status = state.get("state")
    if status not in {"ok", "error", "waiting", "unconfigured", "cash_shift_closed"}:
        status = "waiting"
    result = {
        "count": None,
        "total": None,
        "discount": None,
        "complete": False,
        "asOf": None,
        "state": status,
        "expired": state.get("expired") is True,
    }
    if mode == "open" and isinstance(state.get("lastKnown"), dict):
        previous = state["lastKnown"]
        stamp = observed(previous.get("asOf"))
        count, total = previous.get("count"), previous.get("total")
        if (
            stamp is not None
            and type(count) is int
            and count >= 0
            and (total is None or finite(total))
        ):
            result["lastKnown"] = {"asOf": stamp.isoformat(), "count": count, "total": total}
    if mode == "open" and status == "cash_shift_closed":
        return result, None, None
    candidates = [item for item in group.get("snapshots", []) if item.get("source") == source]
    if len(candidates) != 1:
        return result, None, None
    snapshot = candidates[0]
    stamp = observed(snapshot.get("asOf"))
    if stamp is not None:
        result["asOf"] = stamp.isoformat()
        age = (now - stamp).total_seconds()
        result["expired"] |= age < -credentials.FUTURE_SKEW or age > MAX_AGE[mode]
    if mode == "closed" and (group.get("day") != day or snapshot.get("day") != day):
        result["expired"] = True
    orders = snapshot.get("orders")
    if (
        result["expired"]
        or stamp is None
        or snapshot.get("complete") is not True
        or not isinstance(orders, list)
        or any(not isinstance(order, dict) for order in orders)
    ):
        return result, None, None
    ids = [
        order["id"].lower() for order in orders if isinstance(order.get("id"), str) and order["id"]
    ]
    if len(set(ids)) != len(ids):
        return result, None, None  # Ambiguous duplicate rows cannot inflate a total.
    result["complete"] = True
    return result, snapshot, stamp


def overview(payload, *, now=None):
    now = now or datetime.now(UTC)
    day = closed_accounting_day(now).isoformat()
    venues = []
    for venue in payload.get("venues", []):
        source = venue["source"]
        modes = {
            mode: mode_snapshot(payload, source, mode, day, now) for mode in ("open", "closed")
        }
        projected = {"source": source, "name": venue["name"]}
        for mode, (result, snapshot, stamp) in modes.items():
            if snapshot is not None:
                orders = snapshot["orders"]
                _, other, other_stamp = modes["closed" if mode == "open" else "open"]
                if other is not None and (
                    other_stamp > stamp or (other_stamp == stamp and mode == "open")
                ):
                    ids = {
                        order["id"].lower()
                        for order in other["orders"]
                        if isinstance(order.get("id"), str) and order["id"]
                    }
                    orders = [
                        order
                        for order in orders
                        if not isinstance(order.get("id"), str)
                        or not order["id"]
                        or order["id"].lower() not in ids
                    ]
                result.update(
                    count=len(orders), total=sum_values([order.get("total") for order in orders])
                )
                discount = snapshot.get("discountTotal")
                result["discount"] = (
                    discount
                    if len(orders) == len(snapshot["orders"]) and finite(discount)
                    else sum_values([order.get("discount") for order in orders])
                )
            projected[mode] = result
        venues.append(projected)
    return {"day": day, "intervalMs": INTERVAL * 1000, "venues": venues}


def authorized_shift(native, repo, shifts, telegram_id, *, access, expected=None):
    identity = credentials.binding(native, telegram_id)
    profile_id = identity["portal"]
    if access is not None and telegram_id == access.telegram_id:
        if profile_id != str(access.linked_profile_id):
            raise HTTPException(403, credentials.UNBOUND)
        profile_id = str(access.sales_profile_id)
    if expected is not None and (
        any(expected[key] != identity[key] for key in identity)
        or expected.get("scope", expected["portal"]) != profile_id
    ):
        credentials.reject()
    scope = repo.scope(UUID(profile_id))
    require_personal_password(scope.user)
    require_section(scope.user, "sales")
    require_department_report(scope)
    if profile_id != identity["portal"]:
        identity["scope"] = profile_id
    return identity, overview(shifts.get(scope))


def create_telegram_shift_router(repo, web, shifts):
    router = APIRouter(prefix="/api/shift-now/telegram")
    global_attempts = WindowLimiter(600)
    failed_attempts = WindowLimiter(30)
    user_attempts = WindowLimiter(10)
    polls = WindowLimiter(60, window=60)

    def native(request):
        request.app.state.auth.check_origin(request)
        service = request.app.state.documents
        if (
            web.origin != PRIMARY_ORIGIN
            or not web.documents_enabled
            or not isinstance(service, DocumentService)
            or not available(service.settings)
        ):
            raise HTTPException(404, "Приложение недоступно.")
        return service

    @router.post("/session")
    async def session(request: Request):
        service = native(request)
        raw = await read_credential(request, "initData")
        token = service.settings.bot_token.get_secret_value()
        try:
            telegram_id, auth_date = credentials.validate_init_data(raw, token)
        except HTTPException:
            # Users behind a shared ingress must still be able to start valid sessions.
            failed_attempts.check(request.client.host if request.client else "unknown")
            raise
        user_attempts.check(telegram_id)
        global_attempts.check("all")
        identity, shift = await run_in_threadpool(
            authorized_shift,
            service,
            repo,
            shifts,
            telegram_id,
            access=web.shift_now_telegram_access,
        )
        return JSONResponse(
            {"session": credentials.issue_session(identity, auth_date, token), "shift": shift},
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/snapshot")
    async def snapshot(request: Request):
        service = native(request)
        raw = await read_credential(request, "session")
        claims = credentials.validate_session(raw, service.settings.bot_token.get_secret_value())
        polls.check(claims["tg"])
        _, shift = await run_in_threadpool(
            authorized_shift,
            service,
            repo,
            shifts,
            claims["tg"],
            access=web.shift_now_telegram_access,
            expected=claims,
        )
        return JSONResponse(shift, headers={"Cache-Control": "no-store"})

    return router
