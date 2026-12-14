"""Prepared economics must exactly preserve the canonical matcher and warehouse boundary."""

from datetime import date
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from test_purchase_digest_query import (
    BAR,
    KITCHEN,
    PRODUCT,
    UNIT,
    VENUE,
    WHOLESALER,
    receipt,
    transfer,
)
from test_purchase_receipts import TemporarySchema, lines
from test_purchase_receipts import digest_db as digest_db
from test_purchase_receipts import prices as prices
from test_purchase_receipts import routed as routed

from app.purchase_receipts_precompute import publish_prepared, source_revision
from app.web.purchase_impact import read_purchase_impact
from app.web.repository import Repository, Scope

SELECTION = PRODUCT, None, UNIT, False


@pytest.fixture
def prepared(routed, prices):
    routed.execute("CREATE TEMP TABLE sources(id text PRIMARY KEY)")
    routed.execute("INSERT INTO sources VALUES ('primary')")
    routed.execute(
        "CREATE TEMP TABLE sync_runs(id uuid,job text,status text,finished_at timestamptz,"
        "counts jsonb DEFAULT '{}')"
    )
    migration = Path(
        "supabase/migrations/20261127010000_purchase_receipts_prepared.sql"
    ).read_text()
    TemporarySchema(routed).execute(migration.split("DO $permissions$")[0])
    TemporarySchema(routed).execute(
        Path("supabase/migrations/20261214010000_purchase_receipts_snapshot.sql").read_text()
    )

    def publish():
        db = TemporarySchema(routed)
        return publish_prepared(db, source_revision(db))

    return publish


def publication(db, job="inventory", resource=None):
    run_id = uuid4()
    db.execute(
        "INSERT INTO sync_runs VALUES (%s,%s,%s,now(),jsonb_build_object("
        "'resource',%s::text,'last_snapshot_id',%s::text))",
        (run_id, job, "running" if resource else "succeeded", resource, str(uuid4())),
    )
    return run_id


@pytest.mark.parametrize("stores", [(KITCHEN,), (BAR,), (KITCHEN, BAR, WHOLESALER)])
def test_prepared_list_and_history_match_canonical(routed, prices, prepared, stores):
    receipt(routed, 1, KITCHEN, 1, 1, 100)
    receipt(routed, 30, WHOLESALER, 8, 3, 100, details={"invoice": "A-12"})
    transfer(routed, 40, WHOLESALER, KITCHEN, 1, "33.33")
    transfer(routed, 41, WHOLESALER, BAR, 2, "66.67")
    raw = prices(stores)
    detail = prices(stores, selection=(PRODUCT, None, UNIT, False))
    prepared()
    assert prices(stores, require_prepared=True) == raw
    assert prices(stores, selection=(PRODUCT, None, UNIT, False), require_prepared=True) == detail


def test_visible_origin_with_hidden_line_does_not_suppress_delivery(routed, prices, prepared):
    origin = receipt(routed, 30, WHOLESALER, 8, 2, 300, details={"invoice": "A-12"})
    routed.execute(
        "INSERT INTO incoming_invoice_items(document_id,store_id,product_id,amount_unit_id,"
        "amount,sum,details,present_in_latest,num) VALUES (%s,%s,%s,%s,1,99,"
        "'{\"is_additional_expense\":true}',true,2)",
        (origin, BAR, PRODUCT, UNIT),
    )
    transfer(routed, 40, WHOLESALER, KITCHEN, 2, 300)
    stores = (KITCHEN, WHOLESALER)
    raw = prices(stores)
    assert raw["rows"][0]["current"]["sum"] == 300
    prepared()
    assert prices(stores, require_prepared=True) == raw
    assert prices((WHOLESALER,), require_prepared=True)["rows"] == []
    publication(routed)
    assert prices(stores, require_prepared=True)["rows"] == raw["rows"]
    assert prices((WHOLESALER,), require_prepared=True)["rows"] == []


def test_stale_history_explicit_store_and_product_filters(routed, prices, prepared):
    receipt(routed, 1, KITCHEN, 1, 1, 100)
    receipt(routed, 2, BAR, 2, 1, 300)
    prepared()
    publication(routed)
    both = (KITCHEN, BAR)
    selection = (PRODUCT, BAR, UNIT, False)
    assert prices(both, selection=selection, require_prepared=True) == prices(
        both, selection=selection
    )
    assert prices(selection=selection, require_prepared=True)["rows"] == []
    assert prices(both, selection=(PRODUCT, None, UNIT, True), require_prepared=True)["rows"] == []
    assert prices(both, selection=(uuid4(), None, UNIT, False), require_prepared=True)["rows"] == []


