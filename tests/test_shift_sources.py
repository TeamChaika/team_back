"""No real tills, URLs, identities or orders are used by these transport tests."""

import json
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest
from test_iiko_cash_shifts import shift as cashier_shift

from app.core.config import Settings
from app.integrations.iiko import shift_closed, shift_sources

DAY = date(2026, 1, 2)
A, B, C, D, E = (UUID(int=value) for value in (101, 102, 103, 104, 105))
DEPARTMENTS = {A: "Italiaof2", B: "POS5"}


@pytest.mark.parametrize(
    "condition, expected",
    [
        ("confirmed", True),
        ("open", False),
        ("empty", None),
        ("different_register", None),
        ("previous_day", None),
        ("future", None),
    ],
)
def test_cash_shift_status_reuses_verified_server_session_and_exact_register(
    monkeypatch, condition, expected
):
    row = cashier_shift(
        pointOfSale=str(D), openDate="2026-01-02T09:00:00", closeDate="2026-01-02T22:00:00"
    )
    if condition == "open":
        row["closeDate"] = None
    elif condition == "different_register":
        row["cashRegNumber"] = 2
    elif condition == "previous_day":
        row.update(openDate="2026-01-01T10:00:00", closeDate="2026-01-01T22:00:00")
    elif condition == "future":
        row["closeDate"] = "2026-01-02T23:59:00"

    def request(_client, _base, endpoint, _label, *, params, token, timeout, limit):
        assert endpoint == "v2/cashshifts/list" and token == "existing-session"
        assert params == {
            "openDateFrom": "2025-12-27",
            "openDateTo": "2026-01-02",
            "status": "ANY",
            "revisionFrom": "-1",
            "departmentId": str(A),
            "groupId": str(B),
        }
        assert timeout == 5 and 0 < limit <= 512 * 1024
        return json.dumps([] if condition == "empty" else [row]).encode()

    monkeypatch.setattr(shift_closed, "_request", request)
    assert (
        shift_closed._cash_shift_closed(
            None,
            "https://iiko.example.invalid/resto/api",
            "existing-session",
            DAY,
            A,
            B,
            frozenset({(D, 1)}),
            now=datetime(2026, 1, 2, 22, 30),
        )
        is expected
    )


@pytest.mark.parametrize(
    "scenario, expected",
    [
        ("complete", True),
        ("incomplete", None),
        ("incomplete_open", False),
        ("unknown_register", None),
        ("previous_accounting_day", None),
        ("duplicate_shift", None),
        ("invalid_times", None),
        ("outside_window", None),
    ],
)
def test_cash_shift_group_requires_coverage_and_current_accounting_day(
    monkeypatch, scenario, expected
):
    current = cashier_shift(
        201, pointOfSale=str(D), openDate="2026-01-02T07:47:00", closeDate="2026-01-03T00:10:00"
    )
    older = cashier_shift(
        202,
        pointOfSale=str(D),
        cashRegNumber=2,
        openDate="2026-01-01T10:00:00",
        closeDate="2026-01-01T22:00:00",
    )
    third = cashier_shift(
        203, pointOfSale=str(E), openDate="2025-12-28T10:00:00", closeDate="2025-12-28T22:00:00"
    )
    rows = [current, older, third]
    if scenario == "incomplete":
        rows.pop()
    elif scenario == "incomplete_open":
        current["closeDate"] = None
        rows.pop()
    elif scenario == "unknown_register":
        rows.append({**third, "id": str(UUID(int=204)), "pointOfSale": str(C)})
    elif scenario == "previous_accounting_day":
        current["closeDate"] = "2026-01-02T07:59:59"
    elif scenario == "duplicate_shift":
        rows.append(third)
    elif scenario == "invalid_times":
        third["closeDate"] = "2025-12-28T09:00:00"
    elif scenario == "outside_window":
        third.update(openDate="2025-12-27T10:00:00", closeDate="2025-12-28T22:00:00")

    def request(*args, params, timeout, **kwargs):
        assert params["openDateFrom"] == "2025-12-28"
        assert params["openDateTo"] == "2026-01-03"
        assert timeout == 1.5
        return json.dumps(rows).encode()

    monkeypatch.setattr(shift_closed, "_request", request)
    assert (
        shift_closed._cash_shift_closed(
            None,
            "https://iiko.example.invalid/resto/api",
            "existing-session",
            DAY,
            A,
            B,
            frozenset({(D, 1), (D, 2), (E, 1)}),
            now=datetime(2026, 1, 3, 0, 30),
            timeout=1.5,
        )
        is expected
    )


