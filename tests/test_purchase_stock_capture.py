"""Synthetic, loopback-only accounting-time and late receipt regression tests."""

from datetime import UTC, date, datetime, timedelta
from threading import Event
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest
from psycopg.types.json import Jsonb
from test_low_markup_postgres import VENUE
from test_low_markup_postgres import database as database

from app import purchase_stock_capture as stock
from app import scheduler
from app.services import sync_jobs
from app.sync_references import SyncError

NOW = datetime(2026, 12, 22, 6, 10, tzinfo=UTC)
DAY = date(2026, 12, 22)
TODAY = datetime(2026, 12, 22, 9)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-12-17T09:00:00", "2026-12-17T08:59:59"),
        ("2026-12-17T09:00:00.500000", "2026-12-17T09:00:00"),
        ("2026-12-17T06:00:00+00:00", "2026-12-17T08:59:59"),
        ("2026-12-17", "2026-12-16T23:59:59"),
    ],
)
def test_pre_receipt_second_is_local_and_strictly_earlier(raw, expected):
    assert stock.before_receipt(raw) == datetime.fromisoformat(expected)


def test_no_future_stock_and_no_approximate_half_hour():
    before_open = NOW.replace(hour=5, minute=59, second=59)
    points = stock._targets(before_open, [("2026-12-22T09:00:00", before_open)])
    assert list(points) == [TODAY - timedelta(days=1)]
    assert list(stock._targets(NOW.replace(minute=0), [])) == [TODAY]


def test_new_backdated_posting_refreshes_later_dates_without_reordering_them():
    late = NOW - timedelta(minutes=5)
    before = datetime(2026, 12, 16, 8, 59, 59)
    after = datetime(2026, 12, 17, 8, 59, 59)
    untouched = datetime(2026, 12, 15, 8, 59, 59)
    points = stock._targets(
        NOW,
        [
            ("2026-12-17T09:00:00", NOW - timedelta(days=5)),
            ("2026-12-15T09:00:00", NOW - timedelta(days=7)),
            ("2026-12-16T09:00:00", NOW - timedelta(days=6)),
            ("2026-12-16T09:00:00", late),
        ],
    )
    assert list(points) == [TODAY, before, after, untouched]
    assert points[before] == points[after] == points[TODAY] == late
    assert points[untouched] == NOW - timedelta(days=7)


def test_scheduler_prioritizes_0900_and_defers_hourly_history(monkeypatch, tmp_path):
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    capture = Mock()
    monkeypatch.setattr(stock, "capture", capture)
    settings, stop = object(), Event()
    morning, history = scheduler.JOBS[0], scheduler.JOBS[-1]
    assert morning.key == "purchase_morning"
    assert morning.slot(NOW).astimezone(UTC) == NOW.replace(minute=0)
    assert history.key == "purchase_history"
    assert history.hour is None
    scheduler.run_job(morning, morning.slot(NOW), settings, stop)
    capture.assert_called_once_with(settings, stop, day=DAY)
    scheduler.run_job(history, history.slot(NOW), settings, stop)
    capture.assert_called_with(settings, stop, day=None)


def test_tenant_does_not_schedule_or_run_primary_stock_queries(monkeypatch, tmp_path):
    monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
    monkeypatch.setattr(sync_jobs, "ROOT", tmp_path)
    tenant_jobs = {job.key for job in scheduler._schedule()}
    assert "balances" in tenant_jobs
    assert not tenant_jobs.intersection({"purchase_morning", "purchase_history"})
    with pytest.raises(SyncError, match="purchase_stock_primary_only"):
        scheduler.run_job(scheduler.Job("purchase_morning", "Stock"), NOW, None, Event())


def test_document_import_precedes_history_even_on_a_busy_slot(monkeypatch):
    from app import support_background

    calls = []

    def run(job, slot, *_):
        calls.append(job.key)
        if job.key == "sales":
            raise SyncError("synthetic_sales_error")

    monkeypatch.setattr(support_background, "capture_failure", Mock())
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = None
    at = datetime(2026, 12, 22, 8, 35, tzinfo=stock.MOSCOW)
    scheduler.run_due(db, None, Event(), now=at, execute=run)
    for imported in ("documents", "document_history", "sales"):
        assert calls.index(imported) < calls.index("purchase_history")
    by_key = {job.key: job for job in scheduler.JOBS}
    assert by_key["documents"].slot(at) < by_key["purchase_history"].slot(at) == at
    assert by_key["document_history"].slot(at).date() == at.date()


@pytest.fixture
def inventory(database, monkeypatch):
    db, settings = database
    db.execute(
        "CREATE TABLE chaika.incoming_invoices (source_id text,id uuid,status text,"
        "date_incoming text,processed_first_seen_at timestamptz,paired_first_seen_at timestamptz,"
        "first_seen_at timestamptz,last_seen_at timestamptz,default_store_id uuid);"
        "CREATE TABLE chaika.purchase_digest_receipt_pairs (source_id text,incoming_id uuid,"
        "first_paired_at timestamptz);"
        "CREATE TABLE chaika.store_balance_reports (source_id text,accounting_timestamp timestamp,"
        "last_seen_at timestamptz,covered_store_ids uuid[],last_snapshot_id int DEFAULT 1,"
        "PRIMARY KEY(source_id,accounting_timestamp));"
        "CREATE TABLE chaika.raw_snapshots(id int,run_id int);"
        "CREATE TABLE chaika.sync_runs(id int,counts jsonb);"
        "INSERT INTO chaika.raw_snapshots VALUES(1,1),(2,2);"
        "INSERT INTO chaika.sync_runs VALUES(1,'{}');"
    )
    calls = []

    def publish(config, query):
        assert config is settings
        calls.append(query.timestamp)
        db.execute(
            "INSERT INTO chaika.store_balance_reports VALUES ('primary',%s,%s,NULL) "
            "ON CONFLICT(source_id,accounting_timestamp) DO UPDATE SET "
            "last_seen_at=EXCLUDED.last_seen_at,covered_store_ids=NULL,last_snapshot_id=1",
            (query.timestamp, NOW),
        )

    monkeypatch.setattr(stock, "synchronize_store_balances", publish)
    return db, settings, calls


