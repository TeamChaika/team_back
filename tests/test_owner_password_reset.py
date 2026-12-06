"""The owner can issue a password, without editing the employee or their grants."""

import json
from dataclasses import replace
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from test_web_pool import pooled_repository as pooled_repository

from app.core.config import Settings
from app.portal import create_portal
from app.web import employee_passwords as reset
from app.web.administration import Administration
from app.web.auth import ACCESS_COOKIE
from app.web.repository import Repository
from app.web.settings import WebSettings
from tests.test_portal import OTHER, USER, FakeRepository

WEB = WebSettings(_env_file=None, auth_admin_key="synthetic-admin-key", anon_key="fake")
ORIGIN = {"Origin": WEB.origin}
PATH = f"/api/management/accounts/{OTHER}/reset-password"
BODY = {"revision": 7, "owner_password": " owner secret "}


def account(uid=OTHER, **kwargs):
    return (
        dict(
            id=str(uid),
            active=True,
            email="work@example.invalid",
            is_portal_admin=False,
            role="manager",
            revision=7,
        )
        | kwargs
    )


@pytest.fixture
def portal(monkeypatch):
    class Owner(FakeRepository):
        attrs = dict(
            role="owner", is_portal_admin=True, all_departments=True, warehouse_scope_mode="all"
        )

        def scope(self, *args):
            result = super().scope(*args)
            return replace(result, user={**result.user, **self.attrs})

    repo = Owner()
    controls = {}
    issued, logouts = [], []

    def provider(request):
        if request.method == "GET":
            token = request.headers["authorization"]
            uid = controls.get("reauth_id", USER) if token == "Bearer proof" else USER
            return httpx.Response(200, json={"id": str(uid), "email": "owner@example.invalid"})
        if request.url.path.endswith("/logout"):
            assert request.url.params["scope"] == "local"
            assert request.headers["authorization"] == "Bearer proof"
            logouts.append("local")
            return httpx.Response(204)
        assert request.url.path.endswith("/token")
        data = json.loads(request.content)
        assert data["email"] == "owner@example.invalid"
        if data["password"] != BODY["owner_password"]:
            return httpx.Response(400, json={"msg": "upstream secret"})
        return httpx.Response(200, json={"access_token": "proof", "refresh_token": "discard"})

    def issue(self, actor, target, revision, web):
        issued.append((actor, target, revision))
        return {"id": str(target), "revision": revision + 1, "temporary_password": "test-once"}

    def catalog(self):
        return {
            "users": [
                account(
                    USER, role=repo.attrs["role"], is_portal_admin=repo.attrs["is_portal_admin"]
                ),
                account(),
                account(UUID(int=4), active=False),
                account(UUID(int=5), is_portal_admin=True),
                account(UUID(int=6), role="owner"),
                account(UUID(int=7), email=None),
            ]
        }

    monkeypatch.setattr("app.web.employee_passwords.issue", issue)
    monkeypatch.setattr(Administration, "catalog", catalog)
    web = WEB.model_copy()
    app = create_portal(
        Settings(_env_file=None), web, repository=repo, auth_transport=httpx.MockTransport(provider)
    )
    with TestClient(app, base_url=WEB.origin) as client:
        client.cookies.set(ACCESS_COOKIE, "session")
        yield client, repo, controls, issued, logouts, web


def test_catalog_shows_eligible_employees_only(portal):
    client, repo, *_ = portal
    users = client.get("/api/management/accounts").json()["users"]
    assert [u["can_reset_password"] for u in users] == [False, True, False, False, False, False]
    repo.attrs["role"] = "manager"
    assert not any(
        u["can_reset_password"] for u in client.get("/api/management/accounts").json()["users"]
    )


@pytest.mark.parametrize(
    "attrs",
    [
        {"role": "manager"},
        {"is_portal_admin": False},
        {"all_departments": False},
        {"password_change_required": True},
        {"warehouse_scope_mode": "selected"},
    ],
)
def test_reset_requires_unrestricted_owner_and_admin(portal, attrs):
    client, repo, _, issued, logouts, _ = portal
    repo.attrs.update(attrs)
    assert client.post(PATH, headers=ORIGIN, json=BODY).status_code == 403
    assert not issued and not logouts


