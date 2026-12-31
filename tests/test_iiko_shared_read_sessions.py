import asyncio
import json
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.integrations.iiko.client import IikoClient
from app.integrations.iiko.errors import IikoError
from app.main import create_app
from app.services.iiko_auth import IikoAuthService
from app.services.iiko_connections import IikoConnectionsService

TOKEN = "shared-test-token"


def settings(shared=True, **kwargs):
    return Settings(
        _env_file=None,
        iiko_base_url="https://primary.example/resto/api",
        iiko_login="reader",
        iiko_password="secret-test-password",
        iiko_shared_read_sessions=shared,
        **kwargs,
    )


@pytest.mark.parametrize("shared", [False, True])
def test_finish_read_retains_shared_session_but_explicit_logout_releases(shared):
    paths = []

    def handler(request):
        paths.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, text=TOKEN)

    with TestClient(create_app(settings(shared), iiko_transport=httpx.MockTransport(handler))) as c:
        endpoint = "/api/v1/iiko/connections/primary/finish-read"
        assert c.post(endpoint).json() == {"configured": True, "state": "logged_out"}
        assert paths == []
        assert c.post("/api/v1/iiko/auth").status_code == 200
        result = c.post(endpoint)
        assert result.status_code == 200
        assert result.json() == {
            "configured": True,
            "state": "token_cached" if shared else "logged_out",
        }
        assert paths == (["auth"] if shared else ["auth", "logout"])
        assert c.post("/api/v1/iiko/connections/primary/logout").json()["state"] == "logged_out"
        assert paths == ["auth", "logout"]
        assert c.post("/api/v1/iiko/auth").status_code == 200
    assert paths == ["auth", "logout", "auth", "logout"]


def test_shared_finish_read_does_not_hide_unknown_auth():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        raise httpx.ReadTimeout("do not log credentials", request=request)

    with TestClient(create_app(settings(), iiko_transport=httpx.MockTransport(handler))) as c:
        assert c.post("/api/v1/iiko/auth").status_code == 504
        response = c.post("/api/v1/iiko/connections/primary/finish-read")
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "iiko_session_unknown"
        assert len(calls) == 1


@pytest.mark.parametrize(
    "error_class", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout]
)
def test_proven_unsent_auth_failure_can_retry(error_class):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if len(calls) == 1:
            raise error_class("secret URL", request=request)
        return httpx.Response(200, text=TOKEN)

    with TestClient(create_app(settings(), iiko_transport=httpx.MockTransport(handler))) as c:
        assert c.post("/api/v1/iiko/auth").status_code in (502, 504)
        assert c.get("/api/v1/iiko/status").json()["state"] == "logged_out"
        assert c.post("/api/v1/iiko/auth").status_code == 200
        assert len(calls) == 2


@pytest.mark.parametrize(
    "stage,expected",
    [
        ("connection.connect_tcp.started", "logged_out"),
        ("connection.start_tls.started", "logged_out"),
        ("http11.send_request_headers.started", "unknown"),
        (None, "unknown"),
    ],
)
def test_outer_auth_timeout_uses_only_proven_connect_stage(stage, expected):
    async def scenario():
        async def handler(request):
            if stage:
                await request.extensions["trace"](stage, {})
            await asyncio.Event().wait()

        config = settings(iiko_timeout_seconds=0.01)
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            with pytest.raises(IikoError):
                await service.authenticate()
            assert service.status().state == expected
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("probe_status", [200, 401, 403, 500, "timeout"])
def test_hourly_validation_keeps_token_except_proven_401(monkeypatch, tmp_path, probe_status):
    now = [100.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0], raising=False)
    calls = []
    probes = 0

    def handler(request):
        nonlocal probes
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        if path in ("auth", "logout"):
            return httpx.Response(200, text=TOKEN)
        assert path == "serverType"
        assert request.headers["cookie"] == f"key={TOKEN}"
        assert request.headers["accept"] == "application/json"
        probes += 1
        if probe_status == "timeout":
            raise httpx.ReadTimeout("secret", request=request)
        return httpx.Response(probe_status if probes == 1 else 200, text="CHAIN")

    async def scenario():
        config = settings()
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            assert await service.validate_active_session() is False
            assert calls == []
            await service.authenticate()
            assert await service.validate_active_session() is False
            now[0] += 3600
            if probe_status in (403, 500, "timeout"):
                with pytest.raises(IikoError):
                    await service.validate_active_session()
            else:
                assert await service.validate_active_session() is True
            assert service.status().state == "token_cached"
            assert calls == (
                ["auth", "serverType", "auth", "serverType"]
                if probe_status == 401
                else ["auth", "serverType"]
            )
            assert await service.validate_active_session() is False
            assert list(tmp_path.iterdir()) == []
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_renewal_during_a_read_does_not_postpone_the_hourly_probe(monkeypatch, tmp_path):
    now = [20.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0])
    expired = True

    def upstream(req):
        nonlocal expired
        if req.url.path.endswith(("auth", "logout")):
            return httpx.Response(200, text=TOKEN)
        if expired:
            expired = False
            return httpx.Response(401)
        if req.headers["accept"] == "application/json":
            return httpx.Response(200, json="REPLICATED_RMS")
        return httpx.Response(200, text="<serverType>REPLICATED_RMS</serverType>")

    async def scenario():
        config = settings()
        auth = IikoAuthService(config, IikoClient(config, httpx.MockTransport(upstream)))
        try:
            await auth.authenticate()
            now[0] += 3599
            await auth.download_server_type(tmp_path / "type")
            assert not auth.validation_due()
            now[0] += 1
            assert await auth.validate_active_session()
            assert auth.read_activity() == {"logins": 2, "reads": 1, "probes": 1}
            assert not auth.validation_due()
            await auth.logout()
            now[0] += 7200
            await auth.authenticate()
            assert not auth.validation_due()
        finally:
            await auth.aclose()

    asyncio.run(scenario())


