"""Synthetic Mini App credentials, current grants, aggregate privacy and private launch."""

import hashlib
import hmac
import json
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_portal import USER, provider
from test_shift_now import A, B, Repository, wait_for_workers

from app.core.config import Settings
from app.documents import telegram_mini_auth as auth
from app.documents.config import DocumentSettings
from app.documents.service import DocumentService
from app.documents.telegram import handle_update
from app.documents.telegram_shift import MINI_APP_URL, PRIMARY_ORIGIN
from app.portal import create_portal
from app.web.auth import ACCESS_COOKIE
from app.web.settings import WebSettings
from app.web.shift_now import ShiftNow, closed_accounting_day
from app.web.sync_policy import SyncPolicy
from app.web.telegram_shift import WindowLimiter, overview

TOKEN = "123456789:synthetic-test-bot-token"
TG = 12345678
NOW = 1800000000
IDENTITY = {"tg": TG, "user": 7, "portal": str(USER), "revision": 3}
ENDPOINT = "/api/shift-now/telegram"
SALES_PROFILE = UUID(int=8)
APP_ONLY = {
    "telegram_id": TG,
    "linked_profile_id": str(USER),
    "sales_profile_id": str(SALES_PROFILE),
}


def signed(*, token=TOKEN, auth_date=NOW, user=None, **extra):
    fields = {
        "auth_date": str(auth_date),
        "query_id": "synthetic-query",
        "user": user
        if isinstance(user, str)
        else json.dumps(user or {"id": TG, "first_name": "Тест"}),
        **extra,
    }
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    check = "\n".join(key + "=" + value for key, value in sorted(fields.items()))
    fields["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def rejects(call, status=401):
    with pytest.raises(HTTPException) as error:
        call()
    assert error.value.status_code == status


def test_init_data_includes_signature_and_unknown_signed_fields():
    raw = signed(signature="synthetic-ed25519", future_field="signed-value")
    assert auth.validate_init_data(raw, TOKEN, now=NOW) == (TG, NOW)
    rejects(lambda: auth.validate_init_data(raw.replace("signed-value", "altered"), TOKEN, now=NOW))
    rejects(lambda: auth.validate_init_data(raw, "different-token", now=NOW))
    rejects(
        lambda: auth.validate_init_data(raw.replace("synthetic-ed25519", "altered"), TOKEN, now=NOW)
    )


@pytest.mark.parametrize(
    "raw",
    [
        signed() + "&auth_date=1800000000",
        signed() + "&%75ser=%7B%7D",
        signed() + "&hash=" + "a" * 64,
        signed().replace("query_id=synthetic-query", "query_id=%GG"),
        signed() + "&extra=%FF",
        signed() + "&extra=%0A",
        signed() + "&extra",
        "x" * 16385,
        signed(auth_date=NOW - 301),
        signed(auth_date=NOW + 31),
        signed(auth_date="+1800000000"),
        signed(user='{"id":1,"id":12345678}'),
        signed(user='{"id":NaN}'),
        signed(user={"id": True}),
        signed(user={"id": 0}),
        signed(user={"id": -1}),
        signed(user={"id": 2**52}),
        signed(user={"id": TG, "is_bot": True}),
        signed(user={"id": str(TG)}),
    ],
)
def test_rejects_ambiguous_stale_or_malformed_init_data(raw):
    rejects(lambda: auth.validate_init_data(raw, TOKEN, now=NOW))


def test_init_data_time_boundaries_and_session_purpose_expiry():
    assert auth.validate_init_data(signed(auth_date=NOW - 300), TOKEN, now=NOW)[1] == NOW - 300
    assert auth.validate_init_data(signed(auth_date=NOW + 30), TOKEN, now=NOW)[1] == NOW + 30
    session = auth.issue_session(IDENTITY, NOW, TOKEN)
    claims = auth.validate_session(session, TOKEN, now=NOW + 7199)
    assert claims["expires"] == NOW + 7200 and claims["purpose"] == auth.PURPOSE
    rejects(lambda: auth.validate_session(session, TOKEN, now=NOW + 7200))
    rejects(lambda: auth.validate_session(session, TOKEN, now=NOW - 31))
    rejects(lambda: auth.validate_session(session, "other-bot-token", now=NOW))
    rejects(
        lambda: auth.validate_session(
            session[:-1] + ("0" if session[-1] != "0" else "1"), TOKEN, now=NOW
        )
    )
    encoded = session.split(".")[0]
    web_key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    wrong_purpose = encoded + "." + hmac.new(web_key, encoded.encode(), hashlib.sha256).hexdigest()
    rejects(lambda: auth.validate_session(wrong_purpose, TOKEN, now=NOW))
    rejects(
        lambda: auth.validate_session(
            session.split(".")[0] + "=." + session.split(".")[1], TOKEN, now=NOW
        )
    )


@pytest.mark.parametrize(
    "change", [{"tg": True}, {"revision": 0}, {"user": -1}, {"portal": "not-uuid"}]
)
def test_session_claim_ranges_are_validated_even_with_correct_signature(change):
    session = auth.issue_session({**IDENTITY, **change}, NOW, TOKEN)
    rejects(lambda: auth.validate_session(session, TOKEN, now=NOW))


class Database:
    def __init__(self):
        self.calls = 0
        self.rows = [
            {
                "tg": TG,
                "user_id": 7,
                "is_active": True,
                "supabase_id": USER,
                "revision": 3,
                "portal_active": True,
            }
        ]

    @contextmanager
    def connection(self, *, readonly=False):
        assert readonly is True
        self.calls += 1
        yield self

    def execute(self, statement, params):
        assert statement.startswith("SELECT ") and "LIMIT 2" in statement
        assert "LEFT JOIN portal_documents_userlink" in statement and "portal_access" in statement
        assert "FOR UPDATE" not in statement
        rows = [row for row in self.rows if row["tg"] == params[0]][:2]
        return SimpleNamespace(fetchall=lambda: deepcopy(rows))

    def close(self):
        pass


def native(database=None):
    return DocumentService(
        DocumentSettings(
            _env_file=None,
            native_enabled=True,
            bot_token=TOKEN,
            dashboard_url=PRIMARY_ORIGIN,
        ),
        database=database or Database(),
    )


@pytest.mark.parametrize(
    "mutation", ["missing", "inactive", "orphan", "portal_inactive", "ambiguous"]
)
def test_binding_requires_one_active_existing_identity(mutation):
    service = native()
    row = service.database.rows[0]
    if mutation == "missing":
        service.database.rows.clear()
    elif mutation == "inactive":
        row["is_active"] = False
    elif mutation == "orphan":
        row["supabase_id"] = None
    elif mutation == "portal_inactive":
        row["portal_active"] = False
    else:
        service.database.rows.append({**row, "user_id": 8, "is_active": False})
    rejects(lambda: auth.binding(service, TG), 403)


def order(identity="synthetic-order", *, total=10, discount=1):
    return {
        "id": identity,
        "total": total,
        "discount": discount,
        "waiter": "PRIVATE_NAME",
        "items": [{"name": "PRIVATE_ITEM"}],
        "number": 777,
        "status": "New",
    }


def payload(now):
    day = closed_accounting_day(now).isoformat()
    return {
        "venues": [{"source": "Italiaof2", "id": str(A), "name": "Тест"}],
        "intervalMs": 15000,
        "sources": {"Italiaof2": {"state": "ok", "detail": "PRIVATE_ERROR"}},
        "snapshots": [
            {
                "source": "Italiaof2",
                "asOf": now.isoformat(),
                "complete": True,
                "orders": [order()],
                "discountTotal": 7,
            }
        ],
        "closedDay": {
            "day": day,
            "sources": {"Italiaof2": {"state": "ok"}},
            "snapshots": [
                {
                    "source": "Italiaof2",
                    "day": day,
                    "asOf": now.isoformat(),
                    "complete": True,
                    "orders": [order("SYNTHETIC-ORDER"), order("other")],
                    "discountTotal": 8,
                }
            ],
        },
    }


def test_projection_deduplicates_case_insensitive_id_closed_wins_tie_and_is_aggregate_only():
    now = datetime(2026, 1, 2, 9, tzinfo=UTC)
    raw = payload(now)
    result = overview(raw, now=now)
    venue = result["venues"][0]
    assert venue["open"]["count"] == 0 and venue["open"]["discount"] == 0
    assert venue["closed"]["count"] == 2 and venue["closed"]["total"] == 20
    assert venue["closed"]["discount"] == 8
    assert set(result) == {"day", "intervalMs", "venues"}
    assert set(venue) == {"source", "name", "open", "closed"}
    assert set(venue["open"]) == {
        "count",
        "total",
        "discount",
        "complete",
        "asOf",
        "state",
        "expired",
    }
    serialized = json.dumps(result)
    assert all(
        value not in serialized
        for value in ("PRIVATE", "synthetic-order", "SYNTHETIC-ORDER", str(A), "777")
    )
    raw["snapshots"][0]["asOf"] = (now + timedelta(seconds=1)).isoformat()
    result = overview(raw, now=now)["venues"][0]
    assert result["open"]["count"] == 1 and result["open"]["discount"] == 7
    assert result["closed"]["count"] == 1 and result["closed"]["discount"] == 1
    raw["closedDay"]["snapshots"][0]["orders"][1]["discount"] = None
    assert overview(raw, now=now)["venues"][0]["closed"]["discount"] is None


@pytest.mark.parametrize(
    "mode,mutation",
    [
        (m, issue)
        for m in ("open", "closed")
        for issue in ("expired", "old", "future", "partial", "bad_time", "duplicate")
    ],
)
def test_projection_never_counts_expired_partial_or_ambiguous_data(mode, mutation):
    now = datetime(2026, 1, 2, 9, tzinfo=UTC)
    raw = payload(now)
    group = raw if mode == "open" else raw["closedDay"]
    snapshot = group["snapshots"][0]
    if mutation == "expired":
        group["sources"]["Italiaof2"]["expired"] = True
    elif mutation == "old":
        snapshot["asOf"] = (now - timedelta(hours=1)).isoformat()
    elif mutation == "future":
        snapshot["asOf"] = (now + timedelta(seconds=31)).isoformat()
    elif mutation == "partial":
        snapshot["complete"] = False
    elif mutation == "bad_time":
        snapshot["asOf"] = "PRIVATE_INVALID"
    else:
        snapshot["orders"] *= 2
    result = overview(raw, now=now)["venues"][0][mode]
    assert result["count"] is result["total"] is result["discount"] is None
    assert result["complete"] is False


def test_projection_rollover_unknown_money_empty_and_bounded_last_good():
    before = datetime(2026, 1, 3, 4, 59, 59, tzinfo=UTC)
    raw = payload(before)
    raw["snapshots"][0]["orders"] = [order("new", total=None)]
    raw["sources"]["Italiaof2"]["state"] = "error"
    result = overview(raw, now=before)["venues"][0]["open"]
    assert result["count"] == 1 and result["total"] is None and result["state"] == "error"
    result = overview(raw, now=before + timedelta(seconds=1))
    assert result["day"] == "2026-01-03"
    assert result["venues"][0]["closed"]["count"] is None
    raw["snapshots"][0]["orders"] = []
    raw["snapshots"][0]["discountTotal"] = None
    assert overview(raw, now=before)["venues"][0]["open"]["total"] == 0


def test_closed_cash_shift_carries_the_previous_aggregate_without_promoting_it():
    now = datetime(2026, 1, 2, 19, tzinfo=UTC)
    raw = payload(now)
    previous = {"asOf": (now - timedelta(hours=2)).isoformat(), "count": 2, "total": 50}
    raw["sources"]["Italiaof2"].update(state="cash_shift_closed", lastKnown=previous)
    venue = overview(raw, now=now)["venues"][0]
    assert venue["open"]["state"] == "cash_shift_closed"
    assert venue["open"]["lastKnown"] == previous
    assert venue["open"]["count"] is venue["open"]["total"] is None
    assert not venue["open"]["complete"]
    assert venue["closed"]["complete"] and "lastKnown" not in venue["closed"]


@pytest.mark.parametrize("value", [None, True, "10", float("nan"), float("inf"), 10**1000])
def test_projection_unknown_or_nonfinite_money_never_becomes_a_total(value):
    now = datetime(2026, 1, 2, 9, tzinfo=UTC)
    raw = payload(now)
    raw["snapshots"][0]["orders"] = [order("new", total=value, discount=value)]
    raw["snapshots"][0]["discountTotal"] = value
    mode = overview(raw, now=now)["venues"][0]["open"]
    assert mode["count"] == 1 and mode["total"] is None and mode["discount"] is None


def test_rate_limit_is_bounded_and_expires():
    tick = [100]
    limiter = WindowLimiter(2, capacity=2, clock=lambda: tick[0])
    limiter.check("actor")
    limiter.check("actor")
    rejects(lambda: limiter.check("actor"), 429)
    limiter.check("second")
    rejects(lambda: limiter.check("third"), 429)
    assert len(limiter.entries) == 2
    tick[0] += 301
    limiter.check("third")
    assert len(limiter.entries) == 1


class PortalRepository(Repository):
    def scope(self, user_id, selected=None):
        if not self.active:
            raise HTTPException(403, "Disabled")
        return super().scope(user_id, selected)


@pytest.fixture
def setup(request):
    settings = Settings(
        _env_file=None,
        iiko_base_url="https://iiko.example.invalid/resto/api",
        iiko_login="synthetic",
        iiko_password="synthetic",
        shift_now_italiaof2_url="https://till-a.example.invalid/api",
        shift_now_italiaof2_department_id=A,
        shift_now_pos5_url="https://till-b.example.invalid/api",
        shift_now_pos5_department_id=B,
    )
    repo, documents, calls = PortalRepository(), native(), []

    def read_open(source):
        calls.append(source)
        snap = payload(datetime.now(UTC))["snapshots"][0]
        return {**snap, "source": source}

    def read_closed(day, sources):
        calls.append(tuple(sources))
        return [
            {
                "source": source,
                "day": day.isoformat(),
                "asOf": datetime.now(UTC).isoformat(),
                "complete": True,
                "orders": [],
                "discountTotal": 0,
            }
            for source in sources
        ]

    shifts = ShiftNow(
        settings, policy_reader=repo.sync_policy, read_open=read_open, read_closed=read_closed
    )
    web = WebSettings(
        _env_file=None,
        anon_key="synthetic",
        origin=PRIMARY_ORIGIN,
        secure_cookie=True,
        documents_enabled=True,
        shift_now_telegram_access=getattr(request, "param", None),
    )
    app = create_portal(
        settings,
        web,
        repository=repo,
        document_service=documents,
        document_settings=documents.settings,
        shift_now_service=shifts,
        auth_transport=httpx.MockTransport(provider),
    )
    with TestClient(app, base_url="https://api.example.invalid") as client:
        client.headers["Origin"] = PRIMARY_ORIGIN
        yield SimpleNamespace(
            client=client, repo=repo, documents=documents, shifts=shifts, calls=calls, web=web
        )


def bootstrap(client):
    return client.post(ENDPOINT + "/session", json={"initData": signed(auth_date=int(time.time()))})


def test_api_no_dashboard_login_and_current_scope_is_rechecked_every_poll(setup):
    s = setup
    s.repo.grants = (A,)
    result = bootstrap(s.client)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    assert "set-cookie" not in result.headers
    assert set(result.json()) == {"session", "shift"}
    session = result.json()["session"]
    wait_for_workers(s.shifts)
    response = s.client.post(ENDPOINT + "/snapshot", json={"session": session})
    assert response.status_code == 200
    assert [venue["source"] for venue in response.json()["venues"]] == ["Italiaof2"]
    assert all("POS5" not in str(call) for call in s.calls)
    assert s.client.get("/api/me").status_code == 401
    assert s.client.get("/api/shift-now").status_code == 401
    s.repo.grants = (B,)
    response = s.client.post(ENDPOINT + "/snapshot", json={"session": session})
    assert [venue["source"] for venue in response.json()["venues"]] == ["POS5"]
    s.repo.policy = SyncPolicy(archived_departments=frozenset({str(B)}))
    assert s.client.post(ENDPOINT + "/snapshot", json={"session": session}).status_code == 403


def distinct_profiles(repo):
    standard_scope = repo.scope

    def scope(user_id, selected=None):
        result = standard_scope(USER, selected)
        if user_id == SALES_PROFILE:
            return replace(result, user={**result.user, "id": SALES_PROFILE})
        assert user_id == USER
        return replace(result, user={**result.user, "sections": ("transfers",)}, departments=())

    repo.scope = scope


@pytest.mark.parametrize("setup", [APP_ONLY], indirect=True)
def test_app_only_grant_inherits_current_venue_access_without_granting_dashboard_sales(setup):
    s = setup
    distinct_profiles(s.repo)
    s.repo.grants = (A,)
    result = bootstrap(s.client)
    assert result.status_code == 200 and "set-cookie" not in result.headers
    session = result.json()["session"]
    claims = auth.validate_session(session, TOKEN)
    assert claims["portal"] == str(USER) and claims["scope"] == str(SALES_PROFILE)
    assert [venue["source"] for venue in result.json()["shift"]["venues"]] == ["Italiaof2"]
    wait_for_workers(s.shifts)
    assert (
        s.client.get("/api/shift-now", headers={"Authorization": f"Bearer {session}"}).status_code
        == 401
    )
    s.client.cookies.set(ACCESS_COOKIE, "verified")
    assert s.client.get("/api/shift-now").status_code == 403

    s.repo.grants = (B,)
    response = s.client.post(ENDPOINT + "/snapshot", json={"session": session})
    assert [venue["source"] for venue in response.json()["venues"]] == ["POS5"]
    s.repo.sections = ("overview",)
    assert s.client.post(ENDPOINT + "/snapshot", json={"session": session}).status_code == 403
    s.repo.sections = ("sales",)
    s.web.shift_now_telegram_access = None
    assert s.client.post(ENDPOINT + "/snapshot", json={"session": session}).status_code == 401


@pytest.mark.parametrize("setup", [APP_ONLY], indirect=True)
def test_app_only_grant_requires_the_expected_existing_telegram_binding(setup):
    s = setup
    s.documents.database.rows[0]["supabase_id"] = SALES_PROFILE
    distinct_profiles(s.repo)
    assert bootstrap(s.client).status_code == 403
    assert not s.calls


@pytest.mark.parametrize(
    "change",
    ["revision", "unlink", "disabled", "password", "sales", "warehouse", "ambiguous", "portal"],
)
def test_existing_session_is_rejected_after_current_identity_or_permission_revocation(
    setup, change
):
    s = setup
    session = bootstrap(s.client).json()["session"]
    wait_for_workers(s.shifts)
    previous = list(s.calls)
    if change == "revision":
        s.documents.database.rows[0]["revision"] += 1
    elif change == "unlink":
        s.documents.database.rows[0]["tg"] += 1
    elif change == "disabled":
        s.repo.active = False
    elif change == "password":
        s.repo.password_change_required = True
    elif change == "sales":
        s.repo.sections = ("overview",)
    elif change == "warehouse":
        s.repo.restricted = True
    elif change == "ambiguous":
        s.documents.database.rows *= 2
    else:
        s.documents.database.rows[0]["supabase_id"] = UUID(int=2)
    response = s.client.post(ENDPOINT + "/snapshot", json={"session": session})
    assert response.status_code in (401, 403)
    assert s.calls == previous


def test_api_wrong_origin_tenant_disabled_bot_invalid_credential_and_body_limits(
    setup, monkeypatch, caplog
):
    s = setup
    raw = signed(auth_date=int(time.time()))
    assert (
        s.client.post(
            ENDPOINT + "/session",
            json={"initData": raw},
            headers={"Origin": "https://other.invalid"},
        ).status_code
        == 403
    )
    assert (
        s.client.post(ENDPOINT + "/session", json={"initData": raw + "&user=bad"}).status_code
        == 401
    )
    assert (
        s.client.post(
            ENDPOINT + "/session",
            content='{"initData":"x","initData":"y"}',
            headers={"Content-Type": "application/json"},
        ).status_code
        == 422
    )
    assert s.client.post(ENDPOINT + "/session", json={"initData": "x" * 21000}).status_code == 413
    assert s.client.post(ENDPOINT + "/session", content="x").status_code == 415
    monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
    assert bootstrap(s.client).status_code == 404
    monkeypatch.delenv("RESTCONTROL_RUNTIME_MODE")
    s.documents.settings.native_enabled = False
    assert bootstrap(s.client).status_code == 404
    assert not s.calls and s.documents.database.calls == 0
    assert raw not in caplog.text and TOKEN not in caplog.text


def test_bootstrap_limits_failures_before_binding_or_polling(setup):
    s = setup
    responses = [
        s.client.post(ENDPOINT + "/session", json={"initData": "invalid"}) for _ in range(31)
    ]
    assert responses[-1].status_code == 429
    assert not s.calls and s.documents.database.calls == 0
    assert bootstrap(s.client).status_code == 200


def test_chunked_body_and_content_length_are_bounded_before_identity_lookup(setup):
    s = setup
    response = s.client.post(
        ENDPOINT + "/session",
        content=iter([b"x" * 10000] * 3),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    response = s.client.post(
        ENDPOINT + "/session",
        content=b"{}",
        headers={"Content-Type": "application/json", "Content-Length": "9" * 5000},
    )
    assert response.status_code == 413
    assert s.documents.database.calls == 0 and not s.calls


def test_reissued_session_keeps_original_expiry_and_bootstrap_checks_current_scope(setup):
    s = setup
    original = int(time.time()) - 200
    raw = signed(auth_date=original)
    response = s.client.post(ENDPOINT + "/session", json={"initData": raw})
    claims = auth.validate_session(response.json()["session"], TOKEN)
    assert claims["expires"] == original + auth.SESSION_TTL
    wait_for_workers(s.shifts)
    s.repo.sections = ("overview",)
    before = list(s.calls)
    assert s.client.post(ENDPOINT + "/session", json={"initData": raw}).status_code == 403
    assert s.calls == before


def test_rotation_of_bot_token_revokes_mini_session(setup):
    from pydantic import SecretStr

    s = setup
    session = bootstrap(s.client).json()["session"]
    wait_for_workers(s.shifts)
    s.documents.settings.bot_token = SecretStr("different-test-token")
    assert s.client.post(ENDPOINT + "/snapshot", json={"session": session}).status_code == 401


def message(command="/shift"):
    return {
        "message": {
            "text": command,
            "chat": {"type": "private", "id": TG},
            "from": {"id": TG, "is_bot": False},
        }
    }


@pytest.mark.parametrize("command", ["/shift", "/start shift", "/shift@iikoStats_bot"])
def test_private_bot_launches_exact_web_app_url_and_no_global_menu(command):
    service, calls = native(), []
    bot = SimpleNamespace(call=lambda method, **payload: calls.append((method, payload)))
    handle_update(service, bot, message(command))
    assert len(calls) == 1 and calls[0][0] == "sendMessage"
    assert calls[0][1]["chat_id"] == TG
    button = calls[0][1]["reply_markup"]["inline_keyboard"][0][0]
    assert button == {"text": "Смена сейчас", "web_app": {"url": MINI_APP_URL}}
    assert service.database.calls == 0


@pytest.mark.parametrize(
    "kind",
    ["group", "other_user", "bot", "missing", "boolean", "other_bot", "extra", "tenant", "config"],
)
def test_bot_launch_is_private_and_sender_bound(kind, monkeypatch):
    service, calls, update = native(), [], message()
    bot = SimpleNamespace(call=lambda *args, **kwargs: calls.append(args))
    if kind == "group":
        update["message"]["chat"]["type"] = "group"
    elif kind == "other_user":
        update["message"]["from"]["id"] += 1
    elif kind == "bot":
        update["message"]["from"]["is_bot"] = True
    elif kind == "missing":
        update["message"].pop("from")
    elif kind == "boolean":
        update["message"]["from"]["id"] = True
    elif kind == "other_bot":
        update["message"]["text"] = "/shift@other_bot"
    elif kind == "extra":
        update["message"]["text"] = "/start shift extra"
    elif kind == "config":
        service.settings.bot_username = "other_bot"
    else:
        monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
    handle_update(service, bot, update)
    assert calls == []


def test_plain_start_keeps_existing_behavior():
    calls = []
    handle_update(
        native(), SimpleNamespace(call=lambda method, **data: calls.append(data)), message("/start")
    )
    assert "Telegram ID" in calls[0]["text"] and "web_app" not in str(calls)
