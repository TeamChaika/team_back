"""Tests for YoY overview, Menu Engineering ABC/XYZ, Monthly Plans, Action Center,
expanded AI assistant analytics tools, and proactive Telegram anomaly alerts."""

import asyncio
from datetime import date
from decimal import Decimal

import httpx
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from test_overview import A, seed_day
from test_reference_sync import db as db

from app.anomaly_alerts import detect_department_anomalies
from app.core.config import Settings
from app.portal import create_portal
from app.web.anomaly_alerts import AnomalyRuleWrite
from app.web.assistant import Context, DataTools
from app.web.menu_engineering import classify_dishes, read_menu_engineering
from app.web.overview import comparison_bounds, read_overview, shift_year_back
from app.web.plans import MonthlyPlanWrite, compute_progress, read_plans
from app.web.repository import Scope
from app.web.settings import WebSettings
from tests.test_portal import DEPARTMENT, USER, FakeRepository, login, provider


def test_yoy_comparison_bounds_handles_leap_day():
    assert shift_year_back(date(2024, 2, 29)) == date(2023, 2, 28)
    assert comparison_bounds(date(2026, 10, 1), date(2026, 10, 7), "previous") == (
        date(2026, 9, 24),
        date(2026, 9, 30),
    )
    assert comparison_bounds(date(2026, 10, 1), date(2026, 10, 7), "yoy") == (
        date(2025, 10, 1),
        date(2025, 10, 7),
    )


def test_yoy_overview_reads_same_dates_last_year(db):
    seed_day(db, date(2025, 10, 1), [{"department_id": A, "revenue": Decimal("1000"), "cost": 400}])
    seed_day(db, date(2026, 10, 1), [{"department_id": A, "revenue": Decimal("1500"), "cost": 450}])
    original = db.row_factory
    db.row_factory = dict_row
    try:
        scope = Scope({"role": "manager"}, ({"id": A, "name": "Point A"},), None, (), ())
        result = read_overview(
            db, scope, date(2026, 10, 1), date(2026, 10, 1), "day", compare="yoy"
        )
    finally:
        db.row_factory = original
    assert result["compare"] == "yoy"
    assert result["current"]["totals"]["revenue"] == Decimal("1500")
    assert result["previous"]["totals"]["revenue"] == Decimal("1000")
    assert result["changes"]["revenue"]["percent"] == Decimal("50")


def test_menu_engineering_classifies_abc_xyz_and_quadrants():
    rows = [
        {
            "dish_id": "d1",
            "dish_name": "Стейк Рибай",
            "revenue": Decimal("10000"),
            "cost": Decimal("3000"),
            "quantity": Decimal("10"),
            "days_sold": 3,
            "daily_quantities": [Decimal("3"), Decimal("4"), Decimal("3")],
        },
        {
            "dish_id": "d2",
            "dish_name": "Картофель фри",
            "revenue": Decimal("2500"),
            "cost": Decimal("1800"),
            "quantity": Decimal("25"),
            "days_sold": 3,
            "daily_quantities": [Decimal("8"), Decimal("9"), Decimal("8")],
        },
        {
            "dish_id": "d3",
            "dish_name": "Тартар",
            "revenue": Decimal("1600"),
            "cost": Decimal("300"),
            "quantity": Decimal("2"),
            "days_sold": 1,
            "daily_quantities": [Decimal("2")],
        },
        {
            "dish_id": "d4",
            "dish_name": "Морс",
            "revenue": Decimal("200"),
            "cost": Decimal("160"),
            "quantity": Decimal("2"),
            "days_sold": 1,
            "daily_quantities": [Decimal("2")],
        },
    ]
    result = classify_dishes(rows, loaded_days=3)
    by_name = {r["dish_name"]: r for r in result["rows"]}
    assert by_name["Стейк Рибай"]["abc_revenue"] == "A"
    assert by_name["Стейк Рибай"]["quadrant"] == "star"
    assert by_name["Картофель фри"]["quadrant"] == "plowhorse"
    assert by_name["Картофель фри"]["xyz"] == "X"
    assert by_name["Тартар"]["quadrant"] == "puzzle"
    assert by_name["Тартар"]["xyz"] == "Z"
    assert by_name["Морс"]["quadrant"] == "dog"
    assert result["summary"]["quadrants"] == {
        "star": 1,
        "plowhorse": 1,
        "puzzle": 1,
        "dog": 1,
        "unknown": 0,
    }


