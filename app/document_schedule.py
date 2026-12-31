"""Durable per-export progress for the single scheduler leader."""

from datetime import UTC, date, datetime, timedelta

from psycopg.types.json import Jsonb

from app.sync_references import SyncError, scheduled_lock_wait_enabled

RESOURCES = ("incoming_invoices", "writeoffs", "outgoing_invoices", "transfers")


class DocumentRetry(SyncError):
    def __init__(self, code, retry_at):
        super().__init__(code)
        self.retry_at = retry_at


def plan(job, start, end, previous, same_slot, now):
    """Reuse completed reads within the slot and carry unresolved exports forward."""
    days = {start + timedelta(days=i): list(RESOURCES) for i in range((end - start).days + 1)}
    waiting, progress = [], {}
    for stamp, results in previous.items():
        day = date.fromisoformat(stamp)
        if day > end or (day < start and job == "documents"):
            continue  # Older hourly dates are covered by the daily sweep.
        for resource, failure in results.items():
            if failure is None:
                if not same_slot or day < start:
                    continue
                days[day].remove(resource)
            else:
                retry_at = datetime.fromisoformat(failure["retry_at"])
                if retry_at > now:
                    waiting.append((retry_at, failure["code"]))
                    if day >= start:
                        days[day].remove(resource)
                elif day < start:
                    days.setdefault(day, []).append(resource)
            progress.setdefault(stamp, {})[resource] = failure
    return days, waiting, progress


def checkpoint(db, job, slot, progress, day, resources, reports):
    waiting = []
    results = progress.setdefault(day.isoformat(), {})
    for resource, report in zip(resources, reports, strict=True):
        if report["status"] == "succeeded":
            results[resource] = None
        else:
            code = report["error_code"]
            delay = timedelta(hours=6) if code.endswith("_http_409") else timedelta(minutes=5)
            retry_at = datetime.now(UTC) + delay
            waiting.append((retry_at, code))
            results[resource] = {"code": code, "retry_at": retry_at.isoformat()}
    if db is not None:
        updated = db.execute(
            "UPDATE chaika.scheduled_sync_runs SET document_progress=%s "
            "WHERE job=%s AND slot=%s AND status='running'",
            (Jsonb(progress), job, slot),
        )
        if updated.rowcount != 1:
            raise SyncError("document_sync_slot_changed")
    return waiting


def sync_documents(db, job, slot, start, end, settings, api, root, stop):
    from app.sync_invoices import HistoryRequest, synchronize_histories

    prior = None
    if db is not None:
        prior = db.execute(
            "SELECT slot,document_progress FROM chaika.scheduled_sync_runs "
            "WHERE job=%s AND slot<=%s AND document_progress IS NOT NULL "
            "ORDER BY slot DESC LIMIT 1",
            (job, slot),
        ).fetchone()
    days, waiting, progress = plan(
        job,
        start,
        end,
        prior[1] if prior else {},
        bool(prior and prior[0] == slot),
        datetime.now(UTC),
    )
    for day, resources in days.items():
        if stop.is_set():
            raise SyncError("scheduled_sync_interrupted")
        if not resources:
            continue
        # Scheduled dates already wait inside the lock. Preserve manual backoff.
        requests = [HistoryRequest(r, root / f"{day}-{r}.json") for r in resources]
        attempts = 1 if scheduled_lock_wait_enabled() else 5
        for attempt in range(attempts):
            try:
                reports = synchronize_histories(
                    settings, api, day, day, requests, stop, isolate_day=True
                )
                break
            except SyncError as error:
                if str(error) != "sync_already_running" or attempt + 1 == attempts:
                    raise
                if stop.wait(2**attempt):
                    raise SyncError("scheduled_sync_interrupted") from None
        waiting.extend(checkpoint(db, job, slot, progress, day, resources, reports))
    if waiting:
        retry_at, code = min(waiting)
        raise DocumentRetry(code, retry_at)
