import asyncio
import json
import os
from contextlib import contextmanager
from datetime import date
from io import BytesIO
from types import SimpleNamespace
from uuid import UUID
from zipfile import ZipFile

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.web.assistant import Context, DataTools
from app.web.assistant_stock_answer import stock_reply
from app.web.inventory_model import calculate, department, overview
from app.web.inventory_routes import inventory_routes
from app.web.inventory_service import (
    Inventories,
    enrich,
    parse_sales,
    recipes,
    subset,
    turnover,
    writeoffs,
)
from app.web.repository import Scope
from app.web.sync_policy import SyncPolicy

V, S, K, A, B, C, U = [UUID(int=i) for i in range(1, 8)]
START, END = date(2024, 1, 1), date(2024, 4, 30)
scope = Scope(dict(role="owner", id=U), ({"id": V},), None, (S, K), ())
stores = {
    str(k): dict(venue_id=str(V), venue="Река", id=str(k), side=side, name="Река " + side)
    for k, side in ((S, "Бар"), (K, "Кухня"))
}
names = {
    str(A): ("Сок яблочный малый", "111"),
    str(B): ("Сок яблочный большой", "222"),
    str(C): ("=1+1", "333"),
}


def row(q, m=1, k=S, item=A, unit="л", v=None):
    v = q * 10 if v is None else v
    return dict(
        day=f"2024-0{m}-03",
        doc=str(m),
        product=str(item),
        store=str(k),
        unit=unit,
        credit=max(0, -q),
        debit=max(0, q),
        cost_in=max(-v, 0),
        cost_out=max(0, v),
    )


def build(rows=None):
    if rows is None:
        rows = [
            row(4),
            row(-2, item=B),
            row(2, 2),
            row(-2, 2, item=B),
            row(1, 3),
            row(-2, 3),
            row(-6, k=K),
            row(-4, unit="шт"),
            row(1, k=K, item=C),
        ]
    return calculate(START, END, stores, dict(rows=rows, oldest="a", latest="b"), names, set())


def test_removed_warehouses_and_independent_net_between_items_units_and_departments():
    assert [
        department(s)
        for s in ["Терияки", "Хангри Выпечка", "Посуда бар", "ХОЗ Кухня", "Двор Бар", "Склад"]
    ] == ["Кухня", "Кухня", None, None, "Бар", None]
    bar = subset(build(), V, "Бар")
    assert bar["totals"] == dict(
        products=3,
        dv=7000,
        sv=10000,
        loss=5000,
        matched=2000,
        residual=0,
        repeated=1,
        remaining=1,
        regular=5000,
    )
    g = bar["groups"][0]
    assert g["items"][0]["q"] == 5000 and g["items"][0]["recent"] == 3
    assert len(g["pairs"]) == 1 and len(g["pairs"][0]["docs"]) == 2
    assert not g["months"][-1]["documents"]
    assert "lines" not in overview(bar)["groups"][0]["items"][0]
    assert build()["totals"]["loss"] == 6000
    assert turnover({str(S): dict(write=1000, sale=9000)}, g) == 10000
    assert turnover({str(S): dict(write=1000, sale=None)}, g) is None


def test_price_residual_and_excess_in_other_document():
    data = build([row(1), row(-1, 2, v=-9), row(-2, 3, item=B), row(0.0001)])
    assert data["totals"]["residual"] == 100 and not data["totals"]["loss"]
    assert not data["groups"][0]["pairs"]
    assert not build([row(1), row(-1, 2, item=B)])["groups"][0]["pairs"]
    with pytest.raises(ValueError):
        parse_sales([{"Store.Id": "x", "Department.Id": "v"}], {"s": "v"})


def fixture(monkeypatch):
    monkeypatch.delenv("RESTCONTROL_RUNTIME_MODE", raising=False)
    repo = SimpleNamespace(scope=lambda *_: scope, settings=None, sync_policy=SyncPolicy)

    async def read(spec):
        assert set(spec.stores) == {S, K}
        return {}

    def fetch(*args, **kwargs):
        return [
            [{"Store.Id": str(S), "Department.Id": str(V), "ProductCostBase.ProductCost": "100"}]
        ]

    service = Inventories(repo, read, SimpleNamespace(licensed_report=fetch))
    monkeypatch.setattr("app.web.inventory_service.stores_for", lambda *_: stores)
    monkeypatch.setattr("app.web.inventory_assistant.stores_for", lambda *_: stores)
    monkeypatch.setattr("app.web.inventory_service.enrich", lambda *_: build())
    monkeypatch.setattr("app.web.inventory_service.writeoffs", lambda *_: {str(S): 10000})
    return service


