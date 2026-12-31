"""Shared readers never acquire or release a separate licensed iiko session."""

import asyncio
import hashlib
import json
from contextlib import nullcontext
from datetime import date
from threading import Event
from types import SimpleNamespace

import pytest
from test_sales_import import review as review

from app import sync_sales_history as history
from app.import_sales_review import KINDS, parse_review
from app.integrations.iiko.errors import IikoError
from app.services import sales_drilldown as drilldown
from app.web import indicators, live_sales
from app.web.sync_policy import SyncPolicy


def forbidden(*args, **kwargs):
    raise AssertionError("Shared reads must not acquire or logout a direct session")


def shared_reader(monkeypatch, module, *, original=None, state="token_cached", error=None):
    events = []

    class Reader:
        def __init__(self, settings):
            pass

        async def download_daily_sales(self, path, *, query):
            events.append(query.iiko_body())
            if error:
                raise error
            raw = (
                (original / path.name).read_bytes() if original else b'{"data": [], "summary": []}'
            )
            path.write_bytes(raw)
            return SimpleNamespace(sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw))

        async def finish_read(self):
            return SimpleNamespace(state=state)

        async def aclose(self):
            events.append("closed")

    monkeypatch.setattr(module, "SharedReports", Reader, raising=False)
    monkeypatch.setattr(module, "IikoClient", forbidden)
    monkeypatch.setattr(module, "IikoAuthService", forbidden)
    return events


@pytest.mark.parametrize("end", [None, date(2026, 9, 12)])
def test_shared_history_capture_can_be_imported_without_logout(review, monkeypatch, end):
    original, manifest = review
    events = shared_reader(monkeypatch, history, original=original)
    root = original / "capture"
    asyncio.run(
        history.collect_day(
            SimpleNamespace(iiko_shared_read_sessions=True),
            SimpleNamespace(fingerprint="test-source"),
            date(2026, 9, 10),
            {k: v["request"] for k, v in manifest["reports"].items()},
            "approved",
            root,
            Event(),
            end=end,
        )
    )
    bundle = parse_review(root, "test-source", business_date=end or date(2026, 9, 10))
    assert set(bundle["reports"]) == KINDS
    assert bundle["manifest"]["session_mode"] == "shared"
    assert bundle["manifest"]["logout"] == "token_cached"
    assert bundle["manifest"]["business_date"] == (end or date(2026, 9, 10)).isoformat()
    assert events[-1] == "closed"
    assert events[0]["filters"]["OpenDate.Typed"]["to"] == (
        "2026-09-13T00:00:00" if end else "2026-09-11T00:00:00"
    )


@pytest.mark.parametrize(
    "state,error",
    [
        ("unknown", None),
        ("token_cached", IikoError("iiko_unavailable", "unavailable")),
    ],
)
def test_shared_history_failure_is_never_importable(review, monkeypatch, state, error):
    original, manifest = review
    events = shared_reader(monkeypatch, history, original=original, state=state, error=error)
    root = original / "capture"
    from app.sync_references import SyncError

    with pytest.raises((IikoError, SyncError)):
        asyncio.run(
            history.collect_day(
                configured_shared(),
                SimpleNamespace(fingerprint="test-source"),
                date(2026, 9, 10),
                {k: v["request"] for k, v in manifest["reports"].items()},
                "approved",
                root,
                Event(),
            )
        )
    assert events[-1] == "closed"
    saved = json.loads((root / "manifest.json").read_text())
    assert saved["errors"]
    assert saved["logout"] == state
    with pytest.raises(ValueError):
        parse_review(root, "test-source")


@pytest.mark.parametrize(
    "mode,state,accepted",
    [
        ("shared", "token_cached", True),
        ("shared", "unknown", False),
        ("standalone", "token_cached", False),
        (None, "token_cached", False),
    ],
)
def test_capture_import_requires_explicit_shared_mode(review, mode, state, accepted):
    root, manifest = review
    manifest.update(session_mode=mode, logout=state)
    (root / "manifest.json").write_text(json.dumps(manifest))
    if accepted:
        assert parse_review(root, "test-source")["reports"]
    else:
        with pytest.raises(ValueError, match="sales_incomplete"):
            parse_review(root, "test-source")


@pytest.mark.parametrize("state", ["token_cached", "unknown"])
def test_shared_drilldown_keeps_token_and_rejects_unknown(tmp_path, monkeypatch, state):
    events = shared_reader(monkeypatch, drilldown, state=state)
    root = tmp_path / "capture"
    call = drilldown.capture(SimpleNamespace(iiko_shared_read_sessions=True), {}, root)
    if state == "unknown":
        with pytest.raises(Exception, match="drilldown_logout_failed"):
            asyncio.run(call)
    else:
        raw, manifest = asyncio.run(call)
        assert json.loads(raw)["data"] == []
        assert manifest["session_mode"] == "shared"
        assert manifest["logout"] == "token_cached"
    assert events[-1] == "closed"


