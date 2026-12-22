"""Read a single published generation inside the repository's repeatable read."""

from dataclasses import dataclass
from datetime import datetime

from app.purchase_receipt_matching import EXTERNAL_PREDICATE, PROCUREMENT_GROUP
from app.purchase_receipts_precompute import ROUTE_SIGNATURE, source_revision


@dataclass(frozen=True)
class PreparedReceipts:
    lines: tuple[str, list]
    observations: tuple[str, list]
    stale_prepared_at: datetime | None


# A venue may see its share without access to the procurement warehouse. Validate
# the recorded pair and supplier invoice by their IDs only. Never search for an
# alternative origin in HTTP, or return internal document IDs in the evidence.
CURRENT_ROUTE = f"""
    p.receipt_route='via_procurement' AND s.represents_store AND s.represented_store_id=p.via_id
    AND EXISTS (
        SELECT 1 FROM chaika.outgoing_invoices outgoing
        JOIN chaika.stores w ON (w.source_id,w.id)=(outgoing.source_id,p.via_id)
        JOIN chaika.incoming_invoices e ON (e.source_id,e.id)=(outgoing.source_id,p.origin_id)
        JOIN chaika.counteragents supplier
            ON (supplier.source_id,supplier.id)=(e.source_id,e.supplier_id)
        WHERE outgoing.source_id=t.source_id AND outgoing.id=p.outgoing_id
          AND outgoing.status='PROCESSED' AND outgoing.linked_incoming_invoice_id=t.id
          AND outgoing.id::text=t.details->>'linked_outgoing_invoice_id'
          AND w.parent_id=%s AND w.present_in_latest
          AND btrim(w.name) ~* '^(ООО|ИП|АО|ПАО|ОАО|ЗАО)[[:space:]]+[^[:space:]]'
          AND e.status='PROCESSED' AND nullif(e.details->>'linked_outgoing_invoice_id','') IS NULL
          AND NOT coalesce(supplier.represents_store,false)
          AND supplier.represented_store_id IS NULL
          AND {ROUTE_SIGNATURE}=p.route_signature
          AND EXISTS (
              SELECT 1 FROM chaika.outgoing_invoice_items oi
              WHERE (oi.source_id,oi.document_id)=(outgoing.source_id,outgoing.id)
                AND oi.present_in_latest
              HAVING bool_and(coalesce(oi.store_id,outgoing.default_store_id)
                              IS NOT DISTINCT FROM p.via_id)
          )
          AND EXISTS (
              SELECT 1 FROM chaika.incoming_invoice_items origin
              WHERE (origin.source_id,origin.document_id)=(e.source_id,e.id)
                AND origin.present_in_latest
                AND coalesce(origin.store_id,e.default_store_id)=p.via_id
                AND origin.product_id=p.product_id AND origin.amount_unit_id=p.amount_unit_id
                AND coalesce(origin.details->>'is_additional_expense','false')<>'true'
          )
    )
"""


def rechecked_lines(lines, params, spec, *, detail):
    """Intersect the old scope with access to the complete current document.

    The live item anchors the check to a still present, accessible line. The
    invoice guard also inspects other lines, including omitted expenses. No live
    prices, dates or document numbers are used in either projection.
    """
    # Check each header once for a full list. A detail query instead starts from
    # the product index and only needs the corresponding handful of invoices.
    plan = "NOT MATERIALIZED" if detail else "MATERIALIZED"
    sql = f"""
        WITH visible_headers AS {plan} (
            SELECT t.id,t.source_id,t.default_store_id,t.status,t.supplier_id,t.details
            FROM chaika.incoming_invoices t
            WHERE t.source_id='primary' AND t.status='PROCESSED' AND ({spec["guard"]})
        )
        SELECT p.* FROM ({lines}) p
        JOIN visible_headers t ON t.id=p.document_id
        JOIN chaika.incoming_invoice_items i ON (i.source_id,i.document_id)=(t.source_id,t.id)
            AND (i.num,i.num_occurrence)=(p.num,p.num_occurrence)
        LEFT JOIN chaika.counteragents s ON (s.source_id,s.id)=(t.source_id,t.supplier_id)
        WHERE i.present_in_latest AND i.product_id=p.product_id
          AND i.amount_unit_id IS NOT DISTINCT FROM p.amount_unit_id
          AND coalesce(i.store_id,t.default_store_id)=p.store_id
          AND coalesce(i.details->>'is_additional_expense','false')<>'true'
          AND ((p.receipt_route='direct' AND {EXTERNAL_PREDICATE})
               OR ({CURRENT_ROUTE}))
    """
    return sql, [*spec["params"], *params, PROCUREMENT_GROUP]


