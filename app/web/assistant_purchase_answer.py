"""Present exact invoice totals without asking the model to add quantities or money."""

import re
from decimal import ROUND_HALF_UP, Decimal

from app.web.assistant_answers import _number, _period

VOLUME_RULES = """
Для количества, суммы, средней закупочной цены и получателей за период используй purchase_volume
вместо поиска последней цены. Доступен любой прошедший интервал, включая год до сегодня.
Передай только название товара или артикул в query. Период задай явно в start и end.
Если спрашивают, в какие заведения поступил товар, выбирай venues. Пустая строка фильтра
означает все доступные. Для двух произвольных периодов выбери custom и передай обе даты
сравнения. Не подменяй закупку внутренним приходом или приготовлением полуфабриката.
При нескольких товарах попроси уточнить артикул. Не выбирай вместо пользователя.
"""
VOLUME_ACTION = """
Dashboard сам покажет все суммы, количества, даты, поставщиков и получателей.
Ответь одной короткой рекомендацией, что сверить. Без цифр, перечней и предположений.
Не складывай внутренние приходы с закупками. Не повторяй итоги.
"""


def _qty(n, unit, signed=False):
    if n is None:
        return "нет данных"
    value = Decimal(str(n)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    sign = "+" if signed and value > 0 else ""
    return sign + f"{value:,.3f}".replace(",", " ").replace(".", ",") + " " + unit


def _figures(data, unit):
    if not data["documents"]:
        return "нет подтверждённых прямых закупок"
    return (
        f"{_qty(data['quantity'], unit)} на {_number(data['amount'])} ₽"
        f" · в среднем {_number(data['average'])} ₽/{unit}"
    )


def _headline(p, unit):
    label = _period(p)
    summary = p["external"]
    text = f"{label} · у внешних поставщиков "
    if summary["documents"]:
        text += _figures(summary, unit) + f". Накладных {summary['documents']}."
    else:
        text += "прямых закупок в выбранных накладных нет."
    if p["days_loaded"] < p["days"]:
        text += (
            f" Неполные данные. Загрузка подтверждена за {p['days_loaded']} из {p['days']} дней."
        )
    if p["provisional"]:
        text += " Текущий день ещё идёт."
    return text


def _breakdown(period, group, unit):
    lines = []
    if not period["groups"]:
        return lines
    if group in ("suppliers", "months", "years"):
        lines.append(
            {
                "suppliers": "Внешние поставщики",
                "months": "Закупки по месяцам",
                "years": "Закупки по годам",
            }[group]
        )
        for r in period["groups"]:
            lines.append(f"• {r['name']} — " + _figures(r, unit))
    else:
        title = "Поступления по " + ("заведениям" if group == "venues" else "складам")
        lines.append(title + " · стоимость по приходным накладным")
        for r in period["groups"]:
            if r.get("plant") or r.get("hub") or not Decimal(str(r["received"])):
                continue
            details = [
                (source, r[key])
                for key, source in (
                    ("direct", "напрямую"),
                    ("legal", "через юрлица"),
                    ("production", "с производства"),
                )
                if Decimal(str(r[key]))
            ]
            text = f"• {r['name']} — {_qty(r['received'], unit)}"
            if r.get("receipt_average") is not None:
                text += (
                    f" · {_number(r['receipt_value'])} ₽ · {_number(r['receipt_average'])} ₽/{unit}"
                )
            if len(details) > 1:
                text += "\n  " + ", ".join(
                    source + " " + _qty(value, unit) for source, value in details
                )
            elif details:
                text += " · " + details[0][0]
            lines.append(text)
        for r in period["groups"]:
            if r.get("plant") or r.get("hub"):
                kind = "Закупочный склад" if r.get("hub") else "Производство"
                text = f"{kind} · {r['name']} — {_qty(r['received'], unit)}"
                if r.get("receipt_value") is not None:
                    text += " · " + _number(r["receipt_value"]) + " ₽"
                lines.append(text + ".")
        internal = period.get("internal_quantity")
        if internal and Decimal(str(internal)):
            lines.append("Прочие внутренние приходы отдельно — " + _qty(internal, unit) + ".")
        lines.append(
            "Приходы на склады не прибавляются к внешним закупкам. "
            "Производство может выдавать запасы прошлых периодов."
        )
    if period["omitted"]:
        lines.append(
            f"Осталось групп за пределами списка — {period['omitted']}. Итог учитывает все строки."
        )
    return lines


def purchase_reply(r, advice):
    if r.get("error"):
        return "\n".join(
            [
                r["error"],
                *[
                    f"• {c['name']} · {c['code'] or 'без артикула'}"
                    for c in r.get("candidates", [])
                ],
            ]
        )
    unit = r["unit"]
    label = r["product"] + (" · арт. " + r["code"] if r.get("code") else "")
    if r["restricted"]:
        label += " · выбранная часть сети"
    current, old = r["current"], r.get("previous")
    lines = [label, _headline(current, unit)]
    if old:
        lines.append(_headline(old, unit))
        if r.get("changes"):
            parts = []
            for key, title in (
                ("quantity", "объём"),
                ("amount", "сумма"),
                ("average", "средняя цена"),
            ):
                delta = r["changes"][key]
                x = delta["absolute"]
                amount = (
                    _qty(x, unit, True)
                    if key == "quantity"
                    else _number(x, True) + (" ₽" if key == "amount" else " ₽/" + unit)
                )
                if delta["percent"] is not None:
                    amount += " (" + _number(delta["percent"], True) + "%)"
                parts.append(title + " " + amount)
            lines.append("Изменение · " + ", ".join(parts) + ".")
        else:
            lines.append("Полных данных для сравнения внешних закупок нет.")
    lines.extend(["", *_breakdown(current, r["group_by"], unit)])
    if old and old["groups"]:
        lines.extend(["", _period(old), *_breakdown(old, r["group_by"], unit)])
    action = " ".join(advice.split())
    if action and len(action) <= 260 and not re.search(r"\d|[₽%]", action):
        lines.extend(["", action])
    return "\n".join(lines)