@pytest.mark.parametrize(
    "job,resource",
    [
        ("inventory", "incoming_invoices"),
        ("inventory", "outgoing_invoices"),
        ("references", None),
        ("dictionaries", None),
        ("products", None),
    ],
)
def test_changed_publication_serves_last_snapshot_until_refresh(
    routed, prices, prepared, job, resource, monkeypatch
):
    receipt(routed, 1, KITCHEN, 1, 1, 100)
    old = prepared()
    report = prices(require_prepared=True)
    history = prices(selection=SELECTION, require_prepared=True)
    assert "receipts_prepared_at" not in report
    receipt(routed, 2, KITCHEN, 2, 1, 200)
    publication(routed, job, resource)

    def no_matching(*args, **kwargs):
        pytest.fail("HTTP must not run the canonical matcher")

    monkeypatch.setattr("app.web.purchase_prices.receipt_lines_query", no_matching)
    assert prices(require_prepared=True) == dict(
        report, receipts_prepared_at=old["prepared_at"].isoformat()
    )
    assert prices(selection=SELECTION, require_prepared=True) == history
    prepared()
    fresh = prices(require_prepared=True)
    assert "receipts_prepared_at" not in fresh
    assert fresh["rows"][0]["current"]["price"] == 200
    assert prices(selection=SELECTION, require_prepared=True)["rows"][0]["current"]["price"] == 200


@pytest.mark.parametrize("unrestricted", [False, True])
def test_receipt_history_never_mixes_current_headers_and_prepared_lines(
    routed, prices, prepared, unrestricted
):
    receipt(routed, 1, KITCHEN, 1, 1, 100)
    receipt(routed, 2, KITCHEN, 2, 1, 200)
    prepared()
    options = dict(require_prepared=True, unrestricted=unrestricted)
    history = prices(selection=SELECTION, **options)
    report = prices(**options)
    routed.execute(
        "UPDATE incoming_invoices SET document_number='new', date_incoming='2026-01-08',"
        "last_seen_at=last_seen_at+interval '1 day' WHERE document_number='1'"
    )
    routed.execute("UPDATE incoming_invoice_items SET sum=900")
    publication(routed)
    assert prices(selection=SELECTION, **options) == history
    assert prices(**options)["rows"] == report["rows"]
    assert prices(top_increases=True, **options)["rows"] == report["rows"]


@pytest.mark.parametrize("resource", ["incoming_invoices", "outgoing_invoices"])
def test_multiday_history_invalidates_each_commit_even_if_run_fails(
    routed, prices, prepared, resource
):
    prepared()
    db = TemporarySchema(routed)
    before = source_revision(db)
    run = publication(routed, resource=resource)
    first = source_revision(db)
    assert first != before
    routed.execute(
        "UPDATE sync_runs SET counts=counts || jsonb_build_object('last_snapshot_id',%s::text) "
        "WHERE id=%s",
        (str(uuid4()), run),
    )
    second = source_revision(db)
    assert second != first
    routed.execute("UPDATE sync_runs SET status='failed' WHERE id=%s", (run,))
    assert source_revision(db) == second


@pytest.mark.parametrize("resource", ["writeoffs", "transfers"])
def test_unrelated_inventory_history_does_not_invalidate(routed, prices, prepared, resource):
    receipt(routed, 1, KITCHEN, 1, 1, 100)
    prepared()
    db = TemporarySchema(routed)
    before = source_revision(db)
    run = publication(routed, resource=resource)
    assert source_revision(db) == before
    routed.execute("UPDATE sync_runs SET status='succeeded' WHERE id=%s", (run,))
    assert source_revision(db) == before
    assert "receipts_prepared_at" not in prices(require_prepared=True)


def test_missing_cache_is_pending_and_unrelated_job_does_not_invalidate(routed, prices, prepared):
    with pytest.raises(ValueError, match="receipt_preparation_pending"):
        prices(require_prepared=True)
    with pytest.raises(ValueError, match="receipt_preparation_pending"):
        prices(selection=SELECTION, require_prepared=True)
    prepared()
    routed.execute(
        "INSERT INTO sync_runs(id,job,status,finished_at) VALUES "
        "(%s,'store_balances','succeeded',now()),(%s,'inventory','running',NULL)",
        (uuid4(), uuid4()),
    )
    assert prices(require_prepared=True)["rows"] == []