def test_catch_up_after_pairing_and_skip_unchanged_imports(inventory):
    db, settings, calls = inventory
    db.execute(
        "INSERT INTO chaika.incoming_invoices VALUES "
        "('primary',%s,'PROCESSED','2026-12-17T09:00:00',NULL,NULL,%s,%s,NULL),"
        "('primary',%s,'NEW','2026-12-18T09:00:00',NULL,NULL,%s,%s,NULL)",
        (UUID(int=7), NOW - timedelta(days=5), NOW, UUID(int=8), NOW, NOW),
    )
    db.execute(
        "INSERT INTO chaika.store_balance_reports VALUES "
        "('primary','2026-12-17 08:59:59',%s,NULL),"
        "('primary','2026-12-22 08:30:00',%s,NULL)",
        (NOW - timedelta(days=4), NOW),
    )
    stop = Event()
    stock.capture(settings, stop, now=NOW, day=DAY)
    stock.capture(settings, stop, now=NOW)
    assert calls == [TODAY]
    db.execute(
        "INSERT INTO chaika.purchase_digest_receipt_pairs VALUES ('primary',%s,%s)",
        (UUID(int=7), NOW - timedelta(hours=1)),
    )
    stock.capture(settings, stop, now=NOW)
    assert calls == [TODAY, datetime(2026, 12, 17, 8, 59, 59)]
    db.execute("UPDATE chaika.incoming_invoices SET last_seen_at=%s", (NOW + timedelta(hours=1),))
    stock.capture(settings, stop, now=NOW + timedelta(hours=1))
    assert len(calls) == 2


def test_repeated_timestamps_batch_limit_disabled_scope_and_manual_run(inventory):
    db, settings, calls = inventory
    db.execute(
        "INSERT INTO chaika.incoming_invoices SELECT 'primary',gen_random_uuid(),'PROCESSED',"
        "'2026-12-'||d||'T09:00:00',NULL,NULL,%s,%s,NULL "
        "FROM generate_series(10,20) d CROSS JOIN generate_series(1,10) n",
        (NOW - timedelta(days=1), NOW),
    )
    stop = Event()
    stock.capture(settings, stop, now=NOW.replace(hour=5), day=DAY)
    assert calls == [TODAY - timedelta(days=1)]
    calls.clear()
    stock.capture(settings, stop, now=NOW)
    assert len(calls) == len(set(calls)) == stock.MAX_CAPTURES
    assert calls[0] == TODAY
    db.execute("ALTER TABLE chaika.corporate_nodes ADD COLUMN parent_id uuid")
    db.execute("CREATE TABLE chaika.stores(id uuid,source_id text,parent_id uuid)")
    db.execute(
        "INSERT INTO chaika.operation_settings VALUES (true,1,%s,%s,NULL)",
        (Jsonb({"sync": {"mode": "selected", "department_ids": []}}), NOW),
    )
    stock.capture(settings, stop, now=NOW)
    assert len(calls) == stock.MAX_CAPTURES


def test_reenabled_warehouse_refreshes_carried_stock_without_collecting_other_dates(inventory):
    db, settings, calls = inventory
    store = UUID(int=992)
    db.execute("ALTER TABLE chaika.corporate_nodes ADD COLUMN parent_id uuid")
    db.execute("CREATE TABLE chaika.stores(id uuid,source_id text,parent_id uuid)")
    db.execute("INSERT INTO chaika.stores VALUES (%s,'primary',%s)", (store, VENUE))
    db.execute(
        "INSERT INTO chaika.operation_settings VALUES (true,2,%s,%s,NULL)",
        (Jsonb({"sync": {"mode": "selected", "department_ids": [str(VENUE)]}}), NOW),
    )
    db.execute(
        "INSERT INTO chaika.sync_runs VALUES(2,%s)",
        (Jsonb({"sync_scope_mode": "selected", "sync_department_ids": [str(UUID(int=4))]}),),
    )
    db.execute(
        "INSERT INTO chaika.store_balance_reports VALUES ('primary',%s,%s,NULL,2)",
        (TODAY, NOW),
    )
    db.execute(
        "CREATE TABLE chaika.incoming_invoice_items (source_id text,document_id uuid,"
        "present_in_latest boolean,store_id uuid)"
    )
    db.execute(
        "INSERT INTO chaika.incoming_invoices VALUES "
        "('primary',%s,'PROCESSED','2026-12-17T09:00:00',NULL,NULL,%s,%s,%s),"
        "('primary',%s,'PROCESSED','2026-12-18T09:00:00',NULL,NULL,%s,%s,%s)",
        (UUID(int=7), NOW, NOW, store, UUID(int=8), NOW, NOW, store),
    )
    db.execute(
        "INSERT INTO chaika.incoming_invoice_items VALUES "
        "('primary',%s,true,NULL),('primary',%s,true,%s)",
        (UUID(int=7), UUID(int=8), UUID(int=993)),
    )
    stock.capture(settings, Event(), now=NOW)
    stock.capture(settings, Event(), now=NOW)
    assert calls == [TODAY, datetime(2026, 12, 17, 8, 59, 59)]
