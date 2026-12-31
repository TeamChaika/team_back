"""Authorized shift snapshots with a durable last-known aggregate for each till."""

import logging
import math
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta, timezone
from functools import partial
from threading import Lock
from time import monotonic
from typing import Annotated

import httpx
import psycopg
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from app.integrations.iiko.shift_closed import CASH_SHIFT_LOOKBACK_DAYS, read_closed_day
from app.integrations.iiko.shift_sources import (
    SOURCES,
    SourceReadError,
    read_snapshot,
    source_configuration,
)
from app.sync_references import reference_lock, shared_report_lock
from app.web.kitchen_heatmap import verify_primary
from app.web.permissions import sections_for
from app.web.sync_policy import SyncPolicy, read_policy
from app.web.warehouse_analytics import require_department_report

LOG = logging.getLogger(__name__)
MOSCOW = timezone(timedelta(hours=3), "MSK")
INTERVAL = 15
MAX_AGE = {"open": 300, "closed": 1200}
CASH_SHIFT_STATUS_MAX_AGE = 60


def closed_accounting_day(now=None):
    return ((now or datetime.now(MOSCOW)).astimezone(MOSCOW) - timedelta(hours=8)).date()


def permitted_venues(settings, scope, policy=None):
    if (
        os.environ.get("RESTCONTROL_RUNTIME_MODE") == "tenant"
        or not settings.iiko_configured
        or scope.user.get("password_change_required")
        or "sales" not in sections_for(scope.user)
        or scope.warehouse_restricted
    ):
        return []
    departments = {str(item["id"]): item for item in scope.departments}
    allowed = {str(value) for value in scope.ids}
    return [
        {
            "source": source,
            "id": str(department),
            "name": departments[str(department)].get("name", source),
        }
        for source, (_, department) in source_configuration(settings).items()
        if str(department) in allowed
        and str(department) in departments
        and (
            policy is None
            or (str(department) not in policy.archived_departments and policy.permits([department]))
        )
    ]


def fetch_closed(settings, day, sources, *, cash_shift_sources=()):
    """Share the licensed-session lock with sync, live sales and indicators."""
    configuration = source_configuration(settings)
    departments = {configuration[source][1]: source for source in sources}
    shared = getattr(settings, "iiko_shared_read_sessions", False)
    with (
        psycopg.connect(
            settings.database_url.get_secret_value(),
            autocommit=True,
            connect_timeout=10,
            application_name="chaika-shift-now",
        ) as db,
        (shared_report_lock(db) if shared else reference_lock(db)),
    ):
        verify_primary(db, settings)
        policy = read_policy(db)
        policy.require(departments)
        if {str(value) for value in departments} & policy.archived_departments:
            raise ValueError("archived_shift_venue")
        if not shared:
            try:
                response = httpx.post(
                    "http://127.0.0.1:8010/api/v1/iiko/connections/primary/logout",
                    timeout=10,
                    trust_env=False,
                )
                response.raise_for_status()
                if response.json().get("state") != "logged_out":
                    raise ValueError("collector_logout_unconfirmed")
            except httpx.ConnectError:
                pass  # Standalone portal has no idle collector session.
        cash_registers = {}
        requested = {
            department: []
            for department, source in departments.items()
            if source in cash_shift_sources
        }
        if requested:
            try:
                oldest = datetime.now(MOSCOW).date() - timedelta(days=CASH_SHIFT_LOOKBACK_DAYS)
                rows = db.execute(
                    "SELECT DISTINCT department_id, group_id, point_of_sale_id, cash_reg_number "
                    "FROM chaika.cash_shifts WHERE source_id='primary' AND mapping_state='matched' "
                    "AND department_id=ANY(%s) AND open_date >= %s",
                    (list(requested), oldest),
                ).fetchall()
            except psycopg.Error:
                LOG.warning("shift_now_cash_register_mapping_unavailable")
            else:
                for department, group, point, number in rows:
                    requested[department].append((group, point, number))
                for department, registers in requested.items():
                    groups = {item[0] for item in registers}
                    if len(groups) == 1 and all(None not in item for item in registers):
                        cash_registers[department] = (
                            groups.pop(),
                            frozenset((point, number) for _, point, number in registers),
                        )
        if cash_registers:
            return read_closed_day(day, settings, departments, cash_registers=cash_registers)
        return read_closed_day(day, settings, departments)


def open_aggregate(snapshot):
    totals = [order.get("total") for order in snapshot["orders"]]
    total = None
    if all(type(value) in (int, float) and abs(value) <= 2**53 - 1 for value in totals):
        combined = math.fsum(totals)
        if abs(combined) <= 2**53 - 1:
            total = combined
    return {"asOf": snapshot["asOf"], "count": len(totals), "total": total}


