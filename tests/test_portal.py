"""Website security contracts, without real accounts or upstream iiko requests."""

from contextlib import contextmanager
from datetime import datetime
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.portal import create_portal
from app.web.auth import ACCESS_COOKIE
from app.web.coverage import ZONE
from app.web.permissions import FINANCE_SECTIONS, SECTIONS
from app.web.repository import Scope, has_store_scope
from app.web.settings import WebSettings

USER = UUID(int=1)
DEPARTMENT = UUID(int=2)
OTHER = UUID(int=3)


class FakeRepository:
    from app.web.repository import Repository
    from app.web.sync_policy import SyncPolicy

    analytics_scope = Repository.analytics_scope

    def sync_policy(self):
        return self.SyncPolicy()

    active = True
    password_change_required = False

    def complete_password_change(self, user_id):
        assert user_id == USER
        self.password_change_required = False

    @contextmanager
    def changing_password(self, user_id, **kwargs):
        yield
        self.complete_password_change(user_id)

    def portal_scope(self, user_id):
        return self.scope(user_id)

    def scope(self, user_id, selected=None):
        if not self.active or user_id != USER or selected not in (None, DEPARTMENT):
            raise HTTPException(403, "Нет доступа")
        return Scope(
            {
                "id": USER,
                "display_name": "Менеджер",
                "role": "manager",
                "password_change_required": self.password_change_required,
            },
            ({"id": DEPARTMENT, "code": "1"},),
            selected,
            (UUID(int=4),),
            ("rms-test",),
        )

    def metadata(self, scope):
        return {"role": scope.user["role"]}

    def resources(self, scope, resource, start, end, q, offset, status=None):
        return {"departments": [str(x) for x in scope.ids]}

    def detail(self, scope, resource, item_id):
        if item_id == OTHER:
            raise HTTPException(404, "Недоступно")
        return {"id": str(item_id)}

    def sales(self, scope, kind, start, end):
        return {}

    def overview(self, scope, start, end, granularity, *, live_bundle=None, trend_only=False):
        return {
            "ids": [str(i) for i in scope.ids],
            "granularity": granularity,
            "trend_only": trend_only,
        }

    def purchase_prices(
        self,
        scope,
        kind,
        exclude_household=True,
        selection=None,
        *,
        recent_only=True,
        recent_period=None,
        include_impact=False,
        top_increases=False,
        document_id=None,
    ):
        if selection:
            assert recent_only is False
            if kind == "warehouse" and document_id is not None:
                return {"rows": [{"store_id": str(selection[1]), "document_id": str(document_id)}]}
            return {"rows": []}
        return {
            "ids": [str(i) for i in scope.ids],
            "kind": kind,
            "exclude_household": exclude_household,
            "recent_only": recent_only,
            "recent_period": recent_period,
            "include_impact": include_impact,
            "top_increases": top_increases,
        }

    def purchase_impact(self, scope, selection, analysis_department_id=None, all_departments=False):
        return {
            "ids": [str(i) for i in scope.ids],
            "selection": [str(i) for i in selection],
            "analysis_department_id": str(analysis_department_id)
            if analysis_department_id
            else None,
            "all_departments": all_departments,
        }


def provider(request):
    if request.url.path.endswith("/token"):
        return httpx.Response(
            200,
            json={
                "access_token": "verified",
                "refresh_token": "refresh",
                "expires_in": 3600,
                "user": {"user_metadata": {"role": "owner"}},
            },
        )
    if request.url.path.endswith("/user"):
        if request.headers.get("authorization") != "Bearer verified":
            return httpx.Response(401, json={})
        return httpx.Response(200, json={"id": str(USER), "user_metadata": {"role": "owner"}})
    return httpx.Response(204)


@pytest.fixture
def client():
    repo = FakeRepository()
    app = create_portal(
        Settings(),
        WebSettings(_env_file=None, anon_key="test"),
        auth_transport=httpx.MockTransport(provider),
        repository=repo,
    )
    with TestClient(app, base_url="http://127.0.0.1:8013") as client:
        client.repo = repo
        yield client


