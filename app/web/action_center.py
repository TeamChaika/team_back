"""Read-only Action Center summary for the Overview home screen."""

from datetime import UTC, datetime
from decimal import Decimal

from app.web.permissions import sections_for
from app.web.repository import serial


def read_action_center(repo, scope, documents_service=None) -> dict:
    allowed = set(sections_for(scope.user))
    top_price_increases = []
    if "purchase-prices" in allowed and not scope.warehouse_restricted:
        try:
            report = repo.purchase_prices(
                scope, "unlinked", True, recent_only=True, include_impact=False
            )
            rising = [
                row
                for row in report.get("rows", [])
                if row.get("percent") is not None and Decimal(str(row["percent"])) > 0
            ]
            rising.sort(key=lambda r: Decimal(str(r["percent"])), reverse=True)
            top_price_increases = [
                {
                    "product_id": r["product_id"],
                    "unit_id": r["unit_id"],
                    "linked": r["linked"],
                    "product": r["product"],
                    "unit": r["unit"],
                    "percent": r["percent"],
                    "delta": r["delta"],
                    "current_price": r["current"]["price"],
                    "previous_price": r["previous"]["price"],
                    "date": r["current"]["date"],
                }
                for r in rising[:3]
            ]
        except Exception:
            top_price_increases = []

    negative_stock_count = 0
    negative_stock_items = []
    sync_failures = []
    with repo.connection(repeatable=True) as db:
        if "balances" in allowed and scope.store_ids:
            latest = db.execute(
                "SELECT id, accounting_timestamp FROM chaika.store_balance_reports "
                "WHERE source_id='primary' ORDER BY accounting_timestamp DESC LIMIT 1"
            ).fetchone()
            if latest:
                neg_rows = db.execute(
                    "SELECT r.store_id, COALESCE(s.name, r.store_id::text) AS store, "
                    "r.product_id, COALESCE(p.name, r.product_id::text) AS product, "
                    "r.amount, r.sum "
                    "FROM chaika.store_balance_rows r "
                    "LEFT JOIN chaika.stores s ON s.source_id='primary' AND s.id=r.store_id "
                    "LEFT JOIN chaika.products p ON p.source_id='primary' AND p.id=r.product_id "
                    "WHERE r.report_id=%s AND r.store_id=ANY(%s::uuid[]) AND r.amount < 0 "
                    "ORDER BY r.amount ASC LIMIT 6",
                    (latest["id"], list(scope.store_ids)),
                ).fetchall()
                count_row = db.execute(
                    "SELECT COUNT(*) AS n FROM chaika.store_balance_rows "
                    "WHERE report_id=%s AND store_id=ANY(%s::uuid[]) AND amount < 0",
                    (latest["id"], list(scope.store_ids)),
                ).fetchone()
                negative_stock_count = int(count_row["n"]) if count_row else 0
                negative_stock_items = neg_rows[:5]

        if "status" in allowed and not scope.warehouse_restricted:
            failed = db.execute(
                "SELECT DISTINCT ON (job) job, slot, status, error_code, finished_at "
                "FROM chaika.scheduled_sync_runs "
                "ORDER BY job, slot DESC"
            ).fetchall()
            sync_failures = [row for row in failed if row["status"] == "failed"]

    pending_documents = {"available": False, "transfers": 0, "writeoffs": 0, "total": 0}
    if (
        documents_service is not None
        and hasattr(documents_service, "dispatch")
        and ({"transfers", "writeoffs"} & allowed)
    ):
        counts = {"transfers": 0, "writeoffs": 0}
        try:
            for section, kind in (("transfers", "waybill"), ("writeoffs", "writeoff")):
                if section not in allowed:
                    continue
                listing = documents_service.dispatch(
                    scope.user["id"],
                    "GET",
                    kind,
                    params={"status": "pending", "limit": "1"},
                )
                counts[section] = int(listing.get("total", 0))
            pending_documents = {
                "available": True,
                "transfers": counts["transfers"],
                "writeoffs": counts["writeoffs"],
                "total": counts["transfers"] + counts["writeoffs"],
            }
        except Exception:
            pending_documents = {"available": False, "transfers": 0, "writeoffs": 0, "total": 0}

    return serial(
        {
            "generated_at": datetime.now(UTC),
            "pending_documents": pending_documents,
            "top_price_increases": top_price_increases,
            "negative_stock": {
                "count": negative_stock_count,
                "items": negative_stock_items,
            },
            "sync_failures": sync_failures,
        }
    )
