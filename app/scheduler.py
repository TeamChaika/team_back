"""Backend cron worker: durable slots, one leader, sequential iiko requests."""

import logging
import os
import signal
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Event

import httpx
import psycopg

from app.core.config import BACKEND_DIR, Settings
from app.document_schedule import DocumentRetry, sync_documents
from app.sync_references import SyncError, sync_lock_scope
from app.web.coverage import ZONE

log = logging.getLogger(__name__)
LEADER_LOCK = 7623011091051
API = "http://127.0.0.1:8010"


class ExternalCollector:
    """Popen-compatible observation only; Docker owns the external process."""

    def poll(self):
        try:
            with httpx.stream(
                "GET",
                API + "/api/v1/health",
                timeout=1,
                trust_env=False,
                follow_redirects=False,
            ) as response:
                return None if response.status_code == 200 else 1
        except httpx.HTTPError:
            return 1


def start_collector():
    if (
        os.environ.get("CHAIKA_RUNTIME_ROLE") == "worker"
        and os.environ.get("CHAIKA_EXTERNAL_COLLECTOR") == "1"
    ):
        return ExternalCollector()
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8010",
            "--workers",
            "1",
            "--no-access-log",
        ],
        cwd=BACKEND_DIR,
    )


@dataclass(frozen=True)
class Job:
    key: str
    label: str
    hour: int | None = None
    minute: int = 0

    def slot(self, now):
        local = now.astimezone(ZONE)
        slot = local.replace(
            hour=self.hour if self.hour is not None else local.hour,
            minute=self.minute,
            second=0,
            microsecond=0,
        )
        if slot > local:
            slot -= timedelta(days=1) if self.hour is not None else timedelta(hours=1)
        return slot

    @property
    def schedule(self):
        return (
            f"{self.hour:02}:{self.minute:02} ежедневно"
            if self.hour is not None
            else f"Каждый час, :{self.minute:02}"
        )


_STANDARD_JOBS = (
    Job("purchase_impact", "Закупочные цены и недельное влияние", minute=0),
    Job("sales", "Продажи OLAP · вчера", 6, 0),
    Job("low_markup", "Отчёт по наценке · вчера", 9, 0),
    Job("documents", "Накладные, списания и перемещения · вчера и сегодня", minute=10),
    Job("events", "События всех RMS · последние 7 дней", minute=20),
    Job("balances", "Остатки на складах", minute=30),
    Job("document_history", "Документы · открытые 60 дней", 3, 0),
    Job("references", "Структура, сотрудники, должности и справочники", 4, 30),
    Job("indicator_filters", "Фильтры показателей", 7, 30),
    Job("products", "Номенклатура", minute=40),
    Job("assembly_charts", "Техкарты", 5, 0),
    Job("cash_shifts", "Кассовые смены · открытые 60 дней", 6, 30),
    Job("money_balances", "Денежные балансы", 7, 0),
    Job("sales_history", "Продажи OLAP · открытые 60 дней", 2, 0),
)


def _schedule():
    if os.environ.get("RESTCONTROL_RUNTIME_MODE") == "tenant":
        return _STANDARD_JOBS
    return (
        Job("purchase_morning", "Остатки для закупок на 09:00", 9, 0),
        *_STANDARD_JOBS,
        Job("anomaly_alerts", "Оповещения об отклонениях в Telegram", minute=50),
        Job("purchase_history", "Остатки перед поступлениями", minute=35),
    )


JOBS = _schedule()

PURCHASE_IMPACT_INPUT_JOBS = frozenset(
    (
        "documents",
        "document_history",
        "sales",
        "sales_history",
        "inventory",
        "products",
        "assembly_charts",
        "references",
    )
)


