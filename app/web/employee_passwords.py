"""Owner-initiated password issuance for existing Dashboard employees only."""

import secrets
from contextlib import contextmanager

import httpx
import psycopg
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr

STARTED = "password.reset.started"
ISSUED = "password.reset.issued"
REVIEWED = "password.reset.reviewed"
NOT_SENT = "password.reset.not_sent"
UNCONFIRMED = "Сброс не подтверждён. Для проверки результата обратитесь к администратору сервера."
BUSY = "Данные сотрудника меняются. Обновите список и откройте сотрудника заново."


class EmployeePasswordReset(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    revision: int = Field(strict=True, ge=1, lt=2**31 - 1)
    owner_password: SecretStr = Field(min_length=1, max_length=256)


def can_issue(user):
    # portal_scope already requires an active profile. Recheck under lock before writing.
    return (
        user.get("role") == "owner"
        and user.get("is_portal_admin") is True
        and user.get("all_departments") is True
        and user.get("warehouse_scope_mode") == "all"
        and user.get("password_change_required") is False
    )


def eligible(actor, employee):
    return (
        str(employee["id"]) != str(actor)
        and employee.get("role") in {"manager", "analyst", "deposits"}
        and employee.get("is_portal_admin") is False
        and employee.get("active") is True
        and bool(employee.get("email"))
    )


async def confirm_owner(auth, actor, token, password):
    identity = await auth.call("GET", "user", headers={"Authorization": "Bearer " + token})
    if identity.get("id") != str(actor) or not identity.get("email"):
        raise HTTPException(403, "Не удалось подтвердить владельца.")
    try:
        proof = await auth.call(
            "POST",
            "token?grant_type=password",
            json={"email": identity["email"], "password": password.get_secret_value()},
        )
    except HTTPException as error:
        if error.status_code == 401:
            raise HTTPException(422, "Пароль владельца указан неверно.") from None
        raise
    fresh = proof["access_token"]
    if fresh == token:
        raise HTTPException(503, "Не удалось подтвердить отдельный вход владельца.")
    try:
        if await auth.user(fresh) != actor:
            raise HTTPException(403, "Не удалось подтвердить владельца.")
    finally:
        # Never log out the browser session or send this proof back to the client.
        await auth.call("POST", "logout?scope=local", headers={"Authorization": "Bearer " + fresh})


def latest_reset(db, user_id):
    return db.execute(
        "SELECT action,created_at, "
        "created_at <= clock_timestamp()-interval '24 hours' AS expired "
        "FROM chaika.portal_admin_audit WHERE target_id=%s AND action IN (%s,%s,%s,%s) "
        "ORDER BY id DESC LIMIT 1",
        (user_id, STARTED, ISSUED, REVIEWED, NOT_SENT),
    ).fetchone()


def check_temporary_password(reset):
    if reset and reset["action"] != ISSUED:
        raise HTTPException(403, "Сброс пароля не завершён. Обратитесь к владельцу.")
    if reset and reset["expired"]:
        raise HTTPException(
            403,
            "Временный пароль истёк. Попросите владельца выдать новый или используйте Telegram.",
        )


@contextmanager
def locked_employee(store, actor, user_id, revision):
    try:
        with store.write(actor) as db:
            owner = db.execute(
                "SELECT role,is_portal_admin,all_departments,warehouse_scope_mode,"
                "password_change_required FROM chaika.web_users WHERE id=%s AND active FOR SHARE",
                (actor,),
            ).fetchone()
            if not owner or not can_issue(owner):
                raise HTTPException(403, "Сброс пароля доступен только владельцу сети.")
            row = db.execute(
                "SELECT w.id,w.role,w.active,w.is_portal_admin,w.revision,"
                "w.password_change_required,i.email FROM chaika.web_users w "
                "JOIN chaika.portal_identities i USING(id) WHERE w.id=%s FOR UPDATE OF w NOWAIT",
                (user_id,),
            ).fetchone()
            if not row:
                raise HTTPException(404, "Сотрудник не найден.")
            if not eligible(actor, row):
                raise HTTPException(403, "Сброс пароля для этой учётной записи недоступен.")
            if row["revision"] != revision:
                raise HTTPException(409, BUSY)
            yield db, row
    except psycopg.errors.LockNotAvailable:
        raise HTTPException(409, BUSY) from None


def update_auth_password(web, user_id, password, *, transport=None) -> bool | None:
    """True only for verified success, None only if no credential was sent."""
    key = web.auth_admin_key.get_secret_value()
    if not key:
        return None
    try:
        with httpx.Client(
            timeout=httpx.Timeout(15, connect=3),
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        ) as client:
            response = client.put(
                web.supabase_url.rstrip("/") + "/auth/v1/admin/users/" + str(user_id),
                headers={"apikey": key, "Authorization": "Bearer " + key},
                json={"password": password},
            )
        return response.status_code == 200 and response.json().get("id") == str(user_id)
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return None
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


def issue(store, actor, user_id, revision, web, *, transport=None):
    if not web.auth_admin_key.get_secret_value():
        raise HTTPException(503, "Сброс пароля не настроен.")
    temporary = "aA2!" + secrets.token_urlsafe(15)
    with locked_employee(store, actor, user_id, revision) as (db, _):
        last = latest_reset(db, user_id)
        if last and last["action"] == STARTED:
            # Elapsed time cannot rule out an upstream write still in progress.
            raise HTTPException(423, UNCONFIRMED)
        # Commit the gate and consume this revision BEFORE the non-transactional Auth write.
        db.execute(
            "UPDATE chaika.web_users SET password_change_required=true,revision=revision+1 "
            "WHERE id=%s",
            (user_id,),
        )
        store.audit(db, actor, STARTED, user_id)

    try:
        with locked_employee(store, actor, user_id, revision + 1) as (db, row):
            if not row["password_change_required"]:
                raise HTTPException(409, BUSY)
            result = update_auth_password(web, user_id, temporary, transport=transport)
            if result is False:
                raise HTTPException(503, UNCONFIRMED)
            # Use the completion time (also the cut-off for old Telegram recovery links).
            db.execute(
                "INSERT INTO chaika.portal_admin_audit(actor_id,action,target_id,created_at) "
                "VALUES(%s,%s,%s,clock_timestamp())",
                (actor, ISSUED if result else NOT_SENT, user_id),
            )
    except psycopg.Error:
        raise HTTPException(503, UNCONFIRMED) from None
    if result is None:
        raise HTTPException(502, "Сервис входа недоступен. Откройте карточку заново и повторите.")
    return {"id": str(user_id), "revision": revision + 1, "temporary_password": temporary}
