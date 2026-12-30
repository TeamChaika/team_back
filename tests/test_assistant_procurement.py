"""Annual purchases, one external cost and separate receiving channels in synthetic iiko data."""

import json
from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from test_purchase_digest_query import (
    BAR,
    KITCHEN,
    PRODUCT,
    SIBLING,
    SUPPLIER,
    UNIT,
    VENUE,
    WHOLESALER,
    receipt,
    transfer,
    warehouse_agent,
)
from test_purchase_receipts import TemporarySchema
from test_purchase_receipts import digest_db as digest_db
from test_purchase_receipts import prices as prices
from test_purchase_receipts import routed as routed
from test_purchase_receipts_precompute import prepared as prepared

from app.web import assistant
from app.web.repository import Repository, Scope
from tests.test_assistant_business import Repo, ask, names, tools
from tests.test_portal import login
from tests.test_purchase_assistant import app_client, payload, tool_response

DAY = date(2026, 12, 31)
Q = "сколько говяжей вырезки купили в этом году и какое заведение"
ARGS = {
    "query": "говяжьей вырезки",
    "start": "2026-01-01",
    "end": "2026-12-31",
    "group_by": "venues",
}
FACTORY = UUID(int=600)
PLANT = UUID(int=601)


def test_period_tool_permissions_and_targeted_routing(monkeypatch):
    for sections in (["purchase-prices"], ["invoices"], ["sales"]):
        data = tools(Repo(*sections), today=DAY, question=Q)
        assert "purchase_volume" not in names(data)
        assert "error" in ask(data, "purchase_volume", ARGS)
    data = tools(Repo("purchase-prices", "invoices"), today=DAY, question=Q)
    assert "purchase_volume" in names(data)
    assert "warehouse_prices" not in names(data)
    assert "warehouse_prices" in names(
        tools(Repo("purchase-prices", "invoices"), question="Что подорожало?")
    )
    monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
    assert "purchase_volume" not in names(data)


@pytest.fixture
def source(routed, prepared):
    db = routed
    db.execute("UPDATE products SET name='Мясо Говядина вырезка',code='55555'")
    db.execute(
        "INSERT INTO corporate_nodes(id,name,type) VALUES (%s,'Мясокомбинат','MANUFACTURE')",
        (PLANT,),
    )
    db.execute("INSERT INTO stores(id,parent_id,name) VALUES (%s,%s,'Цех')", (FACTORY, PLANT))
    db.execute(
        "INSERT INTO counteragents(id,name,represents_store,represented_store_id) "
        "VALUES (%s,'Цех',true,%s)",
        (warehouse_agent(FACTORY), FACTORY),
    )
    db.execute("""INSERT INTO sync_runs VALUES (gen_random_uuid(),'inventory','succeeded',now(),
       '{"resource":"incoming_invoices","date_from":"2026-01-01","next_date":"2027-01-01","completed_days":365}')""")

    def build(restricted=False, question=Q):
        prepared()
        user = {
            "role": "manager" if restricted else "owner",
            "sections": ["invoices", "purchase-prices"],
            "warehouse_scope_mode": "selected" if restricted else "all",
        }
        scope = Scope(
            user,
            ({"id": VENUE, "name": "Первый ресторан"}, {"id": SIBLING, "name": "Второй ресторан"}),
            VENUE if restricted else None,
            (KITCHEN,) if restricted else (KITCHEN, BAR, FACTORY, WHOLESALER),
            (),
        )
        repo = object.__new__(Repository)
        repo.connection = lambda **kw: nullcontext(TemporarySchema(db))
        return assistant.DataTools(
            repo,
            scope,
            assistant.Context(mode="analytics", kind="warehouse"),
            today=DAY,
            question=question,
        )

    return build


def read(data, **kw):
    from app.web.assistant_procurement import purchase_volume

    return purchase_volume(data, assistant.PurchaseVolume(**(ARGS | kw)))