def test_housekeeping_uses_only_known_used_connections_and_continues_after_failure(
    monkeypatch, tmp_path, caplog
):
    now = [100.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0], raising=False)
    calls = []

    def handler(request):
        host, path = request.url.host, request.url.path.rsplit("/", 1)[-1]
        calls.append((host, path))
        if path in ("auth", "logout"):
            return httpx.Response(200, text=TOKEN)
        return httpx.Response(403 if host == "primary.example" else 200, text="CHAIN")

    async def scenario():
        definitions = [
            {
                "id": cid,
                "label": cid,
                "base_url": f"https://{cid}.example/resto/api",
                "use_primary_credentials": True,
            }
            for cid in ("used", "unused")
        ]
        config = settings(iiko_connections_json=json.dumps({"connections": definitions}))
        transport = httpx.MockTransport(handler)
        primary = IikoAuthService(config, IikoClient(config, transport))
        service = IikoConnectionsService(config, primary, transport=transport, directory=tmp_path)
        try:
            await primary.authenticate()
            await service.get_connection("used").auth.authenticate()
            now[0] += 3600
            await service.validate_active_sessions()
            assert calls == [
                ("primary.example", "auth"),
                ("used.example", "auth"),
                ("primary.example", "serverType"),
                ("used.example", "serverType"),
            ]
            assert all(
                x.auth.status().state == "token_cached"
                for x in (service.get_connection("primary"), service.get_connection("used"))
            )
            assert list(tmp_path.iterdir()) == []
        finally:
            await service.aclose()
            await primary.aclose()

    caplog.set_level(logging.INFO)
    asyncio.run(scenario())
    assert "primary" in caplog.text and "used" in caplog.text
    assert TOKEN not in caplog.text and "secret-test-password" not in caplog.text


def test_due_session_is_released_if_source_disabled_and_kept_if_scope_unavailable(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0])
    calls = []

    def handler(request):
        calls.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, text=TOKEN)

    async def scenario():
        config = settings()
        transport = httpx.MockTransport(handler)
        primary = IikoAuthService(config, IikoClient(config, transport))
        service = IikoConnectionsService(config, primary, transport=transport)
        try:
            await primary.authenticate()
            now[0] += 3600

            def unavailable():
                raise ValueError("invalid selection")

            monkeypatch.setattr(service, "_enabled_sources", unavailable, raising=False)
            await service.validate_active_sessions()
            assert primary.status().state == "token_cached" and calls == ["auth"]
            monkeypatch.setattr(service, "_enabled_sources", lambda: set())
            await service.validate_active_sessions()
            assert primary.status().state == "logged_out"
            await service.validate_active_sessions()
            assert calls == ["auth", "logout"]
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_concurrent_reads_finish_and_probe_share_one_serialized_session(monkeypatch, tmp_path):
    now = [100.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0])
    calls = []
    active = 0
    peak = 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        await asyncio.sleep(0.001)
        active -= 1
        return httpx.Response(200, text=TOKEN if path in ("auth", "logout") else "CHAIN")

    async def scenario():
        config = settings()
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            await service.authenticate()
            now[0] += 3600
            await asyncio.gather(
                service.download_server_type(tmp_path / "one"),
                service.finish_read(),
                service.validate_active_session(),
                service.download_server_type(tmp_path / "two"),
                service.validate_active_session(),
            )
            assert calls == ["auth", "serverType", "serverType", "serverType"]
            assert peak == 1
            assert service.status().state == "token_cached"
        finally:
            await service.aclose()
        assert calls[-1] == "logout"

    asyncio.run(scenario())


