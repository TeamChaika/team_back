"""Morning purchase variance for direct and routed receipts at each venue."""

from datetime import date, datetime, time, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import sql

from app.operation_settings import settings_schema
from app.purchase_comparison import enrich_digest
from app.purchase_digest_xlsx import render_workbook
from app.purchase_receipt_matching import PROCUREMENT_GROUP, routing_ctes
from app.web.purchase_prices import HOUSEHOLD_GROUP_ID

QUERY = sql.SQL(
    Path(__file__)
    .with_suffix(".sql")
    .read_text(encoding="utf-8")
    .replace(
        "{receipt_routing}",
        routing_ctes(
            schema="{schema}",
            day_pair_window="true",
            destination_guard="true",
            receipt_end="%(end)s",
            procurement_group="%(procurement_group)s",
        ),
    )
    .replace(
        "{local_previous}",
        Path(__file__).with_name("purchase_digest_previous.sql").read_text(encoding="utf-8"),
    )
)
MOSCOW = ZoneInfo("Europe/Moscow")


def build_report(db, department_id: UUID | str, business_date: date) -> bytes:
    """Return the XLSX for receipts available in the preceding 09:00–09:00 MSK window."""
    identifier = UUID(str(department_id))
    end = datetime.combine(business_date, time(9), MOSCOW)
    schema = settings_schema(db)
    db.execute("SET LOCAL statement_timeout='75s'")
    planner = db.execute("SHOW enable_nestloop").fetchone()["enable_nestloop"]
    db.execute("SET LOCAL enable_nestloop=off")
    source = db.execute(
        QUERY.format(schema=sql.Identifier(schema)),
        {
            "venue": identifier,
            "procurement_group": PROCUREMENT_GROUP,
            "household": HOUSEHOLD_GROUP_ID,
            "start": end - timedelta(days=1),
            "end": end,
        },
    ).fetchone()
    # Warehouse stock lookups use indexed point reads, unlike the invoice matcher.
    db.execute("SELECT set_config('enable_nestloop',%s,true)", (planner,))
    if not source or str(source["venue_id"]) != str(identifier):
        raise ValueError("purchase_digest_venue_unavailable")
    enrich_digest(db, source["rows"], business_date, schema=schema)
    return render_workbook(source, business_date)
