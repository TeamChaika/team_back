"""Server-rendered warehouse results. No source document text sent to the model."""

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal


def fmt(value, digits=3):
    if value is None:
        return "не подтверждено"
    value = Decimal(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")


def money(value):
    return fmt(value, 2) + " ₽"


def doc(day, number):
    label = "№" + number if number else "без номера"
    return f"{date.fromisoformat(day):%d.%m.%Y} {label}"


def top(report):
    name = "Недостачи" if report["view"] == "shortages" else "Излишки"
    lines = [f"{name} по сумме · {report['period']}"]
    if not report["ranking"]:
        lines.append("Проведённых корректировок этого знака в выбранных складах не найдено.")
    for place, items in report["ranking"].items():
        lines.append("\n" + place)
        for i, row in enumerate(items, 1):
            docs = ", ".join(f"{doc(d, n)} ({store})" for d, n, store in row["docs"][:12])
            if len(row["docs"]) > 12:
                docs += f" и ещё {len(row['docs']) - 12}"
            code = f" (арт. {row['code']})" if row["code"] else ""
            lines.append(
                f"{i}. {row['name']}{code} — {fmt(row['qty'])} {row['unit']}, "
                f"{money(row['value'])}. {docs}"
            )
    checked = datetime.fromisoformat(report["oldest"])
    lines.append(
        "\nПо проведённым корректировкам iiko. "
        f"Самая ранняя проверка месяцев выборки {checked:%d.%m.%Y %H:%M} МСК."
    )
    return "\n".join(lines)


def stock_reply(r, _answer=""):
    if "error" in r:
        options = ", ".join(f"{p['name']} ({p['code']})" for p in r.get("candidates", []))
        return r["error"] + (" " + options if options else "")
    if "ranking" in r:
        return top(r)
    unit = r["unit"] or "ед."

    def qty(value):
        return fmt(value) + " " + unit if value is not None else "нет подтверждения"

    lines = [f"{r['item']} · {r['place']}\n{r['period']}"]
    if r["status"] == "matched":
        lines.append("Баланс сходится по проводкам iiko. Расхождение " + qty(0) + ".")
    elif r["status"] == "unknown":
        lines.append("Баланс не подтверждён. Не хватает независимых данных об остатках.")
    else:
        lines.append("Баланс не сходится. Разница расчётного и учётного остатка по складам")
    for line in r["differences"]:
        lines.append(f"• {line['store']} — {qty(line['qty'])}")
    if r.get("today"):
        lines.append("Текущий день ещё идёт. Учтены проводки на момент запроса.")
    lines.append(f"\nОстаток на начало — {qty(r['opening'])}. На конец — {qty(r['closing'])}.")
    if r["inferred"]:
        lines.append(
            "Пустые строки остатков приняты за ноль только там, где это подтверждают движения."
        )
    lines.append(f"Поступило без инвентаризаций — {qty(r['in'])} ({r['in_documents']} док.).")
    lines.append(f"Израсходовано без инвентаризаций — {qty(r['out'])} ({r['out_documents']} док.).")
    if Decimal(r["direct"]):
        lines.append("• Напрямую — " + qty(r["direct"]) + ".")
    if r["components"]:
        lines.append(
            "• Через другие позиции, включая полуфабрикаты — "
            + qty(sum(Decimal(x["qty"]) for x in r["components"]))
            + " в составе расхода."
        )
        for row in r["components"][:30]:
            lines.append(f"  {row['name']} — {qty(row['qty'])} сырья.")
        if len(r["components"]) > 30:
            lines.append(f"  Ещё {len(r['components']) - 30} поз. включено в итог.")
    if Decimal(r["other"]):
        lines.append("• Без встречной номенклатуры — " + qty(r["other"]) + ".")
    if r["components"] and Decimal(r["direct"]) > Decimal(r["in"]):
        lines.append(
            "Прямой расход превышает поступления на "
            + qty(Decimal(r["direct"]) - Decimal(r["in"]))
            + ". Эта разница сама по себе не доказывает недостачу."
        )
    lines.append(f"\nИнвентаризации · корректировок в iiko — {len(r['changes'])}")
    if r["changes"]:
        lines.append(f"Недостачи — {qty(r['short'])}, {money(r['loss'])}.")
        lines.append(f"Излишки — {qty(r['surplus'])}, {money(r['gain'])}.")
        lines.append(
            "Влияние на остаток — "
            + qty(Decimal(r["surplus"]) - Decimal(r["short"]))
            + ", "
            + money(Decimal(r["gain"]) - Decimal(r["loss"]))
            + "."
        )
        several = len({line["store"] for line in r["changes"]}) > 1
        for line in r["changes"][:100]:
            label = line["store"] + " · " if several else ""
            lines.append(
                f"• {label}{doc(line['day'], line['doc'])} — "
                f"{qty(line['qty'])}, {money(line['value'])}."
            )
        if len(r["changes"]) > 100:
            lines.append(f"Показано 100 из {len(r['changes'])}. В итогах учтены все корректировки.")
    else:
        lines.append("Проведённых корректировок по товару не найдено.")
    if r["status"] == "matched" and r["rounded"] is not None and Decimal(r["rounded"]):
        lines.append(
            f"\nРазница {qty(abs(Decimal(r['rounded'])))} при сложении показанных строк "
            "возникает из-за округления. Сверка выполнена до округления."
        )
    return "\n".join(lines)
