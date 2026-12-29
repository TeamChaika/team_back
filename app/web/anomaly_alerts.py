"""Administrator settings and dry-run preview for proactive Telegram anomaly alerts."""

import re
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import httpx
from fastapi import HTTPException
from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.anomaly_alerts import (
    LOCK,
    active_venue,
    allowed_sections,
    detect_department_anomalies,
    primary_dashboard,
    required_sections,
)
from app.documents.config import DocumentSettings
from app.documents.telegram import Telegram
from app.low_markup_delivery import bot_id, table
from app.operation_settings import settings_schema
from app.purchase_receipt_matching import PROCUREMENT_GROUP
from app.sync_references import SyncError
from app.web.coverage import ZONE
from app.web.repository import serial
from app.web.sync_policy import read_policy


class AnomalyRuleWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    revision: int = Field(ge=0, strict=True)
    chat_id: str
    enabled: bool = Field(strict=True)
    price_jump_percent: Decimal = Field(default=Decimal("15"), ge=1, le=500)
    discount_percent_max: Decimal = Field(default=Decimal("10"), ge=1, le=100)
    return_sum_max: Decimal = Field(default=Decimal("5000"), ge=0, le=Decimal("99999999"))
    negative_stock_enabled: bool = Field(default=True, strict=True)
    sync_failure_enabled: bool = Field(default=True, strict=True)

    @field_validator("chat_id")
    @classmethod
    def validate_chat(cls, value: str) -> str:
        if not re.fullmatch(r"-[1-9][0-9]{0,18}", value) or not -(2**63) < int(value) < 0:
            raise ValueError("Укажите отрицательный ID группы или канала.")
        return value


def _require_primary(db):
    if not primary_dashboard(db):
        raise HTTPException(404, "Алерты недоступны.")


def _require_access(db, actor, department_id, negative_stock=False, sync_failure=False):
    _require_primary(db)
    allowed = allowed_sections(db, actor, department_id)
    if not required_sections(negative_stock, sync_failure) <= allowed:
        raise HTTPException(403, "Нет доступа к данным выбранного заведения.")
    return allowed


def _verified_chat(config, chat_id):
    token = config.bot_token.get_secret_value()
    if not token:
        raise HTTPException(422, "Сначала подключите Telegram-бота.")
    try:
        identity = bot_id(token)
    except SyncError:
        raise HTTPException(422, "Проверьте настройки Telegram-бота.") from None
    bot = Telegram(
        token,
        transport=httpx.HTTPTransport(local_address=config.telegram_local_address)
        if config.telegram_local_address
        else None,
    )
    try:
        chat = bot.call("getChat", chat_id=int(chat_id))
        member = bot.call("getChatMember", chat_id=int(chat_id), user_id=int(identity))
        if (
            not isinstance(chat, dict)
            or chat.get("id") != int(chat_id)
            or chat.get("type") not in {"group", "supergroup", "channel"}
            or not isinstance(chat.get("title"), str)
            or not chat["title"].strip()
            or not isinstance(member, dict)
            or (member.get("user") or {}).get("id") != int(identity)
        ):
            raise HTTPException(422, "Проверьте ID группы и доступ бота.")
        status = member.get("status")
        if chat["type"] == "channel":
            allowed = status == "administrator" and member.get("can_post_messages") is True
        elif status == "member":
            allowed = chat.get("permissions", {}).get("can_send_messages") is not False
        elif status == "restricted":
            allowed = member.get("is_member") is True and member.get("can_send_messages") is True
        else:
            allowed = status in {"administrator", "creator"}
        if not allowed:
            raise HTTPException(422, "Разрешите боту отправлять сообщения в этот чат.")
        return identity, chat["title"]
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Не удалось проверить чат Telegram.") from None
    finally:
        bot.close()