def test_reset_requires_cookie_origin_and_owner_proof(portal):
    client, _, controls, issued, logouts, _ = portal
    assert client.post(PATH, json=BODY).status_code == 403
    assert (
        client.post(PATH, headers={"Origin": "https://other.invalid"}, json=BODY).status_code == 403
    )
    wrong = client.post(PATH, headers=ORIGIN, json=BODY | {"owner_password": "wrong-secret"})
    assert wrong.status_code == 422 and "secret" not in wrong.text
    controls["reauth_id"] = OTHER
    assert client.post(PATH, headers=ORIGIN, json=BODY).status_code == 403
    assert logouts == ["local"]
    client.cookies.clear()
    assert client.post(PATH, headers=ORIGIN, json=BODY).status_code == 401
    assert not issued


def test_reset_input_cannot_offer_a_password_or_permissions(portal):
    client, _, _, issued, *_ = portal
    for other in [
        {"password": "secret"},
        {"sections": []},
        {"revision": True},
        {"revision": 0},
        {"owner_password": ""},
        {"target_id": str(USER)},
    ]:
        response = client.post(PATH, headers=ORIGIN, json=BODY | other)
        assert response.status_code == 422 and "secret" not in response.text
    assert not issued


def test_missing_admin_key_and_self_reset_do_not_reauth(portal):
    from pydantic import SecretStr

    client, _, _, issued, logouts, web = portal
    own = PATH.replace(str(OTHER), str(USER))
    assert client.post(own, headers=ORIGIN, json=BODY).status_code == 403
    web.auth_admin_key = SecretStr("")
    assert client.post(PATH, headers=ORIGIN, json=BODY).status_code == 503
    assert not any(
        u["can_reset_password"] for u in client.get("/api/management/accounts").json()["users"]
    )
    assert not issued and not logouts


def test_wrong_proof_rate_limited_before_any_employee_update(portal):
    client, _, _, issued, *_ = portal
    for _ in range(5):
        assert (
            client.post(PATH, headers=ORIGIN, json=BODY | {"owner_password": "bad"}).status_code
            == 422
        )
    assert client.post(PATH, headers=ORIGIN, json=BODY).status_code == 429
    assert not issued


def test_reset_returned_only_to_authorized_owner_without_persistence(portal, caplog):
    client, _, _, issued, logouts, _ = portal
    response = client.post(PATH, headers=ORIGIN, json=BODY)
    assert response.status_code == 200
    assert issued == [(USER, OTHER, 7)] and logouts == ["local"]
    assert response.json() == {"id": str(OTHER), "revision": 8, "temporary_password": "test-once"}
    assert "no-store" in response.headers["cache-control"]
    assert "set-cookie" not in response.headers
    assert "test-once" not in client.get("/api/management/accounts").text
    assert "test-once" not in caplog.text and "owner secret" not in caplog.text


@pytest.fixture
def employees(pooled_repository):
    # The fixture above refuses all but the explicitly isolated test database.
    url = pooled_repository.settings.database_url.get_secret_value()
    owner, manager = uuid4(), uuid4()
    repo = Repository(
        Settings(_env_file=None, database_url=make_conninfo(url, options="-c role=chaika_backend"))
    )
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as db:
        try:
            for uid, role in [(owner, "owner"), (manager, "manager")]:
                db.execute(
                    "INSERT INTO auth.users(id,email) VALUES(%s,%s)",
                    (uid, f"{uid}@example.invalid"),
                )
                db.execute(
                    "INSERT INTO chaika.web_users(id,display_name,role,sections,all_departments,"
                    "is_portal_admin,password_change_required) "
                    "VALUES(%s,'Test',%s,ARRAY['transfers'],%s,%s,false)",
                    (uid, role, uid == owner, uid == owner),
                )
            repo.open()
            yield db, Administration(repo), owner, manager
        finally:
            repo.close()
            db.execute("DELETE FROM chaika.portal_admin_audit WHERE actor_id=%s", (owner,))
            db.execute("DELETE FROM chaika.web_users WHERE id IN (%s,%s)", (owner, manager))
            db.execute("DELETE FROM auth.users WHERE id IN (%s,%s)", (owner, manager))


def employee(db, uid):
    return db.execute("SELECT * FROM chaika.web_users WHERE id=%s", (uid,)).fetchone()


def cannot_send(request):
    pytest.fail("An invalid request reached Auth")


