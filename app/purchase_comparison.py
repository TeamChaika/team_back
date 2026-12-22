"""One warehouse, one receiving invoice. Shared by dashboard and the morning XLSX."""

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, localcontext
from uuid import UUID

from psycopg import sql

from app.purchase_stock_capture import MOSCOW, before_receipt, morning

PENNY = Decimal("0.01")

# Request all accounting times in one trip. Read each point just once, even
# when the entire kitchen was supplied at the same time. Never use a later
# receipt or the latest known balance as a substitute for an exact snapshot.
STOCK = """
WITH wanted AS MATERIALIZED (
    SELECT * FROM unnest(%s::uuid[],%s::uuid[],%s::timestamp[])
             AS k(store_id,product_id,point)
), reports AS MATERIALIZED (
    SELECT r.* FROM {schema}.store_balance_reports r
    JOIN (SELECT DISTINCT point FROM wanted) t ON t.point=r.accounting_timestamp
    WHERE r.source_id='primary'
), stock AS (
    SELECT k.store_id,k.product_id,k.point,sum(i.amount) AS quantity,sum(i.sum) AS value,
           bool_or(i.origin_snapshot_id IS NOT NULL) AS carried,
           max(r.last_seen_at) AT TIME ZONE 'Europe/Moscow' AS seen
    FROM reports r JOIN LATERAL (
        SELECT store_id,product_id,amount,sum,origin_snapshot_id
        FROM {schema}.store_balance_items WHERE snapshot_id=r.last_snapshot_id OFFSET 0
    ) i ON true
    JOIN wanted k ON (k.store_id,k.product_id,k.point)=
                     (i.store_id,i.product_id,r.accounting_timestamp)
    WHERE r.covered_store_ids IS NULL OR i.store_id=ANY(r.covered_store_ids)
    GROUP BY k.store_id,k.product_id,k.point
)
SELECT k.*,p.main_unit_id,s.quantity,s.value,s.carried,s.seen
FROM wanted k LEFT JOIN stock s USING(store_id,product_id,point)
LEFT JOIN {schema}.products p ON p.source_id='primary' AND p.id=k.product_id
"""


def _load(db, schema, keys):
    if not keys:
        return {}
    # Some separate company installations have not enabled balance collection.
    name = sql.SQL("chaika") if schema == "chaika" else sql.Identifier(schema)
    check = sql.SQL(
        "SELECT to_regclass({}) IS NOT NULL AND to_regclass({}) IS NOT NULL AS ready"
    ).format(
        sql.Literal(f"{schema}.store_balance_reports"), sql.Literal(f"{schema}.store_balance_items")
    )
    if not db.execute(check).fetchone()["ready"]:
        return {}
    result = db.execute(
        sql.SQL(STOCK).format(schema=name),
        [list(column) for column in zip(*keys, strict=True)],
    )
    return {(r["store_id"], r["product_id"], r["point"]): r for r in result.fetchall()}


def _local(value):
    if not value:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(MOSCOW).replace(tzinfo=None) if value.tzinfo else value


def _value(record, unit, required, *, price):
    if not record or record["quantity"] is None:
        return None, "missing"
    if record["main_unit_id"] != unit:
        return None, "unit_mismatch"
    if record["carried"] or (required and (not record["seen"] or record["seen"] < required)):
        return None, "stale"
    amount, value = record["quantity"], record["value"]
    if not amount.is_finite():
        return None, "invalid"
    if not price:
        # A recorded zero (or negative quantity) is real information.
        return amount, None
    if value is None or not value.is_finite():
        return None, "invalid"
    if amount <= 0 or value <= 0:
        return None, "nonpositive"
    return value / amount, None


def _percent(price, base):
    if base is None or base <= 0:
        return None
    return (price - base) * 100 / base


def compare(row):
    """Use unrounded prices and round the lot difference only once, to kopecks."""
    amount, cost = Decimal(row["qty"]), Decimal(row["cost"])
    price = cost / amount
    previous = None
    if row.get("prev_qty") is not None and row.get("prev_cost") is not None:
        qty, total = Decimal(row["prev_qty"]), Decimal(row["prev_cost"])
        if qty.is_finite() and total.is_finite() and qty > 0 and total >= 0:
            previous = total / qty
    row.update(
        price=price,
        prev_price=previous,
        delta=price - previous if previous is not None else None,
        percent=_percent(price, previous),
        lot_delta=(
            ((cost * qty - total * amount) / qty).quantize(PENNY, rounding=ROUND_HALF_UP)
            if previous is not None
            else None
        ),
        stock_percent=_percent(price, row.get("stock_price")),
    )


def enrich_digest(db, rows, day, *, schema="chaika", show_stock=True):
    """Enrich only already authorized, confirmed invoice/warehouse lines in place."""
    cutoff = morning(day)
    keys = set()
    points = []
    for row in rows:
        supply = _local(row["stamp"])
        at = before_receipt(supply)
        key = (UUID(str(row["store_id"])), UUID(str(row["pid"])))
        points.append((key, supply, at))
        if show_stock:
            keys.update([(*key, at), (*key, cutoff)])
    records = _load(db, schema, keys)
    with localcontext() as ctx:
        ctx.prec = 60
        for row, (key, supply, at) in zip(rows, points, strict=True):
            required = _local(row.get("stock_required_at") or row.get("noticed"))
            unit = UUID(str(row["uid"]))
            if show_stock:
                price, reason = _value(records.get((*key, at)), unit, required, price=True)
                quantity, why = _value(
                    records.get((*key, cutoff)),
                    unit,
                    required if supply <= cutoff else None,
                    price=False,
                )
            else:
                price = quantity = None
                reason = why = "restricted"
            row.update(
                stock_price=price,
                stock_as_of=at.isoformat() if price is not None else None,
                stock_reason=reason,
                morning_amount=quantity,
                morning_at=cutoff.isoformat(),
                morning_reason=why,
            )
            compare(row)