def settings(**overrides):
    return Settings(
        _env_file=None,
        **{
            "iiko_base_url": "https://iiko.example.invalid/resto/api",
            "iiko_login": "test",
            "iiko_password": "synthetic",
            "pos5_tunnel_secret": "synthetic-tunnel-secret",
            "shift_now_italiaof2_url": "https://till-a.example.invalid/api",
            "shift_now_italiaof2_department_id": A,
            "shift_now_pos5_url": "https://till-b.example.invalid/api",
            "shift_now_pos5_department_id": B,
            **overrides,
        },
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://till.example.invalid/api",
        "https://till.example.invalid/api/",
        "https://till.example.invalid/api?key=value",
        "https://test@till.example.invalid/api",
        "https://till.example.invalid/api#fragment",
        "https://till.example.invalid:123/api",
        "https://till.example.invalid/wrong",
        "",
    ],
)
def test_url_validation_closes_unsafe_source(url):
    config = shift_sources.source_configuration(settings(shift_now_italiaof2_url=url))
    assert set(config) == {"POS5"}


def test_duplicate_department_mapping_closes_all_sources():
    assert shift_sources.source_configuration(settings(shift_now_pos5_department_id=A)) == {}
    assert (
        shift_sources.source_configuration(
            settings(shift_now_pos5_url="https://till-a.example.invalid/api")
        )
        == {}
    )


@pytest.mark.parametrize("prefix", ["italiaof2", "pos5", "pos_w10", "pos_teriyaki", "pos_panorama"])
def test_blank_department_is_unconfigured(prefix):
    field = f"shift_now_{prefix}_department_id"
    assert getattr(settings(**{field: ""}), field) is None


def pos_w10_settings(**overrides):
    return settings(
        **{
            "shift_now_pos_w10_url": "https://till-c.example.invalid/api",
            "shift_now_pos_w10_department_id": C,
            "pos_w10_tunnel_secret": "synthetic-third-tunnel-secret",
            **overrides,
        }
    )


def teriyaki_settings(**overrides):
    return pos_w10_settings(
        **{
            "shift_now_pos_teriyaki_url": "https://till-d.example.invalid/api",
            "shift_now_pos_teriyaki_department_id": D,
            "pos_teriyaki_tunnel_secret": "synthetic-fourth-tunnel-secret",
            **overrides,
        }
    )


def panorama_settings(**overrides):
    return teriyaki_settings(
        **{
            "shift_now_pos_panorama_url": "https://till-e.example.invalid/api",
            "shift_now_pos_panorama_department_id": E,
            "pos_panorama_tunnel_secret": "synthetic-fifth-tunnel-secret",
            **overrides,
        }
    )