def test_api_access_and_export(monkeypatch):
    service = fixture(monkeypatch)
    app = FastAPI()
    app.include_router(inventory_routes(lambda: scope, service))
    with TestClient(app) as client:
        url = "/api/inventories"
        q = dict(start=START, end=END)
        assert client.get(url, params=q | dict(store_id=A)).status_code == 403
        assert client.get(url, params=q | dict(start=END, end=START)).status_code == 422
        assert client.get(url, params=q).json()["totals"]["loss"] == 6000
        assert client.get(url + "/expense", params=q).json()[str(S)]["sale"] == 40000
        params = q | dict(venue=V, side="Бар", product_id=A, unit="л")
        assert len(client.get(url + "/product", params=params).json()) == 4
        assert client.get(url + "/product", params=params | dict(product_id=K)).status_code == 404
        blob = client.get(url + "/export", params=q)
        assert blob.status_code == 200
        with ZipFile(BytesIO(blob.content)) as book:
            assert b"<f>" not in book.read("xl/worksheets/sheet3.xml")
            assert b"=1+1" in book.read("xl/worksheets/sheet3.xml")
            assert b"0.1</v>" in book.read("xl/worksheets/sheet1.xml")
        service.repo.scope = lambda *_: Scope(dict(id=U, role="manager"), (), None, (), ())
        assert client.get(url, params=q).status_code == 409


def test_private_and_errors_never_zero(monkeypatch):
    service = fixture(monkeypatch)
    for attrs in [
        dict(role="manager"),
        dict(warehouse_scope_mode="selected"),
        dict(sections=["balances"]),
    ]:
        restricted = Scope(scope.user | attrs, (), None, (), ())
        with pytest.raises(HTTPException) as ex:
            asyncio.run(service.report(restricted, START, END))
        assert ex.value.status_code == 403

    async def fail(*args):
        raise ValueError("private")

    service.reader = fail
    with pytest.raises(HTTPException) as ex:
        asyncio.run(service.report(scope, START, END))
    assert ex.value.status_code == 503 and "private" not in str(ex.value)


def test_assistant_same_scope_and_totals(monkeypatch):
    svc = fixture(monkeypatch)
    tools = DataTools(
        svc.repo,
        scope,
        Context(mode="analytics", inventory=dict(start=START, end=END, side="Бар")),
        stock_reader=svc.reader,
        inventories=svc,
        question="Регулярные недостачи по месяцам и процент от расхода",
    )
    answer = stock_reply(
        asyncio.run(
            tools.call(
                "stock_flow", json.dumps(dict(start="2023-01-01", end="2023-01-31", view="regular"))
            )
        )
    )
    assert "Река · Бар" in answer and "Кухня" not in answer
    assert "50,00 ₽" in answer and "10,00 %" in answer and "2024-04 · нет" in answer
    assert tools.sources[0]["href"].startswith("/inventories?")
    assert "error" in asyncio.run(
        tools.call(
            "stock_flow",
            json.dumps(dict(start=str(START), end=str(END), side="Кухня", view="regular")),
        )
    )


def test_schema_integration():
    dsn = os.environ.get("CHAIKA_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("isolated PostgreSQL required")

    @contextmanager
    def connect(**kwargs):
        with psycopg.connect(dsn, row_factory=dict_row) as db:
            db.execute("SET TRANSACTION READ ONLY")
            yield db

    repo = SimpleNamespace(connection=connect)
    assert not recipes(repo, A, START, END)
    assert not writeoffs(repo, [str(S)], START, END)
    assert (
        enrich(repo, START, END, stores, dict(rows=[row(1)], oldest="a", latest="b"))["totals"][
            "loss"
        ]
        == 1000
    )
