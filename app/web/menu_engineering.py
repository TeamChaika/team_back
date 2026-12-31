"""ABC/XYZ and Kasavana-Smith Menu Engineering over published OLAP dish reports."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, localcontext
from math import sqrt

from app.web.coverage import partial_days
from app.web.warehouse_analytics import require_department_report


def _abc_class(cumulative_share: Decimal) -> str:
    if cumulative_share <= Decimal("80"):
        return "A"
    if cumulative_share <= Decimal("95"):
        return "B"
    return "C"


def _xyz_class(daily_quantities: list[Decimal], loaded_days: int) -> tuple[str, Decimal | None]:
    if loaded_days < 3:
        return "—", None
    values = [float(v) for v in daily_quantities]
    if len(values) < loaded_days:
        values.extend([0.0] * (loaded_days - len(values)))
    mean = sum(values) / loaded_days
    if mean <= 0:
        return "Z", None
    variance = sum((v - mean) ** 2 for v in values) / loaded_days
    cv = Decimal(str(round((sqrt(variance) / mean) * 100, 1)))
    if cv <= Decimal("10"):
        return "X", cv
    if cv <= Decimal("25"):
        return "Y", cv
    return "Z", cv


def classify_dishes(rows: list[dict], loaded_days: int) -> dict:
    """Compute ABC/XYZ and Kasavana-Smith quadrants from grouped dish sales."""
    with localcontext() as ctx:
        ctx.prec = 28
        items = []
        for row in rows:
            qty = row.get("quantity")
            revenue = row.get("revenue") or Decimal(0)
            cost = row.get("cost")
            if qty is None or qty <= 0 or revenue <= 0:
                continue
            gross_profit = revenue - cost if cost is not None else None
            avg_price = revenue / qty
            unit_profit = gross_profit / qty if gross_profit is not None else None
            margin_pct = (
                (gross_profit / revenue) * Decimal(100)
                if gross_profit is not None and revenue > 0
                else None
            )
            markup_pct = (
                (gross_profit / cost) * Decimal(100)
                if gross_profit is not None and cost is not None and cost > 0
                else None
            )
            xyz, cv = _xyz_class(row.get("daily_quantities") or [], loaded_days)
            items.append(
                {
                    "dish_id": row.get("dish_id"),
                    "dish_name": row.get("dish_name") or "Без названия",
                    "quantity": qty,
                    "revenue": revenue,
                    "cost": cost,
                    "gross_profit": gross_profit,
                    "avg_price": avg_price,
                    "unit_profit": unit_profit,
                    "margin_pct": margin_pct,
                    "markup_pct": markup_pct,
                    "days_sold": row.get("days_sold", 0),
                    "xyz": xyz,
                    "cv_pct": cv,
                    "abc_revenue": "C",
                    "abc_profit": "—",
                    "quadrant": "unknown",
                }
            )

        total_revenue = sum((i["revenue"] for i in items), Decimal(0))
        total_qty = sum((i["quantity"] for i in items), Decimal(0))
        with_profit = [i for i in items if i["gross_profit"] is not None]
        total_profit = sum((i["gross_profit"] for i in with_profit), Decimal(0))
        total_cost = sum((i["cost"] for i in with_profit), Decimal(0))
        total_profit_qty = sum((i["quantity"] for i in with_profit), Decimal(0))

        # ABC by revenue
        items.sort(key=lambda i: (-i["revenue"], i["dish_name"]))
        running = Decimal(0)
        for item in items:
            share = (
                (item["revenue"] / total_revenue * Decimal(100))
                if total_revenue > 0
                else Decimal(0)
            )
            prev_running = running
            running += share
            item["revenue_share_pct"] = share
            item["abc_revenue"] = "A" if prev_running == 0 else _abc_class(running)

        # ABC by gross profit (only for positive-profit dishes)
        positive_profit = sorted(
            (i for i in with_profit if i["gross_profit"] > 0),
            key=lambda i: (-i["gross_profit"], i["dish_name"]),
        )
        pos_total_profit = sum((i["gross_profit"] for i in positive_profit), Decimal(0))
        running_p = Decimal(0)
        for item in positive_profit:
            share = (
                (item["gross_profit"] / pos_total_profit * Decimal(100))
                if pos_total_profit > 0
                else Decimal(0)
            )
            prev_running = running_p
            running_p += share
            item["abc_profit"] = "A" if prev_running == 0 else _abc_class(running_p)
        for item in with_profit:
            if item["gross_profit"] <= 0:
                item["abc_profit"] = "C"

        # Kasavana-Smith Matrix thresholds
        n_items = len(items)
        popularity_threshold = (
            (Decimal("70") / Decimal(n_items)) if n_items > 0 else Decimal(0)
        )
        avg_unit_profit = (
            total_profit / total_profit_qty if total_profit_qty > 0 else None
        )

        counts = {"star": 0, "plowhorse": 0, "puzzle": 0, "dog": 0, "unknown": 0}
        for item in items:
            pop_pct = (item["quantity"] / total_qty * Decimal(100)) if total_qty > 0 else Decimal(0)
            item["popularity_pct"] = pop_pct
            if item["unit_profit"] is None or avg_unit_profit is None:
                quadrant = "unknown"
            else:
                high_pop = pop_pct >= popularity_threshold
                high_margin = item["unit_profit"] >= avg_unit_profit
                if high_pop and high_margin:
                    quadrant = "star"
                elif high_pop and not high_margin:
                    quadrant = "plowhorse"
                elif not high_pop and high_margin:
                    quadrant = "puzzle"
                else:
                    quadrant = "dog"
            item["quadrant"] = quadrant
            counts[quadrant] += 1

        return {
            "summary": {
                "dish_count": n_items,
                "total_revenue": total_revenue,
                "total_cost": total_cost if with_profit else None,
                "total_profit": total_profit if with_profit else None,
                "total_quantity": total_qty,
                "popularity_threshold_pct": popularity_threshold,
                "avg_unit_profit": avg_unit_profit,
                "quadrants": counts,
            },
            "rows": items,
        }


def read_menu_engineering(db, scope, start: date, end: date) -> dict:
    require_department_report(scope)
    expected_days = (end - start).days + 1
    coverage = db.execute(
        "SELECT d.business_date,r.observed_at,s.checks FROM chaika.sales_report_days d "
        "JOIN chaika.sales_report_sets s ON s.id=d.current_set_id "
        "JOIN chaika.sales_reports r ON r.set_id=s.id "
        "WHERE d.source_id='primary' AND d.business_date BETWEEN %s AND %s "
        "AND r.kind='dishes' ORDER BY d.business_date",
        (start, end),
    ).fetchall()
    incomplete = {r["date"] for r in partial_days(coverage, scope.ids)}
    loaded_dates = {r["business_date"] for r in coverage} - incomplete
    raw_rows = db.execute(
        "SELECT d.business_date,"
        "NULLIF(x.dimensions->>'DishId','') AS dish_id,"
        "COALESCE(x.dimensions->>'DishName','') AS dish_name,"
        "SUM(x.revenue) AS revenue,"
        "CASE WHEN COUNT(x.cost)=COUNT(*) THEN SUM(x.cost) END AS cost,"
        "CASE WHEN COUNT(x.quantity)=COUNT(*) THEN SUM(x.quantity) END AS quantity "
        "FROM chaika.sales_report_days d "
        "JOIN chaika.sales_report_sets s ON s.id=d.current_set_id "
        "JOIN chaika.sales_reports r ON r.set_id=s.id "
        "JOIN chaika.sales_report_rows x ON x.report_id=r.id "
        "WHERE d.source_id='primary' AND d.business_date BETWEEN %s AND %s "
        "AND r.kind='dishes' AND x.department_id=ANY(%s::uuid[]) "
        "GROUP BY d.business_date, NULLIF(x.dimensions->>'DishId',''), "
        "CASE WHEN NULLIF(x.dimensions->>'DishId','') IS NULL "
        "THEN COALESCE(x.dimensions->>'DishName','') ELSE '' END, "
        "COALESCE(x.dimensions->>'DishName','')",
        (start, end, scope.ids),
    ).fetchall()

    grouped: dict[tuple[str | None, str], dict] = {}
    daily_qty: dict[tuple[str | None, str], dict[date, Decimal]] = defaultdict(
        lambda: defaultdict(Decimal)
    )
    for r in raw_rows:
        if r["business_date"] not in loaded_dates:
            continue
        key = (r["dish_id"], "" if r["dish_id"] else r["dish_name"])
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "dish_id": r["dish_id"],
                "dish_name": r["dish_name"],
                "revenue": Decimal(0),
                "cost": Decimal(0),
                "has_cost": True,
                "quantity": Decimal(0),
                "has_qty": True,
            }
            grouped[key] = entry
        if r["dish_name"]:
            entry["dish_name"] = r["dish_name"]
        entry["revenue"] += r["revenue"] or Decimal(0)
        if r["cost"] is None:
            entry["has_cost"] = False
        else:
            entry["cost"] += r["cost"]
        if r["quantity"] is None:
            entry["has_qty"] = False
        else:
            entry["quantity"] += r["quantity"]
            daily_qty[key][r["business_date"]] += r["quantity"]

    merged = []
    for key, entry in grouped.items():
        day_map = daily_qty[key]
        merged.append(
            {
                "dish_id": entry["dish_id"],
                "dish_name": entry["dish_name"],
                "revenue": entry["revenue"],
                "cost": entry["cost"] if entry["has_cost"] else None,
                "quantity": entry["quantity"] if entry["has_qty"] else None,
                "days_sold": len(day_map),
                "daily_quantities": list(day_map.values()),
            }
        )

    result = classify_dishes(merged, len(loaded_dates))
    missing_dates = [
        start + timedelta(days=i)
        for i in range(expected_days)
        if start + timedelta(days=i) not in loaded_dates
    ]
    return {
        "start": start,
        "end": end,
        "loaded_days": len(loaded_dates),
        "expected_days": expected_days,
        "complete": not missing_dates,
        "missing_dates": missing_dates,
        **result,
    }
