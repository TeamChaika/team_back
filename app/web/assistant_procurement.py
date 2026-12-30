"""Authorized, date-based invoice analysis, separate from the latest-price screen."""

import calendar
import re
from collections import defaultdict
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.purchase_receipt_matching import EXTERNAL_PREDICATE, PROCUREMENT_GROUP
from app.web.assistant_product_search import product_choice
from app.web.assistant_warehouse import _scope
from app.web.overview import change, shift_year_back
from app.web.purchase_prices import ELIGIBLE, JOIN


class PurchaseVolume(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(max_length=150)
    start: date
    end: date
    group_by: Literal["venues", "stores", "suppliers", "months", "years"] = "venues"
    compare: Literal["none", "month", "year", "previous", "custom"] = "none"
    compare_start: str = Field(default="", max_length=10)
    compare_end: str = Field(default="", max_length=10)
    venue: str = Field(default="", max_length=150)
    store: str = Field(default="", max_length=150)
    supplier: str = Field(default="", max_length=150)


def annual_or_volume(question):
    text = question.casefold().replace("ё", "е")
    return bool(
        re.search(
            r"\b(?:купи(?:ли|ло|ла|л)|закупи\w*|закуп(?:ка|ок|ки|аем|лено)|поступил\w*|приобрел\w*)\b",
            text,
        )
        and re.search(
            r"\b(?:сколько|объем\w*|количеств\w*|сумм\w*|год\w*|месяц\w*|квартал\w*|сравни\w*|20\d\d)\b",
            text,
        )
        and not re.search(r"себестоим|продал|выручк|списан|подорож|дешев|остато[кч]|рецепт", text)
    )


def year_to_date(question, today):
    text = " ".join(question.casefold().split())
    if re.search(
        r"\b(?:в (?:этом|текущем) году|за (?:этот|текущий) год|с начала года)\b", text
    ) and not re.search(
        r"\b\d{1,2}[./-]\d{1,2}|\b(?:январ|феврал|март|апрел|мая|май|июн|июл|август|сентябр|октябр|ноябр|декабр|квартал|месяц)",
        text,
    ):
        return today.replace(month=1, day=1), today
    return None


def _previous(args):
    a, b = args.start, args.end
    if args.compare == "none":
        return None
    if args.compare == "year":
        return shift_year_back(a), shift_year_back(b)
    if args.compare == "month":

        def last_month(d):
            last = d.replace(day=1) - timedelta(days=1)
            return last.replace(day=min(d.day, last.day))

        if (a.year, a.month) != (b.year, b.month):
            raise ValueError
        finish = last_month(b)
        if b.day == calendar.monthrange(b.year, b.month)[1]:
            finish = a.replace(day=1) - timedelta(days=1)
        return last_month(a), finish
    if args.compare == "custom":
        return date.fromisoformat(args.compare_start), date.fromisoformat(args.compare_end)
    return a - (b - a) - timedelta(days=1), a - timedelta(days=1)


def _coverage(db, start, end):
    # A failed run may still have published an initial sequence of days atomically.
    row = db.execute(
        """
        WITH windows AS (
            SELECT greatest((counts->>'date_from')::date,%s::date) a,
                   least((counts->>'next_date')::date-1,%s::date) b
            FROM chaika.sync_runs
            WHERE job='inventory' AND counts->>'resource'='incoming_invoices'
            AND (counts->>'completed_days')::int>0 AND counts->>'next_date' IS NOT NULL
            AND counts->>'date_from' IS NOT NULL
        ) SELECT count(DISTINCT day) AS n
          FROM windows, LATERAL generate_series(a,b,interval '1 day') day
    """,
        (start, end),
    ).fetchone()
    return row["n"]


def _locations(db):
    topology = db.execute("""
        SELECT id,parent_id,name,type FROM chaika.corporate_nodes WHERE source_id='primary'
        UNION ALL SELECT id,parent_id,name,'STORE' FROM chaika.stores WHERE source_id='primary'
    """).fetchall()
    nodes = {r["id"]: r for r in topology}

    def locate(key):
        seen = set()
        while key in nodes and key not in seen:
            row = nodes[key]
            if (
                row["type"] in ("DEPARTMENT", "CENTRALSTORE", "MANUFACTURE")
                or key == PROCUREMENT_GROUP
            ):
                return row
            seen.add(key)
            key = row["parent_id"]
        return {}

    return nodes, locate


def _rows(db, spec, product, store_id, start, end):
    # Date of delivery, not date of ingestion. Guard the whole invoice AND the selected line.
    sql = f"""SELECT t.id AS doc,left(t.date_incoming,10) AS day,
        coalesce(i.store_id,t.default_store_id) AS destination,
        s.represented_store_id AS origin,({EXTERNAL_PREDICATE}) AS external,
        t.supplier_id,s.name AS supplier,i.amount_unit_id AS unit_id,u.name AS unit,
        i.amount AS qty,i.sum AS cost
        FROM {JOIN}
        LEFT JOIN chaika.counteragents s ON (s.source_id,s.id)=(t.source_id,t.supplier_id)
        LEFT JOIN chaika.measure_units u ON (u.source_id,u.id)=(i.source_id,i.amount_unit_id)
        WHERE {ELIGIBLE} AND ({spec["guard"]})
        AND i.product_id=%s AND t.date_incoming>=%s AND t.date_incoming<%s"""
    params = [*spec["params"], product, start.isoformat(), (end + timedelta(days=1)).isoformat()]
    if store_id:
        sql += " AND coalesce(i.store_id,t.default_store_id)=%s"
        params.append(store_id)
    return db.execute(sql, params).fetchall()


def _channel(row, origin):
    if row["external"]:
        return "direct"
    if origin.get("id") == PROCUREMENT_GROUP:
        return "legal"
    if (
        origin.get("type") == "MANUFACTURE"
        or "мясокомбинат" in (origin.get("name") or "").casefold()
    ):
        return "production"
    return "internal"


def _classify(rows, nodes, locate):
    for row in rows:
        destination = locate(row["destination"])
        row.update(
            venue=destination.get("name") or "Без заведения",
            venue_id=destination.get("id"),
            store=nodes.get(row["destination"], {}).get("name") or "Склад не указан",
            channel=_channel(row, locate(row["origin"])),
        )
        row["hub"] = destination.get("id") == PROCUREMENT_GROUP
        row["plant"] = (
            destination.get("type") == "MANUFACTURE" or "мясокомбинат" in row["venue"].casefold()
        )


def _filter(rows, args):
    for key, ident in (
        ("venue", "venue_id"),
        ("store", "destination"),
        ("supplier", "supplier_id"),
    ):
        text = getattr(args, key).casefold()
        if not text:
            continue
        if key == "supplier":
            rows = [r for r in rows if r["external"]]
        matches = {r[ident] for r in rows if (r[key] or "").casefold() == text}
        if not matches:
            matches = {r[ident] for r in rows if text in (r[key] or "").casefold()}
        if len(matches) != 1:
            return None
        rows = [r for r in rows if r[ident] in matches]
    return rows


def _totals(rows):
    if not rows:
        return dict(quantity=None, amount=None, average=None, documents=0)
    qty = sum(r["qty"] for r in rows)
    amount = sum(r["cost"] for r in rows)
    return dict(
        quantity=qty,
        amount=amount,
        average=amount / qty if qty > 0 else None,
        documents=len({r["doc"] for r in rows}),
    )


def _groups(rows, group):
    groups = defaultdict(list)
    for row in rows:
        if group in ("suppliers", "months", "years") and not row["external"]:
            continue
        if group == "venues" and row["hub"]:
            continue
        if group == "venues":
            key = row["venue_id"], row["venue"]
        elif group == "stores":
            key = row["destination"], row["venue"] + " · " + row["store"]
        elif group == "suppliers":
            key = row["supplier_id"], row["supplier"] or "Поставщик не указан"
        else:
            key = None, row["day"][: 7 if group == "months" else 4]
        groups[key].append(row)
    result = []
    for (_, label), part in groups.items():
        name = " ".join(label.split())[:130]
        if group in ("venues", "stores"):
            channels = {
                k: sum(r["qty"] for r in part if r["channel"] == k)
                for k in ("direct", "legal", "production", "internal")
            }
            received = [r for r in part if r["channel"] != "internal"]
            values = _totals(received)
            result.append(
                dict(
                    name=name,
                    **channels,
                    plant=part[0]["plant"],
                    hub=part[0]["hub"],
                    received=sum(r["qty"] for r in received),
                    receipt_value=values["amount"],
                    receipt_average=values["average"],
                )
            )
        else:
            result.append(dict(name=name, **_totals(part)))
    if group in ("months", "years"):
        return sorted(result, key=lambda r: r["name"])
    return sorted(result, key=lambda r: (-r.get("received", r.get("quantity")), r["name"]))


def _period(db, rows, group, start, end, today, limit):
    part = [r for r in rows if str(start) <= r["day"] <= str(end)]
    purchases = [r for r in part if r["external"]]
    groups = _groups(part, group)
    return dict(
        start=str(start),
        end=str(end),
        provisional=end == today,
        days=(end - start).days + 1,
        days_loaded=_coverage(db, start, end),
        external=_totals(purchases),
        groups=groups[:limit],
        omitted=max(0, len(groups) - limit),
        received_documents=len({r["doc"] for r in part}),
        internal_quantity=sum(r["qty"] for r in part if r["channel"] == "internal"),
    )


def _differences(current, previous):
    if not previous or any(
        p["days"] != p["days_loaded"] or not p["external"]["documents"] for p in (current, previous)
    ):
        return None
    return {
        k: change(current["external"][k], previous["external"][k])
        for k in ("quantity", "amount", "average")
    }


def purchase_volume(data, args):
    if not (2001 <= args.start.year and args.start <= args.end <= data.today):
        return {"error": "Проверьте даты поступлений. Будущие даты недоступны."}
    try:
        prior = _previous(args)
    except ValueError:
        return {"error": "Уточните даты сравнения."}
    if prior and not (2000 <= prior[0].year and prior[0] <= prior[1] <= data.today):
        return {"error": "Уточните второй период без будущих дат."}
    first = min(args.start, prior[0]) if prior else args.start
    last = max(args.end, prior[1]) if prior else args.end
    scope = _scope(data)
    spec = data.repo.resource_query(scope, "invoices")
    ctx = data.context
    selected = ctx.warehouse_product or (ctx.product.product_id if ctx.product else None)
    if ctx.warehouse_store and ctx.warehouse_store not in scope.store_ids:
        return {"error": "Выбранный склад недоступен."}
    with data.repo.connection(repeatable=True) as db:
        item, error = product_choice(db, args, spec, selected, ctx.warehouse_store)
        if error:
            return error
        rows = _rows(db, spec, item["id"], ctx.warehouse_store, first, last)
        if prior:
            rows = [
                r
                for r in rows
                if str(args.start) <= r["day"] <= str(args.end)
                or str(prior[0]) <= r["day"] <= str(prior[1])
            ]
        nodes, locate = _locations(db)
        _classify(rows, nodes, locate)
        rows = _filter(rows, args)
        if rows is None:
            return {"error": "Уточните доступное заведение, склад или внешнего поставщика."}
        if not rows:
            return {
                "error": "За запрошенные даты нет доступных проведённых приходов. "
                "Это не подтверждает нулевые закупки."
            }
        if len({r["unit_id"] for r in rows}) != 1 or not rows[0]["unit"]:
            return {
                "error": "В накладных разные или неизвестные единицы. Количество не суммировалось."
            }
        if any(r["qty"] is None or r["qty"] <= 0 or r["cost"] is None for r in rows):
            return {"error": "Есть строки без количества или суммы. Общий итог не подтверждён."}
        limit = 20 if prior else 40
        current = _period(db, rows, args.group_by, args.start, args.end, data.today, limit)
        previous = _period(db, rows, args.group_by, *prior, data.today, limit) if prior else None
    # Link only to a document visible to this user. Keep identifiers out of the model.
    for external in (True, False):
        example = max(
            (
                r
                for r in rows
                if r["external"] == external and str(args.start) <= r["day"] <= str(args.end)
            ),
            key=lambda r: r["day"],
            default=None,
        )
        if example:
            label = "Пример закупки" if external else "Пример внутреннего прихода"
            data.source(
                {
                    "kind": "invoice",
                    "label": label + " · " + example["day"],
                    "href": "/invoices/" + str(example["doc"]),
                }
            )
    return dict(
        product=item["name"],
        code=item["code"],
        unit=rows[0]["unit"],
        restricted=bool(
            not scope.unrestricted
            or ctx.warehouse_store
            or args.venue
            or args.store
            or args.supplier
        ),
        group_by=args.group_by,
        current=current,
        previous=previous,
        changes=_differences(current, previous),
    )
