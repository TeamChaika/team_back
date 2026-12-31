from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from test_reference_sync import db as db

from app import scheduler


def test_daily_and_hourly_slots_use_local_calendar():
    daily = scheduler.Job("daily", "Test", 6)
    hourly = scheduler.Job("hourly", "Test", minute=10)
    now = datetime(2026, 9, 15, 2, 59, tzinfo=UTC)
    assert daily.slot(now).isoformat() == "2026-09-14T06:00:00+03:00"
    assert daily.slot(now + timedelta(minutes=1)).day == 15
    assert hourly.slot(now).isoformat() == "2026-09-15T05:10:00+03:00"


def test_sales_history_continues_after_each_prefetch_cleanup(monkeypatch, tmp_path):
    from app import sync_sales_history as history
    from app.import_sales_review import KINDS
    from app.services import sync_jobs

    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda _: False)
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    windows, published = [], []
    prepared_after = []
    monkeypatch.setattr(
        scheduler, "prepare_purchase_impact", lambda *_: prepared_after.append(len(published))
    )

    def capture(settings, first, last, capture_stop, **kwargs):
        windows.append((first, last))

        def publish(root, day):
            published.append(day)
            return {"status": "imported", "rows": dict.fromkeys(KINDS, 1)}

        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        return history.run_prefetched_history(
            days, {}, lambda *_: tmp_path, publish, lambda _: None, capture_stop
        )

    monkeypatch.setattr(history, "synchronize_history", capture)
    slot = datetime(2026, 9, 15, 2, tzinfo=scheduler.ZONE)
    scheduler.run_job(scheduler.Job("sales_history", "History", 2), slot, None, stop)
    assert len(windows) == 9
    assert len(set(published)) == 60
    assert published[0] == slot.date() - timedelta(days=60)
    assert published[-1] == slot.date() - timedelta(days=1)
    assert not stop.is_set()
    assert prepared_after == [60]


def test_manual_sales_lock_contention_at_last_window_does_not_repeat_first_56_days(
    monkeypatch, tmp_path
):
    from app import sync_sales_history as history
    from app.services import sync_jobs

    calls, prepared = [], []
    slot = datetime(2026, 12, 28, 2, tzinfo=scheduler.ZONE)
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda seconds: False)
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "prepare_purchase_impact", lambda *_: prepared.append(True))

    def capture(settings, first, last, capture_stop, **kwargs):
        calls.append((first, last))
        if len(calls) == 9:
            raise scheduler.SyncError("sync_already_running")
        return {"status": "succeeded"}

    monkeypatch.setattr(history, "synchronize_history", capture)
    scheduler.run_job(
        scheduler.Job("sales_history", "History", 2), slot, None, stop, namespace="manual"
    )
    assert len(calls) == 10
    assert len(set(calls[:9])) == 9
    assert calls[-1] == calls[-2] == (slot.date() - timedelta(days=4), slot.date() - timedelta(1))
    assert prepared == [True]


@pytest.mark.parametrize(
    "code,cancel,expected,waits",
    [
        ("sync_already_running", False, "sync_already_running", [1, 2, 4, 8]),
        ("sync_already_running", True, "scheduled_sync_interrupted", [1]),
        ("sales_history_already_running", False, "sales_history_already_running", []),
        ("sales_history_day_not_committed", False, "sales_history_day_not_committed", []),
    ],
)
def test_manual_sales_lock_retry_is_bounded_and_only_for_lock_denial(
    monkeypatch, tmp_path, code, cancel, expected, waits
):
    from app import sync_sales_history as history
    from app.services import sync_jobs

    calls, delays = [], []
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda seconds: delays.append(seconds) or cancel)
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)

    def capture(*args, **kwargs):
        calls.append(args[1])
        raise scheduler.SyncError(code)

    monkeypatch.setattr(history, "synchronize_history", capture)
    with pytest.raises(scheduler.SyncError, match=f"^{expected}$"):
        scheduler.run_job(
            scheduler.Job("sales", "Daily", 6), datetime.now(UTC), None, stop, namespace="manual"
        )
    assert delays == waits
    assert len(calls) == (1 if cancel else 1 + len(waits))


