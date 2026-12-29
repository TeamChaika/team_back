"""Warehouse scope, full-snapshot totals and exact product selection."""

import hashlib
from contextlib import contextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from psycopg.rows import dict_row
from test_inventory_sync import inventory as inventory
from test_reference_sync import bundle as bundle
from test_reference_sync import db as db
from test_reference_sync import stage

from app.sync_inventory import publish_inventory
from app.sync_references import append_snapshot, publish
from app.web.balances import product_suggestions, read_balances
from app.web.repository import Repository, Scope


@pytest.fixture
def stock(db, bundle, inventory):
    sources, snapshots = stage(db, bundle)
    publish(db, sources, snapshots)
    run, _, goods = inventory
    publish_inventory(db, goods, date(2026, 9, 9))
    store = db.execute("SELECT id FROM chaika.stores").fetchone()[0]
    department = db.execute("SELECT parent_id FROM chaika.stores").fetchone()[0]
    other, empty = uuid4(), uuid4()
    for key, name in [(other, "Other store"), (empty, "Empty store")]:
        db.execute(
            "INSERT INTO chaika.stores SELECT source_id,%s,parent_id,code,%s,"
            "first_seen_at,last_seen_at,present_in_latest,last_snapshot_id "
            "FROM chaika.stores WHERE id=%s",
            (key, name, store),
        )
    product = db.execute("SELECT id FROM chaika.products").fetchone()[0]
    similar, hidden = uuid4(), uuid4()
    for key, name, code in [
        (similar, "Мясо Бедро куриное с кожей", "ABC_2"),
        (hidden, "Секретное мясо", "SECRET"),
    ]:
        db.execute(
            "INSERT INTO chaika.products SELECT source_id,%s,%s,type,group_id,main_unit_id,"
            "category_id,%s,num,deleted,default_sale_price,unit_weight,unit_capacity,"
            "details,present_in_latest,first_seen_at,last_seen_at,last_snapshot_id "
            "FROM chaika.products WHERE id=%s",
            (key, name, code, product),
        )
    db.execute(
        "UPDATE chaika.products SET name='Мясо Бедро куриное',code='ABC_1' WHERE id=%s", (product,)
    )
    snapshot = uuid4()
    raw = b"[]"
    now = datetime.now(UTC)
    append_snapshot(
        db,
        run,
        dict(
            id=str(snapshot),
            source_id="primary",
            resource="store_balances",
            observed_at=now,
            raw=raw,
            sha256=hashlib.sha256(raw).hexdigest(),
            payload={},
        ),
    )
    unit = uuid4()
    db.execute(
        "INSERT INTO chaika.measure_units VALUES"
        "('primary',%s,'MeasureUnit',NULL,'кг',false,true,%s,%s,%s,'{}')",
        (unit, now, now, snapshot),
    )
    db.execute("UPDATE chaika.products SET main_unit_id=%s", (unit,))
    lines = [(store, product, Decimal("1"), Decimal("1.123456789123456789"))] * 51
    lines += [
        (store, similar, Decimal("-2"), Decimal("-10")),
        (other, hidden, Decimal("3"), Decimal("9999")),
    ]
    db.execute(
        "INSERT INTO chaika.store_balance_reports "
        "VALUES('primary','2026-09-10T23:59:59',%s,%s,%s,%s)",
        (snapshot, len(lines), now, now),
    )
    for n, line in enumerate(lines, 1):
        db.execute(
            "INSERT INTO chaika.store_balance_items VALUES(%s,%s,%s,%s,%s,%s)", (snapshot, n, *line)
        )
    scope = Scope(
        {"role": "manager"},
        ({"id": department, "name": "Restaurant"},),
        department,
        (store, empty),
        (),
    )
    db.row_factory = dict_row
    return scope, store, empty, other, product, similar, hidden


def test_summary_is_whole_warehouse_not_filtered_page(db, stock):
    scope, store, empty, _, product, *_ = stock
    result = read_balances(db, scope, offset=50, product_id=product)
    assert result["total"] == 51 and len(result["rows"]) == 1
    assert result["filtered_value"] == Decimal("57.296296245296296239")
    assert result["filtered_amount"] == 51 and result["filtered_unit"] == "кг"
    assert "accounting_timestamp" not in {c["key"] for c in result["columns"]}
    assert (
        result["last_synced_at"]
        == db.execute("SELECT last_seen_at FROM chaika.store_balance_reports").fetchone()[
            "last_seen_at"
        ]
    )
    by_id = {s["id"]: s for s in result["stores"]}
    assert set(by_id) == {store, empty}
    assert by_id[store]["value"] == Decimal("47.296296245296296239")
    assert by_id[store]["product_count"] == 2 and by_id[store]["row_count"] == 52
    assert by_id[store]["department"] == "Restaurant"
    assert by_id[empty]["value"] is None
    assert read_balances(db, scope, offset=999, product_id=product)["total"] == 51


