"""Completed days, today's iiko snapshot and server-calculated venue deltas."""

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException

from app.web import assistant
from tests.test_assistant_business import Repo, ask, tools
from tests.test_portal import DEPARTMENT, login
from tests.test_purchase_assistant import app_client, payload, tool_response

TODAY = date(2026, 12, 30)
ROLLING = dict(start="2026-12-24", end="2026-12-30")
QUESTION = "Как изменилась выручка за последние 7 дней?"


class Sales(Repo):
    def __init__(self, *, missing=(), selected=False):
        super().__init__("overview", "sales", selected=selected)
        self.missing = missing
        self.scopes = []

    def implicit_report_scope(self, scope, **flags):
        self.scopes.append(flags)
        return scope

    def overview(self, scope, start, end, grain, *, live_bundle=None, compare="previous"):
        from app.web.overview import comparison_bounds

        self.calls.append((start, end, live_bundle, compare))

        def part(a, b, amount):
            gaps = [str(d) for d in self.missing if a <= d <= b]
            return dict(
                start=str(a),
                end=str(b),
                complete=not gaps,
                missing_dates=gaps,
                totals={"revenue": None if gaps else amount},
            )

        return dict(
            current=part(start, end, "150.01"),
            previous=part(*comparison_bounds(start, end, compare), "100"),
            restaurants=[
                dict(
                    department_id=str(DEPARTMENT),
                    department="Зал",
                    totals={"revenue": "150.01"},
                    previous_totals={"revenue": "100"},
                    private="NEVER",
                )
            ],
            changes={},
        )


def test_closed_window_fixes_inclusive_provider_for_business_and_menu():
    repo = Sales()
    data = tools(repo, today=TODAY, question=QUESTION)
    report = ask(data, "sales_overview", ROLLING)
    assert (report["start"], report["end"]) == ("2026-12-23", "2026-12-29")
    assert report["previous_start"] == "2026-12-16" and report["previous_end"] == "2026-12-22"
    assert report["restaurants"][0]["revenue_delta"] == "50.01"
    assert "NEVER" not in json.dumps(report)
    assert data.sources[0]["href"] == "/?start=2026-12-23&end=2026-12-29"
    assert not repo.scopes[0]["sync_only"] and not repo.scopes[0]["include_archived"]
    assert ask(data, "sales_overview", dict(start="2026-12-23", end="2026-12-29")) == report
    assert len(repo.calls) == 1
    assert ask(data, "team_sales", ROLLING)["end"] == "2026-12-29"
    repo.menu_engineering = lambda *a: dict(complete=True, rows=[])
    assert ask(data, "menu_engineering", ROLLING)["end"] == "2026-12-29"


@pytest.mark.parametrize(
    "question",
    [
        "Выручка за последние 7 дней, включая сегодня?",
        "Выручка с 24.12 по 30.12",
        "За последнюю неделю с учётом сегодняшнего дня",
    ],
)
def test_explicit_today_uses_only_scoped_live_bundle_and_moscow_timestamp(question):
    repo = Sales()
    bundle = {"manifest": {"business_date": str(TODAY)}, "private": "NEVER"}

    def fetch(scope):
        assert tuple(scope.ids) == (DEPARTMENT,)
        return bundle, dict(
            source="iiko_api", observed_at="2026-12-30T09:10:00Z", stale=False, private="NEVER"
        )

    data = tools(repo, live_sales=SimpleNamespace(get=fetch), today=TODAY, question=question)
    r = ask(data, "sales_overview", ROLLING)
    assert r["end"] == str(TODAY) and r["provisional"]
    assert r["live"]["as_of_msk"] == "12:10" and r["live"]["source"] == "iiko_api"
    assert repo.calls[0][2] is bundle and repo.scopes[0]["sync_only"]
    assert "NEVER" not in json.dumps(r)