@pytest.mark.parametrize("job_key,expected_days", [("documents", 2), ("document_history", 60)])
def test_document_batch_prepares_once_after_all_days(monkeypatch, tmp_path, job_key, expected_days):
    from app import sync_invoices
    from app.services import sync_jobs

    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    completed, prepared_after = [], []

    def capture(settings, api, first, last, requests, stop, *, isolate_day):
        assert first == last and isolate_day and len(requests) == 4
        completed.append(first)
        return [{"status": "succeeded"} for request in requests]

    monkeypatch.setattr(sync_invoices, "synchronize_histories", capture)
    monkeypatch.setattr(
        scheduler, "prepare_purchase_impact", lambda *_: prepared_after.append(len(completed))
    )
    scheduler.run_job(
        scheduler.Job(job_key, "Documents"),
        datetime(2026, 10, 7, 10, tzinfo=scheduler.ZONE),
        None,
        Event(),
    )
    assert len(completed) == expected_days
    assert prepared_after == [expected_days]


def test_manual_document_lock_contention_retries_same_day_without_replaying_previous(
    monkeypatch, tmp_path
):
    from app import sync_invoices
    from app.services import sync_jobs

    calls, waits = [], []
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda seconds: waits.append(seconds))
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    monkeypatch.setattr(scheduler, "prepare_purchase_impact", lambda *_: None)

    def capture(*args, **kwargs):
        calls.append(args[2])
        if len(calls) == 2:
            raise scheduler.SyncError("sync_already_running")
        return [{"status": "succeeded"} for request in args[4]]

    monkeypatch.setattr(sync_invoices, "synchronize_histories", capture)
    slot = datetime.now(scheduler.ZONE)
    scheduler.run_job(scheduler.Job("documents", "Docs"), slot, None, stop, namespace="manual")
    assert calls == [slot.date() - timedelta(days=1), slot.date(), slot.date()]
    assert waits == [1]


def test_prepares_after_partial_batch_even_on_global_failure(monkeypatch, tmp_path):
    from app import sync_invoices
    from app.services import sync_jobs

    calls = []
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)

    def capture(*args, **kwargs):
        calls.append(args[2])
        if len(calls) == 2:
            raise scheduler.SyncError("reference_lock_busy")
        return [{"status": "succeeded"} for request in args[4]]

    monkeypatch.setattr(sync_invoices, "synchronize_histories", capture)
    monkeypatch.setattr(scheduler, "prepare_purchase_impact", lambda *_: calls.append("prices"))
    with pytest.raises(scheduler.SyncError, match="reference_lock_busy"):
        scheduler.run_job(scheduler.Job("documents", "Docs"), datetime.now(UTC), None, Event())
    assert len(calls) == 3 and calls[-1] == "prices"


@pytest.mark.parametrize(
    "failure", ["iiko_writeoffs_http_409", "iiko_transfers_department_access_http_409"]
)
def test_document_retry_is_durable_and_only_requests_the_missing_resource(
    db, monkeypatch, tmp_path, failure
):
    from app import sync_invoices
    from app.services import sync_jobs

    resource = failure.split("_")[1]
    job = scheduler.Job("document_history", "History", 3)
    monkeypatch.setattr(scheduler, "JOBS", (job,))
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    now = datetime.now(UTC)
    slot = job.slot(now)
    first = slot.date() - timedelta(days=59)
    calls, prepared = [], []

    def capture(settings, api, day, end, requests, stop, *, isolate_day):
        calls.append((day, [r.resource for r in requests]))
        return [
            {"status": "failed", "error_code": failure}
            if len(calls) == 1 and r.resource == resource
            else {"status": "succeeded"}
            for r in requests
        ]

    monkeypatch.setattr(sync_invoices, "synchronize_histories", capture)
    monkeypatch.setattr(
        scheduler, "prepare_purchase_impact", lambda *_: prepared.append(len(calls))
    )
    scheduler.run_due(db, None, Event(), now=now)
    assert len(calls) == 60 and prepared == [60]
    assert calls[-1][0] == slot.date()
    status, code, retry = db.execute(
        "SELECT status,error_code,next_retry_at FROM chaika.scheduled_sync_runs"
    ).fetchone()
    assert status == "failed" and code == failure
    assert retry > now + timedelta(hours=5)
    scheduler.run_due(db, None, Event(), now=now)
    assert len(calls) == 60
    db.execute(
        "UPDATE chaika.scheduled_sync_runs SET next_retry_at=now()-interval '1 hour',"
        "document_progress=jsonb_set(document_progress,%s,to_jsonb(now()-interval '1 hour'))",
        ([first.isoformat(), resource, "retry_at"],),
    )
    scheduler.run_due(db, None, Event(), now=now)
    assert calls[60:] == [(first, [resource])]
    status, progress = db.execute(
        "SELECT status,document_progress FROM chaika.scheduled_sync_runs"
    ).fetchone()
    assert status == "succeeded" and len(progress) == 60
    assert all(value is None for batch in progress.values() for value in batch.values())


