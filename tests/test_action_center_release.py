"""Action Center contracts with isolated stock and native document fixtures."""

from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from test_inventory_sync import inventory as inventory
from test_portal_stock import stock as stock
from test_reference_sync import bundle as bundle
from test_reference_sync import db as db

from app.web.action_center import read_action_center
from app.web.repository import Scope
from tests.test_native_documents import RECEIVER, SENDER, SOURCE, TARGET, act, create
from tests.test_native_documents import database as database
from tests.test_native_documents import service as service
from tests.test_receipt_discrepancies import receive


def _scope(*sections, user_id=RECEIVER, stores=(TARGET,), mode="selected", role="manager"):
    user = {
        "id": user_id,
        "role": role,
        "sections": ["overview", *sections],
        "warehouse_scope_mode": mode,
    }
    return Scope(user, ({"id": uuid4()},), None, stores, ())


def test_overview_alone_does_not_read_other_sections_or_infer_legacy_grants():
    scope = _scope()
    for current in (scope, replace(scope, user={"id": RECEIVER, "role": "manager"})):
        result = read_action_center(object(), current, Mock())
        assert result["negative_stock"] == {"count": 0, "items": []}
        assert result["top_price_increases"] == result["sync_failures"] == []
        assert not result["pending_documents"]["available"]
    for denied in (
        replace(scope, user={"role": "manager", "sections": ["balances"]}),
        _scope("balances", "purchase-prices", role="owner", stores=()),
    ):
        with pytest.raises(HTTPException) as exc:
            read_action_center(object(), denied)
        assert exc.value.status_code == 403


def test_selected_warehouse_uses_matched_lots_and_preserves_ruble_ranking():
    scope = _scope("purchase-prices")
    repo = Mock()
    product, unit = uuid4(), uuid4()
    repo.purchase_prices.return_value = {
        "rows": [
            {
                "product_id": product,
                "unit_id": unit,
                "document_id": uuid4(),
                "store_id": TARGET,
                "store": "Кухня",
                "product": "Мука",
                "unit": "кг",
                "linked": False,
                "percent": percent,
                "delta": delta,
                "lot_delta": lot,
                "current": {"date": "2026-12-01", "price": Decimal(base) + delta},
                "previous": {"price": Decimal(base)},
                "supplier": "Не передаётся",
            }
            for percent, base, delta, lot in [
                (None, 0, 100, "2000.00"),
                ("5", 100, 5, "1000.00"),
                ("20", 100, 20, "200.00"),
                ("9", 100, 9, "90.00"),
                ("1", 100, 1, "10.00"),
            ]
        ]
    }
    rows = read_action_center(repo, scope)["top_price_increases"]
    repo.purchase_prices.assert_called_once_with(
        scope,
        "warehouse",
        True,
        recent_only=True,
        recent_period="month",
        include_impact=False,
        top_increases=True,
    )
    assert [row["percent"] for row in rows] == ["5", "20", "9"]
    assert [row["lot_delta"] for row in rows] == ["1000.00", "200.00", "90.00"]
    assert rows[0]["store_id"] == str(TARGET) and rows[0]["store"] == "Кухня"
    assert rows[0]["current_price"] == "105" and rows[0]["previous_price"] == "100"
    assert len({row["document_id"] for row in rows}) == 3
    assert "supplier" not in rows[0]


def test_unavailable_reports_and_service_errors_are_not_reported_as_empty():
    repo = Mock()
    repo.purchase_prices.side_effect = HTTPException(503, "Обновляем цены.")
    with pytest.raises(HTTPException) as exc:
        read_action_center(repo, _scope("purchase-prices"))
    assert exc.value.status_code == 503
    documents = Mock()
    documents.database.connection.side_effect = RuntimeError("unavailable")
    with pytest.raises(RuntimeError, match="unavailable"):
        read_action_center(repo, _scope("transfers"), documents)


def test_scheduler_requires_unrestricted_status_access_and_omits_manual_controls():
    unrestricted = _scope("status", mode="all", role="owner")
    selected = replace(unrestricted, selected=unrestricted.departments[0]["id"])
    for restricted in (selected, _scope("status", role="owner"), _scope("status", mode="all")):
        assert read_action_center(object(), restricted)["sync_failures"] == []
    repo = Mock()
    repo.status.return_value = {
        "scheduled": [
            {"job": "sales", "status": "succeeded"},
            {"job": "inventory", "status": "failed", "error_code": "busy", "manual": {}},
        ]
    }
    [failure] = read_action_center(repo, unrestricted)["sync_failures"]
    repo.status.assert_called_once_with(unrestricted, schedule_only=True)
    assert failure["job"] == "inventory" and failure["error_code"] == "busy"
    assert "manual" not in failure


