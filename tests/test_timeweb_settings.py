"""Owner-only primary Dashboard integration, with PostgreSQL and a simulated agent."""

import os
from contextlib import contextmanager
from dataclasses import replace
from uuid import UUID

import httpx
import psycopg
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.core.config import Settings
from app.portal import create_portal
from app.web.settings import WebSettings
from tests.test_portal import USER, login, provider
from tests.test_purchase_assistant import (
    MemoryStore,
    Reports,
    payload,
    text_response,
    tool_response,
)

URL = "/api/management/integrations/timeweb"
ORIGIN = "http://127.0.0.1:8013"
HEADERS = {"Origin": ORIGIN}
AGENT, NEXT = str(UUID(int=101)), str(UUID(int=102))
KEY, NEW_KEY = "fixture-token-one", "fixture-token-two"
OWNER = {
    "role": "owner",
    "all_departments": True,
    "is_portal_admin": True,
    "warehouse_scope_mode": "all",
    "password_change_required": False,
}


@pytest.fixture
def portal(monkeypatch):
    url = os.getenv("CHAIKA_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Isolated PostgreSQL required")
    assert "127.0.0.1:15438/" in url
    monkeypatch.delenv("RESTCONTROL_RUNTIME_MODE", raising=False)
    monkeypatch.setenv("CHAIKA_AI_PROVIDER", "openai")
    monkeypatch.setenv("CHAIKA_AI_API_KEY", "fixture-other-provider")
    monkeypatch.setenv("CHAIKA_AI_REQUESTS_PER_HOUR", "17")
    monkeypatch.delenv("CHAIKA_AI_TIMEWEB_AGENT_ID", raising=False)
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as db, db.transaction():
        db.execute("INSERT INTO auth.users (id) VALUES (%s)", (USER,))
        db.execute(
            "INSERT INTO chaika.web_users "
            "(id,display_name,role,is_portal_admin,all_departments,password_change_required) "
            "VALUES (%s,'Owner','owner',true,true,false)",
            (USER,),
        )
        db.execute("SET LOCAL ROLE chaika_backend")

        class Pool:
            def open(self):
                pass

            @contextmanager
            def connection(self):
                yield db

        class Repo(Reports):
            _pool = Pool()
            connection = _pool.connection
            profile = OWNER.copy()

            def scope(self, *args):
                scope = super().scope(*args)
                return replace(scope, user={**scope.user, **self.profile})

        repo = Repo()
        calls = []
        master = Fernet.generate_key().decode()

        def agent(request):
            assert request.url.host == "agent.timeweb.cloud"
            calls.append((request.url.path, request.headers["authorization"]))
            return tool_response() if len(calls) % 2 else text_response()

        def client(encryption_key=master):
            monkeypatch.setenv("CHAIKA_WEB_ASSISTANT_ENCRYPTION_KEY", encryption_key)
            app = create_portal(
                Settings(_env_file=None),
                WebSettings(_env_file=None, anon_key="test"),
                repository=repo,
                auth_transport=httpx.MockTransport(provider),
                assistant_store=MemoryStore(),
                assistant_transport=httpx.MockTransport(agent),
            )
            return TestClient(app, base_url=ORIGIN)

        yield client, repo, db, calls
        raise psycopg.Rollback()


def save(client, revision=0, agent=AGENT, key=KEY, headers=HEADERS):
    data = {"agent_id": agent, "revision": revision}
    if key is not None:
        data["api_key"] = key
    result = client.post(URL, json=data, headers=headers)
    assert all(value not in result.text for value in (KEY, NEW_KEY, "fixture-other-provider"))
    return result


def test_rotate_immediately_without_restarting_and_across_workers(portal, caplog):
    client, _, db, calls = portal
    with client() as owner, client() as second:
        assert owner.get(URL).status_code == 401
        login(owner)
        login(second)
        assert owner.get("/api/me").json()["can_manage_timeweb"] is True
        first = owner.get(URL)
        assert first.headers["cache-control"] == "no-store"
        assert first.json()["revision"] == 0
        assert first.json()["key_configured"] is False
        assert "fixture-other-provider" not in first.text
        assert save(owner, key=None).status_code == 422
        assert save(owner, headers={"Origin": "https://invalid.example"}).status_code == 403
        assert save(owner).status_code == 200
        assert not calls
        for revision, agent, key in [(1, AGENT, KEY), (2, NEXT, KEY), (3, NEXT, NEW_KEY)]:
            if revision != 1:
                assert save(owner, revision - 1, agent, None if revision == 2 else key).is_success
            state = second.get(URL)
            assert state.json()["revision"] == revision
            assert state.json()["agent_id"] == agent and state.json()["key_configured"]
            assert key not in state.text
            status = second.get("/api/assistant/status")
            assert status.json()["provider"] == "timeweb" and status.json()["configured"]
            assert status.json()["requests_per_hour"] == 17
            assert key not in status.text and agent not in status.text
            answer = second.post("/api/assistant/messages", headers=HEADERS, json=payload())
            assert answer.status_code == 200 and key not in answer.text
            assert calls[-2:] == [
                (f"/api/v1/cloud-ai/agents/{agent}/v1/chat/completions", f"Bearer {key}")
            ] * 2
        assert len(calls) == 6
        assert save(second, 1, AGENT).status_code == 409
        assert owner.get(URL).json()["agent_id"] == NEXT
        row = db.execute("SELECT * FROM chaika.assistant_integration").fetchone()
        audit = db.execute(
            "SELECT * FROM chaika.portal_admin_audit WHERE actor_id=%s", (USER,)
        ).fetchall()
        assert len(audit) == 3
        assert row["updated_by"] == USER
        for secret in KEY, NEW_KEY:
            assert secret not in repr((row, audit)) and secret not in caplog.text
        assert NEXT not in repr(row)


