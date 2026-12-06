"""Closed shift reads share the collector session without changing scope or budgets."""

import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_shift_sources import DAY, A, B, C, D, E, metadata, row, settings

from app.integrations.iiko import shift_closed
from app.integrations.iiko.errors import IikoError
from app.web import shift_now
from app.web.sync_policy import SyncPolicy


def forbidden(*args, **kwargs):
    raise AssertionError("Shared reads must not use direct auth or logout")


def reader(monkeypatch, response):
    calls = []

    class Reader:
        def __init__(self, config):
            assert config.iiko_shared_read_sessions

        def read(self, endpoint, *, params, document, timeout, limit):
            calls.append((endpoint, params, document, timeout, limit))
            return response(endpoint, params, document, timeout, limit)

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(shift_closed, "ShiftReports", Reader, raising=False)
    monkeypatch.setattr(shift_closed, "build_opener", forbidden)
    monkeypatch.setattr(shift_closed.hashlib, "sha1", forbidden)
    return calls


def test_shared_shift_reads_olap_without_auth_credentials_or_logout(monkeypatch):
    def response(endpoint, params, document, timeout, limit):
        if endpoint == "v2/reports/olap/columns":
            assert params == {"reportType": "SALES"}
            assert document is None and timeout == 8 and limit == 4 * 1024 * 1024
            data = metadata()
        else:
            assert endpoint == "v2/reports/olap"
            assert params is None and timeout == 20 and limit == 16 * 1024 * 1024
            assert document["filters"]["Department.Id"]["values"] == [str(A)]
            assert document["filters"]["OpenDate.Typed"]["to"] == "2026-01-03T00:00:00.000"
            data = {"data": [row(**{"DishDiscountSumInt": "12.34"})], "summary": []}
        return json.dumps(data).encode()

    calls = reader(monkeypatch, response)
    result = shift_closed.read_closed_day(DAY, settings(iiko_shared_read_sessions=True), {A: "a"})
    assert result[0]["source"] == "a"
    assert result[0]["orders"][0]["total"] == 12.34
    assert [call[0] for call in calls[:-1]] == ["v2/reports/olap/columns", "v2/reports/olap"]
    assert calls[-1] == "closed"


@pytest.mark.parametrize(
    "error",
    [
        IikoError("iiko_unavailable", "synthetic private URL and password"),
        RuntimeError("synthetic private URL and password"),
    ],
)
def test_shared_shift_failure_is_safe_and_never_falls_back(monkeypatch, error):
    def response(*args):
        raise error

    calls = reader(monkeypatch, response)
    with pytest.raises(shift_closed.ClosedOrdersError) as failure:
        shift_closed.read_closed_day(DAY, settings(iiko_shared_read_sessions=True), {A: "a"})
    assert "private" not in str(failure.value)
    assert calls[-1] == "closed"


def test_shared_shift_supplemental_failure_keeps_verified_orders(monkeypatch):
    def response(endpoint, params, document, timeout, limit):
        if endpoint.endswith("columns"):
            data = metadata() | {"DiscountSum": {"aggregationAllowed": True}}
        elif document["aggregateFields"] == ["DiscountSum"]:
            raise IikoError("iiko_session_unknown", "unknown")
        else:
            data = {"data": [row(**{"DishDiscountSumInt": "12.34"})], "summary": []}
        return json.dumps(data).encode()

    calls = reader(monkeypatch, response)
    result = shift_closed.read_closed_day(DAY, settings(iiko_shared_read_sessions=True), {A: "a"})
    assert result[0]["orders"][0]["total"] == 12.34
    assert result[0]["discountTotal"] is None
    assert calls[-1] == "closed"


def test_shared_shift_cash_checks_keep_global_and_per_request_budgets(monkeypatch):
    clock = [0.0]
    cash_calls = []

    def response(endpoint, params, document, timeout, limit):
        if endpoint == "v2/cashshifts/list":
            cash_calls.append((params["departmentId"], timeout))
            assert limit == 512 * 1024
            clock[0] += timeout
            raise IikoError("iiko_timeout", "timeout")
        data = metadata() if endpoint.endswith("columns") else {"data": [], "summary": []}
        return json.dumps(data).encode()

    reader(monkeypatch, response)
    monkeypatch.setattr(shift_closed, "monotonic", lambda: clock[0])
    sources = {A: "a", B: "b", C: "c", D: "d"}
    registers = {dept: (dept, frozenset({(dept, 1)})) for dept in sources}
    result = shift_closed.read_closed_day(
        DAY, settings(iiko_shared_read_sessions=True), sources, cash_registers=registers
    )
    assert len(result) == 4
    assert cash_calls == [(str(A), 2), (str(B), 2), (str(C), 1)]
    assert all("cashShiftClosed" not in snapshot for snapshot in result)


def test_shared_shift_fetch_keeps_policy_source_and_register_guards(monkeypatch):
    calls = []

    def execute(query, params):
        assert "mapping_state='matched'" in query and params[0] == [A]
        calls.append("registers")
        return SimpleNamespace(fetchall=lambda: [(A, C, D, 1), (A, C, E, 2)])

    db = SimpleNamespace(execute=execute)
    monkeypatch.setattr(shift_now.psycopg, "connect", lambda *a, **k: nullcontext(db))
    monkeypatch.setattr(shift_now, "reference_lock", forbidden)
    monkeypatch.setattr(shift_now, "shared_report_lock", lambda _: nullcontext())
    monkeypatch.setattr(shift_now, "verify_primary", lambda *a: calls.append("verify"))
    monkeypatch.setattr(
        shift_now, "read_policy", lambda _: SyncPolicy(departments=frozenset({str(A)}))
    )
    monkeypatch.setattr(shift_now.httpx, "post", forbidden)

    def read(day, config, departments, *, cash_registers):
        assert day == DAY and departments == {A: "Italiaof2"}
        assert cash_registers == {A: (C, frozenset({(D, 1), (E, 2)}))}
        calls.append("read")
        return [{"source": "Italiaof2", "orders": []}]

    monkeypatch.setattr(shift_now, "read_closed_day", read)
    config = settings(iiko_shared_read_sessions=True)
    assert shift_now.fetch_closed(config, DAY, ("Italiaof2",), cash_shift_sources=("Italiaof2",))
    assert calls == ["verify", "registers", "read"]
    calls.clear()
    with pytest.raises(HTTPException):
        shift_now.fetch_closed(config, DAY, ("POS5",))
    assert calls == ["verify"]
