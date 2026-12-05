import asyncio
import hashlib
import json
from datetime import date
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.integrations.iiko.errors import IikoError
from app.main import create_app
from app.schemas.iiko_olap_sales import DailySalesQuery
from app.services.shared_reports import SharedReports, ShiftReports

BASE = "/api/v1/reads/"
SECRET = "synthetic-test-sync-key-1234567890123456"
HEADERS = {
    "X-Sync-Key": SECRET,
    "X-Read-Source": hashlib.sha256(b"https://iiko.example/resto/api\ntester").hexdigest(),
}
SALE = DailySalesQuery(business_date=date(2026, 1, 1))
RAW = b'{"data":[{"amount":12.3456789}]}'


def settings(shared=True):
    return Settings(
        _env_file=None,
        iiko_base_url="https://iiko.example/resto/api",
        iiko_login="tester",
        iiko_password="fixture",
        sync_api_key=SECRET,
    ).model_copy(update={"iiko_shared_read_sessions": shared})


def test_only_same_source_and_sync_key_can_read_fixed_sales_route():
    def forbidden(req):
        raise AssertionError("unexpected upstream request")

    app = create_app(settings(), iiko_transport=httpx.MockTransport(forbidden))
    with TestClient(app, client=("127.0.0.1", 1234)) as c:
        body = SALE.iiko_body()
        assert c.post(BASE + "sales", json=body).status_code == 401
        response = c.post(BASE + "sales", json=body, headers={**HEADERS, "X-Read-Source": "bad"})
        assert response.status_code == 403
        for change in ({"reportType": "TRANSACTIONS"}, {"url": "https://fake.example/"}):
            assert (
                c.post(BASE + "sales", json={**body, **change}, headers=HEADERS).status_code == 422
            )
        assert c.post(BASE + "auth", json=body, headers=HEADERS).status_code == 404
    with TestClient(app, client=("10.1.1.2", 1234)) as c:
        assert c.post(BASE + "sales", json=body, headers=HEADERS).status_code == 403
    legacy = create_app(settings(False), iiko_transport=httpx.MockTransport(forbidden))
    with TestClient(legacy, client=("127.0.0.1", 1234)) as c:
        assert c.post(BASE + "sales", json=body, headers=HEADERS).status_code == 404


def test_cash_shift_columns_and_sales_share_auth_and_do_not_export_it():
    seen = []
    budgets = []
    token = "only-in-private-collector"

    def upstream(req):
        op = req.url.path.removeprefix("/resto/api/")
        seen.append(op)
        assert "X-Sync-Key" not in req.headers
        if op == "auth":
            return httpx.Response(200, text=token)
        assert req.headers["Cookie"] == f"key={token}"
        if op == "logout":
            return httpx.Response(200, text=token)
        budgets.append(req.extensions["timeout"]["read"])
        return httpx.Response(200, content=RAW, headers={"set-cookie": f"key={token}"})

    app = create_app(settings(), iiko_transport=httpx.MockTransport(upstream))
    with TestClient(app, client=("127.0.0.1", 1234), headers=HEADERS) as c:
        cash = {
            "open_date_from": "2026-01-01",
            "open_date_to": "2026-01-02",
            "department_id": ["01234567-aaaa-0000-bbbb-111111111111"],
            "group_id": ["01234567-aaaa-0000-bbbb-222222222222"],
        }
        for kind, body, seconds in [
            ("columns", {}, 8),
            ("sales", SALE.iiko_body(), 20),
            ("cash", cash, 2),
        ]:
            r = c.post(BASE + kind, json=body, headers={"X-Read-Timeout": str(seconds)})
            assert r.status_code == 200 and r.content == RAW
            assert r.headers["Cache-Control"] == "no-store" and token not in str(r.headers)
        assert c.post(BASE + "finish").json()["state"] == "token_cached"
        state = c.get(BASE + "status").json()["items"][0]
        assert [state[k] for k in ("connection_id", "logins", "reads")] == ["primary", 1, 3]
        assert token not in str(state) and "base_url" not in state
    assert seen == [
        "auth",
        "v2/reports/olap/columns",
        "v2/reports/olap",
        "v2/cashshifts/list",
        "logout",
    ]
    assert budgets == [8, 20, 2]


def test_read_clients_use_only_loopback_with_original_filters_and_digest(tmp_path):
    seen = []
    sha = hashlib.sha256(RAW).hexdigest()

    def collector(req):
        assert req.url.host == "127.0.0.1" and req.url.port == 8010
        assert req.headers["X-Sync-Key"] == SECRET
        assert req.headers["X-Read-Source"] == HEADERS["X-Read-Source"]
        assert "Cookie" not in req.headers and not req.url.query
        kind = req.url.path.removeprefix(BASE)
        seen.append(kind)
        if kind == "finish":
            return httpx.Response(200, json={"configured": True, "state": "token_cached"})
        if kind != "cash":
            assert req.extensions["timeout"]["read"] > (
                float(req.headers["X-Read-Timeout"]) + settings().iiko_timeout_seconds
            )
        else:
            assert req.extensions["timeout"]["read"] == 2
        body = json.loads(req.content)
        if kind == "sales":
            assert int(req.headers["X-Read-Limit"]) in {4194304, 512}
            assert float(req.headers["X-Read-Timeout"]) in {60, 2}
            assert body == SALE.iiko_body()
        if kind == "cash":
            assert body["department_id"] == ["dept"] and body["group_id"] == ["group"]
        return httpx.Response(200, content=RAW, headers={"X-Read-SHA256": sha})

    transport = httpx.MockTransport(collector)

    async def run():
        reader = SharedReports(settings(), transport=transport)
        try:
            result = await reader.download_daily_sales(tmp_path / "raw", query=SALE)
            assert result.sha256 == sha and result.size_bytes == len(RAW)
            assert (tmp_path / "raw").read_bytes() == RAW
            assert (await reader.finish_read()).state == "token_cached"
        finally:
            await reader.aclose()

    asyncio.run(run())
    shift = ShiftReports(settings(), transport=transport)
    try:
        cash = {
            "openDateFrom": "2026-01-01",
            "openDateTo": "2026-01-01",
            "departmentId": "dept",
            "groupId": "group",
            "status": "ANY",
            "revisionFrom": "-1",
        }
        for endpoint, query, data in (
            ("v2/reports/olap", None, SALE.iiko_body()),
            ("v2/reports/olap/columns", {"reportType": "SALES"}, None),
            ("v2/cashshifts/list", cash, None),
        ):
            assert shift.read(endpoint, params=query, document=data, limit=512, timeout=2) == RAW
        with pytest.raises(IikoError):
            shift.read("auth", params=None, document=None, limit=512, timeout=2)
    finally:
        shift.close()
    assert seen == ["sales", "finish", "sales", "columns", "cash"]


