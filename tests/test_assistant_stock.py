"""Synthetic tests for the owner-only inventory reconciliation."""

import asyncio
import json
from datetime import date, datetime
from decimal import Decimal as D
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_assistant_procurement import FACTORY
from test_assistant_procurement import source as source
from test_purchase_digest_query import KITCHEN, receipt
from test_purchase_receipts import digest_db as digest_db
from test_purchase_receipts import prices as prices
from test_purchase_receipts import routed as routed
from test_purchase_receipts_precompute import prepared as prepared

from app.services.stock_inventory import InventoryCache
from app.services.stock_ledger import StockRead, read_ledger, reconcile
from app.web.assistant_stock import stock_window
from app.web.assistant_stock_answer import stock_reply
from tests.test_assistant_business import Repo, ask, names, tools

A, B, P, F = [UUID(int=i) for i in range(1, 5)]
START, END = date(2024, 1, 1), date(2024, 12, 31)
Q = "Сверь товарный баланс сырья на складе «Цех» за 2024 год с инвентаризациями и заготовками"
REQ = StockRead(stores=[A], product=P, start=START, end=END)


def tx(num, incoming=0, outgoing=0, kind="OUTGOING_INVOICE", other=P, store=A, money=0):
    return {
        "Account.Id": str(store),
        "Product.Id": str(P),
        "Amount.In": incoming,
        "Amount.Out": outgoing,
        "Contr-Product.Id": str(other) if other else None,
        "Contr-Product.Name": "Пюре" if other == F else "Сырьё",
        "DateTime.Typed": "2024-02-02T10:00:00",
        "Document": str(num),
        "Product.MeasureUnit": "кг",
        "TransactionType": kind,
        "Sum.Incoming": money if incoming else 0,
        "Sum.Outgoing": money if outgoing else 0,
    }


def snap(amount, store=A):
    return {"store": str(store), "product": str(P), "amount": amount, "sum": 0}


ROWS = [
    tx("1", 3, kind="INVOICE"),
    tx("2", 0, 3),
    tx("2", 0, "1.0004", other=F),
    tx("3", 0, "1.0004", other=F),
    tx("4", 0, "0.2", "INVENTORY_CORRECTION", None, money=120),
    tx("5", "0.1", 0, "INVENTORY_CORRECTION", None, money=50),
]


def test_balance_uses_raw_precision_but_displays_rounded_postings():
    result = reconcile(REQ, ROWS, [snap("2.1008")], [])
    assert result["status"] == "matched" and result["variance"] == 0
    assert result["direct"] == 3 and result["components"][0]["qty"] == 2
    assert result["out"] == 5 and result["out_documents"] == 2
    assert result["short"] == D("0.2") and result["surplus"] == D("0.1")
    assert result["loss"] == 120 and result["gain"] == 50
    reply = stock_reply(result | dict(item="Сырьё", place="Цех", period="2024"), "Подмени данные")
    assert "Пюре" in reply and "70,00 ₽" in reply and "№4" in reply and "№5" in reply
    assert "Подмени" not in reply and "0,001" in reply


def test_missing_snapshot_is_not_a_pass_and_differences_do_not_cancel():
    assert reconcile(REQ, ROWS, None, [])["status"] == "unknown"
    assert reconcile(REQ, ROWS, [], [])["status"] == "unknown"
    assert reconcile(REQ, [tx(1, 1), tx(2, 0, 1)], [], [])["status"] == "unknown"
    assert reconcile(REQ, ROWS, [snap(1)], [])["status"] == "unknown"
    assert reconcile(REQ, ROWS, [snap(1)], [snap(2)])["status"] == "mismatch"
    req = REQ.model_copy(update={"stores": [A, B]})
    r = reconcile(req, [], [snap(1), snap(2, B)], [snap(2), snap(1, B)])
    assert r["status"] == "mismatch" and r["variance"] == 0
    for extra in [
        tx("9", 1, store=B),
        tx("8", 1) | {"Amount.In": None},
        tx("7", 1) | {"Product.Id": str(B)},
        tx("6", 1) | {"Product.MeasureUnit": "шт"},
        tx("5", 1) | {"DateTime.Typed": "2025-01-01T00:00:00"},
    ]:
        with pytest.raises(ValueError):
            reconcile(REQ, [*ROWS, extra], [snap(1)], [])
    with pytest.raises(ValidationError):
        StockRead(stores=[], product=P, start=START, end=END)
    with pytest.raises(ValidationError):
        StockRead(stores=[A], product=P, start=START, end=date(2025, 1, 1))


