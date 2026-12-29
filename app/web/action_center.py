"""Read-only Action Center summary for the Overview home screen."""

from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException

from app.documents import reads
from app.documents.policy import SECTIONS, actor, stores_for, table
from app.web import balances
from app.web.permissions import require_section, require_warehouse_section
from app.web.repository import serial


def _price_increases(repo, scope):
    # Keep the warehouse report's order by lot cost. A zero previous price has
    # no meaningful percentage, even if the change in rubles is positive.
    report = repo.purchase_prices(
        scope,
        "warehouse",
        True,
        recent_only=True,
        recent_period="month",
        include_impact=False,
        top_increases=True,
    )
    return [
        {
            "product_id": row["product_id"],
            "store_id": row["store_id"],
            "document_id": row["document_id"],
            "unit_id": row["unit_id"],
            "linked": row["linked"],
            "product": row["product"],
            "store": row["store"],
            "unit": row["unit"],
            "percent": row["percent"],
            "delta": row["delta"],
            "lot_delta": row["lot_delta"],
            "current_price": row["current"]["price"],
            "previous_price": row["previous"]["price"],
            "date": row["current"]["date"],
        }
        for row in report["rows"]
        if row["percent"] is not None and Decimal(str(row["percent"])) > 0
    ][:3]


def _negative_stock(repo, scope):
    # A partial sync can advance one warehouse without covering its neighbours.
    where, params = balances.filters(scope)
    with repo.connection(repeatable=True) as db:
        rows = db.execute(
            balances.LATEST
            + "SELECT count(*) OVER () AS total, i.store_id, "
            "COALESCE(s.name,i.store_id::text) AS store, i.product_id, "
            "COALESCE(p.name,i.product_id::text) AS product, i.amount, i.sum, "
            "(r.frozen OR i.origin_snapshot_id IS NOT NULL) AS frozen FROM "
            + balances.BASE
            + " WHERE i.amount < 0 AND "
            + where
            + " ORDER BY i.amount,i.store_id,i.product_id,i.line_num LIMIT 5",
            params,
        ).fetchall()
    count = rows[0]["total"] if rows else 0
    for row in rows:
        del row["total"]
    return {"count": count, "items": rows}


def _approval_count(db, scope, kind):
    try:
        user = actor(db, scope.user["id"], kind=kind)
    except HTTPException as exc:
        if exc.status_code == 403:
            return None  # The portal account may have no linked document profile.
        raise

    # The listing total includes documents the user can only view. Reuse its
    # view and submission-state checks, plus the action required on this side
    # of the transfer (including discrepancies returned to the sender).
    stores = set(scope.store_ids).intersection(stores_for(db, user["id"], kind, "view"))
    approve = stores.intersection(stores_for(db, user["id"], kind, "approve"))
    edit = (
        stores.intersection(stores_for(db, user["id"], kind, "edit"))
        if kind == "waybill"
        else set()
    )
    if not approve and not edit:
        return None
    where, params = reads.filters(db, user, kind, {"status": "Created"})
    parent, _ = table(kind)
    if kind == "waybill":
        where += (
            " AND ((d.counteragent_id=ANY(%s::uuid[]) AND d.receipt_state!='pending_sender')"
            " OR (d.store_id=ANY(%s::uuid[]) AND d.receipt_state='pending_sender'))"
        )
        params.extend([list(approve), list(edit)])
    else:
        where += " AND d.store_id=ANY(%s::uuid[])"
        params.append(list(approve))
    query = f"SELECT count(*) AS n FROM {parent} d WHERE {where}"
    return db.execute(query, params).fetchone()["n"]


def _pending_documents(service, scope, allowed):
    counts = {}
    kinds = [kind for kind, section in SECTIONS.items() if section in allowed]
    if kinds and scope.store_ids and hasattr(service, "database"):
        with service.database.connection(readonly=True) as db:
            for kind in kinds:
                count = _approval_count(db, scope, kind)
                if count is not None:
                    counts[SECTIONS[kind]] = count
    return {
        "available": bool(counts),
        "transfers_available": "transfers" in counts,
        "writeoffs_available": "writeoffs" in counts,
        "transfers": counts.get("transfers", 0),
        "writeoffs": counts.get("writeoffs", 0),
        "total": sum(counts.values()),
    }


def read_action_center(repo, scope, documents_service=None) -> dict:
    require_section(scope.user, "overview")
    require_warehouse_section(scope, "overview")
    # Never infer grants to secondary sections from a legacy overview profile.
    allowed = set(scope.user.get("sections", ()))
    has_stores = scope.unrestricted or bool(scope.store_ids)
    prices = []
    if "purchase-prices" in allowed and has_stores:
        prices = _price_increases(repo, scope)
    stock = {"count": 0, "items": []}
    if "balances" in allowed and has_stores:
        stock = _negative_stock(repo, scope)
    sync_failures = []
    if "status" in allowed and scope.unrestricted:
        scheduled = repo.status(scope, schedule_only=True)["scheduled"]
        sync_failures = [
            {key: row.get(key) for key in ("job", "slot", "status", "error_code", "finished_at")}
            for row in scheduled
            if row["status"] == "failed"
        ]
    pending_documents = _pending_documents(documents_service, scope, allowed)

    return serial(
        {
            "generated_at": datetime.now(UTC),
            "pending_documents": pending_documents,
            "top_price_increases": prices,
            "negative_stock": stock,
            "sync_failures": sync_failures,
        }
    )