def prepare_purchase_impact(settings, stop, *, strict=False):
    """Prepare prices and impact after a batch without undoing a successful source sync."""
    if stop.is_set():
        return
    from app.purchase_impact_precompute import ensure_prepared as prepare_impact
    from app.purchase_prices_precompute import ensure_prepared as prepare_prices
    from app.purchase_receipts_precompute import ensure_prepared as prepare_receipts
    from app.sync_sales_history import error_code

    failure = None
    for name, prepare in (
        ("purchase_receipts", prepare_receipts),
        ("purchase_prices", prepare_prices),
        ("purchase_impact", prepare_impact),
    ):
        if stop.is_set():
            break
        try:
            result = prepare(settings, stop=stop)
            if result["status"] == "busy" and strict:
                raise SyncError(f"{name}_preparation_busy")
        except Exception as error:
            log.warning("%s preparation failed: %s", name, error_code(error))
            failure = failure or error
    if strict and failure is not None:
        raise failure


class CaptureStop:
    """Allow a capture to cancel its prefetch without stopping the cron worker."""

    def __init__(self, parent):
        self.parent = parent
        self.local = Event()

    def is_set(self):
        return self.local.is_set() or self.parent.is_set()

    def set(self):
        self.local.set()


def run_job(job, slot, settings, stop, *, namespace="scheduled", progress_db=None):
    with sync_lock_scope(job.key, stop if namespace == "scheduled" else None):
        return _run_job(job, slot, settings, stop, namespace, progress_db)


def _run_job(job, slot, settings, stop, namespace, progress_db):
    # All existing loaders take the same database advisory lock and release iiko tokens.
    from app.services.sync_jobs import ROOT

    day = slot.astimezone(ZONE).date()
    yesterday = day - timedelta(days=1)
    stamp = "%Y%m%dT%H%M" if namespace == "scheduled" else "%Y%m%dT%H%M%S%f"
    root = ROOT / namespace / job.key / slot.strftime(stamp)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if job.key == "purchase_impact":
        prepare_purchase_impact(settings, stop, strict=True)
    elif job.key in {"purchase_morning", "purchase_history"}:
        if os.environ.get("RESTCONTROL_RUNTIME_MODE") == "tenant":
            raise SyncError("purchase_stock_primary_only")
        from app.purchase_stock_capture import capture

        capture(settings, stop, day=day if job.key == "purchase_morning" else None)
    elif job.key == "low_markup":
        from app.low_markup_delivery import run_reports

        run_reports(settings, yesterday, stop)
    elif job.key == "anomaly_alerts":
        from app.anomaly_alerts import run_anomaly_alerts

        run_anomaly_alerts(settings, stop)
    elif job.key in {"sales", "sales_history"}:
        from app.sync_sales_history import synchronize_history

        # Release the shared iiko lock between weekly captures.
        first = day - timedelta(days=60) if job.key == "sales_history" else yesterday
        while first <= yesterday:
            if stop.is_set():
                raise SyncError("scheduled_sync_interrupted")
            end = min(first + timedelta(days=6), yesterday)
            # Scheduled batches already wait inside the lock. Preserve manual backoff.
            attempts = 1 if namespace == "scheduled" else 5
            for attempt in range(attempts):
                try:
                    result = synchronize_history(
                        settings,
                        first,
                        end,
                        CaptureStop(stop),
                        directory=root / first.isoformat(),
                        reports=root / "raw",
                        refresh=True,
                    )
                    break
                except SyncError as error:
                    if str(error) != "sync_already_running" or attempt + 1 == attempts:
                        raise
                    if stop.wait(2**attempt):
                        raise SyncError("scheduled_sync_interrupted") from None
            if result["status"] != "succeeded":
                raise SyncError("scheduled_sales_incomplete")
            first = end + timedelta(days=1)
            stop.wait(1)
    elif job.key == "indicator_filters":
        from app.sync_indicator_filters import synchronize_filters

        synchronize_filters(settings, stop)
    elif job.key in {"documents", "document_history"}:
        start = day - timedelta(days=59) if job.key == "document_history" else yesterday
        try:
            sync_documents(progress_db, job.key, slot, start, day, settings, API, root, stop)
        finally:
            # An unrelated export can fail after new receipts have already committed.
            prepare_purchase_impact(settings, stop)
        return
    elif job.key == "events":
        from app.sync_event_history import synchronize_history

        result = synchronize_history(settings, day - timedelta(days=6), day, stop, directory=root)
        if result["status"] != "succeeded":
            raise SyncError("scheduled_events_incomplete")
    elif job.key in {"balances", "money_balances"}:
        from app.schemas.iiko_reports import AccountingReportQuery
        from app.sync_counteragent_balances import synchronize_counteragent_balances
        from app.sync_store_balances import synchronize_store_balances

        fn = (
            synchronize_store_balances
            if job.key == "balances"
            else synchronize_counteragent_balances
        )
        fn(
            settings,
            AccountingReportQuery(timestamp=datetime.now(ZONE).replace(tzinfo=None, microsecond=0)),
        )
    elif job.key in {"inventory", "products", "assembly_charts"}:
        from app.documents.catalog_sync import refresh_after_inventory
        from app.sync_inventory import synchronize_inventory

        synchronize_inventory(settings, API, day, root / f"{job.key}.json", job=job.key)
        if job.key != "assembly_charts":
            refresh_after_inventory()
    elif job.key == "cash_shifts":
        from app.schemas.sync_jobs import CashShiftSyncQuery
        from app.sync_cash_shifts import synchronize_cash_shifts

        for offset in range(0, 60, 7):
            if stop.is_set():
                raise SyncError("scheduled_sync_interrupted")
            start = day - timedelta(days=60 - offset)
            end = min(start + timedelta(days=6), yesterday)
            synchronize_cash_shifts(
                settings, CashShiftSyncQuery(open_date_from=start, open_date_to=end), stop=stop
            )
    elif job.key == "references":
        from app.sync_accounts import synchronize_accounts
        from app.sync_dictionaries import synchronize_dictionaries
        from app.sync_employee_roles import synchronize_employee_roles
        from app.sync_employees import synchronize_employees
        from app.sync_references import synchronize

        synchronize(settings, API, root / "references.json")
        for fn in (
            synchronize_employees,
            synchronize_employee_roles,
            synchronize_dictionaries,
            synchronize_accounts,
        ):
            if stop.is_set():
                raise SyncError("scheduled_sync_interrupted")
            fn(settings, API)

    if job.key in PURCHASE_IMPACT_INPUT_JOBS:
        # Source loaders have committed the whole batch and released their iiko sessions.
        prepare_purchase_impact(settings, stop)


