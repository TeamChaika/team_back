"""Use the same authorized snapshot for the owner assistant and Excel."""

import re
from urllib.parse import urlencode
from uuid import UUID

from starlette.concurrency import run_in_threadpool

from app.web.assistant_warehouse import _scope
from app.web.inventory_service import permitted, stores_for, subset, turnover


def norm(s):
    return " ".join(re.findall(r"[а-яa-z0-9]+", s.lower().replace("ё", "е")))


def amount(v, digits=2):
    if v is None:
        return "—"
    return f"{v / (10**digits):,.{digits}f}".replace(",", " ").replace(".", ",")


def money(v):
    return amount(v) + " ₽"


def brief(t):
    return f"{t['name']} ({t['code']})"


def item_text(t, up):
    value = -t["v"] if up else t["loss"]
    q = -t["q"] if up else t["q"]
    months = sorted({e["day"][:7] for e in t["lines"] if (e["qty"] < 0) == up})
    label = "излишком" if up else "нехваткой"
    return (
        f"{brief(t)} — {amount(q, 3)} {t['unit']}, {money(value)}"
        f" · месяцев с {label} — {len(months)}."
    )


def choose(stores, field, search):
    if not search:
        return stores
    key = norm(search)
    found = [s for s in stores if key and key in norm(s[field])]
    return [s for s in found if key == norm(s[field])] or found


