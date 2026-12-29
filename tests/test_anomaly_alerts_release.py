"""Synthetic alert data only. Telegram is mocked for both preview and delivery."""

from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from psycopg.rows import dict_row
from pydantic import SecretStr
from test_low_markup_postgres import ACTOR
from test_low_markup_settings import Administration
from test_purchase_digest_query import (
    BAR,
    KITCHEN,
    PRODUCT,
    SIBLING,
    VENUE,
    WHOLESALER,
    receipt,
    transfer,
)
from test_purchase_receipts import TemporarySchema
from test_purchase_receipts import digest_db as digest_db
from test_purchase_receipts import prices as prices
from test_purchase_receipts import routed as routed
from test_purchase_receipts_precompute import prepared as prepared
from test_purchase_receipts_precompute import publication
from test_reference_sync import bundle as bundle
from test_reference_sync import db as db
from test_reference_sync import stage
from test_warehouse_purchases import balances as balances

from app import anomaly_alerts as alerts
from app.documents.telegram_cleanup import TelegramError
from app.sync_references import publish
from app.web import anomaly_alerts as api
from app.web.sync_policy import SyncPolicy

DAY = date(2026, 1, 10)
ITEM = alerts.Anomaly("sales_anomaly", "synthetic", "Test", "Synthetic message")
RULE = dict(
    department_id=VENUE,
    name="Example",
    revision=1,
    updated_by=ACTOR,
    chat_id=-123,
    bot_id="123",
    price_jump_percent=Decimal(15),
    discount_percent_max=Decimal(10),
    return_sum_max=Decimal(5000),
    negative_stock_enabled=True,
    sync_failure_enabled=True,
)


@pytest.mark.parametrize(
    ("result", "state"),
    [
        ({"message_id": 8, "chat": {"id": -123}}, "sent"),
        ({"message_id": 8, "chat": {"id": -999}}, "unknown"),
        ({"message_id": True, "chat": {"id": -123}}, "unknown"),
        ({"message_id": 0, "chat": {"id": -123}}, "unknown"),
        (httpx.ReadTimeout("uncertain"), "unknown"),
        (TelegramError(429, retry_after=60), "failed"),
    ],
)
def test_validate_receipt_and_never_repeat_claim(result, state):
    database, bot = Mock(), Mock()
    database.execute.return_value.fetchone.side_effect = [{"alert_kind": ITEM.kind}, None]
    bot.call.side_effect = [result]
    assert alerts._send(database, bot, RULE, ITEM, DAY) == state
    update = database.execute.call_args.args[1]
    assert update[0] == state
    assert update[1] == (8 if state == "sent" else None)
    assert alerts._send(database, bot, RULE, ITEM, DAY) is None
    bot.call.assert_called_once()
    assert bot.call.call_args.kwargs["chat_id"] == -123


@pytest.mark.parametrize("permitted", [True, False])
def test_chat_must_allow_text_messages(monkeypatch, permitted):
    config = SimpleNamespace(bot_token=SecretStr("123:synthetic"), telegram_local_address="")
    bot = Mock()
    bot.call.side_effect = [
        {
            "id": -123,
            "type": "supergroup",
            "title": "Kitchen",
            "permissions": {"can_send_messages": permitted, "can_send_documents": False},
        },
        {"user": {"id": 123}, "status": "member"},
    ]
    monkeypatch.setattr(api, "Telegram", lambda *args, **kwargs: bot)
    if permitted:
        assert api._verified_chat(config, "-123") == ("123", "Kitchen")
    else:
        with pytest.raises(HTTPException) as exc:
            api._verified_chat(config, "-123")
        assert exc.value.status_code == 422
    assert [c.args[0] for c in bot.call.call_args_list] == ["getChat", "getChatMember"]
    bot.close.assert_called_once()


def test_changed_route_or_revoked_ability_blocks_send(monkeypatch):
    database, bot = Mock(), Mock()
    database.transaction.return_value = nullcontext()
    monkeypatch.setattr(alerts, "_lock", lambda *args: nullcontext(True))
    monkeypatch.setattr(alerts, "detect_department_anomalies", lambda *a, **k: [ITEM])
    monkeypatch.setattr(alerts, "_can_deliver", lambda *args: True)
    database.execute.return_value.fetchone.return_value = None
    assert alerts._process(database, bot, RULE, DAY, Event()) == 0
    assert "r.revision=%s" in database.execute.call_args.args[0]
    monkeypatch.setattr(alerts, "_can_deliver", lambda *args: False)
    with pytest.raises(alerts.SyncError, match="access_revoked"):
        alerts._process(database, bot, RULE, DAY, Event())
    bot.call.assert_not_called()


def test_tenant_or_archived_department_cannot_send(monkeypatch):
    monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
    assert alerts.run_anomaly_alerts(None, Event()) == 0
    with pytest.raises(HTTPException) as exc:
        api.preview_department_alerts(Administration(None), VENUE, ACTOR)
    assert exc.value.status_code == 404
    archived = SyncPolicy(archived_departments=frozenset({str(VENUE)}))
    assert not alerts.active_venue(archived, VENUE)
    assert not alerts.active_venue(SyncPolicy(departments=frozenset()), VENUE)


