"""Monthly revenue, food cost and average check Plan vs Fact tracking."""

import calendar
from datetime import date, datetime
from decimal import Decimal, localcontext
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.web.coverage import ZONE, financial_scope_gaps, partial_days
from app.web.permissions import require_section
from app.web.repository import serial
from app.web.warehouse_analytics import require_department_report


def parse_month(value: str | None) -> date:
    if not value:
        today = datetime.now(ZONE).date()
        return today.replace(day=1)
    try:
        parts = value.strip().split("-")
        if len(parts) != 2:
            raise ValueError
        year, month = int(parts[0]), int(parts[1])
        return date(year, month, 1)
    except ValueError:
        raise HTTPException(422, "Укажите месяц в формате ГГГГ-ММ.") from None


class MonthlyPlanWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    department_id: UUID
    month: str
    revenue_target: Decimal | None = Field(default=None, ge=0, le=Decimal("999999999999.99"))
    food_cost_pct_target: Decimal | None = Field(default=None, ge=0, le=100)
    avg_check_target: Decimal | None = Field(default=None, ge=0, le=Decimal("9999999999.99"))

    @field_validator("month")
    @classmethod
    def valid_month(cls, value: str) -> str:
        parsed = parse_month(value)
        return parsed.strftime("%Y-%m")


def compute_progress(
    month_start: date,
    today: date,
    loaded_days: int,
    actual_revenue: Decimal | None,
    actual_cost: Decimal | None,
    actual_checks: Decimal | None,
    revenue_target: Decimal | None,
    food_cost_pct_target: Decimal | None,
    avg_check_target: Decimal | None,
) -> dict:
    days_in_month = calendar.monthrange(month_start.year, month_start.month)[1]
    month_end = month_start.replace(day=days_in_month)
    if today < month_start:
        elapsed_days = 0
    elif today > month_end:
        elapsed_days = days_in_month
    else:
        elapsed_days = today.day

    with localcontext() as ctx:
        ctx.prec = 28
        revenue_pct = (
            (actual_revenue / revenue_target) * Decimal(100)
            if actual_revenue is not None and revenue_target and revenue_target > 0
            else None
        )
        forecast_revenue = None
        if actual_revenue is not None and loaded_days > 0:
            if month_start <= today <= month_end and loaded_days >= elapsed_days - 1:
                forecast_revenue = actual_revenue * days_in_month / loaded_days
            elif today > month_end and loaded_days == days_in_month:
                forecast_revenue = actual_revenue
        forecast_pct = (
            (forecast_revenue / revenue_target) * Decimal(100)
            if forecast_revenue is not None and revenue_target and revenue_target > 0
            else None
        )
        actual_food_cost_pct = (
            (actual_cost / actual_revenue) * Decimal(100)
            if actual_cost is not None and actual_revenue and actual_revenue > 0
            else None
        )
        actual_avg_check = (
            actual_revenue / actual_checks
            if actual_revenue is not None and actual_checks and actual_checks > 0
            else None
        )
        return {
            "days_in_month": days_in_month,
            "elapsed_days": elapsed_days,
            "loaded_days": loaded_days,
            "actual_revenue": actual_revenue,
            "revenue_target": revenue_target,
            "revenue_pct": revenue_pct,
            "forecast_revenue": forecast_revenue,
            "forecast_pct": forecast_pct,
            "actual_food_cost_pct": actual_food_cost_pct,
            "food_cost_pct_target": food_cost_pct_target,
            "actual_avg_check": actual_avg_check,
            "avg_check_target": avg_check_target,
        }


