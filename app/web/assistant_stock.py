"""Owner-only warehouse ledger. The model selects dimensions, never account IDs or totals."""

import logging
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.integrations.iiko.errors import IikoError
from app.services.shared_reports import _options
from app.services.stock_ledger import StockRead, inventory_line
from app.web.assistant_procurement import _locations, year_to_date
from app.web.assistant_product_search import product_choice
from app.web.assistant_warehouse import _scope
from app.web.inventory_assistant import inventory_reply

log = logging.getLogger(__name__)
STOCK_RULES = """
Вызови stock_flow один раз. Для конкретного товара укажи только название сырья в query
или только артикул, view=balance. Даже если спрашивают об инвентаризациях, недостачах,
вложении в полуфабрикаты или движениях этого товара. Не добавляй к названию сырья слова
из вопроса. В store укажи название склада дословно без кавычек, в venue только явно
названное заведение. Остальные фильтры оставь пустыми строками. Для рейтинга разных
товаров по каждому заведению оставь query пустым и используй view=shortages или surpluses,
limit от 1 до 20. Начало и конец периода включительно, до 366 дней.
Для отчёта об инвентаризациях доступны также view=regular (частые недостачи),
months (по месяцам), pairs (пересортица), expense (доля от расхода), recipes (проверка
товара и техкарт). Для отдела side=Бар или Кухня, тогда store пустой, например для
бара Чайки venue=Чайка и side=Бар. При наличии контекста inventory используй его даты
и отдел по умолчанию. Не подставляй склады и заведения из памяти.
"""


class StockArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(default="", max_length=150)
    start: date
    end: date
    venue: str = Field(default="", max_length=150)
    store: str = Field(default="", max_length=150)
    view: Literal[
        "balance", "shortages", "surpluses", "regular", "months", "pairs", "expense", "recipes"
    ] = "balance"
    side: Literal["", "Кухня", "Бар"] = ""
    limit: int = Field(default=10, ge=1, le=20)


def stock_question(question):
    text = question.casefold().replace("ё", "е")
    return bool(
        re.search(
            r"инвентаризац|недостач|излиш[ке]|пересорт|товарн\w* расход|"
            r"товарн\w* баланс|баланс\w* товар|"
            r"(?<!пере)движени[еяй] (?:товар|сырья|по |на |за )|"
            r"(?<!пере)движени\w*.*(?:склад|остат|год)|"
            r"(?:остат[ок]|расход\w* сырья).*"
            r"(?:начал|конец|конц[ае]|год|период|движен|полуфабрик|заготов)|"
            r"(?:израсход|ушло|расход|списал).*(?:полуфабрик|заготов|техкарт)|"
            r"(?:сверь|сверк|сверить).*(?:баланс|склад|остатк)",
            text,
        )
    )


def stock_window(question, today):
    matched = year_to_date(question, today)
    if matched:
        return matched
    text = question.casefold()
    years = re.findall(r"\b(20\d{2})\b", text)
    if (
        len(years) == 1
        and re.search(r"\b(?:за|в)\s+20\d{2}\b|\b20\d{2}\s*г", text)
        and not re.search(
            r"\b\d{1,2}[./-]\d{1,2}|\d{4}-\d\d-\d\d|\b(?:январ|феврал|март|апрел|мая|май|июн"
            r"|июл|август|сентябр|октябр|ноябр|декабр|квартал|месяц|полугод)",
            text,
        )
    ):
        year = int(years[0])
        return date(year, 1, 1), min(date(year, 12, 31), today)
    return None


def stock_client(settings, transport=None):
    if not settings.sync_enabled or not settings.iiko_shared_read_sessions:
        return None

    async def read(spec):
        async with httpx.AsyncClient(**_options(settings, transport), timeout=63) as client:
            response = await client.post("stock", json=spec.model_dump(mode="json"))
            response.raise_for_status()
            return response.json(parse_float=Decimal)

    return read


def norm(name):
    return " ".join(re.findall(r"[а-яa-z0-9]+", name.casefold().replace("ё", "е")))