def test_unresolved_export_is_retried_even_after_rolling_out_of_the_window():
    from app.document_schedule import plan

    slot = datetime.now(UTC)
    day = slot.date() - timedelta(days=59)
    retry = slot + timedelta(hours=6)
    state = {
        day.isoformat(): {
            "incoming_invoices": None,
            "writeoffs": {"code": "iiko_writeoffs_http_409", "retry_at": retry.isoformat()},
        }
    }
    tomorrow = slot + timedelta(days=1)
    start = day + timedelta(days=1)
    days, waiting, saved = plan("document_history", start, tomorrow.date(), state, False, slot)
    assert len(days) == 60 and day not in days and len(waiting) == 1
    assert list(saved[day.isoformat()]) == ["writeoffs"]
    days, waiting, _ = plan("document_history", start, tomorrow.date(), saved, True, retry)
    assert days[day] == ["writeoffs"] and not waiting


def test_interrupted_slot_resumes_and_new_slot_refreshes_complete_dates():
    from app.document_schedule import RESOURCES, plan

    now = datetime.now(UTC)
    last = now.date()
    first = last - timedelta(days=1)
    state = {first.isoformat(): dict.fromkeys(RESOURCES)}
    days, waiting, saved = plan("documents", first, last, state, True, now)
    assert days[first] == [] and days[last] == list(RESOURCES)
    assert not waiting and saved == state
    days, waiting, saved = plan("documents", first, last, state, False, now)
    assert days[first] == days[last] == list(RESOURCES)
    assert not waiting and not saved


def test_preparation_failure_keeps_source_sync_success_but_retry_job_fails(monkeypatch, caplog):
    from app import (
        purchase_impact_precompute,
        purchase_prices_precompute,
        purchase_receipts_precompute,
    )

    monkeypatch.setattr(
        purchase_receipts_precompute, "ensure_prepared", lambda *a, **kw: {"status": "ready"}
    )

    monkeypatch.setattr(
        purchase_prices_precompute, "ensure_prepared", lambda *a, **kw: {"status": "ready"}
    )

    def fail(*args, **kwargs):
        raise ValueError("private connection details")

    monkeypatch.setattr(purchase_impact_precompute, "ensure_prepared", fail)
    scheduler.prepare_purchase_impact(None, Event())
    assert "ValueError" in caplog.text and "private connection" not in caplog.text
    with pytest.raises(ValueError):
        scheduler.prepare_purchase_impact(None, Event(), strict=True)


def test_stopped_preparation_does_not_start_and_busy_job_retries(monkeypatch):
    from app import (
        purchase_impact_precompute,
        purchase_prices_precompute,
        purchase_receipts_precompute,
    )

    monkeypatch.setattr(
        purchase_receipts_precompute, "ensure_prepared", lambda *a, **kw: {"status": "ready"}
    )

    monkeypatch.setattr(
        purchase_prices_precompute, "ensure_prepared", lambda *a, **kw: {"status": "ready"}
    )

    calls = []
    monkeypatch.setattr(
        purchase_impact_precompute,
        "ensure_prepared",
        lambda *args, **kwargs: calls.append(1) or {"status": "busy"},
    )
    stop = Event()
    stop.set()
    scheduler.prepare_purchase_impact(None, stop)
    assert not calls
    with pytest.raises(scheduler.SyncError, match="purchase_impact_preparation_busy"):
        scheduler.prepare_purchase_impact(None, Event(), strict=True)
    assert calls == [1]


