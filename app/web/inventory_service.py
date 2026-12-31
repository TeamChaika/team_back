"""Read-only inventory reports. Only use the existing collector and authorized warehouses."""

import asyncio
import logging
import os
from collections import OrderedDict, defaultdict
from datetime import datetime
from time import monotonic
from uuid import UUID

import httpx
import psycopg
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from app.integrations.iiko.errors import IikoError
from app.services.stock_inventory import month_end, months
from app.services.stock_ledger import DAY, ZONE, StockRead, number
from app.sync_references import SyncError
from app.web.assistant_procurement import _locations
from app.web.assistant_store import access_hash
from app.web.indicators import collect_reports
from app.web.inventory_model import calculate, cents, department, totals
from app.web.kitchen_heatmap import verify_primary
from app.web.permissions import sections_for
from app.web.purchase_prices import HOUSEHOLD_GROUP_ID

log = logging.getLogger(__name__)
ERRORS = (
    httpx.HTTPError,
    IikoError,
    SyncError,
    OSError,
    ValueError,
    TypeError,
    ArithmeticError,
    KeyError,
    psycopg.Error,
)
COST = "ProductCostBase.ProductCost"
REQUIRED = {"balances", "purchase-prices", "invoices", "writeoffs", "sales", "charts"}


def permitted(scope):
    return (
        os.getenv("RESTCONTROL_RUNTIME_MODE") != "tenant"
        and scope.user.get("role") == "owner"
        and not scope.warehouse_restricted
        and REQUIRED <= set(sections_for(scope.user))
    )


def check(scope, start, end):
    if not permitted(scope):
        raise HTTPException(403, "Раздел доступен владельцу со складскими правами.")
    if (
        not 2001 <= start.year
        or not start <= end <= datetime.now(ZONE).date()
        or (end - start).days >= 366
    ):
        raise HTTPException(422, "Укажите до 366 дней без будущих дат.")


def stores_for(repo, scope):
    with repo.connection(repeatable=True) as db:
        nodes, locate = _locations(db)
    result = {}
    for store in scope.store_ids:
        node = nodes.get(store)
        if not node or node["type"] != "STORE":
            continue
        place = locate(store)
        if place.get("type") != "DEPARTMENT" or place["id"] not in scope.ids:
            continue
        side = department(node["name"])
        if side:
            result[str(store)] = dict(
                id=str(store),
                name=node["name"],
                venue=place["name"],
                venue_id=str(place["id"]),
                side=side,
            )
    return result


def household_product_ids(db):
    """Also exclude dishware filed outside the administrative group."""
    return [
        row["id"]
        for row in db.execute(
            """
        WITH RECURSIVE omit(id) AS (
          SELECT id FROM chaika.product_groups WHERE source_id='primary'
          AND (id=%s OR name ILIKE %s OR name ILIKE %s)
          UNION SELECT g.id FROM chaika.product_groups g
          JOIN omit h ON g.parent_id=h.id WHERE g.source_id='primary'
        )
        SELECT p.id FROM chaika.products p JOIN omit ON p.group_id=omit.id
        WHERE p.source_id='primary'
    """,
            (HOUSEHOLD_GROUP_ID, "%посуд%", "%хознужд%"),
        ).fetchall()
    ]


def enrich(repo, start, end, stores, raw):
    products = list({UUID(r["product"]) for r in raw["rows"]})
    with repo.connection(repeatable=True) as db:
        excluded = {str(k) for k in household_product_ids(db)}
        names = {
            str(p["id"]): (p["name"], p["code"])
            for p in db.execute(
                "SELECT id,name,code FROM chaika.products "
                "WHERE source_id='primary' AND id=ANY(%s::uuid[])",
                (products,),
            ).fetchall()
        }
    return calculate(start, end, stores, raw, names, excluded)


def writeoffs(repo, ids, start, end):
    with repo.connection(repeatable=True) as db:
        excluded = household_product_ids(db)
        rows = db.execute(
            """
            SELECT w.store_id,sum(i.cost) AS cost,count(*) FILTER (WHERE i.cost IS NULL) missing
            FROM chaika.writeoffs w LEFT JOIN chaika.writeoff_items i
            ON i.source_id=w.source_id AND i.document_id=w.id AND i.present_in_latest
            WHERE w.source_id='primary' AND w.status='PROCESSED'
              AND w.store_id=ANY(%s::uuid[]) AND w.last_export_date BETWEEN %s AND %s
              AND (i.product_id IS NULL OR NOT i.product_id=ANY(%s::uuid[]))
            GROUP BY w.store_id
        """,
            (ids, start, end, excluded),
        ).fetchall()
    return {str(row["store_id"]): None if row["missing"] else cents(row["cost"]) for row in rows}