def run_due(db, settings, stop, *, now=None, execute=None, manual=False):
    from app.manual_sync import job_lock, run_one

    now = now or datetime.now(UTC)
    for job in JOBS:
        if stop.is_set():
            break
        if manual:
            run_one(db, settings, stop, execute=lambda *args: run_job(*args, namespace="manual"))
            if stop.is_set():
                break
        slot = job.slot(now)
        with db.transaction():
            job_lock(db, job.key)
            pending = db.execute(
                "SELECT 1 FROM chaika.manual_sync_requests "
                "WHERE job=%s AND state IN ('pending','running') LIMIT 1",
                (job.key,),
            ).fetchone()
            if pending:
                continue
            previous = db.execute(
                "SELECT status,next_retry_at FROM chaika.scheduled_sync_runs "
                "WHERE job=%s AND slot=%s",
                (job.key, slot),
            ).fetchone()
            if previous and (previous[0] == "succeeded" or (previous[1] and previous[1] > now)):
                continue
            db.execute(
                "INSERT INTO chaika.scheduled_sync_runs(job,slot,status) VALUES(%s,%s,'running') "
                "ON CONFLICT(job,slot) DO UPDATE SET status='running',"
                "started_at=now(),finished_at=NULL,"
                "attempts=chaika.scheduled_sync_runs.attempts+1,error_code=NULL,next_retry_at=NULL",
                (job.key, slot),
            )
        try:
            if execute is None:
                run_job(job, slot, settings, stop, progress_db=db)
            else:
                execute(job, slot, settings, stop)
        except Exception as error:
            from app.sync_sales_history import error_code

            code = error_code(error)
            db.execute(
                "UPDATE chaika.scheduled_sync_runs SET status='failed',"
                "finished_at=now(),error_code=%s,"
                "next_retry_at=coalesce(%s,now()+interval '5 minutes') WHERE job=%s AND slot=%s",
                (code, error.retry_at if isinstance(error, DocumentRetry) else None, job.key, slot),
            )
            from app.support_background import capture_failure

            capture_failure("sync_failed", exception=error)
            log.warning("Scheduled sync failed: %s (%s)", job.key, code)
        else:
            db.execute(
                "UPDATE chaika.scheduled_sync_runs SET status='succeeded',"
                "finished_at=now(),error_code=NULL "
                "WHERE job=%s AND slot=%s",
                (job.key, slot),
            )