@pytest.mark.parametrize("status", [200, 302, 409])
def test_incomplete_response_and_failures_never_fall_back_to_login(tmp_path, status):
    seen = []

    def collector(req):
        seen.append(req.url.host)
        return httpx.Response(status, content=RAW, headers={"location": "https://external.example"})

    async def run():
        reader = SharedReports(settings(), transport=httpx.MockTransport(collector))
        try:
            with pytest.raises(IikoError) as e:
                await reader.download_daily_sales(tmp_path / "bad", query=SALE)
            if status == 409:
                assert e.value.code == "iiko_session_unknown"
            assert not (tmp_path / "bad").exists()
        finally:
            await reader.aclose()

    asyncio.run(run())
    assert seen == ["127.0.0.1"]


def test_recovery_is_per_incident_private_and_never_retries_login():
    attempts = []

    def upstream(req):
        attempts.append(req.url.path)
        raise httpx.ReadTimeout("response lost")

    app = create_app(settings(), iiko_transport=httpx.MockTransport(upstream))
    with TestClient(app, client=("127.0.0.1", 1234)) as c:
        assert c.post(BASE + "sales", json=SALE.iiko_body(), headers=HEADERS).status_code == 504
        path = BASE + "recovery"
        assert c.get(path).status_code == 401
        item = c.get(path, headers=HEADERS).json()["items"][0]
        assert item["connection_id"] == "primary" and item["reason"]
        ack = {"outage_id": item["outage_id"], "release_verified": True}
        path += "/primary"
        assert c.post(path, json=ack).status_code == 401
        assert (
            c.post(path, json={**ack, "outage_id": str(uuid4())}, headers=HEADERS).status_code
            == 409
        )
        assert (
            c.post(path, json={**ack, "release_verified": False}, headers=HEADERS).status_code
            == 422
        )
        assert c.post(path, json=ack, headers=HEADERS).json()["state"] == "logged_out"
        assert c.post(path, json=ack, headers=HEADERS).status_code == 409
    assert attempts == ["/resto/api/auth"]


def test_sales_read_limits_follow_the_caller_without_changing_next_read():
    timeouts = []

    def upstream(req):
        if req.url.path.endswith(("auth", "logout")):
            return httpx.Response(200, text="test-token")
        timeouts.append(req.extensions["timeout"]["read"])
        return httpx.Response(200, content=RAW)

    config = settings().model_copy(update={"iiko_olap_sales_max_response_bytes": 1})
    app = create_app(config, iiko_transport=httpx.MockTransport(upstream))
    with TestClient(app, client=("127.0.0.1", 1234), headers=HEADERS) as c:
        path = BASE + "sales"
        for key, val in [("X-Read-Limit", "16777217"), ("X-Read-Timeout", "121")]:
            assert c.post(path, json=SALE.iiko_body(), headers={key: val}).status_code == 422
        limits = {"X-Read-Limit": "16777216", "X-Read-Timeout": "120"}
        assert c.post(path, json=SALE.iiko_body(), headers=limits).content == RAW
        assert c.post(path, json=SALE.iiko_body()).status_code == 502
    assert timeouts == [120, 60]


def test_warm_sales_starts_after_collector_in_shared_mode(monkeypatch):
    from test_portal import FakeRepository

    from app import portal, scheduler
    from app.web.settings import WebSettings

    order = []

    async def ready():
        order.append("ready")
        return True

    monkeypatch.setattr(portal, "wait_for_collector", ready, raising=False)
    monkeypatch.setattr(scheduler, "start_process", lambda: order.append("start") or True)
    monkeypatch.setattr(scheduler, "stop_process", lambda p: order.append("stop"))
    monkeypatch.setattr(portal.LiveSales, "get", lambda self: order.append("sales"))
    monkeypatch.setattr(portal.IndicatorService, "start", lambda self: order.append("indicators"))
    app = portal.create_portal(
        settings().model_copy(update={"sync_enabled": True, "live_sales_enabled": True}),
        WebSettings(_env_file=None, anon_key="test"),
        repository=FakeRepository(),
    )
    with TestClient(app) as c:
        assert c.get(BASE + "recovery", headers=HEADERS).status_code in (403, 404, 401)
    assert order == ["start", "ready", "indicators", "sales", "stop"]