def test_price_jump_only_for_matched_own_store_and_previous_time(routed, prepared):
    routed.execute("UPDATE corporate_nodes SET parent_id=%s WHERE id=%s", (VENUE, SIBLING))
    receipt(routed, 1, KITCHEN, 7, 3, 360)
    receipt(routed, 2, KITCHEN, 7, 1, 40)
    receipt(routed, 3, BAR, 9, 1, 1)
    receipt(routed, 4, BAR, 10, 1, 9999)
    receipt(routed, 5, WHOLESALER, 8, 2, 300, details={"invoice": "A-12"})
    transfer(routed, 6, WHOLESALER, KITCHEN, 2, 300)
    transfer(routed, 7, WHOLESALER, KITCHEN, 2, 900, ref="unmatched")
    prepared()
    reader = TemporarySchema(routed)
    stores = alerts._venue_stores(reader, VENUE)
    assert stores.store_ids == (KITCHEN,)
    [jump] = alerts._price_jumps(reader, stores, DAY, Decimal(15))
    assert jump["store_id"] == KITCHEN
    assert jump["previous_price"] == 100
    assert jump["percent"] == 50
    assert not alerts._price_jumps(reader, stores, DAY, Decimal(51))
    routed.execute(
        "UPDATE incoming_invoices SET default_store_id=%s WHERE id=%s",
        (BAR, jump["document_id"]),
    )
    publication(routed)
    assert not alerts._price_jumps(reader, stores, DAY, Decimal(15))


def test_stock_only_from_latest_covered_snapshot_of_own_store(routed, balances):
    reader = TemporarySchema(routed)
    stores = alerts._venue_stores(reader, VENUE)
    snapshot = balances("2026-01-11 08:00", -1, -60)
    routed.execute(
        "INSERT INTO store_balance_items VALUES (%s,%s,%s,-200,-1000,NULL)",
        (snapshot, BAR, PRODUCT),
    )
    routed.execute("UPDATE store_balance_reports SET covered_store_ids=NULL")
    [row] = alerts._negative_stock(reader, stores)
    assert row["store_id"] == KITCHEN and row["amount"] == -1
    balances("2026-01-11 09:00", -1, -60, carried=True)
    assert alerts._negative_stock(reader, stores) == []
    balances("2026-01-11 10:00", -99, -600, store=BAR)
    assert alerts._negative_stock(reader, stores) == []


def test_preview_grants_and_delivery_ledger_against_migrations(db, bundle, monkeypatch):
    sources, snapshots = stage(db, bundle)
    publish(db, sources, snapshots)
    venue = db.execute(
        "SELECT id FROM chaika.corporate_nodes WHERE source_id='primary' AND type='DEPARTMENT'"
    ).fetchone()[0]
    db.execute("RESET ROLE")
    db.execute("INSERT INTO auth.users(id) VALUES(%s)", (ACTOR,))
    db.execute(
        "INSERT INTO chaika.web_users(id,display_name,role,is_portal_admin,sections,"
        "password_change_required) VALUES (%s,'Test','manager',true,"
        "ARRAY['sales','purchase-prices','balances','status'],false)",
        (ACTOR,),
    )
    db.execute("SET LOCAL ROLE chaika_backend")
    db.row_factory = dict_row
    admin = Administration(db)
    monkeypatch.setattr(api, "_verified_chat", Mock(return_value=("123", "Example")))
    monkeypatch.setattr(api, "Telegram", Mock(side_effect=AssertionError("No HTTP")))
    monkeypatch.setattr(
        api, "DocumentSettings", lambda: SimpleNamespace(bot_token=SecretStr(""), bot_username="")
    )
    with pytest.raises(HTTPException) as exc:
        api.preview_department_alerts(admin, venue, ACTOR)
    assert exc.value.status_code == 403
    db.execute(
        "INSERT INTO chaika.web_department_access VALUES(%s,'primary',%s)", (ACTOR, venue)
    )
    rule = api.AnomalyRuleWrite(revision=0, chat_id="-123", enabled=True)
    # A venue-limited administrator cannot publish the global scheduler.
    with pytest.raises(HTTPException) as exc:
        api.save_alert_rule(admin, ACTOR, venue, rule)
    assert exc.value.status_code == 403
    rule = rule.model_copy(update={"sync_failure_enabled": False})
    [saved] = api.save_alert_rule(admin, ACTOR, venue, rule)["departments"]
    assert saved["chat_id"] == "-123" and saved["enabled"]
    assert api.preview_department_alerts(admin, venue, ACTOR)["department_id"] == str(venue)
    assert not db.execute("SELECT 1 FROM chaika.anomaly_alert_deliveries").fetchall()
    bot = Mock()
    bot.call.return_value = {"message_id": 7, "chat": {"id": -123}}
    target = RULE | {"department_id": venue, "sync_failure_enabled": False}
    assert alerts._current(db, target)
    assert alerts._send(db, bot, target, ITEM, DAY) == "sent"
    assert alerts._send(db, bot, target, ITEM, DAY) is None
    bot.call.assert_called_once()
    db.execute("UPDATE chaika.web_users SET warehouse_scope_mode='selected' WHERE id=%s", (ACTOR,))
    assert not alerts._current(db, target)
    assert api.read_alert_settings(admin, ACTOR)["departments"] == []
    with pytest.raises(HTTPException) as exc:
        api.preview_department_alerts(admin, venue, ACTOR)
    assert exc.value.status_code == 403
    assert not alerts.allowed_sections(db, uuid4(), venue)