def test_existing_timeweb_key_is_preserved_when_only_id_changes(portal, monkeypatch):
    client, _, _, calls = portal
    monkeypatch.setenv("CHAIKA_AI_PROVIDER", "timeweb")
    monkeypatch.setenv("CHAIKA_AI_API_KEY", KEY)
    monkeypatch.setenv("CHAIKA_AI_TIMEWEB_AGENT_ID", AGENT)
    with client() as owner:
        login(owner)
        state = owner.get(URL)
        assert state.json()["agent_id"] == AGENT and KEY not in state.text
        assert save(owner, agent=NEXT, key=None).is_success
        assert owner.post("/api/assistant/messages", headers=HEADERS, json=payload()).is_success
        assert NEXT in calls[0][0] and calls[0][1] == f"Bearer {KEY}"


def test_only_network_owner_can_read_or_write_and_tenant_uses_own_settings(portal, monkeypatch):
    client, repo, db, _ = portal
    with client() as owner:
        login(owner)
        for override in [
            {"role": "manager"},
            {"is_portal_admin": False},
            {"all_departments": False},
            {"warehouse_scope_mode": "selected"},
        ]:
            repo.profile = OWNER | override
            assert owner.get("/api/me").json().get("can_manage_timeweb") is not True
            assert owner.get(URL).status_code == save(owner).status_code == 403
        repo.profile = OWNER.copy()
        db.execute("UPDATE chaika.web_users SET role='manager' WHERE id=%s", (USER,))
        assert save(owner).status_code == 403
        db.execute("UPDATE chaika.web_users SET role='owner' WHERE id=%s", (USER,))
        assert save(owner).is_success
        monkeypatch.setenv("RESTCONTROL_RUNTIME_MODE", "tenant")
        assert owner.get(URL).status_code == save(owner).status_code == 403
        assert owner.get("/api/assistant/status").json()["provider"] == "openai"


def test_invalid_input_and_loss_of_encryption_key_do_not_leak_or_switch_providers(portal):
    client, _, db, calls = portal
    with client("") as unconfigured:
        login(unconfigured)
        assert unconfigured.get("/api/assistant/status").json()["provider"] == "openai"
        assert save(unconfigured).status_code == 503
    with client() as owner:
        login(owner)
        for agent, key in [
            ("12", KEY), ("https://invalid.example", KEY), (AGENT, KEY + "\nextra"),
            (AGENT, " "), (AGENT, "Bearer " + KEY), (AGENT, "●" * 10),
        ]:
            assert save(owner, agent=agent, key=key).status_code == 422
        assert owner.get(URL).json()["revision"] == 0
        assert save(owner).is_success
    for master in ("", Fernet.generate_key().decode()):
        with client(master) as broken:
            login(broken)
            assert broken.get("/api/assistant/status").status_code == 503
            assert broken.post(
                "/api/assistant/messages", headers=HEADERS, json=payload()
            ).status_code == 503
            assert not calls
    assert db.execute("SELECT revision FROM chaika.assistant_integration").fetchone() == {
        "revision": 1
    }


def test_ciphertext_is_private_and_corruption_does_not_restore_env_credentials(portal):
    client, _, db, calls = portal
    with client() as owner:
        login(owner)
        assert save(owner).is_success
        for role in ("anon", "authenticated"):
            assert not db.execute(
                "SELECT has_table_privilege(%s, 'chaika.assistant_integration', "
                "'SELECT, INSERT, UPDATE, DELETE') AS allowed",
                (role,),
            ).fetchone()["allowed"]
        db.execute(
            "UPDATE chaika.assistant_integration SET encrypted_config = %s",
            (b"damaged-ciphertext",),
        )
        assert owner.get(URL).status_code == 503
        assert owner.post(
            "/api/assistant/messages", headers=HEADERS, json=payload()
        ).status_code == 503
        assert not calls