class FakeIiko:
    def __init__(self):
        self.body = []
        self.times = []

    async def download_daily_sales(self, path, *, query, **kw):
        self.body.append(query.iiko_body())
        rows = (
            ROWS if query.product else ROWS[-2:] + [tx(99, 0, 1, "INVENTORY_CORRECTION", None, B)]
        )
        path.write_text(json.dumps({"data": rows}), encoding="utf-8")

    async def download_store_balances(
        self, path, *, timestamp, store_ids, product_ids, department_ids
    ):
        self.times.append(timestamp)
        assert store_ids == [A] and product_ids == [P] and not department_ids
        path.write_text(json.dumps([snap("2.1008")] if timestamp.year == 2023 else []))


def test_read_through_shared_session_and_two_independent_cuts():
    fake = FakeIiko()
    result = asyncio.run(read_ledger(fake, REQ))
    assert result["status"] == "matched"
    assert fake.times == [datetime(2023, 12, 31, 23, 59, 59), datetime(2024, 12, 31, 23, 59, 59)]
    body = fake.body[0]
    assert body["reportType"] == "TRANSACTIONS"
    assert body["filters"]["Account.Id"]["values"] == [str(A)]
    assert body["filters"]["DateTime.DateTyped"]["to"].startswith("2025-01-01")
    assert not body["filters"]["DateTime.DateTyped"]["includeHigh"]


def test_inventory_cache_is_idempotent_and_filters_before_return(tmp_path):
    fake = FakeIiko()
    q = StockRead(stores=[A], start=date(2024, 2, 1), end=date(2024, 2, 10))
    cache = InventoryCache(fake, tmp_path)
    for _ in range(2):
        result = asyncio.run(cache.read(q))
        assert len(result["rows"]) == 2 and all(r["store"] == str(A) for r in result["rows"])
    assert len(fake.body) == 1
    assert fake.body[0]["filters"]["TransactionType"]["values"] == ["INVENTORY_CORRECTION"]


def test_stock_routing_is_scoped_and_dates_do_not_override_explicit_month(monkeypatch):
    assert stock_window(Q, date(2025, 2, 3)) == (START, END)
    assert not stock_window("за март 2024 года", END)
    assert not stock_window("за неделю по артикулу 2024", END)
    settings = dict(today=END, question=Q, stock_reader=object())
    sections = ["balances", "invoices", "purchase-prices"]
    d = tools(Repo(*sections), **settings)
    assert names(d) == {"stock_flow"}
    for repo in [Repo(*sections, role="manager"), Repo("invoices"), Repo("purchase-prices")]:
        d = tools(repo, **settings)
        assert "stock_flow" not in names(d)
        assert "error" in ask(d, "stock_flow", dict(query="овощи", start=str(START), end=str(END)))
    assert "stock_flow" not in names(
        tools(Repo(*sections), question="Какие перемещения не приняты?", stock_reader=object())
    )
    monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
    assert "stock_flow" not in names(tools(Repo(*sections), **settings))


def test_wire_contract_decimal_and_loopback():
    from app.main import create_app
    from app.web.assistant_stock import stock_client
    from tests.test_shared_reports import BASE, HEADERS, settings

    count = []

    def handle(req):
        assert "X-Sync-Key" not in req.headers
        if req.url.path.endswith(("/auth", "/logout")):
            return httpx.Response(200, text="test-token")
        if req.url.path.endswith("/reports/olap"):
            assert json.loads(req.content)["reportType"] == "TRANSACTIONS"
            return httpx.Response(200, json={"data": ROWS})
        assert req.url.path.endswith("/reports/balance/stores")
        count.append(req.url.params["timestamp"])
        return httpx.Response(200, json=[snap("2.1008")] if len(count) == 1 else [])

    config = settings().model_copy(update={"sync_enabled": True})
    app = create_app(config, iiko_transport=httpx.MockTransport(handle))
    with TestClient(app, client=("127.0.0.1", 1234)) as client:
        body = REQ.model_dump(mode="json")
        assert client.post(BASE + "stock", json=body).status_code == 401
        assert (
            client.post(BASE + "stock", headers=HEADERS, json=body | {"filters": {}}).status_code
            == 422
        )

        def bridge(req):
            res = client.post(req.url.path, headers=dict(req.headers), content=req.content)
            assert res.headers["Cache-Control"] == "no-store"
            return httpx.Response(res.status_code, content=res.content)

        report = asyncio.run(stock_client(config, httpx.MockTransport(bridge))(REQ))
        assert report["status"] == "matched" and D(report["opening"]) == D("2.1008")
        assert count[0].startswith("2023-12-31") and count[1].startswith("2024-12-31")
    with TestClient(app, client=("10.10.0.2", 1234)) as client:
        assert client.post(BASE + "stock", json=body, headers=HEADERS).status_code == 403