@pytest.mark.parametrize("strict", [False, True])
def test_price_preparation_failure_still_attempts_weekly_impact(monkeypatch, strict, caplog):
    from app import (
        purchase_impact_precompute,
        purchase_prices_precompute,
        purchase_receipts_precompute,
    )

    monkeypatch.setattr(
        purchase_receipts_precompute, "ensure_prepared", lambda *a, **kw: {"status": "ready"}
    )

    calls = []

    def prices(*args, **kwargs):
        calls.append("prices")
        raise ValueError("private database details")

    monkeypatch.setattr(purchase_prices_precompute, "ensure_prepared", prices)
    monkeypatch.setattr(
        purchase_impact_precompute,
        "ensure_prepared",
        lambda *a, **kw: calls.append("impact") or {"status": "ready"},
    )
    if strict:
        with pytest.raises(ValueError):
            scheduler.prepare_purchase_impact(None, Event(), strict=True)
    else:
        scheduler.prepare_purchase_impact(None, Event())
    assert calls == ["prices", "impact"]
    assert "private database details" not in caplog.text


def test_capture_stop_observes_shutdown_without_stopping_other_captures():
    stop = Event()
    first, second = scheduler.CaptureStop(stop), scheduler.CaptureStop(stop)
    first.set()
    assert first.is_set() and not second.is_set() and not stop.is_set()
    stop.set()
    assert second.is_set()


def test_completed_slot_not_repeated_after_restart_and_failed_slot_retried(db, monkeypatch):
    job = scheduler.Job("test", "Test", 6)
    monkeypatch.setattr(scheduler, "JOBS", (job,))
    calls = []
    now = datetime.now(UTC)

    def fail(*_):
        calls.append(1)
        raise ValueError("private credentials")

    scheduler.run_due(db, None, Event(), now=now, execute=fail)
    row = db.execute("SELECT status,attempts,error_code FROM chaika.scheduled_sync_runs").fetchone()
    assert row[0] == "failed" and row[1] == 1 and "private" not in row[2]
    scheduler.run_due(db, None, Event(), now=now, execute=fail)
    assert len(calls) == 1
    db.execute("UPDATE chaika.scheduled_sync_runs SET next_retry_at=now()-interval '1 hour'")
    scheduler.run_due(db, None, Event(), now=now, execute=lambda *_: calls.append(2))
    scheduler.run_due(db, None, Event(), now=now, execute=fail)
    assert calls == [1, 2]
    assert db.execute("SELECT status,attempts FROM chaika.scheduled_sync_runs").fetchone() == (
        "succeeded",
        2,
    )


def test_catalog_and_recipes_have_independent_schedules():
    jobs = {job.key: job for job in scheduler.JOBS}
    assert "inventory" not in jobs
    assert jobs["products"].hour is None and jobs["products"].minute == 40
    assert jobs["assembly_charts"].hour == 5 and jobs["assembly_charts"].minute == 0


def test_recipe_job_does_not_refresh_document_catalog(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from app import sync_inventory
    from app.documents import catalog_sync
    from app.services import sync_jobs

    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    loader, catalogs, prepare = Mock(), Mock(), Mock()
    monkeypatch.setattr(sync_inventory, "synchronize_inventory", loader)
    monkeypatch.setattr(catalog_sync, "refresh_after_inventory", catalogs)
    monkeypatch.setattr(scheduler, "prepare_purchase_impact", prepare)
    scheduler.run_job(
        scheduler.Job("assembly_charts", "Техкарты"),
        datetime(2026, 10, 25, 5, tzinfo=scheduler.ZONE),
        None,
        Event(),
    )
    assert loader.call_args.kwargs == {"job": "assembly_charts"}
    catalogs.assert_not_called()
    prepare.assert_called_once()
