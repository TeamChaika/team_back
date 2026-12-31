"""Externally supervised collector is observed but never owned by scheduler."""

from types import SimpleNamespace

import httpx
import pytest

from app import scheduler


@pytest.mark.parametrize(
    "role,flag,external",
    [
        ("worker", "1", True),
        ("worker", "0", False),
        ("worker", "true", False),
        ("combined", "1", False),
        ("api", "1", False),
        (None, "1", False),
    ],
)
def test_external_mode_requires_both_exact_settings(monkeypatch, role, flag, external):
    if role is None:
        monkeypatch.delenv("CHAIKA_RUNTIME_ROLE", raising=False)
    else:
        monkeypatch.setenv("CHAIKA_RUNTIME_ROLE", role)
    monkeypatch.setenv("CHAIKA_EXTERNAL_COLLECTOR", flag)
    spawned = []
    monkeypatch.setattr(scheduler.subprocess, "Popen", lambda *a, **k: spawned.append((a, k)))
    result = scheduler.start_collector()
    assert isinstance(result, scheduler.ExternalCollector) is external
    assert len(spawned) == (0 if external else 1)
    if spawned:
        args = spawned[0][0][0]
        assert args[args.index("--host") + 1] == "127.0.0.1"
        assert args[args.index("--port") + 1] == "8010"


@pytest.mark.parametrize("status,expected", [(200, None), (503, 1), (302, 1)])
def test_poll_is_bounded_private_header_only_probe(monkeypatch, status, expected):
    calls = []

    class Probe:
        def __enter__(self):
            return SimpleNamespace(status_code=status)

        def __exit__(self, *args):
            return False

    def stream(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return Probe()

    monkeypatch.setattr(scheduler.httpx, "stream", stream)
    assert scheduler.ExternalCollector().poll() == expected
    method, url, options = calls[0]
    assert method == "GET" and url == "http://127.0.0.1:8010/api/v1/health"
    assert options["trust_env"] is False and options["follow_redirects"] is False
    assert 0 < options["timeout"] <= 2


def test_poll_failure_is_sanitized(monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise httpx.ReadTimeout("sensitive response")

    monkeypatch.setattr(scheduler.httpx, "stream", fail)
    assert scheduler.ExternalCollector().poll() == 1
    assert "sensitive" not in caplog.text


def test_startup_waits_for_external_collector_without_stopping_it(monkeypatch):
    from app import purchase_digest_delivery, support_background

    monkeypatch.setenv("CHAIKA_RUNTIME_ROLE", "worker")
    monkeypatch.setenv("CHAIKA_EXTERNAL_COLLECTOR", "1")
    secret = SimpleNamespace(get_secret_value=lambda: "configured")
    monkeypatch.setattr(
        scheduler,
        "Settings",
        lambda: SimpleNamespace(
            sync_enabled=True,
            iiko_configured=True,
            database_url=secret,
            sync_api_key=secret,
        ),
    )
    waits, probes, joined = [], [], []
    monkeypatch.setattr(
        scheduler,
        "Event",
        lambda: SimpleNamespace(
            is_set=lambda: False,
            wait=lambda duration: waits.append(duration),
            set=lambda: None,
        ),
    )
    monkeypatch.setattr(scheduler.signal, "signal", lambda *args: None)
    monkeypatch.setattr(support_background, "start_primary", lambda: None)
    monkeypatch.setattr(support_background, "close_primary", lambda value: None)
    monkeypatch.setattr(
        purchase_digest_delivery,
        "start_worker",
        lambda *args: SimpleNamespace(
            join=lambda **kw: joined.append(kw),
        ),
    )
    monkeypatch.setattr(scheduler.subprocess, "Popen", lambda *a, **k: pytest.fail("spawn"))
    monkeypatch.setattr(scheduler.ExternalCollector, "poll", lambda self: probes.append(1) or 1)
    with pytest.raises(scheduler.SyncError, match="scheduler_collector_unavailable"):
        scheduler.main()
    assert probes == [1] * 30 and waits == [1] * 30
    assert joined == [{"timeout": 25}]
