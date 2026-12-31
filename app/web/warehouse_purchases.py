"""Receipt benchmarks for a single authorized warehouse, independent of network pricing."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext

from app.purchase_comparison import enrich_digest
from app.purchase_stock_capture import MOSCOW, OBSERVED_SQL, morning
from app.web.permissions import sections_for
from app.web.purchase_prices import (
    HISTORY_SIZE,
    TOP_INCREASES,
    empty_baseline,
    enrich,
    household_product_ids,
    observation,
    recent_start,
)
from app.web.purchase_receipts_prepared import prepared_queries


def _lines(db, prepared, selection, document_id, today):
    source, args = prepared.lines
    args = list(args)
    clauses = ["p.amount_unit_id IS NOT NULL", "p.date < %s"]
    args.append((today + timedelta(days=1)).isoformat())
    if selection:
        product, store, unit, linked = selection
        if store is None or linked:
            return []
        clauses.append("(p.product_id,p.store_id,p.amount_unit_id)=(%s,%s,%s)")
        args.extend([product, store, unit])

    # The target date comes from the same authorized generation. This also
    # lets history open an earlier, late-posted document without substituting
    # the most recent receipt or disclosing whether a hidden ID exists.
    until = ""
    if document_id is not None:
        until = "WHERE date <= (SELECT max(date) FROM allowed WHERE document_id=%s)"
        args.append(document_id)
    args.append(HISTORY_SIZE + 1 if selection else 2)
    query = f"""
        WITH allowed AS (
            SELECT p.product_id,p.store_id,p.amount_unit_id AS unit_id,p.date,
                   p.document_id,p.document_number,p.supplier_id,p.num,p.num_occurrence,
                   p.amount,p.sum,p.price,p.last_seen_at,p.receipt_route
            FROM ({source}) p WHERE {" AND ".join(clauses)}
        ), ranked AS (
            -- A late posting can affect all subsequent valuations, even
            -- when that invoice no longer fits into the six-row chart.
            SELECT a.*,dense_rank() OVER timeline AS position,
                   max({OBSERVED_SQL}) OVER timeline AS observed
            FROM allowed a
            JOIN chaika.incoming_invoices t ON t.source_id='primary' AND t.id=a.document_id
            LEFT JOIN chaika.purchase_digest_receipt_pairs pair
              ON (pair.source_id,pair.incoming_id)=(t.source_id,t.id)
            {until}
            WINDOW timeline AS (
                PARTITION BY a.product_id,a.store_id,a.unit_id ORDER BY a.date DESC
                RANGE BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING
            )
        ), recent AS MATERIALIZED (SELECT * FROM ranked WHERE position<=%s)
        SELECT r.*,false AS linked
        FROM recent r
        ORDER BY r.product_id,r.store_id,r.unit_id,r.date,r.document_id,r.num,r.num_occurrence
    """
    return db.execute(query, args).fetchall()


def _changes(rows, selection, document_id, since, stats):
    grouped = defaultdict(lambda: defaultdict(list))
    for line in rows:
        key = line["product_id"], line["store_id"], line["unit_id"]
        line.pop("position")
        grouped[key][line["date"]].append(line)
    changes, inputs = [], []
    for (product, store, unit), history in grouped.items():
        dates = sorted(history)
        latest = dates[-1]
        if since and latest[:10] < since.isoformat():
            continue
        required = history[latest][0]["observed"]
        for lines in history.values():
            for line in lines:
                line.pop("observed")
        earlier = [observation(history[d]) for d in dates[:-1]]
        prior = earlier[-1] if earlier else None
        before = empty_baseline()
        count = 0
        if prior:
            count = len({v["document_id"] for v in prior["lines"]})
            before.update(
                date=prior["date"],
                date_from=prior["date"],
                amount=prior["amount"],
                sum=prior["sum"],
                price=prior["price"],
                count=1,
                receipts=earlier if selection else [],
            )
        current = defaultdict(list)
        for line in history[latest]:
            if document_id is None or line["document_id"] == document_id:
                current[line["document_id"]].append(line)
        for doc, lines in current.items():
            stats["observations"] += 1
            now = observation(lines)
            if now["price"] is None:
                stats["invalid"] += 1
                continue
            valid = prior is not None and prior["price"] is not None
            if not valid:
                stats["no_previous"] += 1
            changes.append(
                dict(
                    product_id=product,
                    store_id=store,
                    unit_id=unit,
                    linked=False,
                    current=now,
                    previous=before.copy(),
                    document_id=doc,
                    document_number=lines[0]["document_number"],
                    prev_count=count,
                    receipt_route=lines[0]["receipt_route"],
                )
            )
            inputs.append(
                dict(
                    pid=product,
                    store_id=store,
                    uid=unit,
                    stamp=latest,
                    stock_required_at=required,
                    qty=now["amount"],
                    cost=now["sum"],
                    prev_qty=prior["amount"] if valid else None,
                    prev_cost=prior["sum"] if valid else None,
                )
            )
    return changes, inputs


def _round(value):
    return value.quantize(Decimal("0.0001")) if value is not None else None


def warehouse_report(
    db,
    scope,
    spec,
    exclude_household,
    selection,
    *,
    recent_only,
    recent_period,
    as_of,
    top_increases,
    document_id,
):
    now = datetime.now(MOSCOW)
    today = as_of or now.date()
    day = today if as_of or now.time() >= morning(today).time() else today - timedelta(days=1)
    since = recent_start(today, recent_period)
    prepared = prepared_queries(
        db,
        scope,
        spec,
        household_product_ids(db) if exclude_household else None,
        detail=selection is not None,
        warehouse=True,
    )
    if not prepared:
        raise ValueError("receipt_preparation_pending")
    stats = dict(observations=0, no_previous=0, invalid=0, unchanged=0, short_history=0)
    lines = _lines(db, prepared, selection, document_id, today)
    with localcontext() as ctx:
        ctx.prec = 70
        rows, inputs = _changes(
            lines, selection, document_id, since if recent_only and not selection else None, stats
        )
        enrich_digest(db, inputs, day, show_stock="balances" in sections_for(scope.user))
        for row, item in zip(rows, inputs, strict=True):
            for name in (
                "lot_delta",
                "morning_amount",
                "morning_at",
                "morning_reason",
                "stock_reason",
                "stock_as_of",
            ):
                row[name] = item[name]
            for name in ("delta", "percent", "stock_price", "stock_percent"):
                row[name] = _round(item[name])
            row["previous"]["price"] = _round(item["prev_price"])
            if item["delta"] == 0:
                stats["unchanged"] += 1

    rows.sort(
        key=lambda r: (
            r["lot_delta"] is not None,
            r["lot_delta"] or 0,
            r["current"]["date"],
            str(r["document_id"]),
        ),
        reverse=True,
    )
    if top_increases:
        rows = [r for r in rows if r["lot_delta"] is not None and r["lot_delta"] > 0][
            :TOP_INCREASES
        ]
    if rows:
        enrich(db, scope, rows)
    for row in rows:
        current = row["current"]
        row["supplier"] = current["lines"][0]["supplier"]
        if not selection:
            current["lines"] = []
    report = dict(
        kind="warehouse",
        grouping="product_warehouse",
        comparison_method="warehouse_previous",
        mode="latest",
        history_size=HISTORY_SIZE,
        morning_at=morning(day).isoformat(),
        recent_only=recent_only and selection is None,
        recent_since=since.isoformat(),
        recent_days=(today - since).days + 1,
        exclude_household=exclude_household,
        stats=stats,
        rows=rows,
    )
    if prepared.stale_prepared_at:
        report["receipts_prepared_at"] = prepared.stale_prepared_at.astimezone(UTC).isoformat()
    return report
