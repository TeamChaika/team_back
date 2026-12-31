"""Read actual raw-material postings, with independent end-of-day iiko balances."""

import json
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.integrations.iiko.errors import IikoError

ZONE = ZoneInfo("Europe/Moscow")
DAY = timedelta(days=1)
ZERO = Decimal(0)
EPS = Decimal("0.00000001")
CORRECTION = "INVENTORY_CORRECTION"


class StockRead(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: date
    end: date
    stores: list[UUID] = Field(min_length=1, max_length=400)
    product: UUID | None = None

    @model_validator(mode="after")
    def valid(self):
        if not (
            2001 <= self.start.year
            and self.start <= self.end <= datetime.now(ZONE).date()
            and (self.end - self.start).days < 366
            and len(set(self.stores)) == len(self.stores)
        ):
            raise ValueError("Invalid warehouse scope or date range")
        return self


class Transactions:
    def __init__(self, start, end, product=None, stores=()):
        self.start, self.end, self.product, self.stores = start, end, product, stores

    def iiko_body(self):
        dimensions = [
            "Account.Id",
            "Product.Id",
            "DateTime.Typed",
            "TransactionType",
            "Document",
            "Product.MeasureUnit",
        ]
        filters = {
            "DateTime.DateTyped": {
                "filterType": "DateRange",
                "periodType": "CUSTOM",
                "from": str(self.start) + "T00:00:00.000",
                "to": str(self.end + DAY) + "T00:00:00.000",
                "includeLow": True,
                "includeHigh": False,
            }
        }
        if self.product:
            dimensions.extend(["Contr-Product.Id", "Contr-Product.Name"])
            filters["Product.Id"] = {"filterType": "IncludeValues", "values": [str(self.product)]}
            filters["Account.Id"] = {
                "filterType": "IncludeValues",
                "values": list(map(str, self.stores)),
            }
        else:
            filters["TransactionType"] = {"filterType": "IncludeValues", "values": [CORRECTION]}
        return {
            "reportType": "TRANSACTIONS",
            "buildSummary": False,
            "groupByRowFields": dimensions,
            "groupByColFields": [],
            "aggregateFields": ["Amount.In", "Amount.Out", "Sum.Incoming", "Sum.Outgoing"],
            "filters": filters,
        }


async def transactions(auth, query):
    with TemporaryDirectory(prefix="iiko-ledger-") as tmp:
        path = Path(tmp) / "report.json"
        await auth.download_daily_sales(path, query=query, limit=24 * 1024 * 1024, read_timeout=24)
        rows = json.loads(path.read_bytes(), parse_float=Decimal)["data"]
        if not isinstance(rows, list):
            raise ValueError("Invalid transactions report")
        return rows


def number(value):
    if value is None or isinstance(value, bool):
        raise ValueError("No quantity")
    result = Decimal(str(value))
    if not result.is_finite():
        raise ValueError("Invalid amount")
    return result


def display(value):
    return value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def posting(row, start, end):
    day = datetime.fromisoformat(row["DateTime.Typed"]).date()
    if not start <= day <= end:
        raise ValueError("Date outside ledger")
    product, store = str(UUID(row["Product.Id"])), str(UUID(row["Account.Id"]))
    unit = row["Product.MeasureUnit"]
    if not unit or not row["TransactionType"]:
        raise ValueError("Incomplete dimensions")
    return dict(
        day=str(day),
        store=store,
        product=product,
        unit=unit,
        doc=str(row.get("Document") or ""),
        credit=number(row["Amount.In"]),
        debit=number(row["Amount.Out"]),
        cost_in=number(row["Sum.Incoming"]),
        cost_out=number(row["Sum.Outgoing"]),
    )


def balances(rows, req):
    result = {}
    for row in rows or []:
        key = UUID(row["store"])
        if key not in req.stores or key in result or UUID(row["product"]) != req.product:
            raise ValueError("Wrong scope or duplicate balance")
        result[key] = number(row["amount"])
    return result


def inventory_line(p):
    return dict(
        day=p["day"],
        doc=p["doc"],
        store=p["store"],
        qty=display(number(p["credit"]) - number(p["debit"])),
        value=number(p["cost_in"]) - number(p["cost_out"]),
    )


def reconcile(req, rows, before, after):
    opening, closing = balances(before, req), balances(after, req)
    moves = defaultdict(Decimal)
    parts = defaultdict(Decimal)
    names = {}
    ids = {"in": set(), "out": set()}
    sums = defaultdict(Decimal)
    changes = []
    unit = None
    for row in rows:
        p = posting(row, req.start, req.end)
        key = UUID(p["store"])
        if (
            key not in req.stores
            or UUID(p["product"]) != req.product
            or (unit and unit != p["unit"])
        ):
            raise ValueError("Wrong warehouse, product or unit")
        unit = p["unit"]
        moves[key] += p["credit"] - p["debit"]
        if row["TransactionType"] == CORRECTION:
            line = inventory_line(p)
            changes.append(line)
            if p["debit"] or p["credit"]:
                sums["short"] += display(p["debit"])
                sums["surplus"] += display(p["credit"])
            sums["loss"] += p["cost_out"]
            sums["gain"] += p["cost_in"]
            continue
        for direction, field in (("in", "credit"), ("out", "debit")):
            if p[field]:
                sums[direction] += display(p[field])
                if p["doc"]:
                    ids[direction].add((key, p["day"], row["TransactionType"], p["doc"]))
        if p["debit"]:
            counterpart = row.get("Contr-Product.Id")
            if counterpart and UUID(counterpart) != req.product:
                parts[counterpart] += display(p["debit"])
                names[counterpart] = row.get("Contr-Product.Name") or "Без наименования"
            elif counterpart:
                sums["direct"] += display(p["debit"])
            else:
                sums["other"] += display(p["debit"])
    status = "matched"
    inferred = False
    differences = []
    total = ZERO
    relevant = set(moves) | set(opening) | set(closing)
    for k in sorted(relevant, key=str):
        delta = opening.get(k, ZERO) + moves[k] - closing.get(k, ZERO)
        total += delta
        missing = k not in opening or k not in closing
        inferred |= missing
        if abs(delta) > EPS or (k not in opening and k not in closing):
            differences.append(dict(store=str(k), qty=delta if not missing else None))
            if missing:
                status = "unknown"
            elif status != "unknown":
                status = "mismatch"
    if not relevant or before is None or after is None:
        status = "unknown"

    # Zero lines are suppressed by balance/stores. Infer only against a complete,
    # nonempty ledger, never from failed requests or an unexplained difference.
    def cut(known):
        return (
            None
            if not relevant or (status == "unknown" and set(known) != relevant)
            else sum(known.values(), ZERO)
        )

    start, end = cut(opening), cut(closing)
    rounded = None
    if start is not None and end is not None:
        rounded = (
            display(start)
            + sums["in"]
            - sums["out"]
            + sums["surplus"]
            - sums["short"]
            - display(end)
        )
    return {
        **{
            k: sums[k] for k in ("in", "out", "direct", "other", "short", "surplus", "loss", "gain")
        },
        "status": status,
        "opening": start,
        "closing": end,
        "unit": unit,
        "inferred": inferred and status == "matched",
        "variance": total if status != "unknown" else None,
        "rounded": rounded,
        "differences": differences,
        "in_documents": len(ids["in"]),
        "out_documents": len(ids["out"]),
        "changes": sorted(changes, key=lambda p: (p["day"], p["doc"])),
        "components": [
            dict(name=names[c], qty=q) for c, q in sorted(parts.items(), key=lambda p: -p[1])
        ],
    }


async def read_ledger(auth, req):
    rows = await transactions(auth, Transactions(req.start, req.end, req.product, req.stores))

    async def cut(day):
        result = []
        # Keep query strings short for reverse proxies.
        for n in range(0, len(req.stores), 32):
            with TemporaryDirectory(prefix="iiko-balance-") as tmp:
                path = Path(tmp) / "stock.json"
                try:
                    await auth.download_store_balances(
                        path,
                        timestamp=datetime.combine(day, time(23, 59, 59)),
                        department_ids=[],
                        store_ids=req.stores[n : n + 32],
                        product_ids=[req.product],
                    )
                except IikoError:
                    return None
                data = json.loads(path.read_bytes(), parse_float=Decimal)
                if not isinstance(data, list):
                    raise ValueError("Invalid stock snapshot")
                result.extend(data)
        return result

    return reconcile(req, rows, await cut(req.start - DAY), await cut(req.end))
