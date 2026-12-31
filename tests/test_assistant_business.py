"""Production report boundaries for the primary Dashboard assistant."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException

from app.web import assistant
from app.web.coverage import ZONE
from tests.test_portal import DEPARTMENT, USER
from tests.test_purchase_assistant import PRODUCT, UNIT, Reports, price_row

DAY = dict(start="2026-03-10", end="2026-03-10")
STORE, DOC = UUID(int=4), UUID(int=40)


class Repo(Reports):
    def __init__(self, *sections, role="owner", selected=False):
        super().__init__()
        self.profile = dict(
            role=role,
            sections=list(sections),
            warehouse_scope_mode="selected" if selected else "all",
        )

    def scope(self, user_id, selected=None):
        value = super().scope(user_id, selected)
        return replace(
            value,
            user=value.user | self.profile,
            departments=({**value.departments[0], "type": "DEPARTMENT", "name": "Зал"},),
        )

    def implicit_report_scope(self, scope, **flags):
        return scope

    def sales(self, scope, kind, start, end, **kwargs):
        self.calls.append(kind)
        rows = [
            dict(
                department_id=str(DEPARTMENT),
                department="Зал",
                dimensions={"OrderWaiter.Name": "Ира"},
                revenue=str(amount),
                checks=str(count),
                discount=None,
                return_sum=None,
                guests=count,
                private="NEVER",
            )
            for amount, count in [(400, 1), (200, 2)]
        ]
        return dict(
            complete=True,
            rows=rows,
            totals={"revenue": "600", "cost": "120"},
            partial_days=[],
            incomplete_scope_dates=[],
            reconciliation_issues=[],
        )

    def purchase_prices(self, scope, kind, exclude_household, selection=None, **options):
        self.calls.append((kind, selection, options))
        if kind != "warehouse":
            return {"rows": [price_row()]}
        x = price_row() | dict(
            store="Бар",
            store_id=str(STORE),
            document_id=str(DOC),
            document_number="123",
            stock_price="470",
            stock_percent="24.47",
            morning_amount="0",
            morning_at="2026-03-10T09:00:00+03:00",
            supplier="Доставка",
            lot_delta="850",
            delta="85",
            percent="17",
        )
        x["previous"] = dict(date="2026-02-01", price="500", count=1, receipts=[])
        return {"rows": [x], "comparison_method": "warehouse_previous", "private": "NEVER"}


def tools(repo, **services):
    return assistant.DataTools(
        repo, repo.scope(USER), assistant.Context(mode="analytics", kind="warehouse"), **services
    )


def ask(data, name, args):
    return asyncio.run(data.call(name, json.dumps(args)))


def names(data):
    return {t["name"] for t in data.available_tools(False)}


def test_default_warehouse_comparison_uses_same_store_and_document_and_zero_stock():
    repo = Repo("purchase-prices", "balances", "invoices")
    data = tools(repo)
    assert "warehouse_prices" in names(data) and "search_products" not in names(data)
    result = ask(data, "warehouse_prices", {"query": "бедро", "store": "Бар", "sort": "lot_desc"})
    row = result["rows"][0]
    assert (row["current_price"], row["previous_price"], row["lot_delta"]) == ("585", "500", "850")
    assert row["stock_price"] == "470" and row["morning_amount"] == "0"
    assert row["store"] == "Бар" and row["supplier"] == "Доставка"
    assert "NEVER" not in str(result)
    assert repo.calls[0][0] == "warehouse"
    assert repo.calls[0][2]["recent_period"] == "month"
    assert ask(data, "warehouse_history", {"item": 9}).get("error")
    with pytest.raises(HTTPException):
        ask(data, "warehouse_history", {"item": 99})
    history = ask(data, "warehouse_history", {"item": row["item"]})
    assert repo.calls[-1][1] == (PRODUCT, STORE, UNIT, False)
    assert str(repo.calls[-1][2]["document_id"]) == str(DOC)
    assert history["receipts"][0]["price"] == "585"
    assert any(s.get("kind") == "invoice" for s in data.sources)


def test_stock_and_documents_stay_hidden_without_grants():
    data = tools(Repo("purchase-prices"))
    rows = ask(data, "warehouse_prices", {"query": "", "store": "", "sort": "lot_desc"})["rows"]
    assert rows and "morning_amount" not in rows[0] and "stock_price" not in rows[0]
    assert "document_number" not in rows[0]
    assert not any(s.get("kind") == "invoice" for s in data.sources)


def test_warehouse_no_selection_matches_report_and_explicit_scope_cannot_expand(monkeypatch):
    repo = Repo("purchase-prices")
    monkeypatch.setattr(
        repo,
        "implicit_report_scope",
        lambda *a, **k: pytest.fail("Purchase page does not hide archived units"),
    )
    query = {"query": "", "store": "", "sort": "dashboard"}
    data = tools(repo)
    data.context.warehouse_product = PRODUCT
    data.context.warehouse_store = STORE
    data.context.threshold = 10
    data.context.direction = "rise"
    assert ask(data, "warehouse_prices", query)["total_matches"] == 1
    hidden = tools(repo)
    hidden.context.direction = "fall"
    assert not ask(hidden, "warehouse_prices", query)["rows"]
    denied = tools(repo)
    denied.context.warehouse_departments = [UUID(int=99)]
    with pytest.raises(HTTPException) as exc:
        ask(denied, "warehouse_prices", query)
    assert exc.value.status_code == 403


def test_primary_tools_follow_grants_and_recheck_after_revocation(monkeypatch):
    repo = Repo("sales", "overview", "transfers", "writeoffs")
    data = tools(repo)
    assert {"operating_result", "team_sales", "daily_briefing", "movements"} <= names(data)
    assert "operating_result" not in names(
        tools(Repo("sales", "profit-loss-accounting", role="manager"))
    )
    assert "operating_result" not in names(tools(Repo("overview", selected=True)))
    assert "team_sales" not in names(tools(Repo("overview")))
    assert "movements" not in names(tools(Repo("sales")))
    repo.profile["sections"] = []
    with pytest.raises(HTTPException) as e:
        ask(data, "team_sales", DAY)
    assert e.value.status_code == 409 and not repo.calls
    monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
    assert not {"operating_result", "daily_briefing", "movements", "warehouse_prices"} & names(
        tools(Repo("sales", "overview", "transfers", "purchase-prices"))
    )


def test_profit_reuses_ledger_and_hides_unconfirmed_result(monkeypatch):
    from app.web.finance_ledger import FinanceLedger

    categories = [{"category": "rent", "category_name": "Аренда", "amount": "50", "note": "NEVER"}]
    monkeypatch.setattr(
        FinanceLedger,
        "totals",
        lambda *a: dict(expenses="50" if categories else "0", by_category=categories),
    )
    data = tools(Repo("overview"))
    report = ask(data, "operating_result", DAY)
    assert float(report["current"]["operating_profit"]) == 430
    assert "NEVER" not in str(report)
    categories.clear()
    empty = ask(tools(Repo("overview")), "operating_result", DAY)["current"]
    assert not empty["expenses_recorded"] and empty["operating_profit"] is None
    assert ask(data, "operating_result", dict(start="2026-01-01", end="2026-02-01"))["error"]


def test_profit_scopes_real_restaurants_and_zero_value_record(monkeypatch):
    from app.web.finance_ledger import FinanceLedger

    def totals(self, scope, start, end):
        assert scope.ids == [DEPARTMENT]
        rows = [{"category_name": "Аренда", "amount": "0.00"}] if str(start) == DAY["start"] else []
        return dict(expenses="0.00", by_category=rows)

    monkeypatch.setattr(FinanceLedger, "totals", totals)
    repo = Repo("overview")
    central = {"id": UUID(int=998), "type": "CENTRALSTORE", "name": "Склад"}
    repo.implicit_report_scope = lambda scope, **k: replace(
        scope, departments=(*scope.departments, central), selected=(DEPARTMENT, central["id"])
    )
    data = tools(repo)
    assert ask(data, "operating_result", DAY | {"venue": "Склад"})["error"]
    assert not repo.calls
    for filters in ({}, {"venue": "зал"}):
        report = ask(data, "operating_result", DAY | filters)
        assert report["current"]["expenses_recorded"]
        assert float(report["current"]["operating_profit"]) == 480
        assert report["changes"]["expenses"]["absolute"] is None
        assert report["category_changes"] is None


def test_waiter_weighted_check_and_no_invented_discounts():
    data = tools(Repo("sales"))
    result = ask(data, "team_sales", DAY)
    row = result["employees"][0]
    assert row["waiter"] == "Ира" and float(row["average_check"]) == 200
    assert row["discount"] is None and row["return_sum"] is None and "NEVER" not in str(result)
    assert "waiter_metrics" not in names(data)


def test_one_missing_shift_is_not_zero_or_a_network_total():
    now = datetime.now(UTC).isoformat()
    raw = {
        "venues": [{"source": v, "name": v} for v in ("a", "b")],
        "sources": {"a": {"state": "ok"}, "b": {"state": "waiting"}},
        "snapshots": [
            dict(
                source="a",
                asOf=now,
                complete=True,
                orders=[{"id": "private", "total": 45, "guest": "NEVER"}],
            )
        ],
    }
    service = SimpleNamespace(venues=lambda s: raw["venues"], get=lambda s: raw)
    data = tools(Repo("sales"), shifts=service)
    assert "current_shift" in names(data)
    result = ask(data, "current_shift", {})
    assert result["open"]["covered"] == 1 and result["open"]["expected"] == 2
    assert result["open"]["total"] is None and result["open"]["visible_total"] == 45
    assert result["venues"][1]["open"]["count"] is None
    assert "NEVER" not in str(result) and "private" not in str(result)
    assert "current_shift" not in names(tools(Repo("sales", selected=True), shifts=service))


def test_daily_owner_briefing_uses_yesterday_and_only_permitted_sources():
    repo = Repo("overview")
    repo.overview = lambda *a, **k: {
        "current": {"complete": True, "totals": {"revenue": "603"}},
        "changes": {"revenue": {"percent": "-11"}},
    }
    result = ask(tools(repo), "daily_briefing", {})
    assert result["day"] == str(datetime.now(ZONE).date() - timedelta(days=1))
    assert "603" in str(result["items"]) and not repo.calls
    assert "daily_briefing" not in names(tools(Repo("overview", role="manager")))


def test_staff_details_require_a_current_match_and_indicators_grant():
    def get(scope, query):
        assert scope.selection_ids == (DEPARTMENT,)
        assert query.filters == {"waiter": ["Ира"]}
        return {
            "status": "ready",
            "current": {"totals": {"discount": 33, "return_sum": 4, "secret": 9}},
        }

    data = tools(Repo("sales", "indicators"), indicators=SimpleNamespace(get=get))
    assert "waiter_metrics" in names(data)
    assert ask(data, "waiter_metrics", DAY | {"waiter": "Нет"})["error"]
    result = ask(data, "waiter_metrics", DAY | {"waiter": "Ира"})
    assert result["discount"] == 33 and result["return_sum"] == 4 and "secret" not in result


def test_daily_briefing_never_claims_final_growth_from_partial_reports():
    repo = Repo("overview")
    current = {"complete": True, "totals": {"revenue": "1500"}}
    old = {"complete": True, "partial_days": ["2026-03-08"]}
    repo.overview = lambda *a, **k: {
        "current": current,
        "previous": old,
        "changes": {"revenue": {"percent": "90"}},
        "restaurants": [{"department": "Зал", "changes": {"revenue": {"percent": "-55"}}}],
    }
    items = ask(tools(repo), "daily_briefing", {})["items"]
    assert len(items) == 1 and "%" not in items[0]["text"] and "1 500" in items[0]["text"]
    current["partial_days"] = ["2026-03-09"]
    items = ask(tools(repo), "daily_briefing", {})["items"]
    assert len(items) == 1 and items[0]["priority"] and "1 500" not in items[0]["text"]


def test_ambiguous_waiter_names_require_venue_and_never_combine_discounts():
    repo = Repo("sales", "indicators")
    report = repo.sales(None, "waiters", None, None)
    report["rows"].append(report["rows"][0] | {"department": "Бар", "department_id": "b"})
    repo.sales = lambda *a, **k: report
    queries = []

    def get(scope, query):
        queries.append(scope.ids)
        return {"status": "ready", "current": {"totals": {"discount": 33, "return_sum": 4}}}

    data = tools(repo, indicators=SimpleNamespace(get=get))
    args = DAY | {"waiter": "Ира"}
    assert ask(data, "waiter_metrics", args)["error"] and not queries
    assert ask(data, "waiter_metrics", args | {"venue": "Зал"})["discount"] == 33
    assert queries == [[DEPARTMENT]]


def test_waiter_cold_cache_reuses_one_filter_and_rechecks_grants(monkeypatch):
    calls = []

    async def immediate(_):
        return None

    monkeypatch.setattr(assistant.asyncio, "sleep", immediate)

    def get(scope, query):
        calls.append(query.filters)
        if len(calls) == 1:
            return {"status": "loading", "retry_after": 2}
        return {"status": "ready", "current": {"totals": {"discount": 0, "return_sum": 5}}}

    data = tools(Repo("sales", "indicators"), indicators=SimpleNamespace(get=get))
    result = ask(data, "waiter_metrics", DAY | {"waiter": "Ира"})
    assert result["discount"] == 0 and result["return_sum"] == 5
    assert calls == [{"waiter": ["Ира"]}] * 2
    assert data.repo.calls == ["waiters"]


def test_transfers_limit_documents_and_never_serialize_actors_or_reasons():
    repo = Repo("transfers", role="manager")

    from contextlib import nullcontext

    records = [
        dict(store="Бар", destination="Зал", status="PROCESSED", date=DAY["start"], comment="NEVER")
    ] * 18
    records.append(dict(store="Кухня", destination="Зал", status="NEW", date=DAY["start"]))
    repo.resource_query = lambda scope, resource: dict(
        base="example", guard="true", day="day", params=[]
    )
    repo.connection = lambda **k: nullcontext(
        SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchall=lambda: records))
    )
    data = tools(repo)
    result = ask(data, "movements", DAY)
    assert "documents" not in result and result["total_documents"] == 19
    assert result["statuses"] == {"PROCESSED": 18, "NEW": 1}
    assert result["routes"][0] == dict(store="Бар", destination="Зал", posted=18)
    assert "view=analytics" in data.sources[0]["href"]
    result = ask(data, "movements", DAY | {"details": True})
    assert result["total_documents"] == 19 and len(result["documents"]) == 15
    assert "NEVER" not in str(result) and result["documents"][0]["destination"] == "Зал"
    assert "writeoffs_summary" not in names(data)


def test_no_analytics_through_purchase_mode_or_hidden_role():
    repo = Repo("purchase-prices", "sales", role="manager")
    data = assistant.DataTools(repo, repo.scope(USER), assistant.Context(kind="warehouse"))
    assert names(data) == {"warehouse_prices"}
    for action in ["team_sales", "search_products", "operating_result", "daily_briefing"]:
        with pytest.raises(HTTPException):
            ask(data, action, DAY)
    assert not repo.calls
    assert ask(tools(repo), "operating_result", DAY).get("error") and not repo.calls


def test_first_analytics_question_without_a_price_kind_uses_warehouse():
    assert (
        assistant.Message(
            question="Проверь закупки", request_id=DOC, context={"mode": "analytics"}
        ).context.kind
        == "warehouse"
    )
    assert (
        assistant.Message(
            question="Явный выбор",
            request_id=DOC,
            context={"mode": "analytics", "kind": "unlinked"},
        ).context.kind
        == "unlinked"
    )
    assert (
        assistant.Message(
            question="Продолжение",
            request_id=DOC,
            conversation_id=UUID(int=44),
            context={"mode": "analytics"},
        ).context.kind
        == "unlinked"
    )


def test_timeweb_tool_loop_returns_warehouse_data_and_briefing_never_bills(monkeypatch):
    from tests.test_portal import login
    from tests.test_purchase_assistant import app_client, payload, text_response, tool_response

    calls = []

    def provider(request):
        body = json.loads(request.content)
        calls.append(body)
        assert request.url.host == "agent.timeweb.cloud"
        assert "NEVER" not in request.content.decode()
        names = {t["function"]["name"] for t in body["tools"]}
        assert "warehouse_prices" in names and "search_products" not in names
        if len(calls) == 1:
            return tool_response(
                "warehouse_prices", {"query": "", "store": "", "sort": "dashboard"}
            )
        values = json.loads(body["messages"][-1]["content"])
        assert values["rows"][0]["previous_price"] == "500"
        assert "stock_price" not in values["rows"][0]
        return text_response()

    client, repo, _ = app_client(provider, ai_provider="timeweb")
    owner = Repo("overview", "purchase-prices")
    monkeypatch.setattr(repo, "scope", owner.scope)
    monkeypatch.setattr(repo, "purchase_prices", owner.purchase_prices)
    monkeypatch.setattr(repo, "overview", lambda *a, **k: {"current": {"complete": False}})
    with client:
        login(client)
        response = client.get("/api/assistant/briefing")
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert response.json()["items"][0]["priority"] and not calls
        res = client.post(
            "/api/assistant/messages",
            json=payload() | {"context": {"mode": "analytics", "kind": "warehouse"}},
            headers={"Origin": "http://127.0.0.1:8013"},
        )
        assert res.status_code == 200 and len(calls) == 2
        assert res.json()["turns"][0]["sources"][0]["href"].startswith("/purchase-prices?")
        owner.profile["role"] = "manager"
        assert client.get("/api/assistant/briefing").status_code == 403
        monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
        assert client.get("/api/assistant/briefing").status_code == 404
        assert len(calls) == 2


def test_timeweb_weekly_writeoffs_use_full_report_and_direct_iiko_link(monkeypatch):
    import httpx

    from tests.test_portal import login
    from tests.test_purchase_assistant import app_client, payload, tool_response

    calls = []

    def provider(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            assert "writeoffs_summary" in {t["function"]["name"] for t in body["tools"]}
            return tool_response(
                "writeoffs_summary",
                dict(start="2026-03-04", end="2026-03-10", venue="", view="summary"),
            )
        assert body["tool_choice"] == "none"
        result = json.loads(body["messages"][-1]["content"])
        assert result["total_documents"] == 67 and "documents" not in result
        message = {"role": "assistant", "content": "Сверьте новые акты в баре с iiko."}
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": message}]}
        )

    def report(repo, scope, start, end, *, venue, details):
        assert not details and not venue and (end - start).days == 6
        return dict(
            start=start,
            end=end,
            total_documents=67,
            posted=60,
            drafts=7,
            deleted=0,
            other=0,
            unknown_cost=0,
            known_cost=Decimal("1250"),
            cost=Decimal("1250"),
            provisional=False,
            by_venue=[],
            by_store=[],
            top_products=[],
            revenue_share=None,
            previous=dict(
                start=start - timedelta(days=7),
                end=start - timedelta(days=1),
                cost=Decimal("1000"),
                posted=45,
                drafts=0,
            ),
            change=dict(absolute=Decimal("250"), percent=Decimal("25")),
        )

    client, repo, _ = app_client(provider, ai_provider="timeweb")
    owner = Repo("writeoffs")
    monkeypatch.setattr(assistant, "writeoff_totals", report)
    monkeypatch.setattr(repo, "scope", owner.scope)
    with client:
        login(client)
        response = client.post(
            "/api/assistant/messages",
            json=payload()
            | {
                "question": "Какие списания были за последние 7 дней?",
                "context": {"mode": "analytics", "kind": "warehouse"},
            },
            headers={"Origin": "http://127.0.0.1:8013"},
        )
        assert response.status_code == 200 and len(calls) == 2
        turn = response.json()["turns"][0]
        assert "1 250,00 ₽" in turn["answer"] and "+25,00%" in turn["answer"]
        assert "1 000,00 ₽" in turn["answer"] and "проведено 45" in turn["answer"]
        assert "Сверьте новые акты" in turn["answer"] and "проведено 60" in turn["answer"]
        assert (
            turn["sources"][0]["href"]
            == "/writeoffs?view=analytics&start=2026-03-04&end=2026-03-10"
        )


def test_management_policy_for_every_mode_and_moscow_period():
    from app.web.assistant_answers import response_rules, rolling_week

    today = datetime(2026, 12, 30, 1, 1, tzinfo=ZONE).date()
    assert tuple(map(str, rolling_week(today))) == ("2026-12-23", "2026-12-29")
    for context in (
        assistant.Context(mode="analytics", kind="warehouse"),
        assistant.Context(kind="warehouse"),
        assistant.Context(kind="receipts"),
    ):
        instructions = response_rules(context, today)
        assert "Сначала" in instructions and "рекомендац" in instructions
        assert "2026-12-23" in instructions and "2026-12-29" in instructions
        assert "включая сегодня" in instructions and "2026-12-30" in instructions
        assert "по явному запросу" in instructions


def test_writeoff_answer_is_compact_excludes_drafts_and_reports_missing_costs():
    from app.web.assistant_answers import writeoff_reply

    report = {
        "start": "2026-12-24",
        "end": "2026-12-30",
        "total_documents": 67,
        "posted": 60,
        "drafts": 7,
        "deleted": 0,
        "other": 0,
        "known_cost": "39312.27",
        "cost": None,
        "unknown_cost": 2,
        "provisional": True,
        "revenue_share": None,
        "previous": {"start": "2026-12-17", "end": "2026-12-23", "cost": "23781"},
        "change": {"percent": None, "absolute": None},
        "by_venue": [],
        "by_store": [],
        "top_products": [],
        "documents": [{"store": "NEVER"}],
    }
    text = writeoff_reply(report, "Сверьте акты без стоимости с iiko.")
    assert "39 312,27 ₽" in text and "67" in text and "60" in text
    assert "неполн" in text.lower() and "Сверьте" in text and "NEVER" not in text
    assert "%" not in text
    report.update(
        cost="39312.27",
        unknown_cost=0,
        revenue_share="1.27",
        change={"percent": "65.31", "absolute": "15531.27"},
    )
    text = writeoff_reply(report, "Сверьте акты с iiko.")
    assert "1,27%" in text and "65,31%" in text and "17" in text and "23" in text
    assert "провед" in text.lower()
    report["previous"].update(posted=65, drafts=4)
    report.update(
        posted=15,
        drafts=50,
        deleted=2,
        cost="32000",
        revenue_share=None,
        change=dict(absolute="-480000", percent="-93.75"),
    )
    report["previous"]["cost"] = "512000"
    text = writeoff_reply(report, "Сверьте новые акты в баре с iiko.")
    assert "512 000,00 ₽" in text and "50" in text and "65" in text
    assert "экономи" in text and "предварительн" in text
    text = writeoff_reply(report, "Списано 999999 рублей по первой странице.")
    assert "999999" not in text and "новых актов" in text
    report["previous"].pop("cost")
    text = writeoff_reply(report, "Сверьте акты.")
    assert "Нет полных сумм" in text and "93,75%" not in text


def test_writeoff_share_requires_matching_sales_scope_and_complete_sales():
    from app.web.assistant_writeoffs import revenue_shares

    repo = Repo("writeoffs", "sales")
    scope = repo.scope(USER)
    report = {"cost": Decimal("200"), "by_venue": [{"id": DEPARTMENT, "cost": Decimal("200")}]}
    period = datetime(2026, 3, 10).date()
    repo.sales = lambda *a, **k: dict(
        complete=True,
        rows=[{"department_id": str(DEPARTMENT), "revenue": "4000"}],
        partial_days=[],
        reconciliation_issues=[],
        incomplete_scope_dates=[],
    )
    assert revenue_shares(repo, scope, period, period, report) == Decimal(5)
    assert report["by_venue"][0]["revenue_share"] == 5
    scope.user["warehouse_scope_mode"] = "selected"
    assert revenue_shares(repo, scope, period, period, report) is None
    scope.user["warehouse_scope_mode"] = "all"
    repo.sales = lambda *a, **k: dict(complete=False)
    assert revenue_shares(repo, scope, period, period, report) is None
    scope.user["sections"] = ["writeoffs"]
    repo.sales = lambda *a, **k: pytest.fail("No sales access")
    assert revenue_shares(repo, scope, period, period, report) is None
