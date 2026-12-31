"""Only scheduled catalog acquisition can wait. No real iiko or document calls."""

import logging
import os
from contextlib import ExitStack
from datetime import datetime
from threading import Event
from types import SimpleNamespace

import psycopg
import pytest
from pydantic import SecretStr
from test_reference_sync import bundle as bundle
from test_reference_sync import db as db

from app import scheduler, sync_inventory, sync_references
from app.documents import catalog_sync
from app.services import sync_jobs
from app.sync_references import LOCK_ID, SyncError, reference_lock, shared_report_lock
from app.sync_scope import SyncScope

SLOT = datetime(2026, 12, 29, 22, 40, tzinfo=scheduler.ZONE)
JOB = scheduler.Job("products", "Products", minute=40)


@pytest.fixture
def catalog(db, bundle, monkeypatch, tmp_path):
    # The db fixture validates the isolated test URL. Exercise the actual
    # inventory connection, stop at the scope gate before any iiko request.
    url = os.environ["CHAIKA_TEST_DATABASE_URL"]
    settings = SimpleNamespace(database_url=SecretStr(url))
    monkeypatch.setattr(scheduler, "JOBS", (JOB,))
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    monkeypatch.setattr(sync_inventory, "configured_sources", lambda _: bundle[0])
    events = []

    def scope(connection):
        assert connection.autocommit
        assert not db.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK_ID,)).fetchone()[0]
        events.append("acquired")
        return SyncScope(frozenset())

    monkeypatch.setattr(sync_inventory, "load_scope", scope)
    monkeypatch.setattr(catalog_sync, "refresh_after_inventory", lambda: events.append("catalogs"))
    monkeypatch.setattr(scheduler, "prepare_purchase_impact", lambda *_: events.append("prices"))
    return settings, events


def slot_state(db):
    return db.execute(
        "SELECT status,attempts,error_code,next_retry_at IS NOT NULL "
        "FROM chaika.scheduled_sync_runs WHERE job='products' AND slot=%s",
        (SLOT,),
    ).fetchone()


def test_short_report_lock_does_not_consume_a_scheduler_attempt(
    db, catalog, monkeypatch, caplog
):
    settings, events = catalog
    stop = Event()
    waits = []
    with ExitStack() as readers:
        report = readers.enter_context(
            psycopg.connect(
                os.environ["CHAIKA_TEST_DATABASE_URL"],
                autocommit=True,
                application_name="chaika-indicators",
            )
        )
        readers.enter_context(shared_report_lock(report))

        def release_after_poll(seconds):
            assert not events
            assert 0 < seconds <= 1
            waits.append(seconds)
            # Other readers may proceed while the scheduler is waiting.
            with shared_report_lock(db):
                pass
            if len(waits) == 2:
                readers.close()
            return False

        monkeypatch.setattr(stop, "wait", release_after_poll)
        with caplog.at_level(logging.INFO):
            scheduler.run_due(db, settings, stop, now=SLOT)
        assert slot_state(db) == ("succeeded", 1, None, False)
    assert len(waits) == 2
    assert "chaika-indicators" in caplog.text
    scheduler.run_due(db, settings, stop, now=SLOT)
    assert events == ["acquired", "catalogs", "prices"]
    with reference_lock(db):
        pass


def test_shutdown_while_waiting_does_not_start_the_catalog(db, catalog, monkeypatch):
    settings, events = catalog
    stop = Event()

    def cancel(_seconds):
        stop.set()
        return True

    monkeypatch.setattr(stop, "wait", cancel)
    with shared_report_lock(db), pytest.raises(SyncError, match="scheduled_sync_interrupted"):
        scheduler.run_job(JOB, SLOT, settings, stop)
    assert events == []


def test_manual_products_still_return_busy_immediately(db, catalog, monkeypatch):
    settings, events = catalog
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda _: pytest.fail("manual job waited"))
    with shared_report_lock(db), pytest.raises(SyncError, match="sync_already_running"):
        scheduler.run_job(JOB, SLOT, settings, stop, namespace="manual")
    assert events == []


def test_error_after_catalog_acquisition_is_not_replayed(catalog, monkeypatch):
    settings, events = catalog

    def fail(_db):
        events.append("entered")
        raise SyncError("sync_already_running")

    monkeypatch.setattr(sync_inventory, "load_scope", fail)
    with pytest.raises(SyncError, match="sync_already_running"):
        scheduler.run_job(JOB, SLOT, settings, Event())
    assert events == ["entered"]


def test_persistent_lock_keeps_fallback_and_hides_unknown_holder(
    db, catalog, monkeypatch, caplog
):
    settings, events = catalog
    stop = Event()
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds
        assert elapsed <= 15
        return False

    monkeypatch.setattr(stop, "wait", advance)
    monkeypatch.setattr(sync_references, "monotonic", lambda: elapsed)
    db.execute("SET LOCAL application_name='private-caller-test'")
    with reference_lock(db), caplog.at_level(logging.INFO):
        scheduler.run_due(db, settings, stop, now=SLOT)
    assert 14.99 <= elapsed <= 15
    assert slot_state(db) == ("failed", 1, "sync_already_running", True)
    assert events == []
    assert "private-caller-test" not in caplog.text
    assert "other-exclusive" in caplog.text


def test_already_stopping_never_starts_a_free_catalog(catalog):
    settings, events = catalog
    stop = Event()
    stop.set()
    with pytest.raises(SyncError, match="scheduled_sync_interrupted"):
        scheduler.run_job(JOB, SLOT, settings, stop)
    assert events == []


def test_cancellation_after_acquisition_releases_the_lock(db, catalog, monkeypatch):
    settings, events = catalog
    stop = Event()

    acquire = sync_references._try_lock

    def concurrent_stop(connection, query):
        assert acquire(connection, query)
        stop.set()
        return True

    monkeypatch.setattr(sync_references, "_try_lock", concurrent_stop)
    with pytest.raises(SyncError, match="scheduled_sync_interrupted"):
        scheduler.run_job(JOB, SLOT, settings, stop)
    monkeypatch.setattr(sync_references, "_try_lock", acquire)
    with reference_lock(db):
        assert events == []