@pytest.mark.parametrize("sort", ["amount", "sum"])
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_numeric_sort_covers_all_pages_and_respects_scope(db, stock, sort, direction):
    scope, *_ = stock
    first = read_balances(db, scope, sort=sort, direction=direction)
    second = read_balances(db, scope, offset=50, sort=sort, direction=direction)
    rows = first["rows"] + second["rows"]
    assert len(rows) == first["total"] == 52
    values = [row[sort] for row in rows]
    assert values == sorted(values, reverse=direction == "desc")
    assert first["filtered_amount"] == second["filtered_amount"] == 49
    assert first["filtered_value"] == second["filtered_value"] == sum(r["sum"] for r in rows)
    assert not any(r["title"] == "Секретное мясо" for r in rows)


def test_quantity_total_requires_a_shared_known_unit(db, stock):
    scope, _, _, _, product, similar, _ = stock
    assert read_balances(db, scope)["filtered_amount"] == 49
    db.execute("UPDATE chaika.products SET main_unit_id=%s WHERE id=%s", (uuid4(), similar))
    assert read_balances(db, scope)["filtered_amount"] is None
    assert read_balances(db, scope, product_id=product)["filtered_amount"] == 51
    unit = uuid4()
    db.execute(
        "INSERT INTO chaika.measure_units SELECT source_id,%s,root_type,code,'шт',deleted,"
        "present_in_latest,first_seen_at,last_seen_at,last_snapshot_id,details "
        "FROM chaika.measure_units LIMIT 1",
        (unit,),
    )
    db.execute("UPDATE chaika.products SET main_unit_id=%s WHERE id=%s", (unit, similar))
    assert read_balances(db, scope)["filtered_amount"] is None
    assert read_balances(db, scope, product_id=similar)["filtered_unit"] == "шт"


def test_suggestions_search_catalog_and_keep_ids_and_scope(db, stock):
    scope, store, _, other, product, similar, hidden = stock
    found = product_suggestions(db, scope, "куриное мясо", store)["rows"]
    assert {r["id"] for r in found} == {product, similar}
    assert (
        len(product_suggestions(db, scope, "мясо")["rows"]) == 2
    )  # duplicate stock lines don't repeat suggestions
    assert product_suggestions(db, scope, "секрет")["rows"] == []
    assert product_suggestions(db, scope, "Store")["rows"] == []
    assert product_suggestions(db, scope, "ABC_1")["rows"][0]["id"] == product
    assert product_suggestions(db, scope, "%%")["rows"] == []
    assert read_balances(db, scope, product_id=hidden)["total"] == 0
    for call in [
        lambda: read_balances(db, scope, store_id=other),
        lambda: product_suggestions(db, scope, "", other),
    ]:
        with pytest.raises(HTTPException) as exc:
            call()
        assert exc.value.status_code == 403


def test_store_selection_and_zero_rows(db, stock):
    scope, store, empty, *_ = stock
    assert read_balances(db, scope, store_id=store)["total"] == 52
    result = read_balances(db, scope, store_id=empty)
    assert result["rows"] == [] and result["filtered_value"] is None