def test_failed_live_or_warehouse_never_widens_access_or_invents_zero():
    def failed(scope):
        assert not scope.warehouse_restricted
        raise HTTPException(503, "NEVER")

    for restricted in (False, True):
        repo = Sales(missing=[TODAY], selected=restricted)
        r = ask(
            tools(repo, live_sales=SimpleNamespace(get=failed), today=TODAY),
            "sales_overview",
            ROLLING,
        )
        assert not r["complete"] and r["current"]["revenue"] is None
        assert r["alternative"]["end"] == "2026-12-29"
        assert r["alternative"]["previous_end"] == "2026-12-22"
        assert r["live"]["source"] != "iiko_api"
        assert "NEVER" not in json.dumps(r)


def test_gap_in_previous_does_not_replace_requested_period():
    repo = Sales(missing=[date(2026, 12, 19)])
    r = ask(tools(repo, today=TODAY, question=QUESTION), "sales_overview", ROLLING)
    assert r["end"] == "2026-12-29" and r["complete"] and not r["previous_complete"]
    assert r["restaurants"][0]["revenue_delta"] is None
    assert r["alternative"]["end"] == "2026-12-18"
    assert r["alternative"]["previous_start"] == "2026-12-05"
    assert len(repo.calls) == 2


def test_only_verified_alternatives_and_preserve_year_comparison():
    repo = Sales(missing=[TODAY - timedelta(days=i) for i in range(60)])
    data = tools(repo, today=TODAY)
    r = ask(data, "sales_overview", ROLLING | {"compare": "yoy"})
    assert not r.get("alternative") and not r["complete"]
    assert 1 < len(repo.calls) <= 3 and all(c[3] == "yoy" for c in repo.calls)
    assert ask(data, "sales_overview", dict(start="2026-12-30", end="2026-12-31")).get("error")


def test_venues_use_every_authorized_row_and_distinguish_zero_from_missing():
    from app.web.assistant_sales import _venues

    places = [UUID(int=i) for i in range(1, 21)]
    rows = [
        dict(
            department_id=str(key),
            department=f"Точка {i}",
            totals={"revenue": str(i + 1)},
            previous_totals={"revenue": str(i) if i != 1 else None},
        )
        for i, key in enumerate(places)
    ]
    rows.append(
        dict(department_id=str(UUID(int=23)), department="NEVER", totals={"revenue": "1500"})
    )
    result = _venues({"restaurants": rows}, SimpleNamespace(ids=places), True)
    assert len(result) == 20 and "NEVER" not in str(result)
    by_name = {r["department"]: r for r in result}
    assert by_name["Точка 0"]["revenue_delta"] == 1
    assert by_name["Точка 0"]["revenue_change_pct"] is None
    assert by_name["Точка 1"]["revenue_delta"] is None


@pytest.mark.parametrize(
    "question,expected",
    [
        ("за последние 7 дней", ("2025-12-25", "2025-12-31")),
        ("за последнюю неделю", ("2025-12-25", "2025-12-31")),
        ("за последние 14 дней без учёта сегодняшнего дня", ("2025-12-18", "2025-12-31")),
        ("за последние 7 дней, включая сегодня", ("2025-12-26", "2026-01-01")),
        ("за последние 7 дней с 12.12.2025", None),
        ("за последние 7 дней и за последние 14 дней", None),
        ("за 60 дней", None),
        ("за прошлую неделю", None),
    ],
)
def test_business_dates_across_year_and_unambiguous_intervals(question, expected):
    from app.web.assistant_periods import requested_window

    dates = requested_window(question, date(2026, 1, 1))
    assert (tuple(map(str, dates)) if dates else None) == expected


def test_stale_today_marked_with_confirmed_interval_and_no_model_arithmetic():
    from app.web.assistant_sales import revenue_reply

    old = SimpleNamespace(
        get=lambda scope: ({"manifest": {"business_date": str(TODAY)}}, {"stale": True})
    )
    r = ask(tools(Sales(), today=TODAY, live_sales=old), "sales_overview", ROLLING)
    text = revenue_reply(r, "Рост на 100000%!")
    assert "Свежесть данных за сегодня не подтверждена" in text
    assert "Сопоставимый период" in text and "23.12–29.12.2026" in text and "100000" not in text