def test_menu_engineering_reads_from_postgres(db):
    seed_day(
        db,
        date(2026, 10, 5),
        daily=[],
        dishes=[
            {
                "department_id": A,
                "revenue": Decimal("5000"),
                "cost": Decimal("1500"),
                "quantity": Decimal("5"),
                "dimensions": {"DishId": "dish-1", "DishName": "Уха"},
            }
        ],
        kinds=("dishes",),
    )
    original = db.row_factory
    db.row_factory = dict_row
    try:
        scope = Scope({"role": "manager"}, ({"id": A, "name": "Point A"},), None, (), ())
        report = read_menu_engineering(db, scope, date(2026, 10, 5), date(2026, 10, 5))
    finally:
        db.row_factory = original
    assert report["complete"] is True
    assert len(report["rows"]) == 1
    assert report["rows"][0]["dish_name"] == "Уха"
    assert report["rows"][0]["gross_profit"] == Decimal("3500")


def test_monthly_plan_progress_forecast():
    progress = compute_progress(
        month_start=date(2026, 10, 1),
        today=date(2026, 10, 10),
        loaded_days=10,
        actual_revenue=Decimal("1000000"),
        actual_cost=Decimal("280000"),
        actual_checks=Decimal("500"),
        revenue_target=Decimal("3100000"),
        food_cost_pct_target=Decimal("30"),
        avg_check_target=Decimal("1900"),
    )
    assert progress["days_in_month"] == 31
    assert progress["forecast_revenue"] == Decimal("3100000")
    assert progress["forecast_pct"] == Decimal("100")
    assert progress["actual_food_cost_pct"] == Decimal("28")
    assert progress["actual_avg_check"] == Decimal("2000")


def test_monthly_plan_schema_and_read_on_postgres(db):
    seed_day(
        db,
        date(2026, 10, 2),
        daily=[
            {
                "department_id": A,
                "revenue": Decimal("50000"),
                "cost": Decimal("15000"),
                "checks": 25,
            }
        ],
    )
    db.execute(
        "INSERT INTO chaika.monthly_plans "
        "(department_id, month, revenue_target, food_cost_pct_target, "
        "avg_check_target, updated_by) "
        "VALUES (%s, '2026-10-01', 1500000, 30, 2000, %s)",
        (A, USER),
    )

    class SingleConnRepo:
        def connection(self, *, repeatable=False):
            from contextlib import contextmanager

            @contextmanager
            def _ctx():
                orig = db.row_factory
                db.row_factory = dict_row
                try:
                    yield db
                finally:
                    db.row_factory = orig

            return _ctx()

    scope = Scope({"role": "manager"}, ({"id": A, "name": "Point A"},), None, (), ())
    result = read_plans(SingleConnRepo(), scope, "2026-10")
    assert result["month"] == "2026-10"
    assert Decimal(result["totals"]["actual_revenue"]) == Decimal("50000")
    assert Decimal(result["totals"]["revenue_target"]) == Decimal("1500000")
    assert len(result["departments"]) == 1


def test_monthly_plan_write_validation():
    payload = MonthlyPlanWrite(
        department_id=DEPARTMENT,
        month="2026-10",
        revenue_target=Decimal("2000000"),
        food_cost_pct_target=Decimal("28.5"),
    )
    assert payload.month == "2026-10"


def test_anomaly_detection_flags_sales_discounts_and_returns(db):
    seed_day(
        db,
        date(2026, 10, 4),
        daily=[
            {
                "department_id": A,
                "revenue": Decimal("80000"),
                "cost": Decimal("25000"),
                "checks": 40,
            }
        ],
    )
    db.execute("SET LOCAL ROLE postgres")
    db.execute(
        "UPDATE chaika.sales_report_rows SET discount=20000, return_sum=7500 "
        "WHERE department_id=%s",
        (A,),
    )
    db.execute("SET LOCAL ROLE chaika_backend")
    orig = db.row_factory
    db.row_factory = dict_row
    try:
        items = detect_department_anomalies(
            db,
            A,
            "Чайка",
            business_date=date(2026, 10, 4),
            price_jump_percent=Decimal("15"),
            discount_percent_max=Decimal("10"),
            return_sum_max=Decimal("5000"),
            negative_stock_enabled=False,
            sync_failure_enabled=False,
        )
    finally:
        db.row_factory = orig
    assert len(items) == 1
    assert items[0].kind == "sales_anomaly"
    assert "скидки 20.0%" in items[0].details
    assert "возвраты 7,500" in items[0].details


