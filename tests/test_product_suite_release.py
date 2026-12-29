"""Guards for product features layered on the performance release."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from psycopg.rows import dict_row
from test_overview import A, B, scope, seed_day
from test_reference_sync import bundle as bundle
from test_reference_sync import db as db
from test_reference_sync import stage

from app.sync_references import publish
from app.web.administration import Administration
from app.web.assistant import Context, DataTools
from app.web.assistant_store import same_context
from app.web.menu_engineering import read_menu_engineering
from app.web.plans import MonthlyPlanWrite, read_plans, save_plan
from app.web.warehouse_sales import WarehouseSales


def single_connection(db):
    @contextmanager
    def connection(*, repeatable):
        assert repeatable
        original = db.row_factory
        try:
            db.row_factory = dict_row
            yield db
        finally:
            db.row_factory = original

    return SimpleNamespace(connection=connection)


def test_targets_use_only_comparable_venues_and_distinguish_zero_from_missing(db):
    db.execute(
        "INSERT INTO chaika.monthly_plans(department_id,month,revenue_target,updated_by)"
        " VALUES (%s, '2025-01-01', 1000, %s)",
        (A, uuid4()),
    )
    seed_day(db, date(2025, 1, 1), [{"department_id": B, "revenue": 5000}])
    repo = single_connection(db)
    totals = read_plans(repo, scope(A, B), "2025-01")["totals"]
    assert totals["planned_departments"] == 1
    assert totals["department_count"] == 2
    assert totals["loaded_days"] == 0
    assert totals["actual_revenue"] is totals["revenue_pct"] is totals["forecast_revenue"] is None
    seed_day(db, date(2025, 1, 2), [{"department_id": A, "revenue": 0}])
    totals = read_plans(repo, scope(A, B), "2025-01")["totals"]
    assert totals["loaded_days"] == 1
    assert Decimal(totals["actual_revenue"]) == 0
    seed_day(db, date(2025, 1, 3), [{"department_id": A, "revenue": 250}])
    totals = read_plans(repo, scope(A, B), "2025-01")["totals"]
    assert Decimal(totals["revenue_pct"]) == 25
    assert totals["forecast_revenue"] is None
    assert read_plans(repo, scope(B), "2025-01")["totals"]["revenue_target"] is None


def test_partial_capture_excluded_from_plans_and_menu(db):
    day = date(2025, 1, 4)
    row = {"department_id": A, "revenue": 900, "dimensions": {"DishName": "Example"}}
    seed_day(db, day, [row], [row], observed=datetime(2025, 1, 4, 9, tzinfo=UTC))
    repo = single_connection(db)
    assert read_plans(repo, scope(A), "2025-01")["totals"]["loaded_days"] == 0
    with repo.connection(repeatable=True) as conn:
        menu = read_menu_engineering(conn, scope(A), day, day)
    assert menu["rows"] == [] and menu["missing_dates"] == [day]


def test_warehouse_trend_reads_only_two_matching_ranges(monkeypatch):
    sales = WarehouseSales(None)
    captures = []

    def get(current, start, end, kinds):
        captures.append((start, end, kinds))
        return {"coverage": [], "rows": {"daily": []}}

    monkeypatch.setattr(sales, "get", get)
    target = scope(A)
    target.user["warehouse_scope_mode"] = "selected"
    result = sales.overview(
        target, date(2026, 1, 5), date(2026, 1, 6), "day", trend_only=True, compare="yoy"
    )
    assert result["compare"] == "yoy" and len(result["trend"]) == 2
    assert captures == [
        (date(year, 1, 5), date(year, 1, 6), ("daily",)) for year in (2025, 2026)
    ]


def test_assistant_never_switches_a_purchase_conversation_into_analytics():
    context = Context()
    previous = context.model_dump(exclude={"mode", "recent_period"})
    assert same_context(previous, context.model_dump())
    assert not same_context(previous, Context(mode="analytics").model_dump())
    target = scope(A)
    target.user.update(sections=["sales"], warehouse_scope_mode="selected")
    tools = DataTools(None, target, context)
    assert tools.available_tools(True) == []
    with pytest.raises(HTTPException) as exc:
        asyncio.run(tools.call("sales_overview", "{}"))
    assert exc.value.status_code == 422
    tools = DataTools(None, target, Context(mode="analytics"))
    assert [t["name"] for t in tools.available_tools(True)] == ["sales_overview"]


def test_plan_write_requires_fresh_venue_access_and_preserves_audit(db, bundle):
    sources, snapshots = stage(db, bundle)
    publish(db, sources, snapshots)
    venue = db.execute(
        "SELECT id FROM chaika.corporate_nodes WHERE source_id='primary' AND type='DEPARTMENT'"
    ).fetchone()[0]
    actor = uuid4()
    repo = single_connection(db)
    target = scope(venue)
    target.user.update(sections=["overview"], warehouse_scope_mode="selected")
    repo._read_scope = lambda conn, user, selected: target
    admin = Administration(repo)
    admin.write = lambda identifier: repo.connection(repeatable=True)
    plan = MonthlyPlanWrite(department_id=venue, month="2025-01", revenue_target=120)
    with pytest.raises(HTTPException) as exc:
        save_plan(admin, actor, plan)
    assert exc.value.status_code == 403
    target.user.update(warehouse_scope_mode="all", sections=["sales"])
    with pytest.raises(HTTPException) as exc:
        save_plan(admin, actor, plan)
    assert exc.value.status_code == 403
    target.user.update(sections=["overview"])
    save_plan(admin, actor, plan)
    assert db.execute(
        "SELECT revenue_target,updated_by FROM chaika.monthly_plans WHERE department_id=%s",
        (venue,),
    ).fetchone() == (120, actor)
    assert db.execute(
        "SELECT count(*) FROM chaika.portal_admin_audit WHERE actor_id=%s AND target_id=%s",
        (actor, venue),
    ).fetchone()[0] == 1
