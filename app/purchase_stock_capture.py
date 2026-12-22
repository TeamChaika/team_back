"""Primary iiko store balances at purchase accounting times, collected off the HTTP path."""

from datetime import UTC, date, datetime, time, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

import psycopg

from app.schemas.iiko_reports import AccountingReportQuery
from app.sync_references import SyncError
from app.sync_scope import load_scope
from app.sync_store_balances import synchronize_store_balances

MOSCOW = ZoneInfo("Europe/Moscow")
HISTORY_DAYS = 60
LATE_DAYS = 7
MAX_CAPTURES = 4
MAX_BATCH_SECONDS = 30

# "t" is the incoming receipt, "pair" the persistent incoming/outgoing pairing ledger.
# last_seen_at changes on every import, even an unchanged one. Never use it to decide
# when to re-fetch a historical iiko balance.
OBSERVED_SQL = (
    "greatest(coalesce(t.processed_first_seen_at,t.first_seen_at),"
    "t.paired_first_seen_at,pair.first_paired_at)"
)


def morning(day: date) -> datetime:
    """The iiko API accepts a naive local accounting time at whole-second precision."""
    return datetime.combine(day, time(9))


def before_receipt(supply: str | datetime) -> datetime:
    """Last representable iiko second strictly before the receiving document."""
    stamp = datetime.fromisoformat(supply) if isinstance(supply, str) else supply
    if stamp.tzinfo is not None:
        stamp = stamp.astimezone(MOSCOW).replace(tzinfo=None)
    if stamp.microsecond:
        return stamp.replace(microsecond=0)
    return stamp - timedelta(seconds=1)


def _receipts(db, scope, now):
    """Use posting/link observations, not the last scan or the upload date as supply date."""
    first = (now.date() - timedelta(days=HISTORY_DAYS - 1)).isoformat()
    params = [first, now - timedelta(days=LATE_DAYS)]
    stores = ""
    if scope.departments is not None:
        stores = (
            " AND EXISTS (SELECT 1 FROM chaika.incoming_invoice_items i "
            "WHERE i.source_id=t.source_id AND i.document_id=t.id AND i.present_in_latest "
            "AND coalesce(i.store_id,t.default_store_id)=ANY(%s::uuid[]))"
        )
        params.append(list(scope.stores))
    # Include recently posted documents outside the open history window as well. A
    # backdated incoming movement can invalidate more than one later valuation.
    return db.execute(
        f"SELECT t.date_incoming,max({OBSERVED_SQL}) FROM chaika.incoming_invoices t "
        "LEFT JOIN chaika.purchase_digest_receipt_pairs pair "
        "ON pair.source_id=t.source_id AND pair.incoming_id=t.id "
        "WHERE t.source_id='primary' AND t.status='PROCESSED' AND t.date_incoming IS NOT NULL "
        f"AND (t.date_incoming>=%s OR {OBSERVED_SQL}>=%s)" + stores + " GROUP BY t.date_incoming",
        params,
    ).fetchall()


def _targets(now, receipts):
    """Group all stores at one time. Later valuations inherit earlier late postings."""
    local = now.astimezone(MOSCOW).replace(tzinfo=None)
    cutoff = morning(local.date())
    if cutoff > local:
        cutoff -= timedelta(days=1)
    posted = {}
    for raw, observed in receipts:
        stamp = datetime.fromisoformat(raw)
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(MOSCOW).replace(tzinfo=None)
        if stamp <= local:
            posted[stamp] = max(observed, posted.get(stamp, observed))

    watermark = datetime.min.replace(tzinfo=UTC)
    required = {}
    for stamp in sorted(posted.keys() | {cutoff}):
        if stamp in posted:
            watermark = max(watermark, posted[stamp])
            required[before_receipt(stamp)] = watermark
        if stamp == cutoff:
            required[cutoff] = max(watermark, cutoff.replace(tzinfo=MOSCOW))
    # A new backdated invoice has priority over the initial 60-day warm-up.
    ordered = sorted(posted, key=lambda stamp: (posted[stamp], stamp), reverse=True)
    return {point: required[point] for point in (cutoff, *map(before_receipt, ordered))}


def _missing(db, scope, required):
    stores = None if scope.departments is None else list(scope.stores)
    departments = None if scope.departments is None else list(scope.departments)
    # covered_store_ids includes frozen rows carried over from a previous scope.
    # A store re-enabled after such a refresh needs a live observation of its own.
    known = dict(
        db.execute(
            "SELECT r.accounting_timestamp,r.last_seen_at FROM chaika.store_balance_reports r "
            "JOIN chaika.raw_snapshots raw ON raw.id=r.last_snapshot_id "
            "JOIN chaika.sync_runs job ON job.id=raw.run_id "
            "WHERE r.source_id='primary' AND r.accounting_timestamp=ANY(%s::timestamp[]) "
            "AND (r.covered_store_ids IS NULL OR r.covered_store_ids @> %s::uuid[]) "
            "AND (coalesce(job.counts->>'sync_scope_mode','all')='all' OR "
            "job.counts->'sync_department_ids' @> to_jsonb(%s::text[]))",
            (list(required), stores, departments),
        ).fetchall()
    )
    return [ts for ts, ready in required.items() if ts not in known or known[ts] < ready]


def capture(settings, stop, *, day=None, now=None):
    """A daily 09:00 slot plus an hourly, bounded, lower-priority history pass."""
    if stop.is_set():
        return
    now = (now or datetime.now(UTC)).astimezone(MOSCOW)
    with psycopg.connect(
        settings.database_url.get_secret_value(),
        connect_timeout=10,
        application_name="chaika-purchase-stock",
    ) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.execute("SET LOCAL statement_timeout='15s'")
        scope = load_scope(db)
        if scope.empty or (scope.departments is not None and not scope.stores):
            return
        if day is not None:
            # A manual run before today's cutoff must never ask iiko for future stock.
            point = min(morning(day), morning(now.date()))
            if point > now.replace(tzinfo=None):
                point -= timedelta(days=1)
            required = {point: point.replace(tzinfo=MOSCOW)}
        else:
            required = _targets(now, _receipts(db, scope, now))
        missing = _missing(db, scope, required)

    # No planning transaction is held during HTTP. The existing loader acquires its
    # own sync lock, verifies the source/RAW and re-reads the current store scope.
    started = monotonic()
    for point in missing[:MAX_CAPTURES]:
        if stop.is_set():
            raise SyncError("scheduled_sync_interrupted")
        if monotonic() - started >= MAX_BATCH_SECONDS:
            break
        synchronize_store_balances(settings, AccountingReportQuery(timestamp=point))