def test_precommitted_gate_concurrent_profile_edit_and_replay(employees):
    db, store, owner, target = employees
    before = employee(db, target)
    passwords = []

    def provider(request):
        assert request.method == "PUT" and request.url.path == f"/auth/v1/admin/users/{target}"
        assert set(json.loads(request.content)) == {"password"}
        passwords.append(json.loads(request.content)["password"])
        # Independent connection sees the committed gate even before Auth acknowledges.
        assert employee(db, target) == before | {"password_change_required": True, "revision": 2}
        with pytest.raises(HTTPException) as err, store.repo.changing_password(target):
            pytest.fail("Stale profile update could clear the new gate")
        assert err.value.status_code == 409
        return httpx.Response(200, json={"id": str(target)})

    result = reset.issue(store, owner, target, 1, WEB, transport=httpx.MockTransport(provider))
    secret = result["temporary_password"]
    assert result["revision"] == 2 and passwords == [secret] and len(secret) >= 20
    assert store.repo.portal_scope(target).user["password_change_required"]
    # The directory joins these two records. No external deposit schema is needed.
    directory_record = db.execute(
        "SELECT w.*,i.email FROM chaika.web_users w JOIN chaika.portal_identities i "
        "USING (id) WHERE w.id=%s",
        (target,),
    ).fetchone()
    assert directory_record["email"] == f"{target}@example.invalid"
    assert secret not in repr(directory_record)
    entries = db.execute(
        "SELECT * FROM chaika.portal_admin_audit WHERE actor_id=%s ORDER BY id", (owner,)
    ).fetchall()
    assert [e["action"] for e in entries] == [reset.STARTED, reset.ISSUED]
    assert all(e["target_id"] == target for e in entries) and secret not in repr(entries)
    with pytest.raises(HTTPException) as replay:
        reset.issue(store, owner, target, 1, WEB, transport=httpx.MockTransport(cannot_send))
    assert replay.value.status_code == 409
    with (
        pytest.raises(HTTPException) as stale,
        store.repo.changing_password(target, recovery_issued_at=entries[0]["created_at"]),
    ):
        pytest.fail("Pre-reset link could change the password")
    assert stale.value.status_code == 400
    with store.repo.changing_password(target):
        with pytest.raises(HTTPException) as clash:
            reset.issue(store, owner, target, 2, WEB, transport=httpx.MockTransport(cannot_send))
        assert clash.value.status_code == 409
    after = employee(db, target)
    assert after["password_changed_at"] is not None
    assert after == before | {"revision": 2, "password_changed_at": after["password_changed_at"]}


@pytest.mark.parametrize("outcome", ["timeout", "wrong-user", "bad-json", "audit-error"])
def test_unknown_outcome_keeps_access_closed_and_secret_private(employees, outcome):
    db, store, owner, target = employees
    passwords = []

    def provider(request):
        passwords.append(json.loads(request.content)["password"])
        if outcome == "timeout":
            raise httpx.ReadTimeout("private")
        if outcome == "bad-json":
            return httpx.Response(200, content="not-json")
        if outcome == "audit-error":
            raise psycopg.OperationalError("private")
        return httpx.Response(200, json={"id": str(owner)})

    with pytest.raises(HTTPException) as failure:
        reset.issue(store, owner, target, 1, WEB, transport=httpx.MockTransport(provider))
    assert failure.value.status_code == 503 and len(passwords) == 1
    assert passwords[0] not in failure.value.detail
    assert reset.latest_reset(db, target)["action"] == reset.STARTED
    with pytest.raises(HTTPException):
        store.repo.portal_scope(target)
    with pytest.raises(HTTPException) as early:
        reset.issue(store, owner, target, 2, WEB, transport=httpx.MockTransport(cannot_send))
    assert early.value.status_code == 423
    db.execute(
        "UPDATE chaika.portal_admin_audit SET created_at=now()-interval '2 minutes' "
        "WHERE target_id=%s",
        (target,),
    )
    with pytest.raises(HTTPException) as late:
        reset.issue(store, owner, target, 2, WEB, transport=httpx.MockTransport(cannot_send))
    assert late.value.status_code == 423
    # Only an offline operator can record that the ambiguous upstream write has ended.
    store.audit(db, owner, reset.REVIEWED, target)
    with pytest.raises(HTTPException):
        store.repo.portal_scope(target)
    result = reset.issue(
        store,
        owner,
        target,
        2,
        WEB,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"id": str(target)})),
    )
    assert result["temporary_password"] != passwords[0] and result["revision"] == 3