@pytest.mark.parametrize("known_token", [False, True])
def test_validation_skips_quarantined_sessions_without_new_auth(monkeypatch, known_token):
    now = [100.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0])
    paths = []

    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        paths.append(path)
        if known_token and path == "auth":
            return httpx.Response(200, text=TOKEN)
        raise httpx.ReadTimeout("unknown outcome", request=request)

    async def scenario():
        config = settings()
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            with pytest.raises(IikoError):
                await service.authenticate()
                await service.logout()
            now[0] += 7200
            assert await service.validate_active_session() is False
            with pytest.raises(IikoError) as failure:
                await service.finish_read()
            assert failure.value.status_code == 409
            assert paths == (["auth", "logout"] if known_token else ["auth"])
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("shared", [False, True])
def test_collector_owns_housekeeping_lifetime_and_shutdown_logout(monkeypatch, shared):
    events = []

    async def housekeeping(self):
        events.append("housekeeping_started")
        try:
            await asyncio.Event().wait()
        finally:
            events.append("housekeeping_stopped")

    monkeypatch.setattr(IikoConnectionsService, "run_session_housekeeping", housekeeping)

    def handler(request):
        events.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, text=TOKEN)

    with TestClient(create_app(settings(shared), iiko_transport=httpx.MockTransport(handler))) as c:
        assert c.post("/api/v1/iiko/auth").status_code == 200
    assert events == (
        ["housekeeping_started", "auth", "housekeeping_stopped", "logout"]
        if shared
        else ["auth", "logout"]
    )


