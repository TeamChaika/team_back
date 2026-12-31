"""Synthetic shift snapshots: access boundary, concurrency, freshness and day rollover."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from threading import Event, Lock
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_portal import USER, FakeRepository, login, provider

from app.core.config import Settings
from app.integrations.iiko.shift_sources import SourceReadError
from app.portal import create_portal
from app.web import shift_now
from app.web.repository import Scope
from app.web.settings import WebSettings
from app.web.shift_now import ShiftNow, closed_accounting_day
from app.web.sync_policy import SyncPolicy

A, B, OTHER = UUID(int=101), UUID(int=102), UUID(int=103)
C, D, E = UUID(int=104), UUID(int=105), UUID(int=106)
DAY = date(2026, 1, 2)


@pytest.fixture
def settings():
    return Settings(
        _env_file=None,
        iiko_base_url="https://iiko.example.invalid/resto/api",
        iiko_login="synthetic",
        iiko_password="synthetic",
        shift_now_italiaof2_url="https://till-a.example.invalid/api",
        shift_now_italiaof2_department_id=A,
        shift_now_pos5_url="https://till-b.example.invalid/api",
        shift_now_pos5_department_id=B,
    )


class Repository(FakeRepository):
    grants = (A, B)
    sections = ("sales",)
    restricted = False
    policy = SyncPolicy()

    def sync_policy(self):
        return self.policy

    def scope(self, user_id, selected=None):
        assert user_id == USER
        ids = selected if isinstance(selected, tuple) else (selected,) if selected else ()
        if not set(ids).issubset(self.grants):
            raise HTTPException(403, "Нет доступа")
        return Scope(
            {
                "id": USER,
                "role": "manager",
                "display_name": "Тест",
                "sections": self.sections,
                "password_change_required": self.password_change_required,
                "warehouse_scope_mode": "selected" if self.restricted else "all",
            },
            tuple({"id": item, "name": "Тест " + str(item.int)} for item in self.grants),
            selected,
            (UUID(int=999),),
            (),
        )


def snapshot(source, day=None):
    result = {
        "source": source,
        "asOf": "2026-01-02T12:00:00+03:00",
        "complete": True,
        "discountTotal": 0,
        "orders": [
            {
                "id": str(UUID(int=1)),
                "status": "Closed" if day else "New",
                "number": 1,
                "total": 10,
                "items": [],
            }
        ],
    }
    if day:
        result["day"] = day.isoformat()
    return result


def portal(settings, repo, service):
    return TestClient(
        create_portal(
            settings,
            WebSettings(_env_file=None, anon_key="test"),
            repository=repo,
            auth_transport=httpx.MockTransport(provider),
            shift_now_service=service,
        ),
        base_url="http://127.0.0.1:8013",
    )


def wait_for_workers(service):
    deadline = monotonic() + 2
    while monotonic() < deadline:
        with service.lock:
            if not service.open_running and not service.closed_running:
                return
        sleep(0.001)
    pytest.fail("Snapshot workers did not finish")


def service_for(settings, repo, **kwargs):
    return ShiftNow(
        settings,
        policy_reader=repo.sync_policy,
        read_open=kwargs.pop("read_open", snapshot),
        read_closed=kwargs.pop(
            "read_closed", lambda day, sources: [snapshot(s, day) for s in sources]
        ),
        now=kwargs.pop("now", lambda: datetime(2026, 1, 2, 9, tzinfo=UTC)),
        **kwargs,
    )


def test_authorization_before_all_polling_and_capability(settings, monkeypatch):
    repo = Repository()
    calls = []
    service = service_for(
        settings,
        repo,
        read_open=lambda source: calls.append(source),
        read_closed=lambda *_: calls.append("closed"),
    )
    with portal(settings, repo, service) as client:
        assert client.get("/api/shift-now").status_code == 401
        login(client)
        assert client.get("/api/me").json()["shift_now_enabled"] is True
        assert client.get("/api/shift-now", params={"department_id": str(OTHER)}).status_code == 403
        repo.sections = ("overview",)
        assert client.get("/api/me").json()["shift_now_enabled"] is False
        assert client.get("/api/shift-now").status_code == 403
        repo.sections = ("sales",)
        repo.restricted = True
        assert client.get("/api/me").json()["shift_now_enabled"] is False
        assert client.get("/api/shift-now").status_code == 403
        repo.restricted = False
        monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
        assert client.get("/api/me").json()["shift_now_enabled"] is False
        assert client.get("/api/shift-now").status_code == 403
        monkeypatch.delenv("RESTCONTROL_RUNTIME_MODE")
        repo.password_change_required = True
        assert client.get("/api/me").json()["shift_now_enabled"] is False
        assert client.get("/api/shift-now").status_code == 403
    assert not calls
    assert service.executor is None


def test_scope_filters_every_payload_branch_and_never_polls_hidden_venue(settings):
    repo = Repository()
    calls = []
    service = service_for(
        settings,
        repo,
        read_open=lambda source: (calls.append(source), snapshot(source))[1],
        read_closed=lambda day, sources: (
            calls.append(sources),
            [snapshot(s, day) for s in sources],
        )[1],
    )
    with portal(settings, repo, service) as client:
        login(client)
        params = {"department_id": str(A)}
        assert client.get("/api/shift-now", params=params).status_code == 200
        wait_for_workers(service)
        response = client.get("/api/shift-now", params=params)
        assert response.headers["cache-control"] == "no-store"
        payload = response.json()
        assert payload["venues"] == [{"id": str(A), "name": "Тест 101", "source": "Italiaof2"}]
        for group in (payload, payload["closedDay"]):
            assert set(group["sources"]) == {"Italiaof2"}
            assert [s["source"] for s in group["snapshots"]] == ["Italiaof2"]
        assert payload["intervalMs"] == 15000
        assert calls == ["Italiaof2", ("Italiaof2",)] or calls == [("Italiaof2",), "Italiaof2"]
        repo.grants = (B,)
        assert client.get("/api/shift-now", params=params).status_code == 403
        # The cache for A remains internal; a B-only account receives no A metadata or orders.
        response = client.get("/api/shift-now").json()
        assert "Italiaof2" not in str(response)


@pytest.mark.parametrize(
    "policy",
    [
        SyncPolicy(departments=frozenset()),
        SyncPolicy(archived_departments=frozenset({str(A), str(B)})),
    ],
)
def test_disabled_or_archived_sources_cannot_poll(settings, policy):
    repo = Repository()
    repo.policy = policy
    service = service_for(settings, repo)
    assert not service.venues(repo.scope(USER))
    with pytest.raises(HTTPException) as error:
        service.get(repo.scope(USER))
    assert error.value.status_code == 403
    assert service.executor is None


def test_unconfigured_source_does_not_expose_capability(settings):
    settings = settings.model_copy(update={"shift_now_italiaof2_url": "", "shift_now_pos5_url": ""})
    service = service_for(settings, Repository())
    assert not service.venues(Repository().scope(USER))


def test_unavailable_capability_short_circuits_policy_and_policy_outage_is_safe(settings):
    repo = Repository()
    calls = []

    def unavailable_policy():
        calls.append(True)
        raise RuntimeError("private database detail")

    service = service_for(settings, repo)
    service.policy_reader = unavailable_policy
    repo.sections = ("overview",)
    assert service.venues(repo.scope(USER)) == []
    assert calls == []
    repo.sections = ("sales",)
    assert service.venues(repo.scope(USER)) == []
    assert calls == [True]


def test_shared_single_flight_and_response_cannot_mutate_cache(settings):
    repo = Repository()
    release, started = Event(), Event()
    calls = []

    def read_open(source):
        calls.append(source)
        started.set()
        assert release.wait(2)
        return snapshot(source)

    service = service_for(settings, repo, read_open=read_open)
    scope = repo.scope(USER, A)
    try:
        service.get(scope)
        assert started.wait(2)
        with ThreadPoolExecutor(max_workers=8) as clients:
            list(clients.map(lambda _: service.get(scope), range(20)))
        assert calls == ["Italiaof2"]
        release.set()
        wait_for_workers(service)
        result = service.get(scope)
        result["snapshots"][0]["orders"].clear()
        assert len(service.get(scope)["snapshots"][0]["orders"]) == 1
    finally:
        release.set()
        service.close()


def test_cold_get_reads_authorized_last_known_once_before_refresh(settings):
    repo = Repository()
    release = Event()
    calls = []
    reads = []
    clock = [100.0]
    historical = {"asOf": "2026-01-01T10:00:00+03:00", "count": 3, "total": 99.0}

    def read_many(departments):
        calls.append(departments.copy())
        return {"Italiaof2": historical, "POS5": historical}

    def read_open(source):
        assert release.wait(2)
        raise SourceReadError(source, "чтение заказов", "нет соединения", retryable=True)

    store = SimpleNamespace(
        read_many=read_many,
        read=lambda *args: (reads.append(args), historical)[1],
        save=lambda *_: None,
    )
    service = service_for(
        settings, repo, read_open=read_open, last_known_store=store, clock=lambda: clock[0]
    )
    scope = repo.scope(USER, A)
    try:
        first = service.get(scope)
        state = first["sources"]["Italiaof2"]
        assert state["state"] == "waiting" and state["lastKnown"] == historical
        assert first["snapshots"] == []
        assert first["closedDay"]["sources"]["Italiaof2"].get("lastKnown") is None
        assert set(first["sources"]) == {"Italiaof2"}
        assert calls == [{"Italiaof2": str(A)}]
        service.get(scope)
        assert len(calls) == 1
        release.set()
        wait_for_workers(service)
        failed = service.get(scope)["sources"]["Italiaof2"]
        assert failed["state"] == "error" and failed["lastKnown"] == historical
        assert reads == []
        clock[0] += 16
        service.get(scope)
        wait_for_workers(service)
        assert reads == [("Italiaof2", A)]
    finally:
        release.set()
        service.close()


def test_cold_last_known_store_failure_does_not_stop_refresh(settings, caplog):
    repo = Repository()
    calls = []

    def unavailable(departments):
        calls.append(departments.copy())
        raise RuntimeError("private database details")

    service = service_for(
        settings,
        repo,
        last_known_store=SimpleNamespace(read_many=unavailable, save=lambda *_: None),
    )
    scope = repo.scope(USER, A)
    try:
        assert service.get(scope)["sources"]["Italiaof2"]["state"] == "waiting"
        wait_for_workers(service)
        assert service.get(scope)["sources"]["Italiaof2"]["state"] == "ok"
        assert len(calls) == 1
        assert "private database details" not in caplog.text
    finally:
        service.close()


def test_outage_backoff_expiry_sanitization_and_recovery(settings, caplog):
    repo = Repository()
    clock = [100.0]
    failure = [False]
    calls = []

    def read_open(source):
        calls.append(source)
        if failure[0]:
            raise RuntimeError("private-url?key=private-secret synthetic-order-body")
        return snapshot(source)

    def read_closed(day, sources):
        if failure[0]:
            raise RuntimeError("private-secret")
        return [snapshot(source, day) for source in sources]

    service = service_for(
        settings, repo, clock=lambda: clock[0], read_open=read_open, read_closed=read_closed
    )
    scope = repo.scope(USER, A)
    try:
        service.get(scope)
        wait_for_workers(service)
        failure[0] = True
        clock[0] += 16
        service.get(scope)
        wait_for_workers(service)
        payload = service.get(scope)
        assert payload["snapshots"]
        assert payload["sources"]["Italiaof2"]["state"] == "error"
        assert len(calls) == 2
        assert "private" not in str(payload) + caplog.text
        clock[0] += 301
        payload = service.get(scope)
        assert payload["snapshots"] == []
        assert payload["sources"]["Italiaof2"]["expired"] is True
        assert payload["sources"]["Italiaof2"]["lastKnown"] == {
            "asOf": "2026-01-02T12:00:00+03:00",
            "count": 1,
            "total": 10,
        }
        assert payload["closedDay"]["snapshots"]
        wait_for_workers(service)
        clock[0] += 1201
        payload = service.get(scope)
        assert payload["closedDay"]["snapshots"] == []
        wait_for_workers(service)
        failure[0] = False
        clock[0] += 61
        service.get(scope)
        wait_for_workers(service)
        payload = service.get(scope)
        assert payload["snapshots"] and payload["closedDay"]["snapshots"]
        assert payload["sources"]["Italiaof2"]["state"] == "ok"
        assert payload["sources"]["Italiaof2"]["expired"] is False
    finally:
        service.close()


@pytest.mark.parametrize("source, department", [("Italiaof2", A), ("POS-TERIYAKI", D)])
def test_confirmed_cash_shift_closed_survives_without_live_orders_and_recovers(
    settings, source, department
):
    repo = Repository()
    repo.grants = (department,)
    scope = repo.scope(USER, department)
    settings = settings.model_copy(
        update={
            "shift_now_pos_teriyaki_url": "https://till-d.example.invalid/api",
            "shift_now_pos_teriyaki_department_id": D,
            "pos_teriyaki_tunnel_secret": settings.iiko_password,
        }
    )
    clock = [100.0]
    open_state = ["available"]
    cache = {}
    store = SimpleNamespace(
        read=lambda source, department: cache.get((source, department)),
        save=lambda source, department, value: cache.__setitem__((source, department), value),
    )

    def read_open(source):
        if open_state[0] != "available":
            raise SourceReadError(source, "login", "HTTP 503", retryable=True)
        return snapshot(source)

    def read_closed(day, sources):
        return [
            {**snapshot(source, day), "cashShiftClosed": open_state[0] == "closed"}
            for source in sources
        ]

    def new_service():
        return service_for(
            settings,
            repo,
            clock=lambda: clock[0],
            read_open=read_open,
            read_closed=read_closed,
            last_known_store=store,
        )

    first = new_service()
    try:
        first.get(scope)
        wait_for_workers(first)
        assert first.get(scope)["snapshots"]
        open_state[0] = "unavailable"
        clock[0] += 16
        first.get(scope)
        wait_for_workers(first)
        outage = first.get(scope)
        assert outage["snapshots"] == []
        assert outage["sources"][source]["state"] == "error"
        assert outage["sources"][source]["lastKnown"]["total"] == 10
    finally:
        first.close()

    open_state[0] = "closed"
    service = new_service()
    try:
        service.get(scope)
        wait_for_workers(service)
        report = service.get(scope)
        status = report["sources"][source]
        assert status["state"] == "cash_shift_closed" and "detail" not in status
        assert status["lastKnown"] == {"asOf": "2026-01-02T12:00:00+03:00", "count": 1, "total": 10}
        assert report["snapshots"] == []
        assert "lastKnown" not in report["closedDay"]["sources"][source]
        assert "cashShiftClosed" not in report["closedDay"]["snapshots"][0]

        open_state[0] = "unavailable"
        clock[0] += 61
        service.get(scope)
        wait_for_workers(service)
        status = service.get(scope)["sources"][source]
        assert status["state"] == "error" and status["lastKnown"]["total"] == 10

        open_state[0] = "available"
        clock[0] += 61
        service.get(scope)
        wait_for_workers(service)
        report = service.get(scope)
        assert report["sources"][source]["state"] == "ok"
        assert report["snapshots"][0]["orders"]
    finally:
        service.close()


def test_eight_am_rollover_drops_in_flight_old_day(settings):
    repo = Repository()
    now = [datetime(2026, 1, 3, 4, 59, 59, tzinfo=UTC)]
    entered, release = Event(), Event()

    def closed(day, sources):
        entered.set()
        assert release.wait(2)
        return [snapshot(source, day) for source in sources]

    service = service_for(settings, repo, now=lambda: now[0], read_closed=closed)
    scope = repo.scope(USER, A)
    try:
        payload = service.get(scope)
        assert payload["closedDay"]["day"] == "2026-01-02"
        assert entered.wait(2)
        now[0] += timedelta(seconds=1)
        payload = service.get(scope)
        assert payload["closedDay"]["day"] == "2026-01-03"
        assert payload["closedDay"]["snapshots"] == []
        release.set()
        wait_for_workers(service)
        payload = service.get(scope)
        assert payload["closedDay"]["snapshots"] == []
        wait_for_workers(service)
        assert service.get(scope)["closedDay"]["snapshots"][0]["day"] == "2026-01-03"
    finally:
        release.set()
        service.close()


def test_calendar_date_rollover_is_moscow_eight_am():
    assert closed_accounting_day(datetime(2026, 1, 3, 4, 59, 59, tzinfo=UTC)) == DAY
    assert closed_accounting_day(datetime(2026, 1, 3, 5, tzinfo=UTC)) == DAY + timedelta(days=1)


@pytest.mark.parametrize(
    "source,prefix",
    [
        ("POS-W10", "pos_w10"),
        ("POS-TERIYAKI", "pos_teriyaki"),
        ("POS-PANORAMA", "pos_panorama"),
    ],
)
def test_protected_source_keeps_department_sales_and_archive_guards(settings, source, prefix):
    config = settings.model_copy(
        update={
            f"shift_now_{prefix}_url": "https://till-c.example.invalid/api",
            f"shift_now_{prefix}_department_id": C,
            f"{prefix}_tunnel_secret": settings.iiko_password,
        }
    )
    repo = Repository()
    service = service_for(config, repo)
    assert source not in {venue["source"] for venue in service.venues(repo.scope(USER))}
    repo.grants = (A, B, C)
    assert service.venues(repo.scope(USER, C)) == [
        {"source": source, "id": str(C), "name": "Тест 104"},
    ]
    repo.policy = SyncPolicy(archived_departments=frozenset({str(C)}))
    assert service.venues(repo.scope(USER, C)) == []
    repo.policy = SyncPolicy(departments=frozenset({str(A), str(B)}))
    assert service.venues(repo.scope(USER, C)) == []
    repo.policy = SyncPolicy()
    repo.sections = ("overview",)
    assert service.venues(repo.scope(USER, C)) == []
    repo.sections = ("sales",)
    repo.restricted = True
    assert service.venues(repo.scope(USER, C)) == []
    assert service.executor is None


@pytest.mark.parametrize("with_panorama", [False, True])
def test_open_reads_and_one_olap_read_start_once_without_starvation(settings, with_panorama):
    config = settings.model_copy(
        update={
            "shift_now_pos_w10_url": "https://till-c.example.invalid/api",
            "shift_now_pos_w10_department_id": C,
            "pos_w10_tunnel_secret": settings.iiko_password,
            "shift_now_pos_teriyaki_url": "https://till-d.example.invalid/api",
            "shift_now_pos_teriyaki_department_id": D,
            "pos_teriyaki_tunnel_secret": settings.iiko_password,
        }
    )
    repo = Repository()
    repo.grants = (A, B, C, D)
    expected_sources = {"Italiaof2", "POS5", "POS-W10", "POS-TERIYAKI"}
    selected_department, selected_source = D, "POS-TERIYAKI"
    if with_panorama:
        config = config.model_copy(
            update={
                "shift_now_pos_panorama_url": "https://till-e.example.invalid/api",
                "shift_now_pos_panorama_department_id": E,
                "pos_panorama_tunnel_secret": settings.iiko_password,
            }
        )
        repo.grants += (E,)
        expected_sources.add("POS-PANORAMA")
        selected_department, selected_source = E, "POS-PANORAMA"
    expected_jobs = len(expected_sources) + 1
    started, release = Event(), Event()
    calls, guard = [], Lock()

    def record(value):
        with guard:
            calls.append(value)
            if len(calls) == expected_jobs:
                started.set()
        assert release.wait(3)

    def read_open(source):
        record(source)
        return snapshot(source)

    def read_closed(day, sources):
        record(sources)
        return [snapshot(source, day) for source in sources]

    service = service_for(config, repo, read_open=read_open, read_closed=read_closed)
    try:
        service.get(repo.scope(USER))
        assert started.wait(2)
        for _ in range(5):
            service.get(repo.scope(USER))
        assert len(calls) == expected_jobs
        assert set(value for value in calls if isinstance(value, str)) == expected_sources
        release.set()
        wait_for_workers(service)
        payload = service.get(repo.scope(USER, selected_department))
        for group in (payload, payload["closedDay"]):
            assert set(group["sources"]) == {selected_source}
            assert [item["source"] for item in group["snapshots"]] == [selected_source]
    finally:
        release.set()
        service.close()


def test_closed_fetch_uses_shared_lock_policy_source_check_and_idle_logout(settings, monkeypatch):
    calls = []
    connection = object()

    @contextmanager
    def connect(*args, **kwargs):
        calls.append("connect")
        yield connection
        calls.append("disconnect")

    @contextmanager
    def lock(db):
        assert db is connection
        calls.append("lock")
        yield
        calls.append("unlock")

    def idle_logout(url, **kwargs):
        assert url == "http://127.0.0.1:8010/api/v1/iiko/connections/primary/logout"
        calls.append("idle_logout")
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"state": "logged_out"})

    def read(day, config, departments):
        assert config is settings
        assert day == DAY
        assert departments == {A: "Italiaof2"}
        calls.append("read")
        return [snapshot("Italiaof2", day)]

    monkeypatch.setattr(shift_now.psycopg, "connect", connect)
    monkeypatch.setattr(shift_now, "reference_lock", lock)
    monkeypatch.setattr(shift_now, "verify_primary", lambda *_: calls.append("verify_primary"))
    monkeypatch.setattr(
        shift_now, "read_policy", lambda _: SyncPolicy(departments=frozenset({str(A)}))
    )
    monkeypatch.setattr(shift_now.httpx, "post", idle_logout)
    monkeypatch.setattr(shift_now, "read_closed_day", read)
    assert shift_now.fetch_closed(settings, DAY, ("Italiaof2",))
    assert calls == [
        "connect",
        "lock",
        "verify_primary",
        "idle_logout",
        "read",
        "unlock",
        "disconnect",
    ]
    calls.clear()
    with pytest.raises(HTTPException):
        shift_now.fetch_closed(settings, DAY, ("POS5",))
    assert "read" not in calls and "idle_logout" not in calls


def test_closed_fetch_scopes_register_checks_and_skips_ambiguous_groups(settings, monkeypatch):
    seen = []

    def execute(query, params):
        assert "department_id=ANY(%s)" in query
        assert set(params[0]) == {A, B}
        return SimpleNamespace(
            fetchall=lambda: [(A, C, D, 1), (A, C, E, 2), (B, C, D, 3), (B, E, D, 4)]
        )

    @contextmanager
    def connect(*args, **kwargs):
        yield SimpleNamespace(execute=execute)

    @contextmanager
    def lock(_db):
        yield

    def read(day, config, departments, *, cash_registers):
        assert day == DAY and config is settings
        assert departments == {A: "Italiaof2", B: "POS5"}
        seen.append(cash_registers)
        return [snapshot(source, day) for source in departments.values()]

    monkeypatch.setattr(shift_now.psycopg, "connect", connect)
    monkeypatch.setattr(shift_now, "reference_lock", lock)
    monkeypatch.setattr(shift_now, "verify_primary", lambda *_: None)
    monkeypatch.setattr(shift_now, "read_policy", lambda _: SyncPolicy())
    monkeypatch.setattr(
        shift_now.httpx,
        "post",
        lambda *_args, **_kwargs: SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {"state": "logged_out"}
        ),
    )
    monkeypatch.setattr(shift_now, "read_closed_day", read)
    assert shift_now.fetch_closed(
        settings,
        DAY,
        ("Italiaof2", "POS5"),
        cash_shift_sources=("Italiaof2", "POS5", "POS-W10"),
    )
    assert seen == [{A: (C, frozenset({(D, 1), (E, 2)}))}]


def test_cash_check_only_for_waiting_or_retryable_open_sources(settings, monkeypatch):
    seen = []

    def fetch(_settings, _day, sources, *, cash_shift_sources):
        seen.append((sources, cash_shift_sources))

    monkeypatch.setattr(shift_now, "fetch_closed", fetch)
    service = ShiftNow(settings)
    service._entry("open", "Italiaof2")["state"]["state"] = "ok"
    service._entry("open", "POS-W10").update(state={"state": "error"}, sourceUnavailable=True)
    service._entry("open", "POS-TERIYAKI")["state"]["state"] = "error"
    sources = ("Italiaof2", "POS5", "POS-W10", "POS-TERIYAKI")
    service._read_closed(DAY, sources)
    assert seen == [(sources, ("POS5", "POS-W10"))]