def test_writeoff_total_sums_current_costs_without_multiplying_quantity(db, inventory):
    from app.web.assistant_documents import writeoff_totals

    _, _, snapshots = inventory
    publish_inventory(db, snapshots, date(2026, 9, 9))
    doc = db.execute("SELECT id FROM chaika.writeoffs").fetchone()[0]
    db.execute("UPDATE chaika.writeoff_items SET amount=10,cost=380.76123456789123456789")
    db.execute(
        "INSERT INTO chaika.writeoff_items SELECT source_id,document_id,2,product_id,2,249.58,"
        "measure_unit_id,amount_factor,details,true FROM chaika.writeoff_items"
    )
    db.execute(
        "INSERT INTO chaika.writeoff_items SELECT source_id,document_id,3,product_id,1,9999,"
        "measure_unit_id,amount_factor,details,false FROM chaika.writeoff_items WHERE num=1"
    )
    repo = object.__new__(Repository)

    @contextmanager
    def connection(**kwargs):
        yield db

    repo.connection = connection
    db.row_factory = dict_row
    scope = Scope({"role": "owner"}, (), None, (), ())
    result = repo.resources(scope, "writeoffs")
    assert result["rows"][0]["writeoff_sum"] == "630.34123456789123456789"
    day = date(2026, 9, 9)
    totals = writeoff_totals(repo, scope, day, day)
    assert totals["cost"] == Decimal("630.34123456789123456789")
    assert totals["unknown_cost"] == 0 and totals["by_store"][0]["total_documents"] == 1
    restricted = Scope({"role": "manager"}, (), None, (uuid4(),), ())
    assert not writeoff_totals(repo, restricted, day, day)["by_store"]
    assert (
        repo.detail(scope, "writeoffs", doc)["header"]["writeoff_sum"] == "630.34123456789123456789"
    )
    db.execute("UPDATE chaika.writeoff_items SET cost=NULL WHERE num=2")
    assert repo.resources(scope, "writeoffs")["rows"][0]["writeoff_sum"] is None
    totals = writeoff_totals(repo, scope, day, day)
    assert totals["cost"] is None and totals["unknown_cost"] == 1


def test_executive_writeoffs_count_all_67_split_statuses_and_do_not_leak(db, stock):
    from app.web.assistant_documents import writeoff_totals

    scope, store, _, hidden, product, _, secret = stock
    day = date(2026, 9, 9)
    db.execute("UPDATE chaika.writeoffs SET store_id=%s", (store,))
    db.execute("UPDATE chaika.writeoff_items SET cost=11,amount=9")
    # 60 processed, 6 drafts, 1 deleted. Another store and a previous period
    # both have real costs which must stay out of today's total.
    for n in range(1, 69):
        state = "PROCESSED" if n < 60 or n > 66 else "NEW" if n < 66 else "DELETED"
        doc = uuid4()
        db.execute(
            "INSERT INTO chaika.writeoffs SELECT source_id,%s,%s,date_incoming,%s,%s,"
            "account_id,last_export_date-%s,details,first_seen_at,last_seen_at,last_snapshot_id "
            "FROM chaika.writeoffs WHERE document_number='W1'",
            (doc, str(n), state, hidden if n == 67 else store, int(n == 68)),
        )
        db.execute(
            "INSERT INTO chaika.writeoff_items SELECT source_id,%s,1,%s,amount,%s,measure_unit_id,"
            "amount_factor,details,true FROM chaika.writeoff_items WHERE document_id="
            "(SELECT id FROM chaika.writeoffs WHERE document_number='W1')",
            (doc, secret if n == 67 else product, 330 if n == 68 else 11 if n < 60 else 99999),
        )

    repo = object.__new__(Repository)

    @contextmanager
    def connection(**kwargs):
        yield db

    repo.connection = connection
    scope.user["sections"] = ["writeoffs"]
    result = writeoff_totals(repo, scope, day, day)
    assert result["total_documents"] == 67 and result["posted"] == 60
    assert result["drafts"] == 6 and result["deleted"] == 1
    assert result["cost"] == 660 and result["unknown_cost"] == 0 and "documents" not in result
    assert result["by_venue"][0]["venue"] == "Restaurant" and result["by_venue"][0]["cost"] == 660
    assert result["top_products"][0]["cost"] == 660
    assert result["previous"]["cost"] == 330 and result["change"]["percent"] == 100
    assert "Секретное мясо" not in str(result) and "99999" not in str(result)
    assert result["revenue_share"] is None
    assert writeoff_totals(repo, scope, day, day, venue="Outside").get("error")
    with_docs = writeoff_totals(repo, scope, day, day, details=True)
    assert len(with_docs["documents"]) == 15 and with_docs["omitted"] == 52
    db.execute(
        "UPDATE chaika.writeoff_items SET cost=NULL WHERE document_id="
        "(SELECT id FROM chaika.writeoffs WHERE document_number='W1')"
    )
    partial = writeoff_totals(repo, scope, day, day)
    assert partial["cost"] is None and partial["known_cost"] == 649
    assert partial["unknown_cost"] == 1 and partial["change"]["percent"] is None