def read_alert_settings(administration, actor: UUID) -> dict:
    config = DocumentSettings()
    with administration.repo.connection(repeatable=True) as db:
        _require_primary(db)
        policy = read_policy(db)
        rows = db.execute(
            sql.SQL(
                "SELECT n.id, n.name, r.chat_id, r.chat_title, "
                "COALESCE(r.enabled, false) AS enabled, "
                "COALESCE(r.price_jump_percent, 15) AS price_jump_percent, "
                "COALESCE(r.discount_percent_max, 10) AS discount_percent_max, "
                "COALESCE(r.return_sum_max, 5000) AS return_sum_max, "
                "COALESCE(r.negative_stock_enabled, 'balances'=ANY(u.sections)) "
                "AS negative_stock_enabled, "
                "COALESCE(r.sync_failure_enabled, u.all_departments AND 'status'=ANY(u.sections)) "
                "AS sync_failure_enabled, "
                "COALESCE(r.revision, 0) AS revision, "
                "(SELECT jsonb_build_object('alert_date', l.alert_date, "
                "'alert_kind', l.alert_kind, "
                "'state', l.state, 'error_code', l.error_code, 'updated_at', l.updated_at) "
                "FROM {} l WHERE l.department_id=n.id "
                "AND (l.alert_kind<>'negative_stock' OR 'balances'=ANY(u.sections)) "
                "AND (l.alert_kind<>'sync_failure' OR "
                "(u.all_departments AND 'status'=ANY(u.sections))) "
                "ORDER BY l.updated_at DESC LIMIT 1) "
                "AS last_delivery "
                "FROM {} n LEFT JOIN {} r ON r.department_id=n.id "
                "JOIN chaika.web_users u ON u.id=%s AND u.active AND u.is_portal_admin "
                "AND NOT u.password_change_required AND u.warehouse_scope_mode='all' "
                "AND u.sections @> ARRAY['sales','purchase-prices']::text[] "
                "WHERE n.source_id='primary' AND n.type='DEPARTMENT' AND n.id<>%s "
                "AND (u.all_departments OR EXISTS (SELECT 1 FROM chaika.web_department_access a "
                "WHERE a.user_id=u.id AND a.source_id='primary' AND a.department_id=n.id)) "
                "ORDER BY n.name, n.id"
            ).format(
                table(db, "anomaly_alert_deliveries"),
                table(db, "corporate_nodes"),
                table(db, "anomaly_alert_rules"),
            ),
            (actor, PROCUREMENT_GROUP),
        ).fetchall()
    for row in rows:
        row["sync_enabled"] = active_venue(policy, row["id"])
        row["chat_id"] = str(row["chat_id"]) if row["chat_id"] is not None else None
    return serial(
        {
            "schedule": "Каждый час, :50",
            "timezone": str(ZONE),
            "bot_username": config.bot_username,
            "bot_configured": bool(config.bot_token.get_secret_value()),
            "departments": rows,
        }
    )


def _check_rule(db, actor: UUID, department_id: UUID, payload: AnomalyRuleWrite):
    _require_access(
        db,
        actor,
        department_id,
        payload.enabled and payload.negative_stock_enabled,
        payload.enabled and payload.sync_failure_enabled,
    )
    current = db.execute(
        sql.SQL("SELECT * FROM {} WHERE department_id=%s FOR UPDATE").format(
            table(db, "anomaly_alert_rules")
        ),
        (department_id,),
    ).fetchone()
    if payload.revision != (current["revision"] if current else 0):
        raise HTTPException(409, "Настройки алертов уже изменены. Обновите страницу.")
    venue = db.execute(
        sql.SQL(
            "SELECT 1 FROM {} WHERE source_id='primary' AND id=%s AND type='DEPARTMENT'"
        ).format(table(db, "corporate_nodes")),
        (department_id,),
    ).fetchone()
    if not venue or department_id == PROCUREMENT_GROUP:
        raise HTTPException(404, "Заведение не найдено.")
    if payload.enabled and not active_venue(read_policy(db), department_id):
        raise HTTPException(422, "Проверьте синхронизацию заведения и его статус в архиве.")
    return current