def test_last_covered_balance_per_store_and_total_before_limit(db, stock):
    profile, store, _, other, _, _, hidden = stock
    scope = replace(profile, user=_scope("balances").user, store_ids=(store,))
    snapshot = db.execute("SELECT last_snapshot_id FROM chaika.store_balance_reports").fetchone()
    for number in range(1, 7):
        db.execute(
            "INSERT INTO chaika.store_balance_items "
            "(snapshot_id,line_num,store_id,product_id,amount,sum) VALUES(%s,%s,%s,%s,%s,-10)",
            (snapshot["last_snapshot_id"], 100 + number, store, uuid4(), -number),
        )
    # A newer partial report for the other store cannot erase our older rows.
    newer = db.execute(
        "SELECT id FROM chaika.raw_snapshots WHERE source_id='primary' AND id<>%s LIMIT 1",
        (snapshot["last_snapshot_id"],),
    ).fetchone()["id"]
    db.execute(
        "INSERT INTO chaika.store_balance_reports "
        "VALUES('primary','2026-09-11',%s,1,now(),now(),%s)",
        (newer, [other]),
    )
    db.execute(
        "INSERT INTO chaika.store_balance_items VALUES(%s,1,%s,%s,-1000,-1000)",
        (newer, other, hidden),
    )
    repo = Mock()
    repo.connection.return_value = nullcontext(db)
    result = read_action_center(repo, scope)["negative_stock"]
    assert result["count"] == 7 and len(result["items"]) == 5
    assert result["items"][0]["amount"] == "-6"
    assert all(row["store_id"] == str(store) and row["frozen"] for row in result["items"])
    assert str(hidden) not in str(result)


def test_native_pending_counts_require_action_at_selected_side(service):
    create(service)
    create(service)
    receive(service, create(service))
    act(service, create(service))  # Already approved, queued for iiko.
    create(service, "writeoff", reason="Reason", reason_id=1)

    def pending(user, stores, *sections):
        scope = _scope(*sections, user_id=user, stores=stores)
        return read_action_center(object(), scope, service)["pending_documents"]

    visible = service.dispatch(
        RECEIVER, "GET", "waybill", params={"status": "Created", "page_size": "1"}
    )
    assert visible["total"] == 3 and len(visible["rows"]) == 1
    receiver = pending(RECEIVER, (TARGET, SOURCE), "transfers", "writeoffs")
    assert receiver == {
        "available": True,
        "transfers_available": True,
        "writeoffs_available": True,
        "transfers": 2,
        "writeoffs": 1,
        "total": 3,
    }
    sender = pending(SENDER, (SOURCE,), "transfers", "writeoffs")
    assert sender["transfers"] == 1 and not sender["writeoffs_available"]
    single = pending(RECEIVER, (TARGET,), "transfers", "writeoffs")
    assert single["total"] == 2 and not single["writeoffs_available"]
    assert not pending(RECEIVER, (SOURCE,), "transfers")["available"]
    assert not pending(uuid4(), (TARGET,), "transfers")["available"]
    with service.database.connection() as conn:
        conn.execute(
            "INSERT INTO portal_warehouse_scope_test VALUES (%s,'selected',%s)",
            (RECEIVER, SOURCE),
        )
    revoked = pending(RECEIVER, (TARGET, SOURCE), "transfers", "writeoffs")
    assert revoked["total"] == 1 and not revoked["transfers_available"]
    assert service.provider.sends == []


def test_assistant_native_control_read_only_uses_per_kind_grants(service):
    from datetime import datetime, timedelta

    from app.web.assistant_documents import _documents
    from app.web.coverage import ZONE

    create(service)
    receive(service, create(service))
    act(service, create(service))
    create(service, "writeoff", reason="Reason", reason_id=1)
    day = datetime.now(ZONE).date()
    scope = _scope("transfers", "writeoffs", stores=(TARGET, SOURCE))
    with service.database.connection(readonly=True) as db:
        result = _documents(db, scope, "waybill", day - timedelta(days=1), day)
        assert result["total"] == 3 and result["flagged"] == 1
        assert result["pending"] == 2
        assert any(row["quantity_differences"] for row in result["examples"])
        assert all("auto_receipt_due_at" in row for row in result["examples"])
        assert all("creator" not in row and "comment" not in row for row in result["examples"])
        assert _documents(db, scope, "writeoff", day - timedelta(days=1), day)["total"] == 1
        limited = replace(scope, store_ids=(TARGET,))
        assert _documents(db, limited, "writeoff", day, day) == {"available": False}
    assert service.provider.sends == []