def test_owner_uses_direct_economics_once_and_revision_is_timezone_independent(
    routed, prices, prepared
):
    receipt(routed, 30, WHOLESALER, 8, 2, 300, details={"invoice": "A-12"})
    transfer(routed, 40, WHOLESALER, KITCHEN, 2, 300)
    routed.execute(
        "INSERT INTO sync_runs(id,job,status,finished_at) VALUES "
        "(%s,'inventory','succeeded',now())",
        (uuid4(),),
    )
    raw = prices(unrestricted=True)
    prepared()
    routed.execute("SET LOCAL TIME ZONE 'Europe/Moscow'")
    assert prices(unrestricted=True, require_prepared=True) == raw
    assert raw["rows"][0]["current"]["amount"] == 2


def test_moved_receipt_invalidates_then_refreshes_warehouse_signature(routed, prices, prepared):
    receipt(routed, 1, KITCHEN, 1, 1, 100)
    prepared()
    routed.execute("UPDATE incoming_invoices SET default_store_id=%s", (BAR,))
    routed.execute(
        "INSERT INTO sync_runs(id,job,status,finished_at) VALUES "
        "(%s,'inventory','succeeded',now())",
        (uuid4(),),
    )
    for stores in [(KITCHEN,), (BAR,), ()]:
        assert prices(stores, require_prepared=True)["rows"] == []
        assert prices(stores, selection=SELECTION, require_prepared=True)["rows"] == []
    prepared()
    assert prices(require_prepared=True)["rows"] == []
    assert prices((BAR,), require_prepared=True) == prices((BAR,))


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("change", ["other_line", "unknown", "deleted", "missing", "no_items"])
def test_stale_list_and_history_recheck_whole_current_document(
    routed, prices, prepared, linked, change
):
    receipt(routed, 1, KITCHEN, 10, 1, 100)
    if linked:
        receipt(routed, 30, WHOLESALER, 8, 2, 300, details={"invoice": "A-12"})
        transfer(routed, 40, WHOLESALER, KITCHEN, 2, 300)
        document = UUID(int=1040)
    else:
        document = receipt(routed, 2, KITCHEN, 10, 2, 300)
    prepared()
    assert prices(require_prepared=True)["rows"][0]["current"]["sum"] == 400
    if change == "other_line":
        routed.execute(
            "INSERT INTO incoming_invoice_items(document_id,store_id,sum,details,"
            "present_in_latest,num) VALUES (%s,%s,0,'{\"is_additional_expense\":true}',true,2)",
            (document, BAR),
        )
    elif change == "unknown":
        routed.execute(
            "UPDATE incoming_invoices SET default_store_id=NULL WHERE id=%s", (document,)
        )
    elif change == "deleted":
        routed.execute("UPDATE incoming_invoices SET status='DELETED' WHERE id=%s", (document,))
    elif change == "missing":
        routed.execute("DELETE FROM incoming_invoices WHERE id=%s", (document,))
    else:
        routed.execute(
            "UPDATE incoming_invoice_items SET present_in_latest=false WHERE document_id=%s",
            (document,),
        )
    publication(routed)
    assert prices(require_prepared=True)["rows"][0]["current"]["sum"] == 100
    history = prices(selection=SELECTION, require_prepared=True)
    assert [row["document_number"] for row in lines(history)] == ["1"]


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE outgoing_invoices SET status='DELETED'",
        "UPDATE outgoing_invoices SET linked_incoming_invoice_id=NULL",
        "UPDATE outgoing_invoices SET details='{}'",
        "UPDATE outgoing_invoice_items SET present_in_latest=false",
        f"UPDATE outgoing_invoice_items SET store_id='{BAR}'",
        "UPDATE incoming_invoices SET details='{}' WHERE document_number='40'",
        "UPDATE incoming_invoices SET status='DELETED' WHERE document_number='30'",
        "UPDATE incoming_invoices SET details='{}' WHERE document_number='30'",
        f"UPDATE incoming_invoices SET default_store_id='{BAR}' WHERE document_number='30'",
        "UPDATE counteragents SET represents_store=false",
        "UPDATE stores SET present_in_latest=false",
    ],
)
def test_stale_delivery_rechecks_current_pair_and_origin(routed, prices, prepared, change):
    origin = receipt(routed, 30, WHOLESALER, 8, 2, 300, details={"invoice": "A-12"})
    outgoing = transfer(routed, 40, WHOLESALER, KITCHEN, 2, 300)
    prepared()
    before = prices(require_prepared=True)
    assert before["rows"][0]["current"]["price"] == 150
    publication(routed, resource="outgoing_invoices")
    assert prices(require_prepared=True)["rows"] == before["rows"]
    history = prices(selection=SELECTION, require_prepared=True)
    assert [row["document_number"] for row in lines(history)] == ["40"]
    assert str(origin) not in str(history) and str(outgoing) not in str(history)
    assert prices((WHOLESALER, KITCHEN), require_prepared=True)["rows"][0]["current"]["sum"] == 300
    routed.execute(change)
    assert prices(require_prepared=True)["rows"] == []
    assert prices(selection=SELECTION, require_prepared=True)["rows"] == []