def read_plans(repo, scope, month_str: str | None) -> dict:
    require_department_report(scope)
    month_start = parse_month(month_str)
    days_in_month = calendar.monthrange(month_start.year, month_start.month)[1]
    month_end = month_start.replace(day=days_in_month)
    today = datetime.now(ZONE).date()
    names = {d["id"]: d.get("name") or str(d["id"]) for d in scope.departments}

    with repo.connection(repeatable=True) as db:
        plan_rows = db.execute(
            "SELECT department_id, revenue_target, food_cost_pct_target, avg_check_target, "
            "updated_at FROM chaika.monthly_plans "
            "WHERE month=%s AND department_id=ANY(%s::uuid[])",
            (month_start, scope.ids),
        ).fetchall()
        actual_rows = db.execute(
            "SELECT x.department_id, d.business_date, "
            "COALESCE(SUM(x.revenue), 0) AS revenue, "
            "CASE WHEN COUNT(x.cost)=COUNT(*) THEN SUM(x.cost) END AS cost, "
            "CASE WHEN COUNT(x.checks)=COUNT(*) THEN SUM(x.checks) END AS checks "
            "FROM chaika.sales_report_days d "
            "JOIN chaika.sales_report_sets s ON s.id=d.current_set_id "
            "JOIN chaika.sales_reports r ON r.set_id=s.id "
            "JOIN chaika.sales_report_rows x ON x.report_id=r.id "
            "WHERE d.source_id='primary' AND d.business_date BETWEEN %s AND %s "
            "AND r.kind='daily' AND x.department_id=ANY(%s::uuid[]) "
            "GROUP BY x.department_id,d.business_date",
            (month_start, month_end, scope.ids),
        ).fetchall()
        reports = db.execute(
            "SELECT d.business_date,r.observed_at,s.checks "
            "FROM chaika.sales_report_days d "
            "JOIN chaika.sales_report_sets s ON s.id=d.current_set_id "
            "JOIN chaika.sales_reports r ON r.set_id=s.id "
            "WHERE d.source_id='primary' AND d.business_date BETWEEN %s AND %s "
            "AND r.kind='daily'",
            (month_start, month_end),
        ).fetchall()

    plans = {r["department_id"]: r for r in plan_rows}
    planned = [key for key, plan in plans.items() if plan["revenue_target"] is not None]
    rows = {key: {} for key in scope.ids}
    for row in actual_rows:
        rows[row["department_id"]][row["business_date"]] = row

    def progress(ids):
        # Only combine comparable days. An absent row means zero only with
        # evidence from iiko that this specific restaurant was covered.
        selected = [row for key in ids for row in rows[key].values()]
        days = {r["business_date"] for r in reports} if ids else set()
        days.difference_update(financial_scope_gaps(reports, selected, ids))
        days.difference_update(row["date"] for row in partial_days(reports, ids))
        complete = [row for row in selected if row["business_date"] in days]

        def amount(field):
            if not days or any(row[field] is None for row in complete):
                return None
            return sum((row[field] for row in complete), Decimal(0))

        def target(field):
            values = [plans.get(key, {}).get(field) for key in ids]
            present = [v for v in values if v is not None]
            if not present:
                return None
            if field == "revenue_target":
                return sum(present, Decimal(0))
            return sum(present, Decimal(0)) / len(present)

        return compute_progress(
            month_start,
            today,
            len(days),
            amount("revenue"),
            amount("cost"),
            amount("checks"),
            target("revenue_target"),
            target("food_cost_pct_target"),
            target("avg_check_target"),
        )

    items = [
        {
            "department_id": key,
            "department": names.get(key, str(key)),
            "updated_at": plans.get(key, {}).get("updated_at"),
            **progress([key]),
        }
        for key in scope.ids
    ]
    items.sort(key=lambda item: item["department"])
    totals = {
        **progress(planned or scope.ids),
        "planned_departments": len(planned),
        "department_count": len(scope.ids),
    }
    return serial(
        {
            "month": month_start.strftime("%Y-%m"),
            "totals": totals,
            "departments": items,
        }
    )


def save_plan(administration, actor: UUID, payload: MonthlyPlanWrite) -> dict:
    month_start = parse_month(payload.month)
    with administration.write(actor) as db:
        scope = administration.repo._read_scope(db, actor, payload.department_id)
        require_department_report(scope)
        require_section(scope.user, "overview")
        venue = db.execute(
            "SELECT 1 FROM chaika.corporate_nodes WHERE source_id='primary' AND id=%s "
            "AND type IN ('DEPARTMENT', 'CENTRALSTORE', 'MANUFACTURE')",
            (payload.department_id,),
        ).fetchone()
        if not venue:
            raise HTTPException(404, "Заведение не найдено.")
        if (
            payload.revenue_target is None
            and payload.food_cost_pct_target is None
            and payload.avg_check_target is None
        ):
            db.execute(
                "DELETE FROM chaika.monthly_plans WHERE department_id=%s AND month=%s",
                (payload.department_id, month_start),
            )
        else:
            db.execute(
                "INSERT INTO chaika.monthly_plans "
                "(department_id, month, revenue_target, food_cost_pct_target, "
                "avg_check_target, updated_by, updated_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, now()) "
                "ON CONFLICT(department_id, month) DO UPDATE SET "
                "revenue_target=EXCLUDED.revenue_target, "
                "food_cost_pct_target=EXCLUDED.food_cost_pct_target, "
                "avg_check_target=EXCLUDED.avg_check_target, "
                "updated_by=EXCLUDED.updated_by, updated_at=now()",
                (
                    payload.department_id,
                    month_start,
                    payload.revenue_target,
                    payload.food_cost_pct_target,
                    payload.avg_check_target,
                    actor,
                ),
            )
        administration.audit(db, actor, "monthly_plan.save", payload.department_id)
    return serial({"status": "ok", "month": payload.month, "department_id": payload.department_id})