@pytest.mark.parametrize("secret", ["", None])
@pytest.mark.parametrize(
    "source,prefix,baseline",
    [
        ("POS-TERIYAKI", "pos_teriyaki", pos_w10_settings),
        ("POS-PANORAMA", "pos_panorama", teriyaki_settings),
    ],
)
def test_protected_source_without_own_secret_is_absent_and_cannot_poll(
    monkeypatch,
    secret,
    source,
    prefix,
    baseline,
):
    values = {f"{prefix}_tunnel_secret": secret} if secret is not None else {}
    config = baseline(
        **{
            f"shift_now_{prefix}_url": "https://till-e.example.invalid/api",
            f"shift_now_{prefix}_department_id": E,
            **values,
        }
    )
    monkeypatch.setattr(shift_sources, "build_opener", lambda *_: pytest.fail("Unprotected till"))
    assert set(shift_sources.source_configuration(config)) == set(
        shift_sources.source_configuration(baseline())
    )
    with pytest.raises(shift_sources.SourceReadError):
        shift_sources.read_snapshot(source, config)


@pytest.mark.parametrize(
    "source,prefix,factory,expected",
    [
        (
            "POS-TERIYAKI",
            "pos_teriyaki",
            teriyaki_settings,
            {"Italiaof2", "POS5", "POS-W10", "POS-TERIYAKI"},
        ),
        (
            "POS-PANORAMA",
            "pos_panorama",
            panorama_settings,
            {"Italiaof2", "POS5", "POS-W10", "POS-TERIYAKI", "POS-PANORAMA"},
        ),
    ],
)
def test_protected_source_uses_existing_url_and_collision_rules(source, prefix, factory, expected):
    assert set(shift_sources.source_configuration(factory())) == expected
    assert (
        shift_sources.source_configuration(factory(**{f"shift_now_{prefix}_department_id": C}))
        == {}
    )
    assert (
        shift_sources.source_configuration(
            factory(**{f"shift_now_{prefix}_url": "https://till-c.example.invalid/api"})
        )
        == {}
    )
    for url in (
        "http://till-d.example.invalid/api",
        "https://till-d.example.invalid/api?key=test",
        "https://user@till-d.example.invalid/api",
        "https://till-d.example.invalid/api#test",
        "https://till-d.example.invalid:8443/api",
        "https://till-d.example.invalid/api/",
    ):
        assert set(
            shift_sources.source_configuration(factory(**{f"shift_now_{prefix}_url": url}))
        ) == expected - {source}


def test_pos5_missing_secret_keeps_existing_visible_error_without_polling(monkeypatch):
    config = settings(pos5_tunnel_secret="")
    assert "POS5" in shift_sources.source_configuration(config)
    monkeypatch.setattr(shift_sources, "build_opener", lambda *_: pytest.fail("Unprotected till"))
    with pytest.raises(shift_sources.SourceReadError, match="ключ доступа не задан"):
        shift_sources.read_snapshot("POS5", config)


@pytest.mark.parametrize("secret", ["", None])
def test_pos_w10_without_secret_is_absent_and_cannot_poll(monkeypatch, secret):
    values = {"pos_w10_tunnel_secret": secret} if secret is not None else {}
    config = settings(
        shift_now_pos_w10_url="https://till-c.example.invalid/api",
        shift_now_pos_w10_department_id=C,
        **values,
    )
    monkeypatch.setattr(shift_sources, "build_opener", lambda *_: pytest.fail("Unprotected till"))
    assert set(shift_sources.source_configuration(config)) == {"Italiaof2", "POS5"}
    with pytest.raises(shift_sources.SourceReadError):
        shift_sources.read_snapshot("POS-W10", config)


def test_pos_w10_uses_existing_url_and_collision_rules():
    assert set(shift_sources.source_configuration(pos_w10_settings())) == {
        "Italiaof2",
        "POS5",
        "POS-W10",
    }
    assert (
        shift_sources.source_configuration(pos_w10_settings(shift_now_pos_w10_department_id=A))
        == {}
    )
    assert (
        shift_sources.source_configuration(
            pos_w10_settings(shift_now_pos_w10_url="https://till-a.example.invalid/api")
        )
        == {}
    )
    for url in ("http://till-c.example.invalid/api", "https://till-c.example.invalid/api?key=test"):
        assert set(
            shift_sources.source_configuration(pos_w10_settings(shift_now_pos_w10_url=url))
        ) == {
            "Italiaof2",
            "POS5",
        }


