"""Cross-check both projections on synthetic documents in PostgreSQL temporary tables."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from test_purchase_digest_query import (
    BAR,
    KITCHEN,
    PRODUCT,
    UNIT,
    VENUE,
    WHOLESALER,
    get_report,
    receipt,
    transfer,
)
from test_purchase_receipts import TemporarySchema
from test_purchase_receipts import digest_db as digest_db
from test_purchase_receipts import prices as prices
from test_purchase_receipts import routed as routed
from test_purchase_receipts_precompute import prepared as prepared
from test_purchase_receipts_precompute import publication

from app.web.purchase_prices import read_purchase_prices
from app.web.repository import Repository, Scope

DETAIL = (PRODUCT, KITCHEN, UNIT, False)


@pytest.fixture
def balances(routed):
    db = routed
    db.execute("ALTER TABLE products ADD main_unit_id uuid")
    db.execute("UPDATE products SET main_unit_id=%s", (UNIT,))
    db.execute(
        "CREATE TEMP TABLE store_balance_reports("
        "source_id text,accounting_timestamp timestamp,last_snapshot_id uuid,"
        "last_seen_at timestamptz,covered_store_ids uuid[])"
    )
    db.execute(
        "CREATE TEMP TABLE store_balance_items("
        "snapshot_id uuid,store_id uuid,product_id uuid,amount numeric,sum numeric,"
        "origin_snapshot_id uuid)"
    )

    def add(point, amount, value, *, store=KITCHEN, seen="2026-01-11 09:01+03", carried=False):
        snapshot = uuid4()
        db.execute(
            "INSERT INTO store_balance_reports VALUES ('primary',%s,%s,%s,%s)",
            (point, snapshot, seen, [store]),
        )
        db.execute(
            "INSERT INTO store_balance_items VALUES (%s,%s,%s,%s,%s,%s)",
            (snapshot, store, PRODUCT, amount, value, uuid4() if carried else None),
        )
        return snapshot

    return add


def test_late_post_both_surfaces_two_benchmarks_and_exact_balance(
    routed, prices, prepared, balances
):
    receipt(routed, 1, BAR, 7, 4, 4000)
    receipt(routed, 2, KITCHEN, 4, 3, 300)
    # Entered later than the new lot, but supplied earlier.
    receipt(routed, 3, KITCHEN, 7, 2, 300, observed="2026-01-11T08:55+03")
    current = receipt(routed, 4, KITCHEN, 8, 10, 1200, observed="2026-01-10T12:00+03")
    balances("2026-01-08 08:59:59", 4, 400)
    balances("2026-01-08 09:00:00", 14, 1600)
    balances("2026-01-11 08:30:01", 100, 2000)
    balances("2026-01-11 09:00:00", 0, 0)
    balances("2026-01-11 09:30:00", 60, 8000, seen="2026-01-11 09:30+03")
    prepared()
    [ui] = prices(kind="warehouse")["rows"]
    assert ui["previous"]["date"].startswith("2026-01-07")
    assert ui["previous"]["price"] == 150
    assert ui["store_id"] == KITCHEN
    assert ui["lot_delta"] == -300
    assert ui["percent"] == -20 and ui["stock_percent"] == 20
    assert ui["stock_price"] == 100
    assert ui["morning_amount"] == 0 and ui["morning_reason"] is None
    assert ui["morning_at"] == "2026-01-11T09:00:00"
    assert ui["supplier"] == "Условный поставщик"
    # The assistant must use the exact same dates, stock valuation, and late posting.
    from types import SimpleNamespace

    from app.web.assistant import Context, DataTools, WarehouseItem, WarehouseSearch
    from app.web.assistant_warehouse import warehouse_history, warehouse_prices
    from app.web.repository import serial

    def report(scope, kind, household, selection=None, **kw):
        kw.pop("include_impact", None)
        return serial(prices(kind=kind, selection=selection, exclude_household=household, **kw))

    scope = Scope({"role": "owner"}, ({"id": VENUE},), VENUE, (KITCHEN,), ())
    tools = DataTools(SimpleNamespace(purchase_prices=report), scope, Context(kind="warehouse"))
    query = WarehouseSearch(query="", store="", sort="dashboard")
    [item] = warehouse_prices(tools, query)["rows"]
    assert Decimal(item["previous_price"]) == 150
    assert Decimal(item["stock_price"]) == 100
    assert Decimal(item["lot_delta"]) == -300
    assert Decimal(item["morning_amount"]) == 0
    history = warehouse_history(tools, WarehouseItem(item=item["item"]))
    assert Decimal(history["receipts"][1]["price"]) == 150
    assert history["store"] == ui["store"]
    excel = get_report(routed)["rows"]
    assert len(excel) == 2
    lot = next(row for row in excel if row["doc"] == str(current))
    for key in (
        "lot_delta",
        "percent",
        "stock_price",
        "stock_percent",
        "stock_as_of",
        "morning_amount",
        "morning_at",
    ):
        assert ui[key] == lot[key]
    assert not get_report(routed, day=12)["rows"]


def test_ties_combined_only_for_previous_routed_and_direct(routed, prices, prepared):
    receipt(routed, 3, KITCHEN, 6, 3, 360)
    receipt(routed, 4, KITCHEN, 6, 1, 40)
    origin = receipt(routed, 5, WHOLESALER, 8, 4, 480, details={"invoice": "A-12"})
    transfer(routed, 6, WHOLESALER, KITCHEN, 4, 480)
    direct = receipt(routed, 7, KITCHEN, 10, 1, 150)
    prepared()
    for unrestricted in (False, True):
        ui = prices((KITCHEN, WHOLESALER), kind="warehouse", unrestricted=unrestricted)
        assert [row["lot_delta"] for row in ui["rows"]] == [80, 50]
        assert [row["prev_count"] for row in ui["rows"]] == [2, 2]
        assert all(row["previous"]["price"] == 100 for row in ui["rows"])
        assert all(row["store_id"] == KITCHEN for row in ui["rows"])
        assert str(origin) not in str(ui)
        assert ui["rows"][0]["supplier"] == "Условный поставщик"
    [detail] = prices(kind="warehouse", selection=DETAIL, document_id=direct)["rows"]
    assert detail["current"]["sum"] == 150
    assert len(detail["previous"]["receipts"][0]["lines"]) == 2
    assert not prices(kind="warehouse", selection=DETAIL, document_id=origin)["rows"]
    by_number = {r["number"]: r for r in get_report(routed)["rows"]}
    assert by_number["6"]["lot_delta"] == 80
    assert by_number["7"]["lot_delta"] == 50


@pytest.mark.parametrize("reason", ["missing", "stale", "nonpositive", "unit_mismatch", "carried"])
def test_do_not_guess_stock_prices(routed, prices, prepared, balances, reason):
    receipt(routed, 1, KITCHEN, 9, 2, 0)
    receipt(routed, 2, KITCHEN, 10, 2, 20)
    balances("2026-01-10T08:30:00", 4, 320)
    if reason != "missing":
        balances(
            "2026-01-10T08:59:59",
            -3 if reason == "nonpositive" else 3,
            120,
            carried=reason == "carried",
            seen="2026-01-10 09:01+03" if reason == "stale" else "2026-01-11 09:01+03",
        )
    if reason == "unit_mismatch":
        routed.execute("UPDATE products SET main_unit_id=%s", (uuid4(),))
    prepared()
    [item] = prices(kind="warehouse")["rows"]
    assert item["stock_price"] is item["stock_percent"] is item["morning_amount"] is None
    assert item["stock_reason"] == ("stale" if reason == "carried" else reason)
    assert item["percent"] is None and item["lot_delta"] == 20


def test_backdated_details_without_balance_access_and_no_cross_store_leaks(
    routed, prices, prepared, balances
):
    receipt(routed, 1, BAR, 6, 3, 400)
    late = receipt(routed, 2, KITCHEN, 7, 1, 20, observed="2026-01-10T10:00+03")
    receipt(routed, 3, KITCHEN, 9, 2, 69)
    balances("2026-01-07T08:59:59", 1, 50)
    balances("2026-01-11T09:00:00", 2, 100)
    prepared()
    scope = Scope(
        {"role": "manager", "sections": ["purchase-prices"]},
        ({"id": VENUE, "name": "Первый"},),
        VENUE,
        (KITCHEN,),
        (),
    )
    [item] = read_purchase_prices(
        TemporarySchema(routed),
        scope,
        object.__new__(Repository).resource_query(scope, "invoices"),
        "warehouse",
        selection=DETAIL,
        document_id=late,
        as_of=date(2026, 1, 11),
    )["rows"]
    assert item["document_id"] == late and item["previous"]["price"] is None
    assert item["morning_reason"] == item["stock_reason"] == "restricted"
    assert item["morning_amount"] is item["stock_price"] is item["lot_delta"] is None
    routed.execute("UPDATE incoming_invoices SET default_store_id=%s WHERE id=%s", (BAR, late))
    publication(routed)
    assert not prices(kind="warehouse", selection=DETAIL, document_id=late)["rows"]


def test_latest_increase_by_lot_not_percent_and_one_cent_rounding(routed, prices, prepared):
    receipt(routed, 1, KITCHEN, 1, 3, 10)
    receipt(routed, 2, KITCHEN, 8, 1000, 3500)
    receipt(routed, 3, BAR, 2, 1, 1)
    receipt(routed, 4, BAR, 9, 1, 20)
    prepared()
    rows = prices((KITCHEN, BAR), kind="warehouse", top_increases=True)["rows"]
    assert [row["lot_delta"] for row in rows] == [Decimal("166.67"), 19]
    assert rows[0]["percent"] == 5


def test_older_late_invoice_invalidates_both_list_and_detail(routed, prices, prepared, balances):
    receipt(routed, 1, KITCHEN, 1, 1, 100, observed="2026-01-11 08:55+03")
    for day in range(2, 11):
        receipt(routed, day, KITCHEN, day, 1, day * 100)
    balances("2026-01-10 08:59:59", 4, 420, seen="2026-01-10 19:00+03")
    balances("2026-01-11 09:00:00", -1, -100)
    prepared()
    for selection in (None, DETAIL):
        [item] = prices(kind="warehouse", selection=selection)["rows"]
        assert item["stock_price"] is None and item["stock_reason"] == "stale"
        assert item["previous"]["price"] == 900
        assert item["morning_amount"] == -1 and item["morning_reason"] is None


def test_cutoff_day_before_and_at_nine_moscow(monkeypatch, routed, prices, prepared, balances):
    from datetime import UTC, datetime

    from app.web import warehouse_purchases

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz)

    monkeypatch.setattr(warehouse_purchases, "datetime", Clock)
    receipt(routed, 1, KITCHEN, 9, 1, 50)
    balances("2026-01-10 09:00:00", 3, 150)
    balances("2026-01-11 09:00:00", 2, 100)
    prepared()
    moment = datetime(2026, 1, 11, 5, 59, 59, tzinfo=UTC)
    [item] = prices(kind="warehouse", as_of=None)["rows"]
    assert item["morning_amount"] == 3 and item["morning_at"] == "2026-01-10T09:00:00"
    moment = datetime(2026, 1, 11, 6, 0, 0, tzinfo=UTC)
    [item] = prices(kind="warehouse", as_of=None)["rows"]
    assert item["morning_amount"] == 2 and item["morning_at"] == "2026-01-11T09:00:00"
