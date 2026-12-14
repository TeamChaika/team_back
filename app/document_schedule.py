"""Durable per-export progress for the single scheduler leader."""

from datetime import UTC, datetime, timedelta

from app.sync_references import SyncError

RESOURCES = ("incoming_invoices", "writeoffs", "outgoing_invoices", "transfers")


class DocumentRetry(SyncError):
    def __init__(self, code, retry_at):
        super().__init__(code)
        self.retry_at = retry_at


def plan(db, job, slot, start, end):
    """Keep unfinished history dates even after they leave the 60-day window."""
    days = {start + timedelta(days=i): list(RESOURCES) for i in range((end - start).days + 1)}
    waiting = []
    if db is None:
        return days, waiting
    # Older hourly dates are covered by the daily sweep.
    db.execute(
        "DELETE FROM chaika.document_sync_progress WHERE job=%s AND document_date<%s "
        "AND (error_code IS NULL OR job='documents')",
        (job, start),
    )
    rows = db.execute(
        "SELECT document_date,resource,slot,error_code,next_retry_at "
        "FROM chaika.document_sync_progress WHERE job=%s AND document_date<=%s",
        (job, end),
    )
    now = datetime.now(UTC)
    for day, resource, previous, code, retry_at in rows:
        if code and retry_at > now:
            waiting.append((retry_at, code))
        elif code and day < start:
            days.setdefault(day, []).append(resource)
            continue
        elif code or previous < slot:
            continue
        if day in days:
            days[day].remove(resource)
    return days, waiting


def checkpoint(db, job, slot, day, resources, reports):
    waiting = []
    rows = []
    for resource, report in zip(resources, reports, strict=True):
        code = retry_at = None
        if report["status"] != "succeeded":
            code = report["error_code"]
            delay = timedelta(hours=6) if code.endswith("_http_409") else timedelta(minutes=5)
            retry_at = datetime.now(UTC) + delay
            waiting.append((retry_at, code))
        rows.append((job, day, resource, slot, code, retry_at))
    if db is not None:
        with db.transaction(), db.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO chaika.document_sync_progress"
                "(job,document_date,resource,slot,error_code,next_retry_at) "
                "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (job,document_date,resource) "
                "DO UPDATE SET slot=excluded.slot,error_code=excluded.error_code,"
                "next_retry_at=excluded.next_retry_at",
                rows,
            )
    return waiting


def sync_documents(db, job, slot, start, end, settings, api, root, stop):
    from app.sync_invoices import HistoryRequest, synchronize_histories

    days, waiting = plan(db, job, slot, start, end)
    for day, resources in days.items():
        if stop.is_set():
            raise SyncError("scheduled_sync_interrupted")
        if not resources:
            continue
        # A live report can briefly hold the shared lock between two dates.
        # Contention precedes any export. Never repeat a request of unknown outcome.
        requests = [HistoryRequest(r, root / f"{day}-{r}.json") for r in resources]
        for attempt in range(5):
            try:
                reports = synchronize_histories(
                    settings, api, day, day, requests, stop, isolate_day=True
                )
                break
            except SyncError as error:
                if str(error) != "sync_already_running" or attempt == 4:
                    raise
                if stop.wait(2**attempt):
                    raise SyncError("scheduled_sync_interrupted") from None
        waiting.extend(checkpoint(db, job, slot, day, resources, reports))
    if waiting:
        retry_at, code = min(waiting)
        raise DocumentRetry(code, retry_at)
