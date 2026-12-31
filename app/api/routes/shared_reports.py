"""Allowlisted reads for the portal and scheduler on the private collector only."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.api.dependencies import IikoAuthDependency, IikoConnectionsDependency, SettingsDependency
from app.api.routes.sync_jobs import authorize
from app.schemas.iiko_cash_shifts import CashShiftsQuery
from app.services.shared_reports import read_source
from app.services.stock_ledger import StockRead, read_ledger


def require_shared(
    request: Request, settings: SettingsDependency, x_read_source: str | None = Header(None)
):
    if not settings.iiko_shared_read_sessions:
        raise HTTPException(404)
    if (
        request.client is None
        or request.client.host != "127.0.0.1"
        or x_read_source != read_source(settings)
    ):
        raise HTTPException(403)


router = APIRouter(
    prefix="/reads",
    dependencies=[Depends(authorize), Depends(require_shared)],
    include_in_schema=False,
)


class SalesRead(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    reportType: Literal["SALES"]
    buildSummary: Literal[False]
    groupByRowFields: list[str] = Field(max_length=32)
    groupByColFields: list[str] = Field(default_factory=list, max_length=0)
    aggregateFields: list[str] = Field(max_length=32)
    filters: dict[str, dict] = Field(min_length=1, max_length=64)

    def iiko_body(self):
        return self.model_dump(exclude_unset=True)


async def raw_response(download, **kwargs):
    # Preserve the exact decimal strings and digest of the bounded iiko response.
    # Upstream headers (in particular cookies) never leave the collector.
    with TemporaryDirectory(prefix="iiko-read-") as tmp:
        path = Path(tmp) / "report.json"
        result = await download(path, **kwargs)
        return Response(
            path.read_bytes(),
            media_type="application/json",
            headers={"Cache-Control": "no-store", "X-Read-SHA256": result.sha256},
        )


def read_limits(
    x_read_limit: int | None = Header(None, gt=0, le=16 * 1024 * 1024),
    x_read_timeout: float | None = Header(None, gt=0, le=120),
):
    return {"limit": x_read_limit, "read_timeout": x_read_timeout}


Limits = Annotated[dict, Depends(read_limits)]


@router.post("/sales")
async def sales(body: SalesRead, auth: IikoAuthDependency, limits: Limits):
    return await raw_response(auth.download_daily_sales, query=body, **limits)


@router.post("/stock")
async def stock(body: StockRead, auth: IikoAuthDependency, request: Request):
    try:
        async with asyncio.timeout(58):
            if body.product:
                report = await read_ledger(auth, body)
            else:
                report = await request.app.state.inventory_mirror.read(body)
    except (ValueError, ArithmeticError, KeyError, TypeError, TimeoutError, OSError) as exc:
        raise HTTPException(503, "Сверка iiko недоступна.") from exc
    return Response(
        json.dumps(report, default=str, ensure_ascii=False),
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/columns")
async def columns(auth: IikoAuthDependency, limits: Limits):
    return await raw_response(auth.download_olap_sales_columns, **limits)


@router.post("/cash")
async def cash(body: CashShiftsQuery, auth: IikoAuthDependency, limits: Limits):
    if len(body.department_id) != 1 or len(body.group_id) != 1:
        raise HTTPException(422)
    return await raw_response(
        auth.download_cash_shifts,
        open_date_from=body.open_date_from,
        open_date_to=body.open_date_to,
        department_ids=body.department_id,
        group_ids=body.group_id,
        status=body.status,
        revision_from=body.revision_from,
        **limits,
    )


@router.post("/finish")
async def finish(auth: IikoAuthDependency, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await auth.finish_read()


class ReleaseConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outage_id: UUID
    release_verified: bool = Field(strict=True)


@router.get("/status")
async def activity(connections: IikoConnectionsDependency, response: Response):
    response.headers["Cache-Control"] = "no-store"
    items = []
    for name in connections.connection_ids():
        auth = connections.get_connection(name).auth
        items.append({"connection_id": name, "state": auth.status().state, **auth.read_activity()})
    return {"items": items}


@router.get("/recovery")
async def quarantine(connections: IikoConnectionsDependency, response: Response):
    response.headers["Cache-Control"] = "no-store"
    items = []
    for name in connections.connection_ids():
        details = connections.get_connection(name).auth.quarantine_details()
        if details:
            items.append({"connection_id": name, **details})
    return {"items": items}


@router.post("/recovery/{connection_id}")
async def release(
    connection_id: str,
    body: ReleaseConfirmation,
    connections: IikoConnectionsDependency,
    response: Response,
):
    if not body.release_verified:
        raise HTTPException(422)
    response.headers["Cache-Control"] = "no-store"
    return await connections.get_connection(connection_id).auth.confirm_release(str(body.outage_id))