async def inventory_reply(data, args):
    ctx = data.context
    scope = await run_in_threadpool(_scope, data)

    def unavailable():
        return {"error": "Уточните доступное заведение, склад кухни или бара и выбранный отдел."}

    if not permitted(scope):
        if ctx.inventory or args.side or args.view not in ("shortages", "surpluses"):
            return unavailable()
        return None
    side = ctx.inventory.side if ctx.inventory else ""
    if side and args.side and side != args.side:
        return unavailable()
    side = side or args.side
    selected = ctx.warehouse_store
    stores = list((await run_in_threadpool(stores_for, data.repo, scope)).values())
    stores = [
        s
        for s in stores
        if (not selected or str(selected) == s["id"]) and (not side or s["side"] == side)
    ]
    stores = choose(stores, "venue", args.venue)
    stores = choose(stores, "name", args.store)
    if not stores:
        # Keep the existing ledger tool for explicit non-restaurant warehouses.
        if (
            not ctx.inventory
            and not side
            and args.view in ("shortages", "surpluses")
            and (args.venue or args.store)
        ):
            return None
        return unavailable()
    if args.store:
        if len(stores) != 1:
            return unavailable()
        selected = UUID(stores[0]["id"])
    venues = {s["venue_id"] for s in stores}
    if args.venue and len(venues) != 1:
        return unavailable()
    venue = next(iter(venues)) if len(venues) == 1 else None
    api = data.inventories
    report = subset(await api.report(scope, args.start, args.end, selected), venue, side)
    groups = report["groups"]
    if not groups:
        return {
            "error": "В выбранных складах и датах нет проведённых корректировок кухни или бара."
        }
    params = dict(start=args.start, end=args.end)
    if side:
        params["side"] = side
    if selected:
        params["store_id"] = selected
    if venue:
        params["venue"] = venue
    elif ctx.warehouse_departments:
        params["department_id"] = ctx.warehouse_departments
    data.source(
        {
            "kind": "link",
            "label": "Инвентаризации",
            "href": "/inventories?" + urlencode(params, doseq=True),
        }
    )
    query = norm(args.query)
    sku = ctx.warehouse_product
    text = norm(data.question)
    monthly = args.view == "months" or "по месяц" in text or "помесяч" in text
    regular = args.view == "regular" or bool(re.search("регуляр|повторя|часто", text))
    pairs = args.view == "pairs" or "пересорт" in text
    up = args.view == "surpluses"
    expense = (
        args.view == "expense"
        or bool(re.search("процент|дол[яю]|расход", text))
        or "%" in data.question
    )
    costs = await api.expenses(scope, args.start, args.end, report) if expense else {}
    header = f"Инвентаризации за {args.start:%d.%m.%Y} — {args.end:%d.%m.%Y}."
    footer = "\n\nЗачёт внутри товара, единицы, заведения и отдела за период."
    if pairs:
        footer += " Совпадения в одном документе требуют проверки. Разные товары не зачтены."
    if regular:
        footer += " Регулярные — нехватка от трёх месяцев."
    if expense:
        footer += " Расход — себестоимость продаж и проведённые списания."
    if args.end == data.today:
        footer += " Сегодняшний день ещё открыт."
    parts = []
    if query or sku:
        matches = [
            (g, t)
            for g in groups
            for t in g["items"]
            if (
                str(sku) == t["id"]
                if sku
                else (query == norm(t["code"]) or all(w in norm(t["name"]) for w in query.split()))
            )
        ]
        exact = [(g, t) for g, t in matches if query in (norm(t["code"]), norm(t["name"]))]
        matches = exact or matches
        if not matches:
            return {"error": "Товар не найден в корректировках. Уточните артикул и даты."}
        if len({(t["id"], t["unit"]) for g, t in matches}) > 1:
            return {
                "error": "Уточните товар по артикулу. "
                + ", ".join(sorted({brief(t) for g, t in matches})[:10])
            }
        inspect = args.view in ("balance", "recipes") or bool(
            re.search("движен|техкарт|технологическ", text)
        )
        if inspect and len(matches) > 1:
            return {"error": "Выберите один отдел и заведение для проверки движений и техкарт."}
        for g, t in matches:
            lines = [
                f"Недостача {money(t['dv'])}, излишки {money(t['sv'])}. "
                f"После зачёта {money(t['loss'])}, месяцев с нехваткой {t['count']}."
            ]
            for e in t["lines"]:
                kind = "Недостача" if e["qty"] > 0 else "Излишек"
                lines.append(
                    f"{e['day']} №{e['doc']} · {e['store']} · {kind} "
                    f"{amount(abs(e['qty']), 3)} {t['unit']} · {money(abs(e['value']))}"
                )
            if inspect:
                info = await api.movement(scope, args.start, args.end, g, t)
                x = info["ledger"]
                if x:
                    state = {
                        "matched": "сходится",
                        "mismatch": "расхождение",
                        "unknown": "не подтверждён",
                    }[x["status"]]
                    lines.append(
                        f"Баланс {state} ({t['unit']}). "
                        f"Начало {x['opening'] if x['opening'] is not None else '—'}, "
                        f"приход {x['in']}, расход {x['out']}, "
                        f"конец {x['closing'] if x['closing'] is not None else '—'}."
                    )
                else:
                    lines.append("Сверка движения недоступна.")
                lines.append(
                    f"Техкарт с ингредиентом за период — {len(info['charts'])}. "
                    "Проверьте применимость норм к точке."
                )
                lines.extend(
                    f"{c['name']} с {c['date_from']} · "
                    f"брутто {c['amount_in']} / нетто {c['amount_middle']}"
                    for c in info["charts"][: args.limit]
                )
            parts.append((f"{g['venue']} · {g['side']} · {brief(t)}", lines))
    else:
        for g in groups:
            lines = [
                f"До зачёта {money(g['dv'])}, излишки {money(g['sv'])}. "
                f"Недостача после зачёта {money(g['loss'])}."
            ]
            if expense:
                value = turnover(costs, g)
                lines.append(
                    f"От расхода {money(value)} — {g['loss'] * 100 / value:.2f} %".replace(".", ",")
                    if value and value > 0
                    else "Доля от расхода не подтверждена."
                )
            if monthly:
                for m in g["months"]:
                    docs = ", ".join(f"{d} №{no}" for d, no, _ in m["documents"])
                    lines.append(
                        f"{m['month']} · {money(m['dv'])} / излишки {money(m['sv'])} · {docs}"
                        if docs
                        else f"{m['month']} · нет корректировок"
                    )
            if pairs:
                lines.append(f"Возможная пересортица — {len(g['pairs'])} пар.")
                for p in g["pairs"][: args.limit]:
                    a, b = g["items"][p["a"]], g["items"][p["b"]]
                    lines.append(
                        f"{brief(a)} ↔ {brief(b)} · совместных документов {len(p['docs'])}."
                    )
            if regular:
                lines.append(
                    f"Регулярных — {g['repeated']}, после зачёта — "
                    f"{g['remaining']} на {money(g['regular'])}."
                )
            if regular or not (monthly or pairs or args.view == "expense"):
                items = (
                    sorted(
                        (t for t in g["items"] if t["q"] < 0 and t["v"] < 0), key=lambda t: t["v"]
                    )
                    if up
                    else [t for t in g["items"] if t["loss"] and (not regular or t["count"] >= 3)]
                )
                lines.append(
                    ("Излишки" if up else "Недостачи")
                    + f" · показано {min(args.limit, len(items))} из {len(items)}"
                )
                lines.extend(item_text(t, up) for t in items[: args.limit])
            parts.append((f"{g['venue']} · {g['side']}", lines))
    return {"inventory_answer": (header, parts, footer)}