def test_no_connection_allows_fresh_issue_but_never_replays_the_revision(employees):
    db, store, owner, target = employees

    def offline(request):
        raise httpx.ConnectTimeout("offline")

    with pytest.raises(HTTPException) as failure:
        reset.issue(store, owner, target, 1, WEB, transport=httpx.MockTransport(offline))
    assert failure.value.status_code == 502
    assert reset.latest_reset(db, target)["action"] == reset.NOT_SENT
    with pytest.raises(HTTPException):
        reset.issue(store, owner, target, 1, WEB, transport=httpx.MockTransport(cannot_send))
    result = reset.issue(
        store,
        owner,
        target,
        2,
        WEB,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"id": str(target)})),
    )
    assert result["revision"] == 3


def test_expired_password_requires_new_issue_or_new_telegram_proof(employees):
    db, store, owner, target = employees
    reset.issue(
        store,
        owner,
        target,
        1,
        WEB,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"id": str(target)})),
    )
    db.execute(
        "UPDATE chaika.portal_admin_audit SET created_at=now()-interval '25 hours' "
        "WHERE target_id=%s",
        (target,),
    )
    with pytest.raises(HTTPException) as expired:
        store.repo.portal_scope(target)
    assert expired.value.status_code == 403
    with pytest.raises(HTTPException), store.repo.changing_password(target):
        pytest.fail("An old session bypassed expiry")
    issued = reset.latest_reset(db, target)["created_at"]
    with store.repo.changing_password(target, recovery_issued_at=issued + timedelta(hours=25)):
        pass
    assert not store.repo.portal_scope(target).user["password_change_required"]


@pytest.mark.parametrize(
    "change,who",
    [
        ("role='manager'", "owner"),
        ("active=false", "owner"),
        ("password_change_required=true", "owner"),
        ("active=false", "employee"),
        ("is_portal_admin=true", "employee"),
        ("role='owner'", "employee"),
    ],
)
def test_actor_and_target_permissions_rechecked_at_write(employees, change, who):
    db, store, owner, target = employees
    db.execute(
        "UPDATE chaika.web_users SET " + change + " WHERE id=%s",
        (owner if who == "owner" else target,),
    )
    with pytest.raises(HTTPException) as denied:
        reset.issue(store, owner, target, 1, WEB, transport=httpx.MockTransport(cannot_send))
    assert denied.value.status_code == 403
    assert employee(db, target)["revision"] == 1
    assert reset.latest_reset(db, target) is None


def test_employee_login_and_mandatory_change_after_reset(employees):
    db, store, owner, target = employees
    email = f"{target}@example.invalid"
    previous, private = "Old-synthetic-password", "New-synthetic-password"
    current = previous

    def auth(request):
        nonlocal current
        identity = {"id": str(target), "email": email}
        if request.method == "POST" and request.url.path.endswith("/token"):
            if json.loads(request.content) != {"email": email, "password": current}:
                return httpx.Response(400)
            return httpx.Response(200, json={"access_token": "employee", "refresh_token": "r"})
        if request.method == "PUT":
            assert request.url.path in (f"/auth/v1/admin/users/{target}", "/auth/v1/user")
            current = json.loads(request.content)["password"]
        return httpx.Response(200, json=identity)

    credential = reset.issue(store, owner, target, 1, WEB, transport=httpx.MockTransport(auth))
    temporary = credential["temporary_password"]
    app = create_portal(
        Settings(_env_file=None),
        WEB,
        repository=store.repo,
        auth_transport=httpx.MockTransport(auth),
    )
    with TestClient(app, base_url=WEB.origin) as client:

        def login(password):
            return client.post(
                "/api/auth/login", headers=ORIGIN, json={"email": email, "password": password}
            )

        assert login(previous).status_code == 401
        assert login(temporary).json()["password_change_required"]
        assert client.get("/api/me").json()["sections"] == []
        denied = client.get("/api/documents/waybill")
        assert (
            denied.status_code == 403
            and denied.json()["detail"]["code"] == "password_change_required"
        )
        changed = client.post(
            "/api/profile/password",
            headers=ORIGIN,
            json={"current_password": temporary, "new_password": private},
        )
        assert changed.status_code == 200
        assert login(temporary).status_code == 401
        assert not login(private).json()["password_change_required"]
        assert employee(db, target)["sections"] == ["transfers"]