def recipes(repo, product, start, end):
    with repo.connection(repeatable=True) as db:
        return db.execute(
            """
            SELECT c.id, p.name, p.code, c.date_from, c.date_to, c.assembled_amount,
                   sum(i.amount_in) AS amount_in, sum(i.amount_middle) AS amount_middle,
                   sum(i.amount_out) AS amount_out
            FROM chaika.assembly_chart_items i JOIN chaika.assembly_charts c
              ON c.source_id=i.source_id AND i.chart_id=c.id
            LEFT JOIN chaika.products p ON p.source_id=c.source_id AND p.id=c.product_id
            WHERE i.source_id='primary' AND i.present_in_latest AND i.product_id=%s
              AND c.date_from<=%s AND (c.date_to IS NULL OR c.date_to>%s)
            GROUP BY c.id,p.name,p.code,c.date_from,c.date_to,c.assembled_amount
            ORDER BY c.date_from DESC,p.name,c.id
        """,
            (product, end, start),
        ).fetchall()


def slices(start, end):
    today = datetime.now(ZONE).date()
    for m in months(start, end):
        a, b = max(start, m), min(end, month_end(m))
        if a < today == b:
            yield a, b - DAY
            a = b
        yield a, b


def sale_request(a, b, allowed):
    def include(vals):
        return {"filterType": "IncludeValues", "values": sorted(set(vals))}

    return dict(
        reportType="SALES",
        buildSummary=False,
        groupByRowFields=["Department.Id", "Store.Id"],
        groupByColFields=[],
        aggregateFields=[COST],
        filters={
            "OpenDate.Typed": {
                "filterType": "DateRange",
                "periodType": "CUSTOM",
                "from": str(a) + "T00:00:00",
                "to": str(b + DAY) + "T00:00:00",
                "includeLow": True,
                "includeHigh": False,
            },
            "Department.Id": include(allowed.values()),
            "Store.Id": include(allowed),
            "DeletedWithWriteoff": include(["NOT_DELETED"]),
            "OrderDeleted": include(["NOT_DELETED"]),
            "Storned": include(["FALSE"]),
        },
    )


def parse_sales(rows, allowed):
    result = {}
    for row in rows:
        k = row["Store.Id"]
        if k not in allowed or allowed[k] != row["Department.Id"] or k in result:
            raise ValueError("Invalid sales scope")
        result[k] = number(row[COST])
    return result


def subset(report, venue_id=None, side=None):
    def match(row):
        return (not venue_id or row["venue_id"] == str(venue_id)) and (
            not side or row["side"] == side
        )

    groups = [g for g in report["groups"] if match(g)]
    return {
        **report,
        "groups": groups,
        "stores": [s for s in report["stores"] if match(s)],
        "totals": totals([t for g in groups for t in g["items"]]),
    }


def pick(report, venue, side, product, unit):
    for group in report["groups"]:
        if group["venue_id"] == str(venue) and group["side"] == side:
            for t in group["items"]:
                if t["id"] == str(product) and t["unit"] == unit:
                    return group, t
    raise HTTPException(404, "Товар не найден в выбранных инвентаризациях.")


def _cached(cache, key):
    entry = cache.get(key)
    if entry and monotonic() < entry[0]:
        cache.move_to_end(key)
        return entry[1]
    return None


def _save(cache, key, value, ttl, size):
    cache[key] = (monotonic() + ttl, value)
    cache.move_to_end(key)
    while len(cache) > size:
        cache.popitem(last=False)


