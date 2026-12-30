"""Warehouse purchases for the assistant. Reuse Dashboard valuations and ACLs."""

from decimal import Decimal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import HTTPException

from app.web.permissions import sections_for


def _identity(row):
    return tuple(
        UUID(str(row[key])) for key in ("product_id", "store_id", "unit_id", "document_id")
    )


def _public(row, allowed):
    result = {
        key: row.get(key)
        for key in (
            "department",
            "store",
            "product",
            "unit",
            "supplier",
            "receipt_route",
            "percent",
            "delta",
            "lot_delta",
            "prev_count",
        )
    }
    result.update(
        date=row["current"]["date"],
        current_price=row["current"]["price"],
        amount=row["current"]["amount"],
        sum=row["current"]["sum"],
        previous_date=row["previous"].get("date"),
        previous_price=row["previous"].get("price"),
    )
    if "invoices" in allowed:
        result["document_number"] = row.get("document_number")
    if "balances" in allowed:
        result.update(
            {
                k: row.get(k)
                for k in (
                    "stock_price",
                    "stock_percent",
                    "stock_as_of",
                    "stock_reason",
                    "morning_amount",
                    "morning_at",
                    "morning_reason",
                )
            }
        )
    return result


def _matches(row, ctx, args):
    if ctx.warehouse_product and str(ctx.warehouse_product) != str(row["product_id"]):
        return False
    if ctx.warehouse_store and str(ctx.warehouse_store) != str(row["store_id"]):
        return False
    place = f"{row.get('department') or ''} {row.get('store') or ''}".casefold()
    if not all(word in place for word in args.store.casefold().split()):
        return False
    if not all(word in row["product"].casefold() for word in args.query.casefold().split()):
        return False
    delta = row.get("delta")
    if ctx.direction != "all":
        direction = (
            "no_history"
            if delta is None
            else ("rise" if Decimal(delta) > 0 else "fall" if Decimal(delta) < 0 else "unchanged")
        )
        if ctx.direction != direction:
            return False
    return not ctx.threshold or (
        row.get("percent") is not None and abs(Decimal(row["percent"])) >= ctx.threshold
    )


def _scope(data):
    selected = tuple(data.context.warehouse_departments)
    if not selected:
        # /purchase-prices keeps all granted warehouses unless department_id
        # is supplied. The Overview's implicit active-only selection differs.
        return data.scope
    if not set(selected).issubset(data.scope.ids):
        raise HTTPException(403, "Нет доступа к выбранным заведениям.")
    if data.stock_scope is None:
        data.stock_scope = data.repo.scope(data.scope.user["id"], selected)
    return data.stock_scope


def warehouse_prices(data, args):
    ctx = data.context
    scope = _scope(data)
    if args.sort == "dashboard":
        args = args.model_copy(update={"sort": ctx.warehouse_sort})
    if data.stock_report is None:
        data.stock_report = data.repo.purchase_prices(
            scope,
            "warehouse",
            ctx.exclude_household,
            recent_only=ctx.recent_only,
            recent_period="month" if ctx.recent_only else None,
            include_impact=False,
        )
    report = data.stock_report
    rows = [r for r in report["rows"] if _matches(r, ctx, args)]
    rows.sort(key=lambda r: r["current"]["date"], reverse=args.sort != "date_asc")
    if not args.sort.startswith("date"):
        key = "lot_delta" if args.sort.startswith("lot") else "percent"

        def order(r):
            n = r.get(key)
            if n is None:
                return True, Decimal(0)
            amount = Decimal(n)
            if args.sort == "percent":
                amount = abs(amount)
            return False, amount if args.sort.endswith("_asc") else -amount

        rows.sort(key=order)

    allowed = set(sections_for(scope.user))
    result = []
    for row in rows[:12]:
        key = _identity(row)
        number = data.lots.setdefault(key, len(data.lots) + 1)
        result.append({"item": number, **_public(row, allowed)})
        params = urlencode(
            dict(
                kind="warehouse",
                product=key[0],
                store=key[1],
                recent_only=str(ctx.recent_only).lower(),
                exclude_household=str(ctx.exclude_household).lower(),
            )
        )
        data.source(
            {
                "kind": "link",
                "label": f"{row['product']} · {row['store']}",
                "href": "/purchase-prices?" + params,
            }
        )
    return {
        "rows": result,
        "total_matches": len(rows),
        "omitted": len(rows) - len(result),
        "method": "warehouse_previous",
        "recent_since": report.get("recent_since"),
        "prepared_at": report.get("receipts_prepared_at"),
    }


def warehouse_history(data, args):
    key = next((k for k, v in data.lots.items() if v == args.item), None)
    if not key:
        return {"error": "Сначала найдите поступление по товару и складу."}
    product, store, unit, doc = key
    scope = _scope(data)
    report = data.repo.purchase_prices(
        scope, "warehouse", False, (product, store, unit, False), recent_only=False, document_id=doc
    )
    row = next((r for r in report["rows"] if _identity(r) == key), None)
    if not row:
        return {"error": "Поступление изменилось или недоступно. Обновите отчёт."}
    allowed = set(sections_for(scope.user))
    receipts = []
    for entry in [row["current"], *reversed(row["previous"]["receipts"])]:
        summary = {k: entry.get(k) for k in ("date", "price", "amount", "sum")}
        if "invoices" in allowed:
            lines = entry.get("lines", [])
            summary["documents"] = [
                {k: line.get(k) for k in ("document_number", "supplier", "store", "amount", "sum")}
                for line in lines[:8]
            ]
            summary["omitted_lines"] = max(0, len(lines) - 8)
            for line in lines[:8]:
                data.source(
                    {
                        "kind": "invoice",
                        "label": "Накладная №" + str(line.get("document_number") or "б/н"),
                        "href": "/invoices/" + str(UUID(str(line["document_id"]))),
                    }
                )
        receipts.append(summary)
    return {**_public(row, allowed), "receipts": receipts}
