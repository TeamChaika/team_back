from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.web.inventory_export import workbook
from app.web.inventory_model import overview
from app.web.inventory_service import pick, subset
from app.web.repository import Scope, serial

Side = Literal["Кухня", "Бар"]
PROTECTED = {"Cache-Control": "private, no-store"}


def inventory_routes(access, service):
    router = APIRouter(prefix="/api/inventories")
    Access = Annotated[Scope, Depends(access)]

    @router.get("")
    async def inventory(scope: Access, start: date, end: date, store_id: UUID | None = None):
        data = await service.report(scope, start, end, store_id)
        return await run_in_threadpool(lambda: JSONResponse(overview(data), headers=PROTECTED))

    @router.get("/expense")
    async def expense(scope: Access, start: date, end: date, store_id: UUID | None = None):
        data = await service.report(scope, start, end, store_id)
        return JSONResponse(await service.expenses(scope, start, end, data), headers=PROTECTED)

    @router.get("/product")
    async def product(
        scope: Access,
        start: date,
        end: date,
        venue: UUID,
        side: Side,
        product_id: UUID,
        unit: str,
        store_id: UUID | None = None,
        check_movement: bool = False,
    ):
        data = await service.report(scope, start, end, store_id)
        g, item = pick(data, venue, side, product_id, unit)
        if check_movement:
            info = await service.movement(scope, start, end, g, item)
            return JSONResponse(serial(info), headers=PROTECTED)
        return JSONResponse(item["lines"], headers=PROTECTED)

    @router.get("/export")
    async def export(
        scope: Access,
        start: date,
        end: date,
        venue: UUID | None = None,
        side: Side | None = None,
        store_id: UUID | None = None,
    ):
        source = await service.report(scope, start, end, store_id)
        data = subset(source, venue, side)
        if not data["groups"]:
            raise HTTPException(404, "Нет проведённых корректировок для выгрузки.")
        costs = await service.expenses(scope, start, end, source)
        content = await run_in_threadpool(workbook, data, costs)
        await service.confirm(scope)
        return Response(
            content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                **PROTECTED,
                "Content-Disposition": f'attachment; filename="inventory-{start}-{end}.xlsx"',
            },
        )

    return router
