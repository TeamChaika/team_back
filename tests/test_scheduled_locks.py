"""Exercise the actual scheduled loaders against a disposable PostgreSQL lock."""

import os
from contextlib import ExitStack
from datetime import datetime, timedelta
from importlib import import_module
from threading import Event
from types import SimpleNamespace

import psycopg
import pytest
from pydantic import SecretStr
from test_reference_sync import bundle as bundle
from test_reference_sync import db as db

from app import scheduler, sync_references
from app.services import sync_jobs
from app.sync_references import LOCK_ID, SyncError, reference_lock, shared_report_lock
from app.sync_scope import SyncScope

NOW = datetime(2026, 9, 12, 12, tzinfo=scheduler.ZONE)


@pytest.fixture
def runner(db, monkeypatch, tmp_path):
    settings = SimpleNamespace(
        database_url=SecretStr(os.environ["CHAIKA_TEST_DATABASE_URL"]),
        model_copy=lambda **_: settings,
    )
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "prepare_purchase_impact", lambda *_: None)
    stop = Event()

    def run(key, *, manual=False):
        job = next(item for item in scheduler.JOBS if item.key == key)
        scheduler.run_job(
            job, job.slot(NOW), settings, stop, namespace="manual" if manual else "scheduled"
        )

    return run, stop


@pytest.fixture
def blocker(db, runner, monkeypatch):
    _, stop = runner
    waits = []
    with ExitStack() as locks:
        def release(delay):
            assert 0 < delay <= 0.25
            waits.append(delay)
            locks.close()
            return False

        monkeypatch.setattr(stop, "wait", release)
        yield locks, waits


@pytest.mark.parametrize(
    "key,module,steps",
    [
        ("events", "sync_event_history", 1),
        ("balances", "sync_store_balances", 1),
        ("money_balances", "sync_counteragent_balances", 1),
        ("assembly_charts", "sync_inventory", 1),
        ("cash_shifts", "sync_cash_shifts", 9),
        ("documents", "sync_invoices", 2),
        ("document_history", "sync_invoices", 60),
        ("sales", "sync_sales_history", 1),
        ("sales_history", "sync_sales_history", 9),
    ],
)
def test_busy_last_batch_waits_in_place(
    db, runner, blocker, bundle, monkeypatch, key, module, steps
):
    run, stop = runner
    locks, waits = blocker
    loader = import_module("app." + module)
    monkeypatch.setattr(loader, "configured_sources", lambda _: bundle[0])
    if key == "events":
        monkeypatch.setattr(loader, "active_sources", lambda *_: [])
    if key.startswith("sales"):
        # The scheduler makes a separate pacing pause between sales batches.
        release = stop.wait
        monkeypatch.setattr(stop, "wait", lambda s: False if s == 1 else release(s))
    calls = []

    def scope(connection):
        assert connection.autocommit
        assert not db.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK_ID,)).fetchone()[0]
        calls.append("acquired")
        return SyncScope(frozenset())

    # Only the last batch encounters a concurrent reader. Hold it before
    # acquiring, never while the previous exclusive batch is still active.
    def lock(connection):
        if len(calls) == steps - 1 and not waits:
            locks.enter_context(shared_report_lock(db))
        return reference_lock(connection)

    monkeypatch.setattr(loader, "reference_lock", lock)
    monkeypatch.setattr(loader, "load_scope", scope)
    run(key)
    assert len(calls) == steps
    assert len(waits) == 1


@pytest.mark.parametrize("key", ["purchase_morning", "purchase_history"])
def test_stock_waits_only_for_missing_timestamp(db, runner, blocker, bundle, monkeypatch, key):
    from app import purchase_stock_capture as stock
    from app import sync_store_balances as loader

    run, _ = runner
    locks, waits = blocker
    points = [NOW.replace(tzinfo=None)]
    if key == "purchase_history":
        points.append(points[0] - timedelta(days=1))
    monkeypatch.setattr(stock, "_missing", lambda *_: points)
    monkeypatch.setattr(stock, "_receipts", lambda *_: [])
    monkeypatch.setattr(stock, "load_scope", lambda _: SyncScope(None))
    monkeypatch.setattr(loader, "configured_sources", lambda _: bundle[0])
    monkeypatch.setattr(loader, "load_scope", lambda _: SyncScope(frozenset()))
    calls = []

    def capture(settings, query):
        calls.append(query.timestamp)
        if query.timestamp == points[-1]:
            locks.enter_context(shared_report_lock(db))
        return loader.synchronize_store_balances(settings, query)

    monkeypatch.setattr(stock, "synchronize_store_balances", capture)
    run(key)
    assert calls == points
    assert len(waits) == 1


