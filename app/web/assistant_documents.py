"""Only read existing iiko documents and Dashboard approval/reconciliation results."""

from collections import Counter

from app.documents import reads
from app.documents.auto_receipt_deadlines import add_waybill_deadlines
from app.documents.policy import actor, stores_for, table
from app.web.assistant_business import link
from app.web.assistant_writeoffs import writeoff_totals as writeoff_totals
from app.web.permissions import sections_for


def movements(data, args):
    spec = data.repo.resource_query(data.report_scope(), "transfers")
    query = f"""SELECT s.name AS store,dst.name AS destination,t.status,t.date_incoming AS date
                FROM {spec["base"]} WHERE t.source_id='primary' AND {spec["guard"]}
                AND {spec["day"]} BETWEEN %s AND %s ORDER BY {spec["day"]} DESC,t.id"""
    with data.repo.connection() as db:
        rows = db.execute(query, [*spec["params"], args.start, args.end]).fetchall()
    routes = Counter((r["store"], r["destination"]) for r in rows if r["status"] == "PROCESSED")
    link(data, "Перемещения iiko", "/transfers?view=analytics", args)
    result = {
        "start": args.start,
        "end": args.end,
        "total_documents": len(rows),
        "statuses": dict(Counter(r["status"] or "UNKNOWN" for r in rows)),
        "routes": [
            dict(store=store, destination=destination, posted=count)
            for (store, destination), count in routes.most_common(5)
        ],
    }
    if args.details:
        result["omitted"] = max(0, len(rows) - 15)
        result["documents"] = [
            {k: r.get(k) for k in ("date", "store", "destination", "status")} for r in rows[:15]
        ]
    return result


def _documents(db, scope, kind, start, end):
    user = actor(db, scope.user["id"], kind=kind)
    stores = list(set(stores_for(db, user["id"], kind, "view")).intersection(scope.store_ids))
    if not stores:
        return {"available": False}
    where, params = reads.filters(db, user, kind, {"date_from": str(start), "date_to": str(end)})
    parent, child = table(kind)
    if kind == "waybill":
        where += " AND (d.store_id=ANY(%s) OR d.counteragent_id=ANY(%s))"
        params.extend([stores, stores])
        fields = (
            "t.name AS destination,d.receipt_state,"
            f"(SELECT count(*) FROM {child} i WHERE i.waybill_id=d.id AND "
            "i.received_amount IS NOT NULL AND i.received_amount<>i.amount) "
            "AS quantity_differences,"
            "NULL::boolean AS date_differs,NULL AS reconciliation,NULL AS iiko_status,"
            "NULL AS expected_date,NULL AS actual_date"
        )
        join = "JOIN stores t ON t.id=d.counteragent_id"
    else:
        where += " AND d.store_id=ANY(%s)"
        params.append(stores)
        fields = (
            "NULL AS destination,NULL AS receipt_state,"
            "jsonb_array_length(r.result->'quantity_differences') AS quantity_differences,"
            "(r.result->>'date_differs')::boolean AS date_differs,"
            "r.result->>'state' AS reconciliation,r.result->>'iiko_status' AS iiko_status,"
            "r.result->>'expected_date' AS expected_date,r.result->>'actual_date' AS actual_date"
        )
        join = (
            "LEFT JOIN writeoff_reconciliation r ON r.document_id=d.id AND "
            "r.version=d.version AND (d.status='Sent' OR d.submission_state='unknown')"
        )
    # Compute counters over *all* visible documents, then cap the supporting examples.
    query = f"""
        WITH docs AS (
            SELECT d.id,d.created_at,s.name AS store,d.status,d.submission_state,{fields}
            FROM {parent} d JOIN stores s ON s.id=d.store_id {join} WHERE {where}
        ), flags AS (
            SELECT *,status='Created' AND submission_state NOT IN
                ('queued','sending','unknown') AS waiting,
                coalesce(quantity_differences>0 OR date_differs OR
                    receipt_state='pending_sender' OR submission_state IN ('unknown','failed')
                    OR reconciliation IS NOT NULL AND reconciliation<>'matched',false) AS anomaly
            FROM docs
        )
        SELECT *,count(*) OVER() AS total,count(*) FILTER (WHERE anomaly) OVER() AS flagged,
            count(*) FILTER (WHERE waiting) OVER() AS pending,
            count(*) FILTER (WHERE waiting AND created_at<now()-interval '72 hours')
                OVER() AS older_than_72h,
            count(*) FILTER (WHERE status='Sent' AND reconciliation IS NULL)
                OVER() AS not_verified
        FROM flags ORDER BY anomaly DESC,waiting DESC,created_at,id LIMIT 15
    """
    rows = db.execute(query, params).fetchall()
    if kind == "waybill":
        add_waybill_deadlines(db, rows)
    counters = ["total", "flagged", "pending", "older_than_72h"]
    if kind == "writeoff":
        counters.append("not_verified")
    return {
        "available": True,
        **{k: rows[0][k] if rows else 0 for k in counters},
        "examples": [
            {
                "number": f"DJ{row['id']:06d}",
                **(
                    {"auto_receipt_due_at": row.get("auto_receipt_due_at")}
                    if kind == "waybill"
                    else {k: row[k] for k in ("iiko_status", "expected_date", "actual_date")}
                ),
                **{
                    k: row[k]
                    for k in (
                        "created_at",
                        "store",
                        "destination",
                        "status",
                        "submission_state",
                        "receipt_state",
                        "quantity_differences",
                        "date_differs",
                        "reconciliation",
                        "anomaly",
                        "waiting",
                    )
                },
            }
            for row in rows
            if row["anomaly"] or row["waiting"]
        ],
    }


def document_control(data, args):
    allowed = set(sections_for(data.scope.user))
    section = args.section
    if section not in allowed:
        return {"error": "Нет доступа к этому виду документов."}
    transfer = section == "transfers"
    with data.documents.database.connection(readonly=True) as db:
        result = _documents(
            db, data.scope, "waybill" if transfer else "writeoff", args.start, args.end
        )
    link(data, "Перемещения" if transfer else "Списания", "/" + section, args)
    return {"created_from": args.start, "created_to": args.end, "section": section, **result}