def test_anomaly_rule_validation():
    rule = AnomalyRuleWrite(
        revision=0,
        chat_id="-1001234567890",
        enabled=True,
        price_jump_percent=Decimal("12"),
        discount_percent_max=Decimal("8"),
        return_sum_max=Decimal("3000"),
    )
    assert rule.chat_id == "-1001234567890"


def test_expanded_assistant_analytics_mode_checks_permissions_and_calls_tools():
    class AnalyticsRepo(FakeRepository):
        def menu_engineering(self, scope, start, end):
            return {
                "complete": True,
                "summary": {"dish_count": 1, "quadrants": {"star": 1}},
                "rows": [
                    {
                        "dish_name": "Стейк",
                        "quantity": "10",
                        "revenue": "10000",
                        "margin_pct": "70",
                        "markup_pct": "233",
                        "abc_revenue": "A",
                        "xyz": "X",
                        "quadrant": "star",
                    }
                ],
            }

        def balances(self, scope, q, offset, store_id, product_id, sort, direction):
            return {"rows": [{"product": "Сливки", "store": "Бар", "amount": "-2.5"}]}

    repo = AnalyticsRepo()
    scope = repo.scope(USER)
    tools = DataTools(repo, scope, Context(mode="analytics"))
    tool_names = {t["name"] for t in tools.available_tools(False)}
    assert {
        "search_products",
        "sales_overview",
        "menu_engineering",
        "writeoffs_summary",
        "stock_anomalies",
    } <= tool_names

    async def run():
        res_menu = await tools.call(
            "menu_engineering", '{"start":"2026-10-01","end":"2026-10-07","quadrant":"star"}'
        )
        assert res_menu["total_matching"] == 1
        assert res_menu["dishes"][0]["dish_name"] == "Стейк"
        res_stock = await tools.call("stock_anomalies", '{"limit":5}')
        assert res_stock["negative_count"] == 1
        assert res_stock["items"][0]["product"] == "Сливки"

    asyncio.run(run())


def test_portal_menu_engineering_and_action_center_routes():
    class RouteRepo(FakeRepository):
        def overview(self, scope, start, end, granularity, **kwargs):
            return {
                "ids": [str(i) for i in scope.ids],
                "granularity": granularity,
                "compare": kwargs.get("compare", "previous"),
            }

        def menu_engineering(self, scope, start, end):
            return {"start": str(start), "end": str(end), "summary": {"dish_count": 0}, "rows": []}

        def connection(self, *, repeatable=False):
            from contextlib import contextmanager

            class DummyCur:
                def fetchone(self):
                    return None

                def fetchall(self):
                    return []

            class DummyDb:
                def execute(self, *args, **kwargs):
                    return DummyCur()

            @contextmanager
            def _ctx():
                yield DummyDb()

            return _ctx()

    app = create_portal(
        Settings(),
        WebSettings(_env_file=None, anon_key="test"),
        auth_transport=httpx.MockTransport(provider),
        repository=RouteRepo(),
    )
    with TestClient(app, base_url="http://127.0.0.1:8013") as client:
        menu_url = "/api/menu-engineering?start=2026-10-01&end=2026-10-07"
        assert client.get(menu_url).status_code == 401
        login(client)
        r_menu = client.get(menu_url)
        assert r_menu.status_code == 200
        assert r_menu.json()["rows"] == []
        r_action = client.get("/api/action-center")
        assert r_action.status_code == 200
        assert "negative_stock" in r_action.json()
        assert "pending_documents" in r_action.json()
        r_yoy = client.get("/api/overview?start=2026-10-01&end=2026-10-07&compare=yoy")
        assert r_yoy.status_code == 200
        assert r_yoy.json()["compare"] == "yoy"