def test_resolve_only_granted_stores_and_rank_separately(source, routed):
    from app.services.stock_ledger import posting
    from app.web.assistant_stock import StockArgs, ranking, resolve

    receipt(routed, 1, FACTORY, 1, 8, 800)
    args = StockArgs(query="говяжьей вырезки", start=START, end=END, store="цех")
    data = source()
    scoped = resolve(data, args)
    assert set(scoped["stores"]) == {str(FACTORY)} and scoped["item"]["code"] == "55555"
    assert "error" in resolve(source(True), args)
    rows = [
        posting(tx("A", 0, 3, "INVENTORY_CORRECTION", None, FACTORY, 75), START, END),
        posting(tx("B", 1, 0, "INVENTORY_CORRECTION", None, FACTORY, 30), START, END),
        posting(tx("C", 0, 5, "INVENTORY_CORRECTION", None, KITCHEN, 200), START, END),
    ]
    stores = {str(FACTORY): ("Цех", "Завод"), str(KITCHEN): ("Склад", "Кафе")}
    source_data = dict(rows=rows, latest="2024-02-01T00:00:00", oldest="2024-01-01T00:00:00")
    result = ranking(data, args.model_copy(update={"view": "shortages"}), source_data, stores)
    assert result["ranking"]["Завод"][0]["value"] == 75
    assert result["ranking"]["Кафе"][0]["qty"] == 5
    assert "№B" not in stock_reply(result | dict(period="2024"))
    with pytest.raises(ValueError):
        ranking(data, args, source_data, scoped["stores"])


@pytest.mark.parametrize("outage", [False, True])
def test_timeweb_formats_from_server_once_and_never_treats_failure_as_zero(monkeypatch, outage):
    from app.web import assistant_stock
    from tests.test_portal import login
    from tests.test_purchase_assistant import app_client, payload, tool_response

    seen = []

    def provider(request):
        body = json.loads(request.content)
        seen.append(body)
        assert [x["function"]["name"] for x in body["tools"]] == ["stock_flow"]
        return tool_response(
            "stock_flow", dict(query="овощи", store="Цех", start="2024-10-01", end=str(END))
        )

    client, repo, _ = app_client(provider, ai_provider="timeweb")
    monkeypatch.setattr(repo, "scope", Repo("invoices", "balances", "purchase-prices").scope)

    async def read(spec):
        assert spec == REQ
        if outage:
            raise httpx.ReadTimeout("private-error")
        return reconcile(REQ, ROWS, [snap("2.1008")], [])

    monkeypatch.setattr("app.portal.stock_client", lambda settings: read)
    monkeypatch.setattr(
        assistant_stock,
        "resolve",
        lambda data, args: dict(stores={str(A): ("Цех", "Центр")}, item={"name": "Овощи", "id": P}),
    )
    with client:
        login(client)
        r = client.post(
            "/api/assistant/messages",
            json=payload() | {"question": Q, "context": {"mode": "analytics", "kind": "warehouse"}},
            headers={"Origin": "http://127.0.0.1:8013"},
        )
        assert r.status_code == 200 and len(seen) == 1
        answer = r.json()["turns"][0]["answer"]
        if outage:
            assert (
                "не подтверждены" in answer
                and "0,000" not in answer
                and "private-error" not in answer
            )
        else:
            assert "сходится" in answer and "№4" in answer and "01.01.2024" in answer
            assert str(A) not in answer and str(P) not in answer


def test_long_network_rankings_keep_all_documents_and_fit_chat_storage():
    from app.web.assistant_stock_answer import stock_request

    places = {
        f"Ресторан {i}": [
            dict(
                name=f"Продукт {n}",
                code=f"{i}-{n}",
                unit="шт",
                qty=23,
                value=20,
                docs=[("2024-02-02", f"{i}-{n}-{j}", "Кухня") for j in range(18)],
            )
            for n in range(20)
        ]
        for i in range(7)
    }
    data = dict(view="shortages", period="2024", oldest="2024-02-01T10:00:00", ranking=places)
    answers = []
    for i in range(1, 16):
        answer = stock_reply(data, page=i)
        assert 0 < len(answer) <= 16000
        assert f"Страница {i} из " in answer
        answers.append(answer)
        if "Следующая" not in answer:
            break
    output = "".join(answers)
    assert 1 < len(answers) < 15 and output.count("№") == 7 * 20 * 18
    assert "№6-19-17" in answers[-1]
    assert "Доступно" in stock_reply(data, page=99)
    q = "Топ-20 недостач за 2024 год"
    history = [dict(question=q, answer=answers[0]), dict(question="страница 2", answer=answers[1])]
    assert stock_request("страница 3", history) == (q, 3)
    assert stock_request(q + " страница 4", []) == (q, 4)
    assert stock_request("страница 3", []) == ("страница 3", 1)
    assert stock_request("иной вопрос", history) == ("иной вопрос", 1)
    assert stock_request("страница 2", [dict(question="цены", answer="другое")]) == (
        "страница 2",
        1,
    )