@pytest.mark.parametrize(
    "source,header,secret",
    [
        ("POS5", "X-chaika-pos5-key", "synthetic-tunnel-secret"),
        ("POS-W10", "X-chaika-pos-w10-key", "synthetic-third-tunnel-secret"),
        ("POS-TERIYAKI", "X-chaika-pos-teriyaki-key", "synthetic-fourth-tunnel-secret"),
        ("POS-PANORAMA", "X-chaika-pos-panorama-key", "synthetic-fifth-tunnel-secret"),
    ],
)
def test_open_transport_keeps_secret_in_header_and_logs_out(monkeypatch, source, header, secret):
    requests = []
    token = str(UUID(int=999))

    class Opener:
        @contextmanager
        def open(self, req, timeout):
            requests.append(req)
            if "/login/" in req.full_url:
                body = json.dumps(token)
            elif "/orders?" in req.full_url:
                body = json.dumps(
                    [{"Id": str(UUID(int=1)), "Number": 1, "Status": "New", "ResultSum": 10}]
                )
            else:
                assert req.full_url.endswith("/logout")
                body = ""
            yield SimpleNamespace(read=lambda *_: body.encode())

    def build_opener(*handlers):
        assert shift_sources.NoRedirect in handlers
        assert any(
            isinstance(handler, shift_sources.ProxyHandler) and handler.proxies == {}
            for handler in handlers
        )
        return Opener()

    monkeypatch.setattr(shift_sources, "build_opener", build_opener)
    result = shift_sources.read_snapshot(source, panorama_settings())
    assert result["complete"] is True
    assert len(result["orders"]) == 1
    assert len(requests) == 3
    assert all(req.get_header(header) == secret for req in requests)
    other_headers = {
        "X-chaika-pos-w10-key",
        "X-chaika-pos5-key",
        "X-chaika-pos-teriyaki-key",
        "X-chaika-pos-panorama-key",
    } - {header}
    assert all(req.get_header(other) is None for req in requests for other in other_headers)
    assert all("secret" not in req.full_url for req in requests)
    assert requests[-1].get_header("Cookie") == f"key={token}"


def test_open_transport_releases_session_after_invalid_page(monkeypatch):
    stages = []

    class Opener:
        @contextmanager
        def open(self, req, timeout):
            path = req.full_url.split("/api")[1]
            stages.append(path)
            body = b'"00000000-0000-0000-0000-000000000001"' if "/login" in path else b"not-json"
            yield SimpleNamespace(read=lambda *_: body)

    monkeypatch.setattr(shift_sources, "build_opener", lambda *_: Opener())
    with pytest.raises(shift_sources.SourceReadError):
        shift_sources.read_snapshot("Italiaof2", settings())
    assert stages[-1] == "/logout"


def row(**overrides):
    return {
        "OpenDate.Typed": DAY.isoformat(),
        "Department.Id": str(A),
        "UniqOrderId.Id": str(UUID(int=1)),
        "OrderNum": 1,
        "CloseTime": "2026-01-02T10:00:00",
        "DishName": "Тест",
        "DishDiscountSumInt": Decimal("12.34"),
        **overrides,
    }


def metadata():
    data = {
        key: {"groupingAllowed": True, "filteringAllowed": True}
        for key in (
            *shift_closed.ROW_FIELDS,
            *shift_closed.DELETION_FIELDS,
            "DishName",
        )
    }
    data["DishDiscountSumInt"] = {"aggregationAllowed": True}
    data["CloseTime"] = {"groupingAllowed": True, "type": "DATETIME"}
    return data


