"""Aggregate authorized iiko documents before limiting any model-facing breakdown."""

from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, localcontext

from fastapi import HTTPException

from app.web.coverage import ZONE
from app.web.overview import change
from app.web.permissions import sections_for


def _counts(rows):
    posted = [r for r in rows if r["status"] == "PROCESSED"]
    costs = [r["writeoff_sum"] for r in posted if r["writeoff_sum"] is not None]
    known = sum(costs) if costs else None
    return dict(
        total_documents=len(rows),
        posted=len(posted),
        drafts=sum(r["status"] == "NEW" for r in rows),
        deleted=sum(r["status"] == "DELETED" for r in rows),
        other=sum(r["status"] not in ("PROCESSED", "NEW", "DELETED") for r in rows),
        unknown_cost=len(posted) - len(costs),
        known_cost=known,
        cost=known if len(posted) == len(costs) else None,
    )


def _rank(rows, old, key, label):
    groups, previous = defaultdict(list), defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    for row in old:
        previous[row[key]].append(row)
    result = []
    for group, records in groups.items():
        current = _counts(records)
        before = _counts(previous[group])
        result.append(
            dict(
                id=group,
                **{label: records[0][label]},
                **current,
                change=change(current["cost"], before["cost"]),
            )
        )
    return sorted(
        result, key=lambda r: (r["known_cost"] is None, -(r["known_cost"] or 0), r[label] or "")
    )


def revenue_shares(repo, scope, start, end, result):
    """No revenue inference for users with only cost rights or selected warehouses."""
    if (
        scope.warehouse_restricted
        or not {"sales", "overview"}.intersection(sections_for(scope.user))
        or result["cost"] is None
    ):
        return None
    authorized = set(scope.ids)
    restaurants = tuple(
        d["id"]
        for d in scope.departments
        if d["id"] in authorized and d.get("type") == "DEPARTMENT"
    )
    if not restaurants:
        return None
    try:
        # Use the same stored dates as the writeoffs. Do not mix in live POS sales.
        sales = repo.sales(
            replace(scope, selected=restaurants), "daily", start, end, with_scope_coverage=True
        )
    except HTTPException as error:
        if error.status_code not in (413, 423, 503):
            raise
        return None
    if (
        not sales["complete"]
        or sales["partial_days"]
        or sales["incomplete_scope_dates"]
        or sales["reconciliation_issues"]
    ):
        return None
    revenues = defaultdict(Decimal)
    for row in sales["rows"]:
        if row.get("revenue") is None:
            return None
        revenues[str(row["department_id"])] += Decimal(str(row["revenue"]))
    matched = True
    for part in result["by_venue"]:
        value = revenues.get(str(part["id"]))
        if part["id"] not in restaurants and part.get("posted"):
            matched = False
        if value and value > 0 and part["cost"] is not None:
            part["revenue_share"] = 100 * part["cost"] / value
    denominator = sum(revenues.values())
    if matched and denominator > 0:
        return 100 * result["cost"] / denominator
    return None


def _read(db, spec, scope, start, end):
    query = f"""SELECT {spec["fields"]}, t.store_id, s.parent_id, {spec["day"]} AS day
              FROM {spec["base"]} WHERE t.source_id='primary' AND {spec["guard"]}
              AND {spec["day"]} BETWEEN %s AND %s ORDER BY {spec["day"]} DESC, t.id"""
    rows = db.execute(query, [*spec["params"], start, end]).fetchall()
    parents = {
        r["id"]: r["parent_id"]
        for r in db.execute(
            "SELECT id,parent_id FROM chaika.corporate_nodes WHERE source_id='primary'"
        )
    }
    ids = set(scope.ids)
    venues = {v["id"]: v.get("name") for v in scope.departments if v["id"] in ids}
    for r in rows:
        node = r["parent_id"]
        visited = set()
        while node and node not in venues and node not in visited:
            visited.add(node)
            node = parents.get(node)
        r["venue_id"] = node if node in venues else None
        r["venue"] = venues.get(node) or "Без привязки к заведению"
    return rows


def _products(db, rows):
    ids = [r["id"] for r in rows if r["status"] == "PROCESSED" and r["writeoff_sum"] is not None]
    if not ids:
        return []
    return db.execute(
        "SELECT coalesce(p.name,'Без названия') AS product,sum(i.cost) AS cost "
        "FROM chaika.writeoff_items i LEFT JOIN chaika.products p ON "
        "p.source_id=i.source_id AND p.id=i.product_id "
        "WHERE i.source_id='primary' AND i.document_id=ANY(%s::uuid[]) AND i.present_in_latest "
        "GROUP BY i.product_id,p.name ORDER BY cost DESC,i.product_id LIMIT 5",
        (ids,),
    ).fetchall()


def writeoff_totals(repo, scope, start, end, *, venue="", details=False):
    if venue.strip():
        ids = set(scope.ids)
        matches = [
            v["id"]
            for v in scope.departments
            if v["id"] in ids and (v.get("name") or "").casefold() == venue.strip().casefold()
        ]
        if len(matches) != 1:
            return {"error": "Уточните название доступного заведения."}
        scope = repo.scope(scope.user["id"], matches[0])
    spec = repo.resource_query(scope, "writeoffs")
    previous_end = start - timedelta(days=1)
    previous_start = previous_end - (end - start)
    with repo.connection(repeatable=True) as db:
        records = _read(db, spec, scope, previous_start, end)
        rows = [r for r in records if r["day"] >= start]
        old = [r for r in records if r["day"] < start]
        products = _products(db, rows)
    with localcontext() as context:
        context.prec = 70
        previous = _counts(old)
        result = _counts(rows)
        result.update(
            start=start,
            end=end,
            provisional=end == datetime.now(ZONE).date(),
            previous=dict(start=previous_start, end=previous_end, **previous),
            change=change(result["cost"], previous["cost"]),
            by_store=_rank(rows, old, "store_id", "store"),
            by_venue=_rank(rows, old, "venue_id", "venue"),
            top_products=products,
        )
        result["revenue_share"] = revenue_shares(repo, scope, start, end, result)
    for name in ("by_store", "by_venue"):
        for part in result[name]:
            part.pop("id")
        result["omitted_" + name] = max(0, len(result[name]) - 10)
        result[name] = result[name][:10]
    if details:
        result["documents"] = [
            {k: r[k] for k in ("date", "store", "status", "writeoff_sum")} for r in rows[:15]
        ]
        result["omitted"] = max(0, len(rows) - 15)
    return result