def test_filter_publication_waits_without_another_olap_read(db, runner, blocker, monkeypatch):
    from app import sync_indicator_filters as filters

    run, _ = runner
    locks, waits = blocker
    events = []
    rows = [{"OrderType": "synthetic"}]

    def collect(*_):
        events.append("read")
        locks.enter_context(shared_report_lock(db))
        return [rows]

    def publish(connection, field, start, end, result, **kwargs):
        assert result is rows and kwargs["expected_scope"].revision == 37
        events.append("publish")
        return 1

    actual = filters.synchronize_filters
    monkeypatch.setattr(filters, "FILTERS", {"order_type": filters.FILTERS["order_type"]})
    monkeypatch.setattr(filters, "load_scope", lambda _: SyncScope(None, revision=37))
    monkeypatch.setattr(filters, "_publish_filter_locked", publish)
    monkeypatch.setattr(filters, "synchronize_filters", lambda *a: actual(*a, collect=collect))
    run("indicator_filters")
    assert events == ["read", "publish"]
    assert len(waits) == 1


def test_references_can_wait_between_loaders_without_restarting(db, runner, blocker, monkeypatch):
    run, _ = runner
    locks, waits = blocker
    stages = ("references", "employees", "employee_roles", "dictionaries", "accounts")
    calls = []

    def stage(key):
        def load(settings, *_):
            if key == "accounts":
                locks.enter_context(shared_report_lock(db))
            with (
                psycopg.connect(settings.database_url.get_secret_value(), autocommit=True) as conn,
                reference_lock(conn),
            ):
                calls.append(key)
        return load

    for key in stages:
        module = import_module("app.sync_" + key)
        name = "synchronize" if key == "references" else "synchronize_" + key
        monkeypatch.setattr(module, name, stage(key))
    run("references")
    assert tuple(calls) == stages
    assert len(waits) == 1


def test_report_waits_for_exclusive_lock_before_any_delivery(db, runner, blocker, monkeypatch):
    from app import low_markup_delivery

    run, _ = runner
    locks, waits = blocker
    events = []

    def read(settings, *_):
        events.append("started")
        with (
            psycopg.connect(settings.database_url.get_secret_value(), autocommit=True) as conn,
            shared_report_lock(conn),
        ):
            events.append("read")

    monkeypatch.setattr(low_markup_delivery, "run_reports", read)
    locks.enter_context(reference_lock(db))
    run("low_markup")
    assert events == ["started", "read"] and len(waits) == 1


@pytest.mark.parametrize("key", ["sales", "documents"])
def test_busy_error_inside_loader_is_never_replayed(runner, monkeypatch, key):
    run, stop = runner
    calls = []
    monkeypatch.setattr(stop, "wait", lambda _: False)

    def entered(settings, *_args, **_kwargs):
        with (
            psycopg.connect(settings.database_url.get_secret_value(), autocommit=True) as conn,
            reference_lock(conn),
        ):
            calls.append("inside")
            raise SyncError("sync_already_running")

    if key == "sales":
        monkeypatch.setattr("app.sync_sales_history.synchronize_history", entered)
    else:
        monkeypatch.setattr("app.sync_invoices.synchronize_histories", entered)
    with pytest.raises(SyncError, match="sync_already_running"):
        run(key)
    assert calls == ["inside"]


@pytest.mark.parametrize("key", ["sales", "documents", "events"])
def test_busy_timeout_is_not_multiplied_by_outer_retries(
    db, runner, monkeypatch, bundle, key
):
    from app import sync_event_history as events

    run, stop = runner
    elapsed = 0

    def advance(delay):
        nonlocal elapsed
        elapsed += delay
        assert elapsed <= 15
        return False

    monkeypatch.setattr(stop, "wait", advance)
    monkeypatch.setattr(sync_references, "monotonic", lambda: elapsed, raising=False)

    def load(settings, *args, **kwargs):
        def read(*_):
            with (
                psycopg.connect(settings.database_url.get_secret_value(), autocommit=True) as conn,
                reference_lock(conn),
            ):
                pytest.fail("Busy work started")

        if key == "events":
            rms = bundle[0][1]
            return events.run_history(
                [rms], [NOW.date()], {rms.id: {}}, read, lambda _: None, stop
            )
        return read()

    names = {
        "sales": "app.sync_sales_history.synchronize_history",
        "documents": "app.sync_invoices.synchronize_histories",
        "events": "app.sync_event_history.synchronize_history",
    }
    monkeypatch.setattr(names[key], load)
    with shared_report_lock(db), pytest.raises(SyncError, match="^sync_already_running$"):
        run(key)
    assert elapsed == 15


