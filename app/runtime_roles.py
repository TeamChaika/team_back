"""Process roles and bounded readiness checks without starting provider sessions."""

import asyncio
import os
import signal

import httpx
from fastapi import FastAPI


def runtime_role():
    role = os.environ.get("CHAIKA_RUNTIME_ROLE", "combined")
    if role not in {"combined", "api", "worker", "stage"}:
        raise SystemExit("CHAIKA_RUNTIME_ROLE must be combined, api, worker or stage.")
    return role


def stage_app():
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    return app


async def run_worker(app, stop=None):
    """Use the existing startup/shutdown protocol, with no public HTTP listener."""
    installed = []
    loop = asyncio.get_running_loop()
    if stop is None:
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
    try:
        async with app.router.lifespan_context(app):
            await stop.wait()
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


async def collector_ready(settings, *, transport=None):
    from app.services.shared_reports import read_source

    try:
        async with asyncio.timeout(2):
            async with httpx.AsyncClient(
                timeout=1.5, trust_env=False, follow_redirects=False, transport=transport
            ) as client:
                async with client.stream(
                    "GET",
                    "http://127.0.0.1:8010/api/v1/reads/status",
                    headers={
                        "X-Sync-Key": settings.sync_api_key.get_secret_value(),
                        "X-Read-Source": read_source(settings),
                    },
                ) as response:
                    # Session states are not readiness failures. Never log/read the body.
                    return response.status_code == 200
    except (httpx.HTTPError, TimeoutError):
        return False


def database_ready(repository):
    try:
        with repository._pool.connection(timeout=2) as db, db.transaction():
            db.execute("SET LOCAL statement_timeout='2000ms'")
            db.execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False