def prepared_queries(db, scope, spec, excluded_products=None, *, detail=False, warehouse=False):
    available = db.execute(
        "SELECT to_regclass('chaika.purchase_receipts_prepared') IS NOT NULL AS available"
    ).fetchone()["available"]
    if not available:
        return None
    current = db.execute(
        "SELECT id,revision,prepared_at FROM chaika.purchase_receipts_prepared "
        "WHERE source_id='primary'"
    ).fetchone()
    if current is None:
        return None
    stale = current["revision"] != source_revision(db)
    clauses, params = ["generation_id=%s"], [current["id"]]
    if warehouse:
        # A restaurant report follows the *receiving* warehouse even for an
        # owner who can also see the originating legal entity. Do not list the
        # procurement warehouse a second time alongside the distributed goods.
        clauses.append(
            "store_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM chaika.stores procurement "
            "WHERE procurement.source_id='primary' AND procurement.id=store_id "
            "AND procurement.parent_id=%s)"
        )
        params.append(PROCUREMENT_GROUP)
        if not scope.unrestricted:
            clauses.extend([
                "store_id=ANY(%s::uuid[])",
                "NOT has_unknown_store",
                "required_store_ids <@ %s::uuid[]",
            ])
            params.extend([list(scope.store_ids)] * 2)
    elif scope.unrestricted:
        clauses.append("receipt_route='direct'")
    else:
        clauses.extend(
            [
                "NOT has_unknown_store",
                "required_store_ids <@ %s::uuid[]",
                "(receipt_route='direct' OR NOT (via_id=ANY(%s::uuid[]) "
                "AND NOT origin_unknown_store AND origin_store_ids <@ %s::uuid[]))",
            ]
        )
        params.extend([list(scope.store_ids)] * 3)
    if excluded_products is not None:
        clauses.append("NOT (product_id=ANY(%s::uuid[]))")
        params.append(excluded_products)
    where = " AND ".join(clauses)
    lines = "SELECT * FROM chaika.purchase_receipts_prepared_lines WHERE " + where
    if stale and (not scope.unrestricted or warehouse):
        # A timestamp may combine a moved document with a still-visible receipt.
        # Re-aggregate authorized lines before ranking; the seven-date summary
        # lacks document IDs and cannot restore a newly needed eighth date.
        lines, params = rechecked_lines(lines, params, spec, detail=detail)
        observations = (
            "SELECT product_id,NULL::uuid AS store_id,amount_unit_id AS unit_id,"
            "false AS linked,date,sum(amount) AS amount,sum(sum) AS sum,"
            "bool_and(amount IS NOT NULL AND amount>0 AND sum>=0) AS valid "
            "FROM (" + lines + ") allowed GROUP BY 1,2,3,4,5"
        )
    else:
        observations = (
            "SELECT product_id,NULL::uuid AS store_id,unit_id,false AS linked,date,"
            "sum(amount) AS amount,sum(sum) AS sum,bool_and(valid) AS valid "
            "FROM chaika.purchase_receipts_prepared_observations WHERE "
            + where
            + " GROUP BY 1,2,3,4,5"
        )
    return PreparedReceipts(
        (lines, params), (observations, params), current["prepared_at"] if stale else None
    )