def test_shared_indicators_preserve_guards_and_recover_after_collector_unknown(monkeypatch):
    events = shared_reader(monkeypatch, indicators)
    monkeypatch.setattr(indicators.psycopg, "connect", lambda *a, **k: nullcontext(None))
    monkeypatch.setattr(indicators, "reference_lock", forbidden)
    monkeypatch.setattr(indicators, "shared_report_lock", lambda _: nullcontext())
    monkeypatch.setattr(indicators, "guard_requests", lambda *a: events.append("guard"))
    monkeypatch.setattr(indicators.httpx, "post", forbidden)
    settings = SimpleNamespace(
        iiko_shared_read_sessions=True,
        database_url=SimpleNamespace(get_secret_value=lambda: "unused"),
    )
    assert indicators.collect_reports(settings, [{}]) == [[]]
    assert events == ["guard", {}, "closed"]
    service = indicators.IndicatorService(settings)
    try:
        with pytest.raises(IikoError):
            service.licensed_report(
                lambda: (_ for _ in ()).throw(
                    IikoError("iiko_session_unknown", "unknown", outcome_unknown=True)
                )
            )
        assert service.licensed_report(lambda: "recovered") == "recovered"
        assert not service.session_unknown
    finally:
        service.close()


class ReachedSharedCapture(Exception):
    pass


def configured_shared():
    return SimpleNamespace(
        iiko_shared_read_sessions=True,
        database_url=SimpleNamespace(get_secret_value=lambda: "unused"),
    )


def test_shared_live_sales_does_not_preflight_logout(review, monkeypatch):
    _, manifest = review
    monkeypatch.setattr(live_sales.psycopg, "connect", lambda *a, **k: nullcontext(None))
    monkeypatch.setattr(live_sales, "reference_lock", forbidden)
    monkeypatch.setattr(live_sales, "shared_report_lock", lambda _: nullcontext())
    monkeypatch.setattr(
        live_sales, "configured_sources", lambda _: [SimpleNamespace(fingerprint="test-source")]
    )
    monkeypatch.setattr(live_sales, "read_policy", lambda _: SyncPolicy())
    monkeypatch.setattr(
        live_sales,
        "approved_templates",
        lambda _: ("approved", {k: v["request"] for k, v in manifest["reports"].items()}),
    )
    monkeypatch.setattr(live_sales.httpx, "post", forbidden)

    async def collect(*args):
        raise ReachedSharedCapture()

    monkeypatch.setattr(live_sales, "collect_day", collect)
    with pytest.raises(ReachedSharedCapture):
        live_sales.fetch_day(configured_shared(), date(2026, 9, 10))


def test_shared_drilldown_does_not_preflight_logout(monkeypatch):
    from uuid import UUID

    monkeypatch.setattr(drilldown, "stored_capture", lambda *a: None)
    monkeypatch.setattr(drilldown, "reference_lock", lambda _: nullcontext())
    monkeypatch.setattr(drilldown, "read_policy", lambda _: SyncPolicy())
    monkeypatch.setattr(
        drilldown, "configured_sources", lambda _: [SimpleNamespace(fingerprint="test-source")]
    )
    monkeypatch.setattr(drilldown, "query_for", lambda *a: {})
    monkeypatch.setattr(drilldown.httpx, "Client", forbidden)

    async def collect(*args):
        raise ReachedSharedCapture()

    monkeypatch.setattr(drilldown, "capture", collect)
    context = dict(
        report_id=UUID(int=1), ordinal=0, department_id=UUID(int=2), fingerprint="test-source"
    )
    with pytest.raises(ReachedSharedCapture):
        drilldown.load_capture(None, configured_shared(), context)


def test_shared_history_does_not_preflight_logout(tmp_path, monkeypatch):
    class Rows:
        def fetchall(self):
            return []

        def __iter__(self):
            return iter([])

    db = SimpleNamespace(execute=lambda *a: Rows())
    monkeypatch.setattr(history.fcntl, "flock", lambda *a: None)
    monkeypatch.setattr(history.psycopg, "connect", lambda *a, **k: nullcontext(db))
    monkeypatch.setattr(history, "reference_lock", lambda _: nullcontext())
    monkeypatch.setattr(
        history,
        "configured_sources",
        lambda _: [SimpleNamespace(id="primary", fingerprint="test-source")],
    )
    monkeypatch.setattr(history, "load_scope", lambda _: SimpleNamespace(empty=False))
    monkeypatch.setattr(history, "register_sources", lambda *a: None)
    monkeypatch.setattr(history, "approved_templates", lambda _: ("approved", {}))
    monkeypatch.setattr(history.httpx, "Client", forbidden)

    def collect(*args, **kwargs):
        raise ReachedSharedCapture()

    monkeypatch.setattr(history, "run_prefetched_history", collect)
    with pytest.raises(ReachedSharedCapture):
        history.synchronize_history(
            configured_shared(), date(2026, 9, 10), date(2026, 9, 12), Event(), directory=tmp_path
        )
