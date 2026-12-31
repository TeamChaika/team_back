"""Role boundaries; no live databases, network or child processes."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import serve


@pytest.mark.parametrize("role", ["unknown", "API", ""])
def test_unknown_role_fails_closed(monkeypatch, role):
    monkeypatch.setenv("CHAIKA_RUNTIME_ROLE", role)
    with pytest.raises(SystemExit, match="CHAIKA_RUNTIME_ROLE"):
        serve.main()


def test_stage_has_only_liveness_and_skips_application_initialization(monkeypatch):
    monkeypatch.setenv("CHAIKA_RUNTIME_ROLE", "stage")
    monkeypatch.setenv("PORT", "18001")
    monkeypatch.setattr(serve, "verify_archive_startup", lambda: pytest.fail("archive startup"))
    calls = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda app, **kw: calls.append((app, kw)))
    serve.main()
    app, options = calls[0]
    assert options["host"] == "0.0.0.0" and options["port"] == 8000
    with TestClient(app) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/me").status_code == 404
        assert client.get("/api/ready").status_code == 404


@pytest.mark.parametrize("port", ["18001", "18002"])
def test_api_is_loopback_only(monkeypatch, port):
    monkeypatch.setenv("CHAIKA_RUNTIME_ROLE", "api")
    monkeypatch.setenv("PORT", port)
    monkeypatch.setattr(serve, "verify_archive_startup", lambda: None)
    calls = []
    monkeypatch.setattr(serve.uvicorn, "run", lambda app, **kw: calls.append((app, kw)))
    serve.main()
    assert calls[0][1]["host"] == "127.0.0.1"
    assert calls[0][1]["port"] == int(port)


def test_api_rejects_non_private_port(monkeypatch):
    monkeypatch.setenv("CHAIKA_RUNTIME_ROLE", "api")
    monkeypatch.setenv("PORT", "8000")
    with pytest.raises(SystemExit, match="18001"):
        serve.main()


def test_worker_uses_lifespan_without_http():
    from app.runtime_roles import run_worker

    events = []

    @asynccontextmanager
    async def lifespan(app):
        events.append("start")
        try:
            yield
        finally:
            events.append("stop")

    async def run():
        stop = asyncio.Event()
        stop.set()
        await run_worker(SimpleNamespace(router=SimpleNamespace(lifespan_context=lifespan)), stop)

    asyncio.run(run())
    assert events == ["start", "stop"]


@pytest.mark.parametrize("sync,shared", [(False, False), (True, False), (False, True)])
def test_api_requires_shared_collector(monkeypatch, sync, shared):
    from app.core.config import Settings
    from app.portal import create_portal

    monkeypatch.setenv("CHAIKA_RUNTIME_ROLE", "api")
    with pytest.raises(ValueError, match="shared"):
        create_portal(Settings(_env_file=None, sync_enabled=sync, iiko_shared_read_sessions=shared))


def test_api_never_schedules_persistent_indicator_refresh():
    from app.web.indicators import IndicatorService

    service = IndicatorService(SimpleNamespace(), persistent_refresh_enabled=False)
    service.executor.submit = lambda *a, **k: pytest.fail("API scheduled persistent refresh")
    service._schedule("demand")
    service.start()
    assert service.thread is None
    service.close()


def test_readiness_probe_is_authenticated_and_does_not_read_error_details():
    from app.core.config import Settings
    from app.runtime_roles import collector_ready
    from app.services.shared_reports import read_source

    settings = Settings(_env_file=None, sync_api_key="private-key", iiko_login="reader")

    def handle(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/reads/status"
        assert request.headers["X-Sync-Key"] == "private-key"
        assert request.headers["X-Read-Source"] == read_source(settings)
        return httpx.Response(200, json={"items": [{"state": "unknown"}]})

    assert asyncio.run(collector_ready(settings, transport=httpx.MockTransport(handle)))


@pytest.mark.parametrize("status", [401, 403, 500])
def test_readiness_rejects_collector_failure(status):
    from app.core.config import Settings
    from app.runtime_roles import collector_ready

    transport = httpx.MockTransport(lambda request: httpx.Response(status, text="private"))
    assert not asyncio.run(collector_ready(Settings(_env_file=None), transport=transport))


def test_api_startup_and_readiness_do_not_start_background_jobs(monkeypatch):
    from test_portal import FakeRepository

    from app import portal, scheduler
    from app.core.config import Settings
    from app.documents.config import DocumentSettings
    from app.web.settings import WebSettings

    monkeypatch.setenv("CHAIKA_RUNTIME_ROLE", "api")
    monkeypatch.setattr(scheduler, "start_process", lambda: pytest.fail("API started collector"))
    indicator = SimpleNamespace(
        start=lambda: pytest.fail("API started indicators"), close=lambda: None
    )
    state = {"database": True, "collector": True, "probes": 0}
    monkeypatch.setattr(portal, "database_ready", lambda repo: state["database"])

    async def probe(settings):
        state["probes"] += 1
        return state["collector"]

    monkeypatch.setattr(portal, "collector_ready", probe)
    app = portal.create_portal(
        Settings(_env_file=None, sync_enabled=True, iiko_shared_read_sessions=True),
        WebSettings(_env_file=None),
        repository=FakeRepository(),
        indicator_service=indicator,
        document_settings=DocumentSettings(_env_file=None),
    )
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/ready").json() == {"status": "ok"}
        assert state["probes"] == 1
        state["collector"] = False
        assert client.get("/api/ready?db_only=true").status_code == 200
        assert state["probes"] == 1
        assert client.get("/api/ready").status_code == 503
        state["database"] = False
        assert client.get("/api/ready?db_only=true").status_code == 503
        assert state["probes"] == 2
