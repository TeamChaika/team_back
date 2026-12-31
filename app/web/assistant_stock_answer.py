"""Server-rendered warehouse results. No source document text sent to the model."""

import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from app.web.assistant_stock import stock_question

_PAGE = re.compile(r"(?:^|\s)страниц[аыуе]\s*(?:№|#)?\s*([1-9]\d{0,3})[.?!]?$", re.I)


def stock_request(question, history):
    """Resolve short page requests only in the same private inventory conversation."""
    m = _PAGE.search(question.strip())
    if not m:
        return question, 1
    text = question.strip()[: m.start()].rstrip(" ,.")
    if not text:
        for turn in reversed(history):
            if not re.search(r"\nСтраница \d+ из \d+", turn["answer"]):
                break
            text = _PAGE.sub("", turn["question"].strip()).rstrip(" ,.")
            if text:
                break
    if text and stock_question(text):
        return text, int(m[1])
    return question, 1


def paged(header, groups, page, footer=""):
    """Keep warehouse names on split pages and stay below the DB's 16k character cap."""
    texts = []
    body = ""
    for label, lines in groups:
        heading = "\n\n" + label if label else ""
        if body and len(body) + len(heading) + sum(len(s) + 1 for s in lines) > 14500:
            texts.append(body)
            body = ""
        prefix = heading
        for line in lines:
            if body and len(body) + len(prefix) + len(line) + 1 > 14500:
                texts.append(body)
                body = ""
                prefix = heading
            body += prefix + "\n" + line
            prefix = ""
    texts.append(body)
    if page < 1 or page > len(texts):
        return f"{header}\nДоступно страниц — {len(texts)}. Уточните номер страницы."
    marker = f"\nСтраница {page} из {len(texts)}" if len(texts) > 1 else ""
    hint = f"\nСледующая часть — напишите «страница {page + 1}»." if page < len(texts) else ""
    result = header + marker + texts[page - 1] + footer + hint
    if len(result) > 16000:
        return "Слишком длинные наименования в отчёте. Уточните склад и период."
    return result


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


def top(report, page):
    name = "Недостачи" if report["view"] == "shortages" else "Излишки"
    header = f"{name} по сумме · {report['period']}"
    groups = []
    if not report["ranking"]:
        header += "\nПроведённых корректировок этого знака в выбранных складах не найдено."
    for place, items in report["ranking"].items():
        lines = []
        for i, row in enumerate(items, 1):
            code = f" (арт. {row['code']})" if row["code"] else ""
            item = f"{i}. {row['name']}{code}"
            total = f"{fmt(row['qty'])} {row['unit']}, {money(row['value'])}"
            for offset in range(0, len(row["docs"]), 12):
                docs = ", ".join(
                    f"{doc(d, n)} ({s})" for d, n, s in row["docs"][offset : offset + 12]
                )
                lines.append(f"{item} — {total if not offset else 'продолжение'}. {docs}")
        groups.append((place, lines))
    checked = datetime.fromisoformat(report["oldest"])
    footer = (
        "\nПо проведённым корректировкам iiko. "
        f"Самая ранняя проверка месяцев выборки {checked:%d.%m.%Y %H:%M} МСК."
    )
    return paged(header, groups, page, footer)


def stock_reply(r, _answer="", *, page=1):
    if "inventory_answer" in r:
        header, groups, footer = r["inventory_answer"]
        return paged(header, groups, page, footer)
    if "error" in r:
        options = ", ".join(f"{p['name']} ({p['code']})" for p in r.get("candidates", []))
        return r["error"] + (" " + options if options else "")
    if "ranking" in r:
        return top(r, page)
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
        for row in r["components"]:
            lines.append(f"  {row['name']} — {qty(row['qty'])} сырья.")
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
        for line in r["changes"]:
            label = line["store"] + " · " if several else ""
            lines.append(
                f"• {label}{doc(line['day'], line['doc'])} — "
                f"{qty(line['qty'])}, {money(line['value'])}."
            )
    else:
        lines.append("Проведённых корректировок по товару не найдено.")
    if r["status"] == "matched" and r["rounded"] is not None and Decimal(r["rounded"]):
        lines.append(
            f"\nРазница {qty(abs(Decimal(r['rounded'])))} при сложении показанных строк "
            "возникает из-за округления. Сверка выполнена до округления."
        )
    return paged(lines[0], [("", lines[1:])], page)