def login(client):
    return client.post(
        "/api/auth/login",
        headers={"Origin": "http://127.0.0.1:8013"},
        json={"email": "test@example.invalid", "password": "private-password"},
    )


def test_no_anonymous_or_forged_access(client):
    assert client.get("/api/me").status_code == 401
    client.cookies.set(ACCESS_COOKIE, "forged")
    assert client.get("/api/me").status_code == 401


def test_health_and_api_root_work_without_a_frontend_build(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["Cache-Control"] == "no-store"
    assert client.get("/").json() == {
        "service": "Chaika Team API",
        "health": "/api/health",
    }
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/not-an-endpoint").status_code == 404


def test_latest_purchase_prices_require_scope_but_no_period(client):
    url = "/api/purchase-prices"
    assert client.get(url).status_code == 401
    login(client)
    assert client.get(url).json() == {
        "ids": [str(DEPARTMENT)],
        "kind": "unlinked",
        "exclude_household": True,
        "recent_only": True,
        "recent_period": None,
        "include_impact": False,
        "top_increases": False,
    }
    assert client.get(url + "?exclude_household=false").json()["exclude_household"] is False
    assert client.get(url + "?exclude_household=invalid").status_code == 422
    assert client.get(url + "?recent_only=false").json()["recent_only"] is False
    assert client.get(url + "?recent_only=invalid").status_code == 422
    assert client.get(url + "?recent_period=month").json()["recent_period"] == "month"
    assert client.get(url + "?recent_period=invalid").status_code == 422
    assert client.get(url + "?department_id=" + str(OTHER)).status_code == 403
    assert client.get(url + "?kind=arbitrary").status_code == 422
    assert client.get(url + "?include_impact=true").json()["include_impact"] is True
    assert client.get(url + "?include_impact=invalid").status_code == 422
    assert client.get(url + "?view=top_increases").json()["top_increases"] is True
    assert client.get(url + "?view=invalid").status_code == 422
    assert client.get(f"{url}?view=top_increases&department_id={OTHER}").status_code == 403
    # A previous global date selection cannot narrow the latest product list.
    assert client.get(url + "?start=2026-08-01&end=2026-09-10").json() == client.get(url).json()


def test_purchase_impact_requires_auth_and_preserves_selected_price_scope(client):
    url = f"/api/purchase-prices/impact?product_id={USER}&store_id={UUID(int=4)}&unit_id={USER}"
    assert client.get(url).status_code == 401
    login(client)
    r = client.get(url + "&linked=true&month=2026-08-01")
    assert r.status_code == 200
    assert r.json() == {
        "ids": [str(DEPARTMENT)],
        "selection": [str(USER), str(UUID(int=4)), str(USER), "True"],
        "analysis_department_id": None,
        "all_departments": False,
    }
    assert client.get(url + "&department_id=" + str(OTHER)).status_code == 403
    assert client.get(url + "&linked=true&month=2026-01-01").json() == r.json()
    assert client.get(url + "&all_departments=true").json()["all_departments"] is True
    assert client.get(url + "&analysis_department_id=" + str(DEPARTMENT)).json()[
        "analysis_department_id"
    ] == str(DEPARTMENT)
    assert client.get(url + "&analysis_department_id=invalid").status_code == 422
    network_url = f"/api/purchase-prices/impact?product_id={USER}&unit_id={USER}"
    assert client.get(network_url).json()["selection"] == [str(USER), "None", str(USER), "False"]
    assert client.get(url.replace(str(USER), "bad-id")).status_code == 422
    client.repo.active = False
    assert client.get(url).status_code == 403


def test_warehouse_prices_and_invoice_history_validate_warehouse_and_scope(client):
    login(client)
    url = "/api/purchase-prices"
    response = client.get(url + "?kind=warehouse&view=top_increases")
    assert response.json()["kind"] == "warehouse" and response.json()["top_increases"]
    history = f"{url}/history?product_id={USER}&unit_id={USER}&document_id={USER}"
    assert client.get(history + "&kind=warehouse").status_code == 422
    history += f"&store_id={DEPARTMENT}"
    assert client.get(history + "&kind=receipts").status_code == 422
    assert client.get(history + "&kind=warehouse&linked=true").status_code == 422
    assert client.get(history + f"&kind=warehouse&department_id={OTHER}").status_code == 403
    assert client.get(history + "&kind=warehouse").json() == {
        "document_id": str(USER), "store_id": str(DEPARTMENT)
    }


def test_price_history_validates_scope_and_does_not_leak_unknown_products(client):
    url = f"/api/purchase-prices/history?product_id={USER}&store_id={DEPARTMENT}&unit_id={USER}"
    assert client.get(url).status_code == 401
    login(client)
    assert client.get(url).status_code == 404
    network_url = f"/api/purchase-prices/history?product_id={USER}&unit_id={USER}"
    assert client.get(network_url).status_code == 404
    assert client.get(url + "&department_id=" + str(OTHER)).status_code == 403
    assert client.get("/api/purchase-prices/history?product_id=invalid").status_code == 422


def test_login_uses_database_role_and_safe_cookies(client):
    response = login(client)
    assert response.status_code == 200
    cookies = response.headers.get_list("set-cookie")
    assert len(cookies) == 2
    assert all("HttpOnly" in c and "SameSite=strict" in c for c in cookies)
    assert client.get("/api/me").json() == {
        "role": "manager",
        "modules": ["iiko", "deposits"],
        "sections": [section for section in SECTIONS if section not in FINANCE_SECTIONS],
        "can_manage": False,
        "low_markup_reports_enabled": False,
        "purchase_digest_enabled": False,
        "anomaly_alerts_enabled": False,
        "warehouse_purchases_enabled": True,
        "profit_loss_access": None,
        "documents_enabled": False,
        "live_sales_enabled": False,
        "kitchen_heatmap_enabled": False,
        "shift_now_enabled": False,
        "today": datetime.now(ZONE).date().isoformat(),
        "warehouse_scope": {"mode": "all", "warehouse_ids": [str(UUID(int=4))]},
        "warehouse_capabilities": {
            "supported_sections": [s for s in SECTIONS if s not in FINANCE_SECTIONS],
            "unsupported_sections": [],
        },
    }
    assert "access_token" not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    timing = client.get("/api/me").headers["Server-Timing"]
    assert all(f"{stage};dur=" in timing for stage in ("auth", "permissions", "total"))


def test_login_recovers_from_temporary_session_check_failure_without_replaying_password():
    calls = {"token": 0, "user": 0}

    def temporary_provider(request):
        key = request.url.path.rsplit("/", 1)[-1]
        if key in calls:
            calls[key] += 1
        if key == "user" and calls[key] == 1:
            return httpx.Response(503)
        return provider(request)

    app = create_portal(
        Settings(),
        WebSettings(_env_file=None, anon_key="test"),
        auth_transport=httpx.MockTransport(temporary_provider),
        repository=FakeRepository(),
    )
    with TestClient(app, base_url="http://127.0.0.1:8013") as client:
        assert login(client).status_code == 200
        assert calls == {"token": 1, "user": 2}
        assert client.get("/api/me").status_code == 200


def test_cross_origin_login_and_refresh_rejected(client):
    for path in ("/api/auth/login", "/api/auth/refresh", "/api/auth/logout"):
        response = client.post(
            path,
            headers={"Origin": "https://evil.invalid"},
            json={"email": "a@b.c", "password": "secret"},
        )
        assert response.status_code == 403


@pytest.fixture
def split_domain_client():
    app = create_portal(
        Settings(),
        WebSettings(
            _env_file=None,
            anon_key="test",
            origin="https://dashboard.chaika.team",
            secure_cookie=True,
        ),
        auth_transport=httpx.MockTransport(provider),
        repository=FakeRepository(),
    )
    with TestClient(app, base_url="https://xx.chaika.team") as client:
        yield client


@pytest.mark.parametrize("method", ["GET", "POST", "PATCH"])
def test_dashboard_preflight_allows_credentialed_api_calls(split_domain_client, method):
    response = split_domain_client.options(
        "/api/profit-loss/expenses/test" if method == "PATCH" else "/api/auth/login",
        headers={
            "Origin": "https://dashboard.chaika.team",
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://dashboard.chaika.team"
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "Origin" in response.headers["vary"]


def test_dashboard_login_refresh_and_logout_across_domains(split_domain_client):
    client = split_domain_client
    headers = {"Origin": "https://dashboard.chaika.team"}
    unauthenticated = client.get("/api/me", headers=headers)
    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["access-control-allow-origin"] == headers["Origin"]
    login_response = client.post(
        "/api/auth/login",
        headers=headers,
        json={"email": "test@example.invalid", "password": "private-password"},
    )
    assert login_response.status_code == 200
    for cookie in login_response.headers.get_list("set-cookie"):
        assert all(flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=strict"))
        assert "Domain=" not in cookie
    assert client.get("/api/me", headers=headers).json() == {
        "role": "manager",
        "modules": ["iiko", "deposits"],
        "sections": [section for section in SECTIONS if section not in FINANCE_SECTIONS],
        "can_manage": False,
        "low_markup_reports_enabled": False,
        "purchase_digest_enabled": False,
        "anomaly_alerts_enabled": False,
        "warehouse_purchases_enabled": True,
        "profit_loss_access": None,
        "documents_enabled": False,
        "live_sales_enabled": False,
        "kitchen_heatmap_enabled": False,
        "shift_now_enabled": False,
        "today": datetime.now(ZONE).date().isoformat(),
        "warehouse_scope": {"mode": "all", "warehouse_ids": [str(UUID(int=4))]},
        "warehouse_capabilities": {
            "supported_sections": [s for s in SECTIONS if s not in FINANCE_SECTIONS],
            "unsupported_sections": [],
        },
    }
    assert client.post("/api/auth/refresh", headers=headers).status_code == 200
    logout_response = client.post("/api/auth/logout", headers=headers)
    assert logout_response.status_code == 200
    logout_cookies = logout_response.headers.get_list("set-cookie")
    assert len(logout_cookies) == 2
    assert all(
        all(flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=strict", "Max-Age=0"))
        for cookie in logout_cookies
    )
    assert client.get("/api/me", headers=headers).status_code == 401


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.invalid",
        "https://another.chaika.team",
        "https://dashboard.chaika.team.evil.invalid",
        "http://dashboard.chaika.team",
    ],
)
def test_split_domain_auth_rejects_unapproved_origins(split_domain_client, origin):
    client = split_domain_client
    headers = {"Origin": origin}
    preflight = client.options(
        "/api/auth/login",
        headers={**headers, "Access-Control-Request-Method": "POST"},
    )
    assert preflight.status_code == 400
    assert "access-control-allow-origin" not in preflight.headers
    for path in ("/api/auth/login", "/api/auth/refresh", "/api/auth/logout"):
        response = client.post(
            path,
            headers=headers,
            json={"email": "test@example.invalid", "password": "private-password"},
        )
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers


def test_split_domain_preflight_rejects_unsupported_method(split_domain_client):
    response = split_domain_client.options(
        "/api/me",
        headers={
            "Origin": "https://dashboard.chaika.team",
            "Access-Control-Request-Method": "DELETE",
        },
    )
    assert response.status_code == 400


def test_disabled_user_and_department_tampering(client):
    login(client)
    assert client.get(f"/api/resources/invoices?department_id={OTHER}").status_code == 403
    response = client.get(f"/api/resources/invoices?department_id={DEPARTMENT}")
    assert response.json()["departments"] == [str(DEPARTMENT)]
    assert client.get(f"/api/resources/invoices/{OTHER}").status_code == 404
    assert (
        client.get("/api/topology?source_id=another-rms&day=2026-09-10&order_number=1").status_code
        == 403
    )
    client.repo.active = False
    assert client.get("/api/me").status_code == 403


def test_period_and_password_validation_are_sanitized(client):
    login(client)
    assert client.get("/api/sales/daily?start=2026-08-01&end=2026-09-10").status_code == 422
    password = "should-not-appear-in-response"
    response = client.post("/api/auth/login", json={"email": "", "password": password})
    assert response.status_code == 422
    assert password not in response.text


def test_overview_is_scoped_and_validates_period_and_granularity(client):
    query = "/api/overview?start=2026-09-01&end=2026-09-10"
    assert client.get(query).status_code == 401
    login(client)
    assert client.get(query + f"&department_id={OTHER}").status_code == 403
    assert client.get(query + "&granularity=week").json() == {
        "ids": [str(DEPARTMENT)],
        "granularity": "week",
        "trend_only": False,
    }
    assert client.get(query + "&view=trend&granularity=month").json() == {
        "ids": [str(DEPARTMENT)],
        "granularity": "month",
        "trend_only": True,
    }
    assert client.get(query + f"&view=trend&department_id={OTHER}").status_code == 403
    assert client.get(query + "&view=invalid").status_code == 422
    assert client.get(query + "&granularity=year").status_code == 422
    for start, end in [
        ("2026-09-10", "2026-09-01"),
        ("2026-08-01", "2026-09-10"),
        ("0001-01-01", "0001-01-01"),
    ]:
        assert client.get(f"/api/overview?start={start}&end={end}").status_code == 422


def test_logout_removes_local_session(client):
    login(client)
    response = client.post("/api/auth/logout", headers={"Origin": "http://127.0.0.1:8013"})
    assert response.status_code == 200
    assert client.get("/api/me").status_code == 401


def test_session_refresh_survives_access_expiry_and_renews_persistent_cookie(client):
    response = login(client)
    refresh_cookie = next(
        c for c in response.headers.get_list("set-cookie") if "chaika_refresh=" in c
    )
    assert "Max-Age=2592000" in refresh_cookie
    client.cookies.delete(ACCESS_COOKIE)
    assert client.get("/api/me").status_code == 401
    response = client.post("/api/auth/refresh", headers={"Origin": "http://127.0.0.1:8013"})
    assert response.status_code == 200
    assert any("Max-Age=2592000" in c for c in response.headers.get_list("set-cookie"))
    assert client.get("/api/me").status_code == 200


def test_disabled_user_cannot_renew_persistent_session(client):
    login(client)
    client.repo.active = False
    response = client.post("/api/auth/refresh", headers={"Origin": "http://127.0.0.1:8013"})
    assert response.status_code == 403
    assert not response.headers.get_list("set-cookie")
    assert client.get("/api/me").status_code == 403


def test_scope_ancestry_and_cycles():
    assert has_store_scope(3, {3: 2, 2: 1}, {1})
    assert not has_store_scope(3, {3: 2, 2: 3}, {1})
    assert not has_store_scope(3, {}, {1})
    scope = Scope({"role": "owner"}, (), None, (), ())
    assert scope.unrestricted
    assert not Scope({"role": "owner"}, (), DEPARTMENT, (), ()).unrestricted


def test_login_rate_limit(client):
    for _ in range(10):
        assert login(client).status_code == 200
    assert login(client).status_code == 429


def test_login_rate_limit_isolates_accounts_sharing_nat_ip(client):
    headers = {"Origin": "http://127.0.0.1:8013"}
    for _ in range(10):
        assert (
            client.post(
                "/api/auth/login",
                headers=headers,
                json={"email": "first@example.invalid", "password": "private-password"},
            ).status_code
            == 200
        )
    assert (
        client.post(
            "/api/auth/login",
            headers=headers,
            json={"email": "first@example.invalid", "password": "private-password"},
        ).status_code
        == 429
    )
    assert (
        client.post(
            "/api/auth/login",
            headers=headers,
            json={"email": "second@example.invalid", "password": "private-password"},
        ).status_code
        == 200
    )


def test_https_origin_requires_secure_cookie():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        WebSettings(
            _env_file=None,
            anon_key="test",
            origin="https://dashboard.chaika.team",
            secure_cookie=False,
        )


def test_repository_topology_cache_stores_and_invalidates():
    from app.web.repository import Repository

    repo = Repository(Settings(_env_file=None, web_topology_cache_seconds=60))
    assert repo._cached_topology() is None
    nodes = [{"id": DEPARTMENT, "parent_id": None, "name": "A", "code": "1", "type": "DEPARTMENT"}]
    repo._store_topology(nodes, [], [])
    cached = repo._cached_topology()
    assert cached is not None and cached[0] == nodes
    repo.invalidate_topology_cache()
    assert repo._cached_topology() is None


def test_discount_details_require_origin_and_pass_only_visible_departments(client, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.portal.discount_details",
        lambda settings, payload, ids, **kwargs: calls.append(ids) or {"rows": []},
    )
    payload = {"report_id": str(OTHER), "ordinal": 0}
    assert client.post("/api/discount-details", json=payload).status_code == 401
    login(client)
    assert client.post("/api/discount-details", json=payload).status_code == 403
    assert calls == []
    headers = {"Origin": "http://127.0.0.1:8013"}
    assert client.post("/api/discount-details", json=payload, headers=headers).status_code == 200
    assert calls == [[DEPARTMENT]]
    assert (
        client.post(
            f"/api/discount-details?department_id={OTHER}", json=payload, headers=headers
        ).status_code
        == 403
    )


def test_topology_preserves_exact_order_uuid(client, monkeypatch):
    calls = []

    def reader(settings, source, day, number, *, order_id=None):
        calls.append((source, number, order_id))
        return {"root_order_id": str(order_id)}

    monkeypatch.setattr("app.portal.read_topology", reader)
    login(client)
    result = client.get(
        f"/api/topology?source_id=rms-test&day=2026-09-10&order_number=42&order_id={OTHER}"
    )
    assert result.status_code == 200 and calls == [("rms-test", 42, OTHER)]


def test_stock_suggestions_and_selection_use_authenticated_scope(client):
    assert client.get("/api/balance-products?q=milk").status_code == 401
    login(client)
    client.repo.balance_products = lambda scope, q, store_id: {
        "stores": [str(x) for x in scope.store_ids],
        "q": q,
        "store": str(store_id),
    }
    response = client.get(
        "/api/balance-products", params={"q": "milk", "store_id": str(UUID(int=4))}
    )
    assert response.status_code == 200 and response.json()["stores"] == [str(UUID(int=4))]
    assert client.get("/api/balance-products?store_id=invalid").status_code == 422
    client.repo.balances = lambda scope, q, offset, store_id, product_id, sort, direction: {
        "store": str(store_id),
        "product": str(product_id),
        "sort": sort,
        "direction": direction,
    }
    response = client.get(
        "/api/resources/balances",
        params={
            "store_id": str(UUID(int=4)),
            "product_id": str(UUID(int=5)),
            "sort": "amount",
            "direction": "asc",
        },
    )
    assert response.json() == {
        "store": str(UUID(int=4)),
        "product": str(UUID(int=5)),
        "sort": "amount",
        "direction": "asc",
    }
    assert client.get("/api/resources/balances?sort=invalid").status_code == 422
    assert client.get("/api/resources/balances?direction=invalid").status_code == 422


def test_unhandled_error_retains_exact_cors_security_and_request_id():
    class BrokenRepository(FakeRepository):
        def overview(self, *args, **kwargs):
            raise ValueError("secret internal failure")

    origin = "https://dashboard.chaika.team"
    app = create_portal(
        Settings(),
        WebSettings(_env_file=None, anon_key="test", origin=origin, secure_cookie=True),
        auth_transport=httpx.MockTransport(provider),
        repository=BrokenRepository(),
    )
    with TestClient(app, base_url="https://xx.chaika.team") as client:
        response = client.post(
            "/api/auth/login",
            headers={"Origin": origin},
            json={"email": "test@example.invalid", "password": "private-password"},
        )
        assert response.status_code == 200
        allowed = client.get(
            "/api/overview?start=2026-09-01&end=2026-09-10", headers={"Origin": origin}
        )
        assert allowed.status_code == 500
        assert allowed.headers["Cache-Control"] == "no-store"
        assert allowed.headers["X-Content-Type-Options"] == "nosniff"
        assert allowed.headers["Access-Control-Allow-Origin"] == origin
        assert "X-Request-ID" in allowed.headers["Access-Control-Expose-Headers"]
        UUID(allowed.headers["X-Request-ID"])
        assert "secret" not in allowed.text
        denied = client.get(
            "/api/overview?start=2026-09-01&end=2026-09-10",
            headers={"Origin": "https://attacker.example.invalid"},
        )
        assert denied.status_code == 500
        assert "Access-Control-Allow-Origin" not in denied.headers