def resolve(data, args):
    ctx = data.context
    scope = _scope(data)
    permitted = set(scope.store_ids)
    if ctx.warehouse_store:
        permitted.intersection_update([ctx.warehouse_store])
    with data.repo.connection(repeatable=True) as db:
        nodes, locate = _locations(db)
        stores = {
            str(k): (nodes[k]["name"], locate(k).get("name") or nodes[k]["name"])
            for k in permitted
            if k in nodes and nodes[k]["type"] == "STORE"
        }
        for idx, term in ((0, args.store), (1, args.venue)):
            if not term:
                continue
            term = norm(term)
            matches = {k: v for k, v in stores.items() if term and term in norm(v[idx])}
            exact = {k: v for k, v in matches.items() if term == norm(v[idx])}
            stores = exact or matches
            if len({v[idx] for v in stores.values()}) > 1 or (idx == 0 and len(stores) > 1):
                return {
                    "error": "Уточните склад или заведение. Подходят "
                    + ", ".join(sorted({v[idx] for v in stores.values()})[:8])
                    + "."
                }
        if not stores:
            return {"error": "Уточните название доступного склада или заведения."}
        item = None
        if args.query or args.view == "balance" or ctx.warehouse_product or ctx.product:
            selected = ctx.warehouse_product or (ctx.product.product_id if ctx.product else None)
            item, error = product_choice(
                db, args, data.repo.resource_query(scope, "invoices"), selected, ctx.warehouse_store
            )
            if error:
                return error
    return {"stores": stores, "item": item}


def ranking(data, args, report, stores):
    sign = -1 if args.view == "shortages" else 1
    groups = defaultdict(list)
    for row in report["rows"]:
        if row["store"] not in stores:
            raise ValueError("Unexpected store")
        line = inventory_line(row)
        if line["qty"] * sign > 0:
            groups[stores[row["store"]][1], row["product"], row["unit"]].append(line)
    products = {UUID(k[1]) for k in groups}
    with data.repo.connection(repeatable=True) as db:
        names = (
            {
                str(p["id"]): (p["name"], p["code"])
                for p in db.execute(
                    "SELECT id,name,code FROM chaika.products "
                    "WHERE source_id='primary' AND id=ANY(%s)",
                    (list(products),),
                ).fetchall()
            }
            if products
            else {}
        )
    venues = defaultdict(list)
    for (place, key, unit), lines in groups.items():
        name, code = names.get(key, ("Товар вне справочника", ""))
        venues[place].append(
            dict(
                name=name,
                code=code,
                unit=unit,
                qty=sum(x["qty"] for x in lines) * sign,
                value=sum(x["value"] for x in lines) * sign,
                docs=sorted({(x["day"], x["doc"], stores[x["store"]][0]) for x in lines}),
            )
        )
    return {
        "ranking": {
            place: sorted(rows, key=lambda x: (-x["value"], x["name"]))[: args.limit]
            for place, rows in sorted(venues.items())
        },
        "view": args.view,
        "oldest": report["oldest"],
        "latest": report["latest"],
    }


async def stock_flow(data, args):
    if not (
        2001 <= args.start.year
        and args.start <= args.end <= data.today
        and (args.end - args.start).days < 366
    ):
        return {"error": "Выберите до 366 дней без будущих дат."}
    if getattr(data, "inventories", None) and (
        args.view != "balance" or data.context.inventory or args.side
    ):
        result = await inventory_reply(data, args)
        if result is not None:
            return result
    selection = await run_in_threadpool(resolve, data, args)
    if "error" in selection:
        return selection
    stores, item = selection["stores"], selection["item"]
    try:
        req = StockRead(
            start=args.start,
            end=args.end,
            stores=sorted(stores),
            product=item["id"] if item else None,
        )
        report = await data.stock_reader(req)
        await data.fresh_scope()
        if item:
            report.update(
                item=item["name"] + (f" · арт. {item['code']}" if item.get("code") else ""),
                place=next(iter(stores.values()))[0]
                if len(stores) == 1
                else f"{args.venue or 'Выбранные склады'} · {len(stores)} скл.",
            )
            for line in report["changes"] + report["differences"]:
                line["store"] = stores[line["store"]][0]
        else:
            report = await run_in_threadpool(ranking, data, args, report, stores)
    except (httpx.HTTPError, IikoError, ValueError, TypeError, ArithmeticError, KeyError) as exc:
        log.warning("warehouse report unavailable category=%s", type(exc).__name__)
        return {
            "error": "Сверка с iiko недоступна. Остатки и недостачи не подтверждены. "
            "Повторите запрос позже."
        }
    data.source({"kind": "link", "label": "Остатки на складах", "href": "/balances"})
    return report | dict(
        period=f"{args.start:%d.%m.%Y} — {args.end:%d.%m.%Y}", today=args.end == data.today
    )
