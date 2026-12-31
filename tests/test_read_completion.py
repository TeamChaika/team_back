from types import SimpleNamespace

import httpx

from app.services.read_completion import complete_read


def test_shared_read_keeps_token_and_reports_disposition():
    paths = []

    def handle(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"state": "token_cached"})

    with httpx.Client(
        base_url="http://127.0.0.1:8010", transport=httpx.MockTransport(handle)
    ) as client:
        result = complete_read(client, SimpleNamespace(iiko_shared_read_sessions=True), "rms-one")

    assert paths == ["/api/v1/iiko/connections/rms-one/finish-read"]
    assert result.completion_ok is True
    assert result.logout_ok is False
    assert result.session_retained is True


def test_legacy_read_logs_out_and_rejects_wrong_state():
    paths = []

    def handle(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"state": "token_cached"})

    with httpx.Client(
        base_url="http://127.0.0.1:8010", transport=httpx.MockTransport(handle)
    ) as client:
        result = complete_read(client, SimpleNamespace(), "primary")

    assert paths == ["/api/v1/iiko/connections/primary/logout"]
    assert result.completion_ok is False
    assert result.logout_ok is False
    assert result.session_retained is False


def test_failed_shared_completion_is_not_reported_as_cached():
    with httpx.Client(
        base_url="http://127.0.0.1:8010",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(409, json={"state": "unknown"})
        ),
    ) as client:
        result = complete_read(client, SimpleNamespace(iiko_shared_read_sessions=True), "primary")

    assert result.completion_ok is False
    assert result.logout_ok is False
    assert result.session_retained is False


def test_shared_read_can_report_upstream_logout():
    with httpx.Client(
        base_url="http://127.0.0.1:8010",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"state": "logged_out"})
        ),
    ) as client:
        result = complete_read(client, SimpleNamespace(iiko_shared_read_sessions=True), "primary")

    assert result.completion_ok is True
    assert result.logout_ok is True
    assert result.session_retained is False