def test_whole_year_weighted_external_receipts_and_routes(routed, source):
    receipt(routed, 1, WHOLESALER, 6, 10, 1200, details={"invoice": "A-12"})
    transfer(routed, 2, WHOLESALER, KITCHEN, 10, 1200)
    receipt(routed, 3, FACTORY, 4, 8, 800, supplier=warehouse_agent(WHOLESALER))
    receipt(routed, 4, KITCHEN, 8, 3, 400, supplier=warehouse_agent(FACTORY))
    receipt(routed, 5, KITCHEN, 9, 1, 250, supplier=warehouse_agent(BAR))
    for n in range(10, 20):
        receipt(routed, n, KITCHEN, n, 1, 100, observed="2026-12-31T02:10+03")
    receipt(routed, 24, KITCHEN, 20, 20, 500)
    receipt(routed, 25, KITCHEN, 21, 30, 500)
    routed.execute("UPDATE incoming_invoices SET status='NEW' WHERE document_number='24'")
    routed.execute(
        "UPDATE incoming_invoice_items SET present_in_latest=false WHERE document_id=%s",
        (UUID(int=1025),),
    )
    data = source()
    r = read(data)
    assert r["current"]["external"] == dict(quantity=20, amount=2200, average=110, documents=11)
    assert r["current"]["days_loaded"] == 365
    venue = next(x for x in r["current"]["groups"] if x["name"] == "Первый ресторан")
    assert (
        venue["direct"] == 10
        and venue["legal"] == 10
        and venue["production"] == 3
        and venue["internal"] == 1
    )
    assert venue["received"] == 23
    assert venue["receipt_value"] == 2600
    assert venue["receipt_average"] == Decimal(2600) / 23
    stores = read(data, group_by="stores")
    assert any(
        g.get("hub") and "ООО Первая компания" in g["name"] for g in stores["current"]["groups"]
    )
    from app.web.assistant_purchase_answer import purchase_reply

    text = purchase_reply(r, "")
    assert "23,000 кг" in text and "2 600,00 ₽" in text and "113,04 ₽/кг" in text
    assert "1,000 кг" in text and "8,000 кг" in text
    assert "Цех" in str(read(data, group_by="stores"))
    assert "Условный поставщик" in str(read(data, group_by="suppliers"))
    assert "2026-01" in str(read(data, group_by="months"))
    assert "2026" in str(read(data, group_by="years"))
    assert not any(str(key) in str(r) for key in (KITCHEN, VENUE, PRODUCT, SUPPLIER))
    assert data.sources and data.sources[0]["href"].startswith("/invoices/")


def test_purchases_with_late_entry_and_custom_comparison(routed, source):
    a = receipt(routed, 10, KITCHEN, 11, 5, 1000, observed="2026-03-30T12:00+03")
    receipt(routed, 11, BAR, 28, 2, 300)
    routed.execute("UPDATE incoming_invoices SET date_incoming='2026-02-11' WHERE id=%s", (a,))
    data = source(question="Сравни январь с февралём")
    result = read(
        data,
        start="2026-02-01",
        end="2026-02-28",
        compare="custom",
        compare_start="2026-01-01",
        compare_end="2026-01-31",
    )
    assert result["changes"]["quantity"]["absolute"] == 3
    assert result["changes"]["amount"]["absolute"] == 700
    assert result["changes"]["average"]["absolute"] == 50
    assert read(data, store="Кухня")["current"]["external"]["amount"] == 1000
    assert read(data, venue="Второй ресторан")["current"]["external"]["quantity"] == 2
    assert read(data, supplier="Условный поставщик")["current"]["external"]["quantity"] == 7
    assert read(data, supplier="Посторонний").get("error")
    data.context.warehouse_product = PRODUCT
    assert read(data, query="рис").get("error")


def test_warehouse_boundary_and_no_supplier_inference(routed, source):
    receipt(routed, 1, KITCHEN, 2, 2, 170)
    receipt(routed, 2, BAR, 2, 7, 1500)
    mixed = receipt(routed, 3, KITCHEN, 3, 9, 1000)
    routed.execute(
        "INSERT INTO incoming_invoice_items(document_id,store_id,product_id,amount_unit_id,"
        "amount,sum,details,present_in_latest,num) VALUES (%s,%s,%s,%s,8,500,'{}',true,2)",
        (mixed, BAR, PRODUCT, UNIT),
    )
    receipt(routed, 4, KITCHEN, 5, 4, 400, supplier=warehouse_agent(WHOLESALER))
    data = source(True)
    r = read(data)
    assert r["current"]["external"]["quantity"] == 2
    assert r["current"]["groups"][0]["legal"] == 4
    assert not {"Бар", "Второй ресторан", "ООО Первая компания"}.intersection(
        set(str(r).split("'"))
    )
    assert read(data, store="Бар").get("error")
    data.context.warehouse_store = BAR
    assert read(data).get("error")