def save_alert_rule(administration, actor: UUID, department_id: UUID, payload: AnomalyRuleWrite):
    with administration.write(actor) as db:
        current = _check_rule(db, actor, department_id, payload)
    unchanged_disabled = (
        current and not payload.enabled and str(current["chat_id"]) == payload.chat_id
    )
    identity, title = (
        (current["bot_id"], current["chat_title"])
        if unchanged_disabled
        else _verified_chat(DocumentSettings(), payload.chat_id)
    )
    with administration.write(actor) as db:
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (settings_schema(db) + ":operation-settings",),
        )
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
            (f"{LOCK}:{department_id}",),
        )
        _check_rule(db, actor, department_id, payload)
        db.execute(
            sql.SQL(
                "INSERT INTO {} "
                "(department_id,chat_id,chat_title,bot_id,enabled,"
                "price_jump_percent,discount_percent_max,return_sum_max,"
                "negative_stock_enabled,sync_failure_enabled,revision,updated_by) "
                "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT(department_id) DO UPDATE SET "
                "chat_id=excluded.chat_id,chat_title=excluded.chat_title,"
                "bot_id=excluded.bot_id,enabled=excluded.enabled,"
                "price_jump_percent=excluded.price_jump_percent,"
                "discount_percent_max=excluded.discount_percent_max,"
                "return_sum_max=excluded.return_sum_max,"
                "negative_stock_enabled=excluded.negative_stock_enabled,"
                "sync_failure_enabled=excluded.sync_failure_enabled,"
                "revision=excluded.revision,updated_by=excluded.updated_by,updated_at=now()"
            ).format(table(db, "anomaly_alert_rules")),
            (
                department_id,
                int(payload.chat_id),
                title,
                identity,
                payload.enabled,
                payload.price_jump_percent,
                payload.discount_percent_max,
                payload.return_sum_max,
                payload.negative_stock_enabled,
                payload.sync_failure_enabled,
                payload.revision + 1,
                actor,
            ),
        )
        administration.audit(db, actor, "anomaly_alerts.rule.update", department_id)
    return read_alert_settings(administration, actor)


def preview_department_alerts(administration, department_id: UUID, actor: UUID) -> dict:
    yesterday = datetime.now(ZONE).date() - timedelta(days=1)
    with administration.repo.connection(repeatable=True) as db:
        allowed = _require_access(db, actor, department_id)
        venue = db.execute(
            sql.SQL(
                "SELECT n.id, n.name, "
                "COALESCE(r.price_jump_percent, 15) AS price_jump_percent, "
                "COALESCE(r.discount_percent_max, 10) AS discount_percent_max, "
                "COALESCE(r.return_sum_max, 5000) AS return_sum_max, "
                "COALESCE(r.negative_stock_enabled, true) AS negative_stock_enabled, "
                "COALESCE(r.sync_failure_enabled, true) AS sync_failure_enabled "
                "FROM {} n LEFT JOIN {} r ON r.department_id=n.id "
                "WHERE n.source_id='primary' AND n.id=%s AND n.type='DEPARTMENT'"
            ).format(table(db, "corporate_nodes"), table(db, "anomaly_alert_rules")),
            (department_id,),
        ).fetchone()
        if not venue or department_id == PROCUREMENT_GROUP:
            raise HTTPException(404, "Заведение не найдено.")
        if not active_venue(read_policy(db), department_id):
            raise HTTPException(422, "Проверьте синхронизацию заведения и его статус в архиве.")
        anomalies = detect_department_anomalies(
            db,
            venue["id"],
            venue["name"],
            business_date=yesterday,
            price_jump_percent=Decimal(venue["price_jump_percent"]),
            discount_percent_max=Decimal(venue["discount_percent_max"]),
            return_sum_max=Decimal(venue["return_sum_max"]),
            negative_stock_enabled=venue["negative_stock_enabled"] and "balances" in allowed,
            sync_failure_enabled=venue["sync_failure_enabled"] and "status" in allowed,
        )
    return serial(
        {
            "department_id": venue["id"],
            "department": venue["name"],
            "business_date": yesterday,
            "items": [
                {"kind": a.kind, "title": a.title, "details": a.details} for a in anomalies
            ],
        }
    )