def test_live_forbidden_and_unavailable_alternative_do_not_mask_primary_result():
    def forbidden(scope):
        raise HTTPException(403, "denied")

    data = tools(Sales(), today=TODAY, live_sales=SimpleNamespace(get=forbidden))
    with pytest.raises(HTTPException) as exc:
        ask(data, "sales_overview", ROLLING)
    assert exc.value.status_code == 403
    from app.web.assistant_periods import with_alternative

    def reader(p):
        if p.end == TODAY:
            return {"complete": False, "previous": {"revenue": "500"}}
        raise HTTPException(503, "NEVER")

    r = with_alternative(assistant.PeriodArgs(**ROLLING), reader, TODAY)
    assert not r["complete"] and "alternative" not in r and r["previous"]["revenue"] == "500"
    assert r["suggested_period"]["end"] == "2026-12-29"


def test_missing_cost_only_offers_an_alternative_for_two_known_totals(monkeypatch):
    repo = Repo("writeoffs")

    def report(repo, scope, start, end, **options):
        unknown = int(end == TODAY - timedelta(days=1))
        return dict(
            start=start,
            end=end,
            cost=None if unknown else "10",
            unknown_cost=unknown,
            previous=dict(
                start=start - timedelta(days=7), end=start - timedelta(days=1), cost="15"
            ),
            change={"absolute": None if unknown else "-5"},
            by_store=["private"],
        )

    monkeypatch.setattr(assistant, "writeoff_totals", report)
    r = ask(tools(repo, today=TODAY, question="Списания за 7 дней"), "writeoffs_summary", ROLLING)
    assert r["end"] == "2026-12-29" and r["cost"] is None
    assert r["alternative"]["end"] == "2026-12-28" and r["alternative"]["cost"] == "10"
    assert "by_store" not in r["alternative"]


def test_team_uses_today_snapshot_and_menu_only_complete_days():
    repo = Sales()
    bundle = {"manifest": {"business_date": str(TODAY)}}
    live = SimpleNamespace(get=lambda scope: (bundle, {"stale": False}))
    data = tools(repo, today=TODAY, live_sales=live)
    original = repo.sales

    def read(scope, kind, start, end, **kw):
        assert kind == "waiters" and kw["live_bundle"] is bundle
        return original(scope, kind, start, end, **kw)

    repo.sales = read
    assert ask(data, "team_sales", ROLLING)["live"]["source"] == "iiko_api"
    repo.menu_engineering = lambda scope, a, b: dict(
        complete=b != TODAY, missing_dates=[str(TODAY)] if b == TODAY else [], rows=[]
    )
    r = ask(data, "menu_engineering", ROLLING)
    assert not r["complete"] and r["alternative"]["end"] == "2026-12-29"


def test_timeweb_revenue_handles_provider_including_today_and_returns_verified_numbers(monkeypatch):
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 30, 1, 1, tzinfo=tz)

    monkeypatch.setattr(assistant, "datetime", Fixed)
    calls = []

    def provider(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return tool_response("sales_overview", ROLLING | {"compare": "previous"})
        assert body["tool_choice"] == "none"
        report = json.loads(body["messages"][-1]["content"])
        assert report["start"] == "2026-12-23" and report["previous_start"] == "2026-12-16"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "Сверьте число чеков и средний чек.",
                        },
                    }
                ]
            },
        )

    client, repo, _ = app_client(provider, ai_provider="timeweb")
    owner = Sales()
    monkeypatch.setattr(repo, "scope", owner.scope)
    monkeypatch.setattr(repo, "overview", owner.overview, raising=False)
    with client:
        login(client)
        response = client.post(
            "/api/assistant/messages",
            json=payload()
            | {"question": QUESTION, "context": {"mode": "analytics", "kind": "warehouse"}},
            headers={"Origin": "http://127.0.0.1:8013"},
        )
        assert response.status_code == 200 and len(calls) == 2
        turn = response.json()["turns"][0]
        assert all(
            x in turn["answer"]
            for x in (
                "23.12–29.12.2026",
                "16.12–22.12.2026",
                "150,01 ₽",
                "100,00 ₽",
                "+50,01 ₽",
                "+50,01%",
                "Зал",
                "Сверьте число чеков",
            )
        )
        assert "NEVER" not in str(turn) and str(DEPARTMENT) not in str(turn)
