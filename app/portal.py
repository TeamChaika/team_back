"""Public website API; integration routes stay on the private collector."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from functools import partial
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.gzip import GZipMiddleware

from app.commercial_invoices.historical import historical_pdf, historical_pdf_allowed
from app.commercial_invoices.runtime import build_service as commercial_service
from app.core.config import Settings
from app.documents.config import DocumentSettings
from app.documents.service import DocumentService
from app.manual_sync import RunRequest
from app.runtime_roles import collector_ready, database_ready, runtime_role, stage_app
from app.schemas.sales_drilldown import DiscountDetailsQuery
from app.services.order_topology import read_topology
from app.services.sales_drilldown import discount_details
from app.services.shared_reports import wait_for_collector
from app.services.sync_jobs import SyncJobError
from app.web.action_center import read_action_center
from app.web.administration import create_admin_router
from app.web.assistant import Context as AssistantContext
from app.web.assistant import DataTools, Message, answer_question
from app.web.assistant_briefing import daily_briefing
from app.web.assistant_integration import can_manage_timeweb, current_settings
from app.web.assistant_stock import stock_client
from app.web.assistant_store import AssistantStore
from app.web.auth import ACCESS_COOKIE, REFRESH_COOKIE, Auth, Login, LoginLimiter, login_candidates
from app.web.commercial_invoices import create_commercial_invoices_router
from app.web.coverage import ZONE
from app.web.deposits import DepositsClient, create_deposits_router
from app.web.documents import DocumentsClient, create_documents_router
from app.web.employees import EmployeeCommand, EmployeeEditor, owner
from app.web.finance_routes import create_finance_router
from app.web.ha_bridge import create_ha_bridge_router
from app.web.indicators import IndicatorQuery, IndicatorService, catalog, collect_reports
from app.web.inventory_routes import inventory_routes
from app.web.inventory_service import Inventories
from app.web.kitchen_heatmap import AccountingDate, KitchenHeatmap, heatmap_enabled, kitchen_heatmap
from app.web.live_sales import LiveSales
from app.web.password_policy import require_personal_password
from app.web.password_recovery import create_recovery_router
from app.web.permissions import (
    FINANCE_SECTIONS,
    IIKO_SECTIONS,
    finance_level,
    require_admin,
    require_section,
    require_warehouse_section,
    section_for_path,
    sections_for,
    warehouse_capabilities,
)
from app.web.plans import read_plans
from app.web.profile import create_profile_router
from app.web.repository import NoRestaurants, Repository, Scope, serial
from app.web.settings import WebSettings
from app.web.shift_last_known import PostgresShiftLastKnown
from app.web.shift_now import ShiftNow, create_shift_now_router
from app.web.telegram_shift import create_telegram_shift_router

logger = logging.getLogger(__name__)


def create_portal(
    settings=None,
    web_settings=None,
    *,
    auth_transport=None,
    repository=None,
    assistant_store=None,
    assistant_settings=None,
    assistant_transport=None,
    employee_editor=None,
    indicator_service=None,
    kitchen_heatmap_fetch=None,
    shift_now_service=None,
    deposits_transport=None,
    documents_transport=None,
    document_service=None,
    document_settings=None,
):
    role = runtime_role()
    if role == "stage":
        return stage_app()
    settings = settings or Settings()
    if role == "api" and not (settings.sync_enabled and settings.iiko_shared_read_sessions):
        raise ValueError("API role requires sync and shared read sessions.")
    web = web_settings or WebSettings()
    repo = repository or Repository(settings)
    shift_now = shift_now_service or ShiftNow(
        settings,
        policy_reader=getattr(repo, "sync_policy", None),
        last_known_store=PostgresShiftLastKnown(settings) if repository is None else None,
    )
    ip_limiter = LoginLimiter(web.max_ip_login_attempts)
    account_limiter = LoginLimiter(web.max_login_attempts)
    chats = assistant_store or AssistantStore(repo)
    employees = employee_editor or EmployeeEditor(settings, repo)
    live_sales = (
        LiveSales(settings, policy_reader=getattr(repo, "sync_policy", None))
        if settings.live_sales_enabled
        else None
    )
    from app.web.indicator_cache import PostgresIndicatorCache

    indicators = indicator_service or IndicatorService(
        settings,
        policy_reader=getattr(repo, "sync_policy", None),
        store=PostgresIndicatorCache(settings) if repository is None else None,
        repository=repo,
        persistent_refresh_enabled=role != "api",
    )
    document_config = document_settings or DocumentSettings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.auth = Auth(web, transport=auth_transport)
        app.state.deposits = DepositsClient(web.deposits_api_url, transport=deposits_transport)
        app.state.documents = document_service or (
            DocumentService(document_config)
            if document_config.native_enabled and web.documents_enabled
            else DocumentsClient(
                web.documents_api_url, web.documents_enabled, transport=documents_transport
            )
        )
        app.state.commercial_invoices = commercial_service(app.state.documents, document_config)
        scheduler = None
        shutdown_requested = asyncio.Event()

        async def start_background():
            nonlocal scheduler
            if (
                settings.sync_enabled
                and settings.iiko_shared_read_sessions
                and not shutdown_requested.is_set()
            ):
                from app.scheduler import start_process

                scheduler = start_process()
                ready = await wait_for_collector()
                if shutdown_requested.is_set():
                    return
                # The indicator worker has its own retry cycle even if startup is slow.
                if hasattr(indicators, "start"):
                    indicators.start()
                if not ready:
                    return
            # Standalone mode can also warm the cache before starting any syncs.
            if live_sales:
                try:
                    await run_in_threadpool(live_sales.get)
                except HTTPException:
                    pass  # LiveSales logs the fixed error code; requests can retry later.
            if settings.sync_enabled and scheduler is None and not shutdown_requested.is_set():
                from app.scheduler import start_process

                scheduler = start_process()

        background = None
        document_worker = None
        auto_receipts = None
        stop_receipts = asyncio.Event()
        try:
            if repository is None:
                await run_in_threadpool(repo.open)
            if (
                role != "api"
                and hasattr(indicators, "start")
                and not (settings.sync_enabled and settings.iiko_shared_read_sessions)
            ):
                indicators.start()
            if role != "api":
                background = asyncio.create_task(start_background())
            if (
                role != "api"
                and document_service is None
                and document_config.native_enabled
                and web.documents_enabled
            ):
                from app.documents.runtime import schedule_auto_receipts

                auto_receipts = asyncio.create_task(
                    schedule_auto_receipts(app.state.documents, stop_receipts)
                )
            if (
                role != "api"
                and web.documents_enabled
                and document_config.native_enabled
                and document_config.worker_enabled
            ):
                from app.documents.runtime import supervise

                document_worker = asyncio.create_task(supervise())
            yield
        finally:
            shutdown_requested.set()
            if auto_receipts is not None:
                stop_receipts.set()
                await auto_receipts
            if document_worker is not None:
                document_worker.cancel()
                await asyncio.gather(document_worker, return_exceptions=True)
            if background is not None:
                background.cancel()
                await asyncio.gather(background, return_exceptions=True)
            if scheduler is not None:
                from app.scheduler import stop_process

                await run_in_threadpool(stop_process, scheduler)
            await app.state.auth.client.aclose()
            await app.state.deposits.client.aclose()
            if hasattr(app.state.documents, "dispatch"):
                await run_in_threadpool(app.state.documents.close)
            else:
                await app.state.documents.client.aclose()
            if hasattr(indicators, "close"):
                await run_in_threadpool(indicators.close)
            await run_in_threadpool(shift_now.close)
            if repository is None:
                await run_in_threadpool(repo.close)
            await run_in_threadpool(app.state.support_capture.close)

    app = FastAPI(
        title="Chaika Team", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    from app.support.routes import mount_primary

    # Capture must be inside security and CORS so sanitized 500s retain their headers.
    mount_primary(app, repo)
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=4)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[web.origin],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH"],
        allow_headers=["Content-Type"],
        expose_headers=["X-Request-ID"],
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        started = perf_counter()
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
            timings = getattr(request.state, "timings", [])
            timings.append(("total", (perf_counter() - started) * 1000))
            response.headers["Server-Timing"] = ", ".join(
                f"{name};dur={duration:.1f}" for name, duration in timings
            )
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Pydantic's default errors may contain submitted passwords/tokens.
        return JSONResponse(
            status_code=422, content={"detail": "Проверьте формат полей и выбранный период."}
        )

    @app.exception_handler(psycopg.Error)
    async def database_error(request, exc):
        logger.warning(
            "portal_database_error type=%s sqlstate=%s", type(exc).__name__, exc.sqlstate or "-"
        )
        return JSONResponse(
            status_code=503,
            content={"detail": "База данных временно недоступна. Повторите запрос позже."},
        )

    @app.exception_handler(SyncJobError)
    async def topology_error(request, exc):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    async def access(
        request: Request,
        department_id: Annotated[list[UUID] | None, Query(max_length=100)] = None,
    ):
        started = perf_counter()
        user_id = await request.app.state.auth.user(request.cookies.get(ACCESS_COOKIE))
        authenticated = perf_counter()

        from app.support.models import Context

        request.state.support_context = Context(
            os.environ.get("SUPPORT_COMPANY_ID", "primary-dashboard"),
            os.environ.get("SUPPORT_COMPANY_NAME", "Чайка"),
            str(user_id),
            "Сотрудник",
        )
        selection = tuple(sorted(set(department_id or []), key=str))
        selected = selection[0] if len(selection) == 1 else selection or None
        scope = await run_in_threadpool(repo.scope, user_id, selected)
        context = request.state.support_context
        request.state.support_context = Context(
            context.company_id,
            context.company_name,
            context.actor_id,
            scope.user.get("display_name", "Сотрудник"),
        )
        require_personal_password(scope.user)
        if os.getenv("RESTCONTROL_RUNTIME_MODE") == "tenant":
            if request.url.path in {"/api/menu-engineering", "/api/plans", "/api/action-center"}:
                raise HTTPException(404, "Раздел недоступен.")
            if request.url.path.startswith("/api/assistant/"):
                require_section(scope.user, "purchase-prices")
        require_section(scope.user, section_for_path(request.url.path))
        require_warehouse_section(scope, section_for_path(request.url.path))
        request.state.timings = [
            ("auth", (authenticated - started) * 1000),
            ("permissions", (perf_counter() - authenticated) * 1000),
        ]
        return scope

    Access = Annotated[Scope, Depends(access)]

    async def report_access(scope: Access, sync_only: bool = False, include_archived: bool = True):
        if sync_only or (not include_archived and not scope.selection_ids):
            return await run_in_threadpool(
                repo.implicit_report_scope,
                scope,
                sync_only=sync_only,
                include_archived=include_archived,
            )
        return scope

    ReportAccess = Annotated[Scope, Depends(report_access)]

    def identity_scope(user_id):
        try:
            return repo.portal_scope(user_id)
        except NoRestaurants as exc:
            # Only login and personal password routes use this. No business grants.
            return Scope({**exc.identity, "identity_only": True}, (), None, (), ())

    async def portal_access(request: Request):
        started = perf_counter()
        user_id = await request.app.state.auth.user(request.cookies.get(ACCESS_COOKIE))
        authenticated = perf_counter()

        from app.support.models import Context

        request.state.support_context = Context(
            os.environ.get("SUPPORT_COMPANY_ID", "primary-dashboard"),
            os.environ.get("SUPPORT_COMPANY_NAME", "Чайка"),
            str(user_id),
            "Сотрудник",
        )
        personal = (request.method, request.url.path) in {
            ("GET", "/api/me"),
            ("POST", "/api/profile/password"),
        }
        scope = await run_in_threadpool(identity_scope if personal else repo.portal_scope, user_id)
        context = request.state.support_context
        request.state.support_context = Context(
            context.company_id,
            context.company_name,
            context.actor_id,
            scope.user.get("display_name", "Сотрудник"),
        )
        if not personal:
            require_personal_password(scope.user)
        request.state.timings = [
            ("auth", (authenticated - started) * 1000),
            ("permissions", (perf_counter() - authenticated) * 1000),
        ]
        return scope

    PortalAccess = Annotated[Scope, Depends(portal_access)]

    async def deposit_access(request: Request):
        scope = await portal_access(request)
        require_section(scope.user, "deposits")
        require_warehouse_section(scope, "deposits")
        return scope

    inventories = Inventories(repo, stock_client(settings), indicators)
    app.include_router(inventory_routes(report_access, inventories))
    app.include_router(create_deposits_router(deposit_access, repo))
    app.include_router(create_finance_router(access, repo, live_sales))
    app.include_router(create_shift_now_router(access, shift_now))
    app.include_router(create_telegram_shift_router(repo, web, shift_now))
    app.include_router(create_documents_router(portal_access))
    app.include_router(create_commercial_invoices_router(portal_access))
    app.include_router(create_admin_router(portal_access, repo, web))
    app.include_router(create_profile_router(portal_access, repo))
    app.include_router(create_recovery_router(repo, web, transport=auth_transport))
    app.include_router(create_ha_bridge_router(repo, live_sales, web))

    def check_period(start, end):
        if start > end or (end - start).days > 30 or end > datetime.now(ZONE).date():
            raise HTTPException(422, "Выберите период от одного до 31 дня.")

    @app.get("/api/health")
    async def health():
        # Liveness only; this does not certify Supabase, data freshness or permissions.
        return {"status": "ok"}

    if role == "api":

        @app.get("/api/ready", include_in_schema=False)
        async def ready(db_only: bool = False):
            try:
                async with asyncio.timeout(5):
                    ok = await run_in_threadpool(database_ready, repo)
                    if ok and not db_only:
                        ok = await collector_ready(settings)
            except TimeoutError:
                ok = False
            return JSONResponse(
                {"status": "ok" if ok else "unavailable"},
                status_code=200 if ok else 503,
                headers={"Cache-Control": "no-store"},
            )

    @app.post("/api/auth/login")
    async def login(payload: Login, request: Request, response: Response):
        auth = request.app.state.auth
        auth.check_origin(request)
        ip_limiter.check(request.client.host if request.client else "unknown")
        candidates = login_candidates(payload.email)
        email = (
            await run_in_threadpool(repo.resolve_login_email, candidates)
            if len(candidates) > 1
            else candidates[0]
        )
        account_limiter.check(email.lower())
        result = await auth.call(
            "POST",
            "token?grant_type=password",
            json={"email": email, "password": payload.password.get_secret_value()},
        )
        user_id = await auth.user(result["access_token"])
        scope = await run_in_threadpool(identity_scope, user_id)
        auth.cookies(response, result)
        return {
            "name": scope.user["display_name"],
            "password_change_required": bool(scope.user.get("password_change_required")),
        }

    @app.post("/api/auth/refresh")
    async def refresh(request: Request, response: Response):
        auth = request.app.state.auth
        auth.check_origin(request)
        token = request.cookies.get(REFRESH_COOKIE)
        if not token or len(token) > 8192:
            raise HTTPException(401, "Войдите в систему.")
        result = await auth.call(
            "POST", "token?grant_type=refresh_token", json={"refresh_token": token}
        )
        user_id = await auth.user(result["access_token"])
        scope = await run_in_threadpool(identity_scope, user_id)
        auth.cookies(response, result)
        return {
            "status": "ok",
            "password_change_required": bool(scope.user.get("password_change_required")),
        }

    @app.post("/api/auth/logout")
    async def logout(request: Request):
        auth = request.app.state.auth
        auth.check_origin(request)
        token = request.cookies.get(ACCESS_COOKIE)
        auth.invalidate_token(token)
        response = JSONResponse({"status": "logged_out"})
        if token:
            try:
                await auth.call(
                    "POST", "logout?scope=local", headers={"Authorization": "Bearer " + token}
                )
            except HTTPException as exc:
                if exc.status_code != 401:
                    response = JSONResponse(
                        {
                            "detail": (
                                "Локальный выход выполнен; отзыв сессии в Supabase не подтверждён."
                            )
                        },
                        status_code=503,
                    )
            finally:
                auth.invalidate_token(token)
        for name in (ACCESS_COOKIE, REFRESH_COOKIE):
            response.delete_cookie(
                name, path="/", secure=web.secure_cookie, httponly=True, samesite="strict"
            )
        return response

    @app.get("/api/me")
    def me(scope: PortalAccess):
        if scope.user.get("password_change_required") or scope.user.get("identity_only"):
            return {
                "user": {
                    "id": str(scope.user["id"]),
                    "display_name": scope.user["display_name"],
                    "role": scope.user["role"],
                    "password_change_required": bool(scope.user.get("password_change_required")),
                },
                "departments": [],
                "sales_dates": [],
                "balance_dates": [],
                "sections": [],
                "modules": [],
                "can_manage": False,
                "documents_enabled": False,
                "profit_loss_access": None,
                "live_sales_enabled": False,
                "kitchen_heatmap_enabled": False,
                "shift_now_enabled": False,
                "today": datetime.now(ZONE).date().isoformat(),
            }
        return {
            **repo.metadata(scope),
            "warehouse_scope": {
                "mode": scope.user.get("warehouse_scope_mode", "all"),
                "warehouse_ids": [str(store) for store in scope.store_ids],
            },
            "warehouse_capabilities": warehouse_capabilities(scope),
            "today": datetime.now(ZONE).date().isoformat(),
            "profit_loss_access": finance_level(scope.user),
            "live_sales_enabled": (
                bool(live_sales) or (scope.warehouse_restricted and bool(scope.store_ids))
            )
            and bool((IIKO_SECTIONS - FINANCE_SECTIONS).intersection(sections_for(scope.user))),
            "kitchen_heatmap_enabled": (
                heatmap_enabled(settings)
                and "sales" in sections_for(scope.user)
                and (not scope.warehouse_restricted or bool(scope.store_ids))
            ),
            "shift_now_enabled": bool(shift_now.venues(scope)),
            "sections": sections_for(scope.user),
            "can_manage": bool(scope.user.get("is_portal_admin")),
            **({"can_manage_timeweb": True} if can_manage_timeweb(scope.user) else {}),
            "low_markup_reports_enabled": bool(scope.user.get("is_portal_admin")),
            "purchase_digest_enabled": bool(scope.user.get("is_portal_admin")),
            "anomaly_alerts_enabled": (
                bool(scope.user.get("is_portal_admin"))
                and not scope.warehouse_restricted
                and os.getenv("RESTCONTROL_RUNTIME_MODE") != "tenant"
            ),
            "warehouse_purchases_enabled": os.getenv("RESTCONTROL_RUNTIME_MODE") != "tenant",
            "documents_enabled": web.documents_enabled,
            "modules": (["iiko"] if IIKO_SECTIONS.intersection(sections_for(scope.user)) else [])
            + (["deposits"] if "deposits" in sections_for(scope.user) else []),
        }

    @app.get("/api/sales/kitchen/heatmap")
    def prepared_portions(
        scope: Access,
        department_id: Annotated[list[UUID], Query(min_length=1, max_length=1)],
        date_from: AccountingDate,
        date_to: AccountingDate,
    ) -> KitchenHeatmap:
        fetch = partial(indicators.licensed_report, kitchen_heatmap_fetch or collect_reports)
        return kitchen_heatmap(settings, scope, department_id[0], date_from, date_to, fetch=fetch)

    @app.get("/api/sales/{kind}")
    def sales(
        kind: str,
        scope: ReportAccess,
        start: date,
        end: date,
        dish_id: Annotated[str | None, Query(max_length=200)] = None,
        dish_name: Annotated[str | None, Query(max_length=500)] = None,
    ):
        check_period(start, end)
        if kind not in {"daily", "dishes", "payments", "discounts", "returns", "waiters", "hours"}:
            raise HTTPException(404, "Отчёт не найден.")
        if (dish_id is not None or dish_name is not None) and (
            kind != "dishes" or (dish_id is not None and dish_name is not None)
        ):
            raise HTTPException(422, "Фильтр блюда доступен только в отчёте по блюдам.")
        if (
            live_sales
            and not scope.warehouse_restricted
            and start <= datetime.now(ZONE).date() <= end
        ):
            bundle, metadata = live_sales.get(scope)
            return {
                **repo.sales(
                    scope,
                    kind,
                    start,
                    end,
                    dish_id=dish_id,
                    dish_name=dish_name,
                    live_bundle=bundle,
                ),
                "live": metadata,
            }
        if dish_id is not None or dish_name is not None:
            if kind != "dishes" or (dish_id is not None and dish_name is not None):
                raise HTTPException(422, "Фильтр блюда доступен только в отчёте по блюдам.")
            return repo.sales(scope, kind, start, end, dish_id=dish_id, dish_name=dish_name)
        return repo.sales(scope, kind, start, end)

    @app.get("/api/indicators/filters")
    def indicator_filters(scope: Access, include_archived: bool = False):
        scope = repo.analytics_scope(scope, include_archived)
        return {"filters": catalog(), **repo.indicator_filters(scope)}

    @app.post("/api/indicators/query")
    def indicator_query(payload: IndicatorQuery, request: Request, scope: Access):
        request.app.state.auth.check_origin(request)
        return serial(indicators.get(scope, payload))

    @app.post("/api/indicators/metric/{metric}")
    def indicator_metric(metric: str, payload: IndicatorQuery, request: Request, scope: Access):
        request.app.state.auth.check_origin(request)
        result = serial(indicators.get(scope, payload, metric))
        return JSONResponse(result, status_code=202 if result["status"] == "loading" else 200)

    @app.post("/api/indicators/options/{field}")
    def indicator_options(field: str, payload: IndicatorQuery, request: Request, scope: Access):
        request.app.state.auth.check_origin(request)
        if scope.warehouse_restricted:
            return serial(indicators.warehouse_options(scope, payload, field))
        scope = repo.analytics_scope(scope, payload.include_archived)
        data = repo.indicator_filters(scope)
        if field not in data["options"]:
            raise HTTPException(422, "Неизвестный фильтр.")
        return {"values": data["options"][field], "sync": data["sync"].get(field)}

    @app.get("/api/overview")
    def overview(
        scope: Access,
        start: date,
        end: date,
        granularity: Literal["day", "week", "month"] = "day",
        include_archived: bool = False,
        view: Literal["full", "trend"] = "full",
        sync_only: bool = False,
        compare: Literal["previous", "yoy"] = "previous",
    ):
        if sync_only:
            scope = repo.implicit_report_scope(
                scope, sync_only=True, include_archived=include_archived
            )
        else:
            scope = repo.analytics_scope(scope, include_archived)
        check_period(start, end)
        if compare == "previous" and start.toordinal() <= (end - start).days + 1:
            raise HTTPException(422, "Для выбранной даты невозможно определить предыдущий период.")
        if compare == "yoy" and start.year <= 2000:
            raise HTTPException(422, "Для выбранной даты невозможно определить прошлый год.")
        extra = {"compare": compare} if compare != "previous" else {}
        bundle, metadata = None, None
        if (
            live_sales
            and not scope.warehouse_restricted
            and start <= datetime.now(ZONE).date() <= end
        ):
            bundle, metadata = live_sales.get(scope)
        result = repo.overview(
            scope, start, end, granularity, live_bundle=bundle,
            trend_only=view == "trend", **extra,
        )
        return {**result, "live": metadata} if metadata is not None and view == "full" else result

    @app.get("/api/menu-engineering")
    def menu_engineering(
        scope: ReportAccess,
        start: date,
        end: date,
    ):
        check_period(start, end)
        return repo.menu_engineering(scope, start, end)

    @app.get("/api/action-center")
    def action_center(request: Request, scope: ReportAccess):
        return read_action_center(repo, scope, getattr(request.app.state, "documents", None))

    @app.get("/api/plans")
    def plans(scope: ReportAccess, month: str | None = None):
        return read_plans(repo, scope, month)

    @app.get("/api/purchase-prices")
    def purchase_prices(
        scope: ReportAccess,
        kind: Literal["unlinked", "linked", "all", "receipts", "warehouse"] = "unlinked",
        exclude_household: bool = True,
        recent_only: bool = True,
        recent_period: Literal["month"] | None = None,
        include_impact: bool = False,
        view: Literal["full", "top_increases"] = "full",
    ):
        if kind == "warehouse" and os.getenv("RESTCONTROL_RUNTIME_MODE") == "tenant":
            raise HTTPException(404, "Сравнение закупок по складам недоступно.")
        return repo.purchase_prices(
            scope,
            kind,
            exclude_household,
            recent_only=recent_only,
            recent_period=recent_period,
            include_impact=include_impact,
            top_increases=view == "top_increases",
        )

    @app.get("/api/purchase-prices/history")
    def purchase_price_history(
        scope: ReportAccess,
        product_id: UUID,
        unit_id: UUID,
        kind: Literal["all", "unlinked", "linked", "receipts", "warehouse"] = "all",
        linked: bool = False,
        store_id: UUID | None = None,
        document_id: UUID | None = None,
    ):
        if kind == "warehouse" and os.getenv("RESTCONTROL_RUNTIME_MODE") == "tenant":
            raise HTTPException(404, "Сравнение закупок по складам недоступно.")
        if kind == "warehouse" and (store_id is None or linked):
            raise HTTPException(422, "Выберите склад получения.")
        if document_id is not None and kind != "warehouse":
            raise HTTPException(422, "Выбор накладной доступен в режиме по складам.")
        report = repo.purchase_prices(
            scope, kind, False, (product_id, store_id, unit_id, linked), recent_only=False,
            **({"document_id": document_id} if document_id else {}),
        )
        if not report["rows"]:
            raise HTTPException(404, "История цены не найдена или недоступна.")
        return report["rows"][0]

    @app.get("/api/purchase-prices/impact")
    def purchase_price_impact(
        scope: Access,
        product_id: UUID,
        unit_id: UUID,
        store_id: UUID | None = None,
        linked: bool = False,
        analysis_department_id: UUID | None = None,
        all_departments: bool = False,
        kind: Literal["all", "unlinked", "linked", "receipts"] = "all",
    ):
        return repo.purchase_impact(
            scope,
            (product_id, store_id, unit_id, linked),
            analysis_department_id,
            all_departments,
            **({"kind": kind} if kind != "all" else {}),
        )

    def assistant_services(request):
        service = getattr(request.app.state, "documents", None)
        return dict(
            live_sales=live_sales, indicators=indicators, shifts=shift_now,
            stock_reader=stock_client(settings),
            inventories=inventories,
            documents=service if web.documents_enabled and hasattr(service, "database") else None,
        )

    @app.get("/api/assistant/briefing")
    async def assistant_briefing(scope: Access, request: Request):
        if os.getenv("RESTCONTROL_RUNTIME_MODE") == "tenant":
            raise HTTPException(404, "Раздел недоступен.")
        data = DataTools(
            repo, scope, AssistantContext(mode="analytics"), **assistant_services(request)
        )
        result = await run_in_threadpool(daily_briefing, data)
        await data.fresh_scope()
        return JSONResponse(result, headers={"Cache-Control": "private, no-store"})

    @app.get("/api/assistant/status")
    def assistant_status(scope: Access):
        config = assistant_settings or current_settings(repo, web)
        return {
            "configured": config.configured,
            "provider": config.provider,
            "model": config.model_name,
            "requests_per_hour": config.requests_per_hour,
        }

    @app.get("/api/assistant/conversations")
    def assistant_conversations(scope: Access):
        return chats.list(scope)

    @app.get("/api/assistant/conversations/{conversation_id}")
    def assistant_history(conversation_id: UUID, scope: Access):
        return chats.history(scope, conversation_id)

    @app.post("/api/assistant/messages")
    async def assistant_message(payload: Message, request: Request, scope: Access):
        request.app.state.auth.check_origin(request)
        return await answer_question(
            repo,
            chats,
            scope,
            payload,
            assistant_settings or await run_in_threadpool(current_settings, repo, web),
            transport=assistant_transport,
            **assistant_services(request),
        )

    @app.post("/api/discount-details")
    async def discount_drilldown(payload: DiscountDetailsQuery, request: Request, scope: Access):
        request.app.state.auth.check_origin(request)
        if scope.warehouse_restricted:
            return serial(
                await run_in_threadpool(repo.warehouse_sales.discount_details, scope, payload)
            )
        return await run_in_threadpool(
            discount_details,
            settings,
            payload,
            scope.ids,
            allowed_store_ids=list(scope.store_ids) if scope.warehouse_restricted else None,
        )

    @app.get("/api/balance-products")
    def balance_products(
        scope: Access,
        q: str = Query(default="", max_length=150),
        store_id: UUID | None = None,
    ):
        return repo.balance_products(scope, q, store_id)

    @app.get("/api/employees/options")
    def employee_options(scope: Access):
        owner(scope)
        return employees.options(scope)

    @app.get("/api/employees/{employee_id}/edit")
    def employee_edit(employee_id: UUID, scope: Access):
        owner(scope)
        return employees.read(scope, employee_id)

    @app.get("/api/employees/pending")
    def employee_pending(scope: Access):
        owner(scope)
        return employees.pending(scope)

    @app.post("/api/employees/changes/{request_id}/refresh")
    def employee_reconcile(request_id: UUID, request: Request, scope: Access):
        request.app.state.auth.check_origin(request)
        owner(scope)
        return employees.reconcile(scope, request_id)

    @app.post("/api/employees")
    def employee_create(payload: EmployeeCommand, request: Request, scope: Access):
        request.app.state.auth.check_origin(request)
        owner(scope)
        return employees.save(scope, payload)

    @app.post("/api/employees/{employee_id}")
    def employee_update(
        employee_id: UUID, payload: EmployeeCommand, request: Request, scope: Access
    ):
        request.app.state.auth.check_origin(request)
        owner(scope)
        return employees.save(scope, payload, employee_id)

    @app.get("/api/resources/{resource}")
    def resources(
        resource: str,
        scope: Access,
        start: date | None = None,
        end: date | None = None,
        q: str = Query(default="", max_length=150),
        offset: int = Query(default=0, ge=0, le=100000),
        status: Literal["NEW", "PROCESSED", "DELETED"] | None = None,
        store_id: UUID | None = None,
        product_id: UUID | None = None,
        sort: Literal["amount", "sum"] = "sum",
        direction: Literal["asc", "desc"] = "desc",
        view: Literal["folders"] | None = None,
        folder: str | None = None,
    ):
        if bool(start) != bool(end):
            raise HTTPException(422, "Укажите обе даты.")
        if start:
            check_period(start, end)
        if view is not None or folder is not None:
            if resource != "charts" or (view and folder is not None):
                raise HTTPException(422, "Фильтр папок доступен только для технологических карт.")
            if folder is not None and folder != "ungrouped":
                try:
                    folder = UUID(folder)
                except ValueError as exc:
                    raise HTTPException(422, "Неверная папка технологических карт.") from exc
            return repo.resources(
                scope, resource, start, end, q, offset, status=status, view=view, folder=folder
            )
        if resource == "balances":
            return repo.balances(scope, q, offset, store_id, product_id, sort, direction)
        if resource == "events":
            if not start:
                raise HTTPException(422, "Для событий нужен период.")
            return repo.events(scope, start, end, q, offset)
        return repo.resources(scope, resource, start, end, q, offset, status=status)

    @app.get("/api/resources/{resource}/{item_id}")
    def detail(resource: str, item_id: UUID, request: Request, scope: Access):
        result = repo.detail(scope, resource, item_id)
        if resource == "outgoing":
            result["header"]["can_invoice_pdf"] = historical_pdf_allowed(
                repo, request.app.state.commercial_invoices, scope, item_id
            )
        return result

    @app.get("/api/commercial-invoices/existing-outgoing/{item_id}/pdf")
    async def existing_invoice_pdf(item_id: UUID, request: Request, scope: PortalAccess):
        require_section(scope.user, "outgoing")
        analytical = await run_in_threadpool(repo.scope, scope.user["id"], None)
        result = await run_in_threadpool(
            historical_pdf, repo, request.app.state.commercial_invoices, analytical, item_id
        )
        return Response(
            result,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="invoice-{item_id}.pdf"',
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/api/topology")
    def topology(
        scope: Access,
        source_id: str,
        day: date,
        order_number: int = Query(ge=1),
        order_id: UUID | None = None,
    ):
        if source_id not in scope.rms_ids:
            raise HTTPException(403, "Нет доступа к этому ресторану.")
        return read_topology(settings, source_id, day, order_number, order_id=order_id)

    @app.post("/api/status/sync/{job}/run", status_code=202)
    def run_sync(job: str, body: RunRequest, request: Request, scope: Access):
        require_admin(scope.user)
        request.app.state.auth.check_origin(request)
        return repo.manual_sync(scope, job, body.request_id)

    @app.get("/api/status")
    def status(scope: Access, view: Literal["full", "schedule"] = "full"):
        return repo.status(scope, schedule_only=view == "schedule")

    @app.get("/{path:path}", include_in_schema=False)
    def frontend(path: str):
        if path == "api" or path.startswith("api/"):
            raise HTTPException(404, "Маршрут не найден.")
        root = web.frontend_dir.resolve()
        candidate = (root / path).resolve()
        if not candidate.is_relative_to(root):
            raise HTTPException(404)
        target = candidate if candidate.is_file() else root / "index.html"
        if not target.is_file():
            if path == "":
                # A standalone API image has no React build. Platform probes still need HTTP.
                return JSONResponse({"service": "Chaika Team API", "health": "/api/health"})
            raise HTTPException(503, "Интерфейс ещё собирается.")
        return FileResponse(
            target, headers={"Cache-Control": "no-store"} if target.suffix == ".html" else None
        )

    return app


app = create_portal()