def test_scheduled_policy_is_local_and_restored_even_on_error(db, runner, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    run, stop = runner
    monkeypatch.setattr(stop, "wait", lambda *_: pytest.fail("unexpected manual wait"))

    def manual(settings, *_):
        assert not sync_references.scheduled_lock_wait_enabled()
        with (
            psycopg.connect(settings.database_url.get_secret_value(), autocommit=True) as conn,
            pytest.raises(SyncError, match="sync_already_running"),
            reference_lock(conn),
        ):
            pytest.fail("held by another connection")

    def scheduled(settings, *_):
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(manual, settings).result(timeout=5)
        run("balances", manual=True)
        assert sync_references.scheduled_lock_wait_enabled()
        raise SyncError("transport_failure")

    monkeypatch.setattr("app.sync_store_balances.synchronize_store_balances", manual)
    monkeypatch.setattr(
        "app.sync_counteragent_balances.synchronize_counteragent_balances", scheduled
    )
    with shared_report_lock(db), pytest.raises(SyncError, match="transport_failure"):
        run("money_balances")
    assert not sync_references.scheduled_lock_wait_enabled()


def test_daily_events_wait_before_fetch_and_keep_http_retry(db, runner, blocker, monkeypatch):
    from test_event_history import DAYS, SOURCES, result

    from app import sync_event_history as events

    run, stop = runner
    locks, waits = blocker
    calls = []
    release = stop.wait

    def pause(seconds):
        if seconds == 5:
            waits.append(seconds)
            return False
        return release(seconds)

    def history(settings, *_args, **_kwargs):
        def read(source_id, day):
            with (
                psycopg.connect(settings.database_url.get_secret_value(), autocommit=True) as conn,
                reference_lock(conn),
            ):
                calls.append((source_id, day))
                if len(calls) == 1:
                    raise SyncError("events_http_503")
                return result(source_id, day)

        return events.run_history(SOURCES[:1], DAYS[:2], {"one": {}}, read, lambda _: None, stop)

    monkeypatch.setattr(events, "synchronize_history", history)
    monkeypatch.setattr(stop, "wait", pause)
    locks.enter_context(shared_report_lock(db))
    run("events")
    assert waits == [0.25, 5]
    assert calls == [("one", DAYS[0]), ("one", DAYS[0]), ("one", DAYS[1])]


def test_cancelled_shared_read_releases_session_lock(db, runner, monkeypatch):
    run, stop = runner
    acquire = sync_references._try_lock

    def cancel_after_acquire(connection, query):
        assert acquire(connection, query)
        stop.set()
        return True

    def read(settings, *_):
        with psycopg.connect(settings.database_url.get_secret_value(), autocommit=True) as conn:
            with (
                pytest.raises(SyncError, match="scheduled_sync_interrupted"),
                shared_report_lock(conn),
            ):
                pytest.fail("cancelled report was started")
            # Verify release before close, even if a pool might retain the session.
            assert db.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK_ID,)).fetchone()[0]

    monkeypatch.setattr("app.low_markup_delivery.run_reports", read)
    monkeypatch.setattr(sync_references, "_try_lock", cancel_after_acquire)
    run("low_markup")


def test_event_checkpoint_keeps_completed_dates_after_a_global_lock_timeout(
    runner, monkeypatch
):
    from test_event_history import DAYS, SOURCES, result

    from app import sync_event_history as events

    run, stop = runner
    coverage = {"one": {}, "two": {}}
    checkpoints = []
    calls = []

    def history(*_args, **_kwargs):
        def read(source_id, day):
            calls.append((source_id, day))
            if day == DAYS[1]:
                raise SyncError("sync_already_running")
            return result(source_id, day)

        return events.run_history(SOURCES, DAYS, coverage, read, checkpoints.append, stop)

    monkeypatch.setattr(events, "synchronize_history", history)
    monkeypatch.setattr(stop, "wait", lambda *_: pytest.fail("second lock retry loop"))
    with pytest.raises(SyncError, match="sync_already_running"):
        run("events")
    last = checkpoints[-1]
    assert calls == [("one", DAYS[0]), ("two", DAYS[0]), ("one", DAYS[1])]
    assert last["status"] == "failed"
    assert [s["status"] for s in last["sources"]] == ["failed", "interrupted"]
    assert all(s["counts"]["completed_days"] == 1 for s in last["sources"])
    assert all(s["counts"]["next_date"] == str(DAYS[1]) for s in last["sources"])
