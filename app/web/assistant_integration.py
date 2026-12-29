"""Timeweb configuration for the primary Dashboard. No credential cache across requests."""

import json
import os
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.web.assistant import AssistantSettings

DENIED = "Настройки ИИ доступны только владельцу сети."
UNAVAILABLE = "Не удалось открыть настройки ИИ. Проверьте ключ шифрования на сервере."


def can_manage_timeweb(user):
    return (
        os.getenv("RESTCONTROL_RUNTIME_MODE") != "tenant"
        and user.get("role") == "owner"
        and user.get("is_portal_admin") is True
        and user.get("all_departments") is True
        and user.get("warehouse_scope_mode") == "all"
        and user.get("password_change_required") is False
    )


class TimewebWrite(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    revision: int = Field(strict=True, ge=0, lt=2**31 - 1)
    agent_id: UUID
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)

    @field_validator("agent_id", mode="before")
    @classmethod
    def validate_id(cls, value):
        if not isinstance(value, str) or len(value) != 36:
            raise ValueError("Access ID must be a UUID")
        agent_id = UUID(value)
        if str(agent_id) != value.lower() or not agent_id.int:
            raise ValueError("Access ID must be a non-empty UUID")
        return agent_id

    @field_validator("api_key")
    @classmethod
    def validate_key(cls, value):
        if value is not None:
            key = value.get_secret_value()
            if not key.isascii() or not key.isprintable() or " " in key or not key.strip("*"):
                raise ValueError("Invalid Timeweb key")
        return value


def _cipher(web):
    try:
        return Fernet(web.assistant_encryption_key.get_secret_value())
    except ValueError:
        raise HTTPException(503, UNAVAILABLE) from None


def _load(db, web):
    row = db.execute(
        "SELECT revision,encrypted_config FROM chaika.assistant_integration WHERE singleton"
    ).fetchone()
    settings = AssistantSettings()
    if not row:
        return settings, 0
    # Never silently fall back to another provider when the saved settings cannot be read.
    try:
        data = TimewebWrite.model_validate_json(
            _cipher(web).decrypt(bytes(row["encrypted_config"]))
        )
        if data.api_key is None or data.revision != row["revision"]:
            raise ValueError("Unexpected integration revision")
    except (InvalidToken, ValueError):
        raise HTTPException(503, UNAVAILABLE) from None
    return settings.model_copy(
        update={
            "provider": "timeweb",
            "timeweb_agent_id": data.agent_id,
            "api_key": data.api_key,
            # The actual model is chosen in Timeweb. Do not copy another provider's label.
            "model": "Timeweb",
        }
    ), row["revision"]


def current_settings(repo, web):
    if os.getenv("RESTCONTROL_RUNTIME_MODE") == "tenant":
        return AssistantSettings()
    with repo.connection() as db:
        return _load(db, web)[0]


def _public(settings, revision):
    timeweb = settings.provider == "timeweb"
    return {
        "revision": revision,
        "agent_id": settings.timeweb_agent_id if timeweb else None,
        "key_configured": timeweb and bool(settings.api_key.get_secret_value().strip()),
        "active_provider": settings.provider if settings.configured else None,
    }


def read_timeweb(repo, web, user):
    if not can_manage_timeweb(user):
        raise HTTPException(403, DENIED)
    _cipher(web)  # Do not offer a write form when encryption is unavailable.
    with repo.connection() as db:
        return _public(*_load(db, web))


def save_timeweb(store, web, user, payload):
    if not can_manage_timeweb(user):
        raise HTTPException(403, DENIED)
    cipher = _cipher(web)
    actor = user["id"]
    with store.write(actor) as db:
        profile = db.execute(
            "SELECT role,is_portal_admin,all_departments,warehouse_scope_mode,"
            "password_change_required FROM chaika.web_users WHERE id=%s AND active FOR SHARE",
            (actor,),
        ).fetchone()
        if not profile or not can_manage_timeweb(profile):
            raise HTTPException(403, DENIED)
        # Also serialize the first insert. No iiko or provider calls under this lock.
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended('chaika:assistant-settings',0))")
        previous, revision = _load(db, web)
        if payload.revision != revision:
            raise HTTPException(409, "Настройки уже изменились. Обновите форму.")
        key = payload.api_key
        if key is None and previous.provider == "timeweb":
            key = previous.api_key
        if not key or not key.get_secret_value().strip():
            raise HTTPException(422, "Введите ключ API для Timeweb.")
        encrypted = cipher.encrypt(
            json.dumps(
                {
                    "agent_id": str(payload.agent_id),
                    "api_key": key.get_secret_value(),
                    "revision": revision + 1,
                }
            ).encode()
        )
        saved = db.execute(
            "INSERT INTO chaika.assistant_integration (revision,encrypted_config,updated_by) "
            "VALUES (%s,%s,%s) ON CONFLICT (singleton) DO UPDATE SET "
            "revision=excluded.revision,encrypted_config=excluded.encrypted_config,"
            "updated_by=excluded.updated_by,updated_at=now() RETURNING id",
            (revision + 1, encrypted, actor),
        ).fetchone()
        store.audit(db, actor, "assistant.timeweb.update", saved["id"])
        return _public(*_load(db, web))