def test_closed_report_scope_and_normalization():
    selected = {A: "Italiaof2"}
    query = shift_closed._report_query(DAY, "CloseTime", True, selected)
    assert query["filters"]["Department.Id"]["values"] == [str(A)]
    result = shift_closed._normalize_report(
        {"data": [row()], "summary": []}, DAY, "CloseTime", True, selected
    )
    assert len(result) == 1
    assert result[0]["orders"][0]["total"] == 12.34
    with pytest.raises(shift_closed.ClosedOrdersError):
        shift_closed._normalize_report(
            {"data": [row(**{"Department.Id": str(B)})], "summary": []},
            DAY,
            "CloseTime",
            True,
            selected,
        )
    with pytest.raises(shift_closed.ClosedOrdersError):
        shift_closed._normalize_report(
            {"data": [row(), row()], "summary": []}, DAY, "CloseTime", True, selected
        )


def test_closed_transport_accept_headers_scoped_report_and_logout(monkeypatch):
    requests = []
    token = "synthetic-session"

    class Opener:
        @contextmanager
        def open(self, req, timeout):
            requests.append(req)
            if "/auth?" in req.full_url:
                payload = token
            elif req.full_url.endswith("/logout"):
                payload = f"Connection released: {token}"
            elif "/columns?" in req.full_url:
                payload = json.dumps(metadata())
            else:
                assert json.loads(req.data)["filters"]["Department.Id"]["values"] == [str(A)]
                payload = json.dumps(
                    {"data": [row(**{"DishDiscountSumInt": "12.34"})], "summary": []}
                )
            yield SimpleNamespace(read=lambda *_: payload.encode())

    monkeypatch.setattr(shift_closed, "build_opener", lambda *_: Opener())
    result = shift_closed.read_closed_day(DAY, settings(), {A: "Italiaof2"})
    assert len(result) == 1
    assert [req.get_header("Accept") for req in requests] == [
        "*/*",
        "application/json",
        "application/json",
        "*/*",
    ]
    assert requests[-1].get_header("Cookie") == f"key={token}"


def test_closed_report_checks_each_cash_group_under_one_auth_and_shared_budget(monkeypatch):
    sources = {A: "a", B: "b", C: "c", D: "d"}
    registers = {dept: (dept, frozenset({(dept, 1)})) for dept in (E, *sources)}
    clock = [0.0]
    calls = []

    def request(client, base, endpoint, label, *, token=None, **kwargs):
        calls.append((endpoint, token))
        if endpoint == "auth":
            return b"existing-session"
        if endpoint == "logout":
            return b"Connection released: existing-session"
        payload = (
            metadata() if endpoint == "v2/reports/olap/columns" else {"data": [], "summary": []}
        )
        return json.dumps(payload).encode()

    def cash_shift(client, base, token, day, department, group, expected, *, timeout):
        assert day == DAY and (group, expected) == registers[department]
        calls.append((department, token, timeout))
        clock[0] += timeout
        if department == A:
            raise shift_closed.ClosedOrdersError("Optional cash endpoint timed out")
        return department == C

    monkeypatch.setattr(shift_closed, "_request", request)
    monkeypatch.setattr(shift_closed, "_cash_shift_closed", cash_shift)
    monkeypatch.setattr(shift_closed, "monotonic", lambda: clock[0], raising=False)
    result = shift_closed.read_closed_day(DAY, settings(), sources, cash_registers=registers)

    assert {snapshot["source"]: snapshot.get("cashShiftClosed") for snapshot in result} == {
        "a": None,
        "b": False,
        "c": True,
        "d": None,
    }
    assert calls == [
        ("auth", None),
        ("v2/reports/olap/columns", "existing-session"),
        ("v2/reports/olap", "existing-session"),
        (A, "existing-session", 2.0),
        (B, "existing-session", 2.0),
        (C, "existing-session", 1.0),
        ("logout", "existing-session"),
    ]


def test_redirects_are_rejected():
    assert (
        shift_sources.NoRedirect().redirect_request(
            None, None, 302, "", {}, "https://elsewhere.invalid"
        )
        is None
    )