def test_stale_impact_uses_same_price_and_denies_moved_invoice(
    routed, prices, prepared, monkeypatch
):
    receipt(routed, 1, KITCHEN, 1, 1, 100)
    receipt(routed, 2, KITCHEN, 2, 1, 150)
    prepared()
    publication(routed)
    routed.execute("UPDATE incoming_invoice_items SET sum=900")
    routed.execute("ALTER TABLE products ADD main_unit_id uuid")
    routed.execute("UPDATE products SET main_unit_id=%s", (UNIT,))
    routed.execute(
        "CREATE TEMP TABLE sales_report_days(source_id text, business_date date,"
        "current_set_id uuid)"
    )
    routed.execute("CREATE TEMP TABLE sales_report_sets(id uuid, checks jsonb)")
    routed.execute(
        "CREATE TEMP TABLE sales_reports(id uuid, set_id uuid, kind text,observed_at timestamptz)"
    )
    routed.execute(
        "CREATE TEMP TABLE sales_report_rows(report_id uuid, department_id uuid,"
        "dimensions jsonb, quantity numeric, ordinal int)"
    )
    period = dict(
        start=date(2026, 1, 1), end=date(2026, 1, 30), target_end=date(2026, 1, 30), recipe_day=None
    )
    monkeypatch.setattr(
        "app.web.purchase_impact_prepared.prepared_window", lambda db, scope: (None, period)
    )
    scope = Scope({"role": "manager"}, ({"id": VENUE, "name": "Кухня"},), VENUE, (KITCHEN,), ())
    spec = object.__new__(Repository).resource_query(scope, "invoices")

    def impact():
        return read_purchase_impact(
            TemporarySchema(routed), scope, spec, SELECTION, kind="receipts", require_prepared=True
        )

    assert impact()["price"]["delta"] == 50
    routed.execute("UPDATE incoming_invoices SET default_store_id=%s", (BAR,))
    with pytest.raises(HTTPException) as exc:
        impact()
    assert exc.value.status_code == 404


def test_legacy_generation_does_not_invent_missing_headers_or_guess_route(routed, prices, prepared):
    receipt(routed, 1, KITCHEN, 1, 1, 100)
    receipt(routed, 30, WHOLESALER, 8, 2, 300, details={"invoice": "A-12"})
    transfer(routed, 40, WHOLESALER, KITCHEN, 2, 300)
    prepared()
    # An old writer's INSERT supplies only the original columns.
    routed.execute(
        "CREATE TEMP TABLE old_lines AS SELECT generation_id, document_id, num, num_occurrence, "
        "product_id, amount_unit_id, store_id, amount, sum, price, date, supplier_id, "
        "receipt_route, required_store_ids, has_unknown_store, origin_store_ids, "
        "origin_unknown_store, via_id FROM purchase_receipts_prepared_lines"
    )
    routed.execute("DELETE FROM purchase_receipts_prepared_lines")
    routed.execute("INSERT INTO purchase_receipts_prepared_lines SELECT * FROM old_lines")
    routed.execute(
        "UPDATE purchase_receipts_prepared SET revision=jsonb_set(revision, '{version}', '1')"
    )
    routed.execute("UPDATE incoming_invoices SET document_number='new'")
    report = prices(require_prepared=True)
    assert "receipts_prepared_at" in report
    assert report["rows"][0]["current"]["price"] == 100
    [line] = lines(prices(selection=SELECTION, require_prepared=True))
    assert line["document_number"] is None and line["last_seen_at"] is None