def main():
    logging.basicConfig(level=logging.INFO)
    # iiko authentication uses a password hash in the URL. Never log HTTP request URLs.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings = Settings()
    if not settings.sync_enabled:
        return
    if (
        not settings.iiko_configured
        or not settings.database_url.get_secret_value()
        or not settings.sync_api_key.get_secret_value()
    ):
        raise SystemExit("Scheduler requires iiko, database and sync API key configuration")
    from app.support_background import close_primary, start_primary

    support = start_primary()
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    collector = start_collector()
    external = isinstance(collector, ExternalCollector)
    from app.purchase_digest_delivery import start_worker as start_purchase_digest

    purchase_digest = start_purchase_digest(settings, stop)
    try:
        for _ in range(30):
            if stop.is_set() or (not external and collector.poll() is not None):
                return
            try:
                healthy = (
                    collector.poll() is None
                    if external
                    else httpx.get(API + "/api/v1/health", timeout=2).status_code == 200
                )
                if healthy:
                    break
            except httpx.HTTPError:
                pass
            stop.wait(1)
        else:
            raise SyncError("scheduler_collector_unavailable")
        while not stop.is_set():
            try:
                with psycopg.connect(
                    settings.database_url.get_secret_value(),
                    autocommit=True,
                    connect_timeout=10,
                    application_name="chaika-scheduler",
                ) as db:
                    if not db.execute("SELECT pg_try_advisory_lock(%s)", (LEADER_LOCK,)).fetchone()[
                        0
                    ]:
                        stop.wait(15)
                        continue
                    try:
                        # Retry slots left behind by a vanished leader.
                        db.execute(
                            "UPDATE chaika.scheduled_sync_runs SET status='failed',"
                            "error_code='interrupted',"
                            "finished_at=now(),next_retry_at=now() WHERE status='running'"
                        )
                        from app.manual_sync import heartbeat

                        with heartbeat(settings, db, collector):
                            while not stop.is_set() and collector.poll() is None:
                                run_due(db, settings, stop, manual=True)
                                stop.wait(15)
                    finally:
                        db.execute("SELECT pg_advisory_unlock(%s)", (LEADER_LOCK,))
            except psycopg.Error as error:
                log.warning("Scheduler database unavailable: %s", type(error).__name__)
                stop.wait(15)
            if collector.poll() is not None:
                raise SyncError("scheduler_collector_stopped")
    finally:
        stop.set()
        purchase_digest.join(timeout=25)
        close_primary(support)
        if not external:
            collector.terminate()
            try:
                collector.wait(timeout=15)
            except subprocess.TimeoutExpired:
                collector.kill()
                collector.wait()


def supervise():
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.is_set():
        worker = subprocess.Popen(
            [sys.executable, "-u", "-m", "app.scheduler", "--worker"],
            cwd=BACKEND_DIR,
            start_new_session=True,
        )
        try:
            while worker.poll() is None and not stop.wait(2):
                pass
        finally:
            stop_process(worker)
        if not stop.is_set():
            log.warning("Restarting scheduled sync worker")
            stop.wait(15)


def start_process():
    return subprocess.Popen(
        [sys.executable, "-u", "-m", "app.scheduler"], cwd=BACKEND_DIR, start_new_session=True
    )


def stop_process(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=25)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    except ProcessLookupError:
        process.wait()


if __name__ == "__main__":
    if "--worker" in sys.argv:
        main()
    else:
        supervise()