class ShiftNow:
    def __init__(
        self,
        settings,
        *,
        policy_reader=None,
        read_open=None,
        read_closed=None,
        last_known_store=None,
        clock=monotonic,
        now=None,
    ):
        self.settings = settings
        self.policy_reader = policy_reader or SyncPolicy
        self.read_open = read_open or partial(read_snapshot, settings=settings)
        self.read_closed = read_closed or self._read_closed
        self.last_known_store = last_known_store
        self.clock = clock
        self.now = now or (lambda: datetime.now(UTC))
        self.lock = Lock()
        self.executor = None
        self.stopped = False
        self.day = None
        self.entries = {}
        self.last_known_loading = set()
        self.last_known_checked = set()
        self.open_running = set()
        self.closed_running = False

    def venues(self, scope):
        if not permitted_venues(self.settings, scope):
            return []
        try:
            policy = self.policy_reader()
        except Exception:
            # Optional capability must not break /me when operation settings are unavailable.
            LOG.warning("shift_now_policy_unavailable")
            return []
        return permitted_venues(self.settings, scope, policy)

    def get(self, scope):
        require_department_report(scope)
        venues = self.venues(scope)
        if not venues:
            raise HTTPException(403, "Нет доступных заведений для текущей смены.")
        self._hydrate_last_known(venues)
        sources = tuple(venue["source"] for venue in venues)
        with self.lock:
            if self.stopped:
                raise HTTPException(503, "Обновление смены временно недоступно.")
            if self.executor is None:
                self.executor = ThreadPoolExecutor(
                    max_workers=len(SOURCES) + 1, thread_name_prefix="shift-now"
                )
            day = closed_accounting_day(self.now())
            if self.day != day:
                self.day = day
                self.entries = {
                    key: entry for key, entry in self.entries.items() if key[0] == "open"
                }
                for entry in self.entries.values():
                    entry.pop("cashClosedAt", None)
            now = self.clock()
            for source in sources:
                entry = self._entry("open", source)
                if source not in self.open_running and now >= entry["next"]:
                    self.open_running.add(source)
                    self._attempt(entry)
                    self.executor.submit(self._refresh, "open", (source,), day)
            due = tuple(
                source for source in sources if now >= self._entry("closed", source)["next"]
            )
            if due and not self.closed_running:
                self.closed_running = True
                for source in due:
                    self._attempt(self._entry("closed", source))
                self.executor.submit(self._refresh, "closed", due, day)
            return {
                "venues": venues,
                **self._payload("open", sources, now),
                "intervalMs": INTERVAL * 1000,
                "closedDay": {"day": day.isoformat(), **self._payload("closed", sources, now)},
            }

    def _hydrate_last_known(self, venues):
        reader = getattr(self.last_known_store, "read_many", None)
        if reader is None:
            return
        with self.lock:
            if self.stopped:
                return
            pending = {
                venue["source"]: venue["id"]
                for venue in venues
                if ("open", venue["source"]) not in self.entries
                and venue["source"] not in self.last_known_loading
            }
            self.last_known_loading.update(pending)
        if not pending:
            return
        try:
            historical = reader(pending)
            if not isinstance(historical, dict):
                raise ValueError("invalid_last_known_result")
            checked = set(pending)
        except Exception:
            LOG.warning("shift_now_last_known_store_unavailable")
            historical = {}
            checked = set()
        finally:
            with self.lock:
                if not self.stopped:
                    for source in pending:
                        if source in historical:
                            entry = self._entry("open", source)
                            entry["state"].setdefault("lastKnown", historical[source])
                    self.last_known_checked.update(checked)
                self.last_known_loading.difference_update(pending)

    def _entry(self, mode, source):
        return self.entries.setdefault(
            (mode, source),
            {
                "next": 0,
                "failures": 0,
                "success": None,
                "state": {"state": "waiting", "lastSuccessAt": None},
            },
        )

    def _attempt(self, entry):
        entry["next"] = self.clock() + INTERVAL
        entry["state"]["lastAttemptAt"] = self.now().isoformat()

    @staticmethod
    def _confirmed_closed(entry, now):
        checked = entry.get("cashClosedAt")
        return (
            entry.get("sourceUnavailable", False)
            and checked is not None
            and now - checked <= CASH_SHIFT_STATUS_MAX_AGE
        )

    def _payload(self, mode, sources, now):
        snapshots, states = [], {}
        for source in sources:
            entry = self._entry(mode, source)
            state = entry["state"].copy()
            if mode == "open" and self._confirmed_closed(entry, now):
                state.update(state="cash_shift_closed", expired=False)
                state.pop("detail", None)
                entry.pop("snapshot", None)
                entry["success"] = None
                states[source] = deepcopy(state)
                continue
            expired = entry["success"] is not None and now - entry["success"] > MAX_AGE[mode]
            state["expired"] = expired
            if expired:
                state.update(state="error", detail="Снимок устарел. Ожидаем обновления источника.")
                entry.pop("snapshot", None)
            elif "snapshot" in entry:
                snapshots.append(deepcopy(entry["snapshot"]))
            states[source] = deepcopy(state)
        return {"snapshots": snapshots, "sources": states}

    def _read_closed(self, day, sources):
        with self.lock:
            checks = tuple(
                source
                for source in sources
                if self._entry("open", source)["state"]["state"] == "waiting"
                or self._entry("open", source).get("sourceUnavailable", False)
            )
        return fetch_closed(self.settings, day, sources, cash_shift_sources=checks)

    def _last_known(self, source, department, snapshot):
        aggregate = open_aggregate(snapshot) if snapshot is not None else None
        if self.last_known_store is None or department is None:
            return aggregate
        try:
            if aggregate is not None:
                self.last_known_store.save(source, department, aggregate)
            else:
                with self.lock:
                    entry = self._entry("open", source)
                    cached = entry["state"].get("lastKnown")
                    checked = source in self.last_known_checked
                    self.last_known_checked.discard(source)
                    loading = source in self.last_known_loading
                if checked or loading:
                    return cached
                return self.last_known_store.read(source, department)
        except Exception:
            LOG.warning("shift_now_last_known_store_unavailable")
        return aggregate

    def _refresh(self, mode, sources, day):
        snapshots = None
        department = None
        source_unavailable = False
        try:
            # Re-check policy when queued work begins; grants are checked by the route.
            policy = self.policy_reader()
            configured = source_configuration(self.settings)
            ids = [configured[source][1] for source in sources]
            policy.require(ids)
            if {str(value) for value in ids} & policy.archived_departments:
                raise ValueError("archived_shift_venue")
            if mode == "open":
                department = ids[0]
            snapshots = (
                [self.read_open(sources[0])] if mode == "open" else self.read_closed(day, sources)
            )
            if (
                not isinstance(snapshots, list)
                or len(snapshots) != len(sources)
                or any(not isinstance(item, dict) for item in snapshots)
                or {item.get("source") for item in snapshots} != set(sources)
                or any(
                    item.get("complete") is not True
                    or not item.get("asOf")
                    or not isinstance(item.get("orders"), list)
                    or (mode == "closed" and item.get("day") != day.isoformat())
                    or any(
                        order.get("status")
                        not in ({"New", "Bill"} if mode == "open" else {"Closed"})
                        for order in item["orders"]
                    )
                    for item in snapshots
                )
            ):
                raise ValueError("invalid_shift_snapshot")
        except Exception as error:
            # Never expose exception strings, URLs, credentials, response bodies or orders.
            snapshots = None
            source_unavailable = (
                mode == "open" and isinstance(error, SourceReadError) and error.retryable
            )
        last_known = (
            self._last_known(sources[0], department, snapshots[0] if snapshots else None)
            if mode == "open"
            else None
        )
        with self.lock:
            if mode == "open":
                self.open_running.difference_update(sources)
            else:
                self.closed_running = False
                if day != self.day or day != closed_accounting_day(self.now()):
                    return
            if self.stopped:
                return
            for source in sources:
                entry = self._entry(mode, source)
                if mode == "open":
                    entry["sourceUnavailable"] = source_unavailable
                    if last_known is not None and (snapshots or "lastKnown" not in entry["state"]):
                        entry["state"]["lastKnown"] = last_known
                    if source_unavailable:
                        # Keep the last known amount only as history while checking closure.
                        entry.pop("snapshot", None)
                        entry["success"] = None
                    else:
                        entry.pop("cashClosedAt", None)
                if snapshots is None:
                    if not self._confirmed_closed(entry, self.clock()):
                        LOG.warning("shift_now_%s_refresh_failed", mode)
                    entry["failures"] += 1
                    entry["next"] = self.clock() + min(
                        60, INTERVAL * 2 ** min(entry["failures"] - 1, 2)
                    )
                    entry["state"].update(
                        state="error", detail="Источник временно недоступен. Повторяем обновление."
                    )
                else:
                    snapshot = next(item for item in snapshots if item["source"] == source)
                    if mode == "closed" and "cashShiftClosed" in snapshot:
                        snapshot = snapshot.copy()
                        cashier_closed = snapshot.pop("cashShiftClosed")
                        open_entry = self._entry("open", source)
                        if cashier_closed is True and (
                            open_entry["state"]["state"] == "waiting"
                            or open_entry.get("sourceUnavailable", False)
                        ):
                            open_entry["cashClosedAt"] = self.clock()
                        elif cashier_closed is False:
                            open_entry.pop("cashClosedAt", None)
                    entry.update(
                        snapshot=deepcopy(snapshot),
                        success=self.clock(),
                        failures=0,
                        next=self.clock() + INTERVAL,
                    )
                    entry["state"].update(state="ok", lastSuccessAt=snapshot["asOf"])
                    entry["state"].pop("detail", None)

    def close(self):
        with self.lock:
            self.stopped = True
            executor = self.executor
        if executor:
            executor.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            self.entries.clear()


def create_shift_now_router(access, service):
    router = APIRouter(prefix="/api/shift-now")
    Access = Annotated[object, Depends(access)]

    @router.get("")
    def snapshot(scope: Access):
        return JSONResponse(service.get(scope), headers={"Cache-Control": "no-store"})

    return router