def test_year_comparison_missing_coverage_and_no_false_zero(routed, source):
    receipt(routed, 1, KITCHEN, 1, 10, 1000)
    receipt(routed, 2, KITCHEN, 2, 1, 120)
    routed.execute(
        "UPDATE incoming_invoices SET date_incoming='2025-01-01' WHERE document_number='2'"
    )
    data = source()
    r = read(data, compare="year")
    assert r["previous"]["days_loaded"] == 0 and r["previous"]["external"]["quantity"] == 1
    assert not r["changes"]
    routed.execute("""INSERT INTO sync_runs VALUES (gen_random_uuid(),'inventory','succeeded',now(),
       '{"resource":"incoming_invoices","date_from":"2025-01-01","next_date":"2026-01-01","completed_days":365}')""")
    r = read(data, compare="year")
    assert r["changes"]["quantity"]["absolute"] == 9
    assert r["changes"]["average"]["absolute"] == -20
    assert read(data, end="2027-01-01").get("error")
    r = read(
        source(question="Сравни январь с декабрём"),
        start="2026-01-01",
        end="2026-01-31",
        compare="month",
    )
    assert r["previous"]["start"] == "2025-12-01" and r["previous"]["end"] == "2025-12-31"
    assert r["previous"]["external"]["quantity"] is None and not r["changes"]


def test_product_matching_declension_ambiguity_and_unit_safety(routed, source):
    receipt(routed, 1, KITCHEN, 1, 5, 1000)
    other = uuid4()
    routed.execute(
        "INSERT INTO products(id,name,code) VALUES (%s,'Мясо Говядина вырезка п/ф','55666')",
        (other,),
    )
    doc = receipt(routed, 2, KITCHEN, 2, 10, 2000)
    routed.execute(
        "UPDATE incoming_invoice_items SET product_id=%s WHERE document_id=%s", (other, doc)
    )
    data = source()
    for word in ("говяжей вырезки", "говяжья вырезка", "Вырезка говядины", "55555"):
        assert read(data, query=word)["current"]["external"]["quantity"] == 5
    assert read(data, query="55666")["current"]["external"]["quantity"] == 10
    other2 = uuid4()
    routed.execute(
        "INSERT INTO products(id,name,code) VALUES (%s,'Вырезка свиная','55677')", (other2,)
    )
    doc = receipt(routed, 3, KITCHEN, 3, 3, 600)
    routed.execute(
        "UPDATE incoming_invoice_items SET product_id=%s WHERE document_id=%s", (other2, doc)
    )
    assert read(data, query="вырезка").get("candidates")
    doc = receipt(routed, 4, KITCHEN, 4, 1, 500)
    routed.execute(
        "UPDATE incoming_invoice_items SET amount_unit_id=gen_random_uuid() WHERE document_id=%s",
        (doc,),
    )
    assert "error" in read(data, query="55555")


def test_timeweb_sends_product_and_period_and_does_not_invent_numbers(monkeypatch):
    calls = []

    def provider(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            assert "purchase_volume" in {r["function"]["name"] for r in body["tools"]}
            return tool_response("purchase_volume", ARGS | {"start": "2026-11-30"})
        assert body["tool_choice"] == "none"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "Итого 999 кг."},
                    }
                ]
            },
        )

    from app.web.assistant_procurement import year_to_date

    assert year_to_date(Q, DAY) == (date(2026, 1, 1), DAY)
    client, repo, _ = app_client(provider, ai_provider="timeweb")
    owner = Repo("invoices", "purchase-prices")
    monkeypatch.setattr(repo, "scope", owner.scope)

    def report(data, args):
        assert args.start == date(data.today.year, 1, 1) and args.end == data.today
        return dict(
            product="Мясо Говядина вырезка",
            unit="кг",
            code="55555",
            group_by="venues",
            restricted=False,
            current=dict(
                start=args.start,
                end=args.end,
                days_loaded=365,
                days=365,
                provisional=True,
                external=dict(
                    quantity=Decimal("10.981"), amount=Decimal("1098.1"), average=100, documents=2
                ),
                groups=[
                    dict(
                        name="Ресторан",
                        received=Decimal("9.225"),
                        direct=0,
                        legal=Decimal("9.225"),
                        production=0,
                        internal=0,
                    )
                ],
                omitted=0,
            ),
            previous=None,
            changes=None,
        )

    monkeypatch.setattr(assistant, "purchase_volume", report)
    with client:
        login(client)
        response = client.post(
            "/api/assistant/messages",
            json=payload() | {"question": Q, "context": {"mode": "analytics", "kind": "warehouse"}},
            headers={"Origin": "http://127.0.0.1:8013"},
        )
        assert response.status_code == 200 and len(calls) == 2
        text = response.json()["turns"][0]["answer"]
        assert "10,981 кг" in text and "1 098,10 ₽" in text and "9,225 кг" in text
        assert "999" not in text and "Ресторан" in text