class Inventories:
    def __init__(self, repo, reader, indicators):
        self.repo, self.reader, self.indicators = repo, reader, indicators
        self.reports = OrderedDict()
        self.costs = OrderedDict()
        self.lock = asyncio.Lock()
        self.sale_lock = asyncio.Lock()

    async def confirm(self, scope):
        fresh = await run_in_threadpool(self.repo.scope, scope.user["id"], scope.selected)
        if not permitted(fresh) or access_hash(fresh) != access_hash(scope):
            raise HTTPException(409, "Права изменились. Обновите страницу.")

    async def report(self, scope, start, end, store_id=None):
        check(scope, start, end)
        if not self.reader:
            raise HTTPException(503, "Сборщик инвентаризаций недоступен.")
        key = (scope.user["id"], access_hash(scope), start, end, store_id)
        async with self.lock:
            data = _cached(self.reports, key)
            if data is None:
                stores = await run_in_threadpool(stores_for, self.repo, scope)
                if store_id:
                    if str(store_id) not in stores:
                        raise HTTPException(403, "Склад недоступен.")
                    stores = {str(store_id): stores[str(store_id)]}
                if not stores:
                    raise HTTPException(404, "В выборке нет складов кухни или бара.")
                try:
                    raw = await self.reader(StockRead(start=start, end=end, stores=list(stores)))
                    data = await run_in_threadpool(enrich, self.repo, start, end, stores, raw)
                except ERRORS as exc:
                    log.warning("inventory unavailable category=%s", type(exc).__name__)
                    raise HTTPException(503, "Не удалось проверить инвентаризации iiko.") from None
                _save(self.reports, key, data, 180, 4)
        await self.confirm(scope)
        return data

    async def movement(self, scope, start, end, group, item):
        check(scope, start, end)
        product = UUID(item["id"])
        charts = await run_in_threadpool(recipes, self.repo, product, start, end)
        ledger = None
        try:
            ledger = await self.reader(
                StockRead(start=start, end=end, stores=group["stores"], product=product)
            )
            if ledger["unit"] and ledger["unit"] != item["unit"]:
                raise ValueError("Unit mismatch")
            labels = {
                s["id"]: s["name"]
                for s in (await run_in_threadpool(stores_for, self.repo, scope)).values()
            }
            for row in ledger["changes"] + ledger["differences"]:
                if row["store"] not in group["stores"]:
                    raise ValueError("Unexpected store")
                row["store"] = labels[row["store"]]
        except ERRORS as exc:
            ledger = None
            log.warning("inventory ledger unavailable category=%s", type(exc).__name__)
        await self.confirm(scope)
        return {"ledger": ledger, "charts": charts}

    async def expenses(self, scope, start, end, report):
        check(scope, start, end)
        ids = {k: g["venue_id"] for g in report["groups"] for k in g["stores"]}
        if not ids:
            return {}
        policy = await run_in_threadpool(self.repo.sync_policy)
        allowed = {k: v for k, v in ids.items() if policy.permits([v])}
        costs = defaultdict(int)
        known = False
        try:
            writes = await run_in_threadpool(writeoffs, self.repo, list(ids), start, end)
        except ERRORS as exc:
            log.warning("inventory writeoffs unavailable category=%s", type(exc).__name__)
            writes = dict.fromkeys(ids)
        if allowed:
            try:
                async with self.sale_lock:
                    for a, b in slices(start, end):
                        key = (policy.key, a, b, tuple(sorted(allowed.items())))
                        rows = _cached(self.costs, key)
                        if rows is None:
                            payload = sale_request(a, b, allowed)
                            result = await self._read_sales(payload)
                            if len(result) != 1:
                                raise ValueError("Incomplete sales")
                            rows = parse_sales(result[0], allowed)
                            ttl = 300 if b == datetime.now(ZONE).date() else 3600
                            _save(self.costs, key, rows, ttl, 160)
                        for k, value in rows.items():
                            costs[k] += value
                        await asyncio.sleep(0)
                    known = True
            except (*ERRORS, HTTPException) as exc:
                log.warning("inventory expenses unavailable category=%s", type(exc).__name__)
        await self.confirm(scope)
        return {
            k: dict(
                write=writes.get(k, 0),
                sale=cents(costs[k]) if known and k in allowed else None,
                observed=k in costs if known and k in allowed else None,
            )
            for k in ids
        }

    async def _read_sales(self, payload):
        # A concurrent interactive OLAP report may briefly hold the shared session.
        # Only retry a read that did not start. Never repeat an uncertain iiko request.
        for pause in (0.25, 0.75, 1.5, None):
            try:
                return await run_in_threadpool(
                    self.indicators.licensed_report,
                    collect_reports,
                    self.repo.settings,
                    [payload],
                    validate_source=verify_primary,
                )
            except SyncError as exc:
                if pause is None or str(exc) != "sync_already_running":
                    raise
                await asyncio.sleep(pause)


def turnover(expenses, group):
    rows = [expenses.get(k, {}) for k in group["stores"]]
    if not rows or any(r.get("sale") is None or r.get("write") is None for r in rows):
        return None
    return sum(r["sale"] + r["write"] for r in rows)