def test_validation_probe_rejects_oversized_body_without_auth_rotation(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0])
    calls = []

    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        return httpx.Response(200, text=TOKEN if path in ("auth", "logout") else "x" * 4097)

    async def scenario():
        config = settings()
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            await service.authenticate()
            now[0] += 3600
            with pytest.raises(IikoError) as failure:
                await service.validate_active_session()
            assert failure.value.code == "iiko_server_type_too_large"
            assert service.status().state == "token_cached"
            assert calls == ["auth", "serverType"]
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_manual_confirmed_release_matches_current_unknown_outage_without_network():
    paths = []

    def handler(request):
        paths.append(request.url.path)
        raise httpx.ReadTimeout("credential-bearing message must not escape", request=request)

    async def scenario():
        config = settings()
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            assert service.quarantine_details() is None
            with pytest.raises(IikoError):
                await service.authenticate()
            outage = service.quarantine_details()
            assert set(outage) == {"outage_id", "reason", "quarantined_at"}
            assert outage["reason"] == "iiko_timeout"
            with pytest.raises(IikoError) as stale:
                await service.confirm_release("not-the-current-outage")
            assert stale.value.status_code == 409
            assert service.status().state == "unknown"
            assert (await service.confirm_release(outage["outage_id"])).state == "logged_out"
            assert service.quarantine_details() is None
            assert len(paths) == 1
            with pytest.raises(IikoError):
                await service.authenticate()
            assert service.quarantine_details()["outage_id"] != outage["outage_id"]
            with pytest.raises(IikoError):
                await service.confirm_release(outage["outage_id"])
            assert service.status().state == "unknown"
            assert len(paths) == 2
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("shared,known_token", [(False, False), (True, True)])
def test_confirmed_release_cannot_forget_known_token_or_unlock_legacy(shared, known_token):
    calls = []

    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        if known_token and path == "auth":
            return httpx.Response(200, text=TOKEN)
        raise httpx.ReadTimeout("outcome unknown", request=request)

    async def scenario():
        config = settings(shared)
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            with pytest.raises(IikoError):
                await service.authenticate()
                await service.logout()
            outage = service.quarantine_details()
            with pytest.raises(IikoError) as blocked:
                await service.confirm_release(outage["outage_id"])
            assert blocked.value.status_code == 409
            assert service.status().state == "unknown"
            assert calls == (["auth", "logout"] if known_token else ["auth"])
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_read_activity_counts_successful_operations_reuse_and_401_renewal(monkeypatch, tmp_path):
    now = [100.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0])
    results = iter([200, 403, 401, 200, 401, 200])

    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        if path in ("auth", "logout"):
            return httpx.Response(200, text=TOKEN)
        return httpx.Response(next(results), text="CHAIN")

    async def scenario():
        config = settings()
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            assert service.read_activity() == {"logins": 0, "reads": 0, "probes": 0}
            await service.download_server_type(tmp_path / "one")
            await service.finish_read()
            await service.authenticate()
            assert service.read_activity() == {"logins": 1, "reads": 1, "probes": 0}
            with pytest.raises(IikoError):
                await service.download_server_type(tmp_path / "failed")
            assert service.read_activity() == {"logins": 1, "reads": 1, "probes": 0}
            await service.download_server_type(tmp_path / "renewed")
            assert service.read_activity() == {"logins": 2, "reads": 2, "probes": 0}
            now[0] += 3600
            assert await service.validate_active_session() is True
            assert service.read_activity() == {"logins": 3, "reads": 2, "probes": 1}
            assert await service.validate_active_session() is False
            copy = service.read_activity()
            copy["logins"] = -1
            assert service.read_activity() == {"logins": 3, "reads": 2, "probes": 1}
        finally:
            await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "body,valid",
    [
        ("CHAIN", True),
        ("REPLICATED_RMS", True),
        ("STANDALONE_RMS", True),
        ('"CHAIN"', True),
        (' "REPLICATED_RMS"\n', True),
        ('"STANDALONE_RMS"', True),
        ("", False),
        ("[]", False),
        ("{}", False),
        ('"CHAIN', False),
        ('"UNKNOWN"', False),
        ("<html>login</html>", False),
        ("CHAIN trailing", False),
    ],
)
def test_hourly_probe_validates_known_server_type_without_renewing_bad_content(
    monkeypatch, body, valid
):
    now = [100.0]
    monkeypatch.setattr("app.services.iiko_auth.monotonic", lambda: now[0])
    calls = []

    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        return httpx.Response(200, text=TOKEN if path in ("auth", "logout") else body)

    async def scenario():
        config = settings()
        service = IikoAuthService(config, IikoClient(config, httpx.MockTransport(handler)))
        try:
            await service.authenticate()
            now[0] += 3600
            if valid:
                assert await service.validate_active_session() is True
            else:
                with pytest.raises(IikoError) as failure:
                    await service.validate_active_session()
                assert failure.value.code == "iiko_server_type_invalid_response"
            assert service.status().state == "token_cached"
            assert calls == ["auth", "serverType"]
            assert service.read_activity() == {"logins": 1, "reads": 0, "probes": int(valid)}
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_shared_shutdown_releases_all_seven_servers_concurrently():
    async def scenario():
        started = set()
        all_started = asyncio.Event()
        definitions = [
            {
                "id": f"rms-{i}",
                "label": f"RMS {i}",
                "base_url": f"https://rms-{i}.example/resto/api",
                "use_primary_credentials": True,
            }
            for i in range(6)
        ]

        async def handler(request):
            if request.url.path.endswith("/logout"):
                started.add(request.url.host)
                if len(started) == 7:
                    all_started.set()
                await asyncio.wait_for(all_started.wait(), timeout=0.1)
            return httpx.Response(200, text=TOKEN)

        config = settings(iiko_connections_json=json.dumps({"connections": definitions}))
        application = create_app(config, iiko_transport=httpx.MockTransport(handler))
        async with application.router.lifespan_context(application):
            connections = application.state.iiko_connections
            for connection_id in connections.connection_ids():
                await connections.get_connection(connection_id).auth.authenticate()
        assert len(started) == 7
        assert all(
            connections.get_connection(cid).auth.status().state == "logged_out"
            for cid in connections.connection_ids()
        )

    asyncio.run(scenario())


def test_shared_shutdown_budget_cancels_stalled_logouts_and_reports_unconfirmed(
    monkeypatch, caplog
):
    monkeypatch.setattr(
        "app.services.iiko_connections.SHARED_SHUTDOWN_TIMEOUT_SECONDS", 0.02, raising=False
    )
    started = set()

    async def handler(request):
        if request.url.path.endswith("/logout"):
            started.add(request.url.host)
            await asyncio.Event().wait()
        return httpx.Response(200, text=TOKEN)

    async def scenario():
        definition = {
            "id": "rms",
            "label": "RMS",
            "base_url": "https://rms.example/resto/api",
            "use_primary_credentials": True,
        }
        config = settings(iiko_connections_json=json.dumps({"connections": [definition]}))
        application = create_app(config, iiko_transport=httpx.MockTransport(handler))
        lifespan = application.router.lifespan_context(application)
        await lifespan.__aenter__()
        connections = application.state.iiko_connections
        for cid in connections.connection_ids():
            await connections.get_connection(cid).auth.authenticate()
        await asyncio.wait_for(lifespan.__aexit__(None, None, None), timeout=1)
        assert started == {"primary.example", "rms.example"}
        assert all(
            connections.get_connection(cid).auth.status().state == "unknown"
            for cid in connections.connection_ids()
        )

    asyncio.run(scenario())
    assert "shutdown" in caplog.text and "unconfirmed" in caplog.text
    assert TOKEN not in caplog.text
