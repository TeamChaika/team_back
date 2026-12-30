"""Shared executive reporting policy and exact, server-formatted writeoff figures."""

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.web.assistant_periods import rolling_window


def rolling_week(today):
    return rolling_window(today)


def response_rules(context, today):
    first, last = rolling_week(today)
    common = f"""
Отвечай как аналитик для управляющего, на русском языке. Сначала главный вывод с суммой
или значением, периодом и охватом. Затем до трёх значимых отклонений с конкретными цифрами,
причём сравнение давай только при сопоставимых данных. В конце одна практическая рекомендация,
что именно и где проверить. Пиши короткими абзацами. На узкий вопрос отвечай сразу без
ненужных разделов. Не перечисляй документы, накладные, чеки и строки по дням по умолчанию.
Детализация только по явному запросу. Не суммируй примеры и не считай их полным списком.
Укажи рубли, единицы, базу сравнения и направление изменения. Не приписывай причины сотрудникам
или поставщикам без доказательств. При неполных данных явно назови ограничения рядом с цифрой.
Не выдавай отсутствие данных за ноль, оценку за подтверждённый убыток или действие за выполненное.
Последние 7 дней по Москве — {first} — {last}. «За неделю» и «последние N дней» означают
завершённые дни до вчера включительно во всех отчётах. Только по явной просьбе «включая сегодня»
включи {today} и отметь предварительный результат и время среза. Явно заданные даты сохраняй.
В ответе используй даты функции. При неполноте назови пропуски и отдельно покажи проверенное
сравнение alternative с его датами. Если есть лишь suggested_period, это предложение без
подтверждённых итогов. Не подменяй период. Смена и снимки отражают своё фактическое время.
"""
    if context.mode == "analytics":
        common += """
Период для сравнения — предшествующий равной длины. Для выручки вызывай sales_overview
один раз за основной период. Оба периода и вклад каждого заведения в рублях уже рассчитаны.
При запросе динамики выручки покажи все заведения с продажами и их вклад, без ограничения
тремя лидерами. Не считай отсутствующие строки нулями. При stale предупреди об устаревании.
Для вопроса о списаниях в целом
сначала вызови writeoffs_summary в режиме summary. Для статусов заявок Dashboard используй
document_control. Учитывай только проведённые в iiko акты. Новые и удалённые показывай отдельно.
Доля в выручке доступна только в поле revenue_share. Не подбирай другой знаменатель.
Продажи и прибыль объясняй через вклад заведений и статей, меню — через продажи и маржу.
По складам и перемещениям выделяй конкретные расхождения и риски. По официантам учитывай
число чеков и сопоставимость периода. По смене начни с охвата и свежести точек.
"""
    return common


NEXT_ACTION = """
Суммы, период, сравнение и лидеры будут показаны автоматически. Ответь только коротким
управленческим выводом и предложением проверки по данным writeoffs_summary. Одно-два
предложения, без заголовков, чисел, процентов и перечней. Назови конкретную точку или товар,
если это уместно. Если нет данных, укажи, что проверить в загрузке. Не утверждай причин потерь.
При большом числе новых актов предложи сверить их статус до выводов по динамике.
"""


def _number(value, signed=False):
    n = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "+" if signed and n > 0 else ""
    return sign + f"{n:,.2f}".replace(",", " ").replace(".", ",")


def _period(r):
    start, end = (date.fromisoformat(str(r[k])) for k in ("start", "end"))
    if start == end:
        return end.strftime("%d.%m.%Y")
    return (
        start.strftime("%d.%m" if start.year == end.year else "%d.%m.%Y")
        + "–"
        + end.strftime("%d.%m.%Y")
    )


def _top(records, key):
    result = []
    for r in records:
        if r.get("cost") is not None and r.get(key):
            label = " ".join(str(r[key]).split())[:75]
            suffix = (
                " · " + _number(r["revenue_share"]) + "% выручки"
                if r.get("revenue_share") is not None
                else ""
            )
            result.append(f"• {label} — {_number(r['cost'])} ₽" + suffix)
        if len(result) == 3:
            break
    return result


def writeoff_reply(r, advice):
    """The model proposes an action. Counts and amounts come from the full SQL selection."""
    period = _period(r)
    if r["cost"] is not None:
        headline = f"За {period} списано {_number(r['cost'])} ₽ по проведённым актам."
    elif r["known_cost"] is not None:
        headline = (
            f"За {period} подтверждено {_number(r['known_cost'])} ₽. Итог неполный, "
            f"без стоимости проведённых актов — {r['unknown_cost']}."
        )
    elif r["posted"]:
        headline = f"За {period} у проведённых актов нет стоимости. Сумма неизвестна."
    elif r["total_documents"]:
        headline = f"За {period} проведённых списаний в iiko нет."
    else:
        headline = f"За {period} в Dashboard нет загруженных документов списания."
    if r["provisional"]:
        headline += " Итог предварительный, сегодняшний день ещё идёт."
    lines = [headline]
    counts = [f"Документов {r['total_documents']}", f"проведено {r['posted']}"]
    for field, label in (("drafts", "новых"), ("deleted", "удалённых"), ("other", "прочих")):
        if r[field]:
            counts.append(f"{label} {r[field]}")
    if r["total_documents"]:
        lines.append(" · ".join(counts) + ".")
    change = r["change"]
    if change["absolute"] is not None and r["previous"].get("cost") is not None:
        delta = _number(change["absolute"], True) + " ₽"
        if change["percent"] is not None:
            delta += " (" + _number(change["percent"], True) + "%)"
        previous = r["previous"]
        base = _number(previous["cost"]) + " ₽"
        if "posted" in previous:
            base += f", проведено {previous['posted']}"
        lines.append(f"За {_period(previous)} — {base}. Изменение по проведённым актам {delta}.")
        if r["drafts"] or previous.get("drafts"):
            if Decimal(str(change["absolute"])) < 0:
                lines.append(
                    "Новые акты ещё не учтены. Снижение суммы пока не подтверждает экономию."
                )
            else:
                lines.append("После проведения новых актов сравнение может измениться.")
    elif r["posted"]:
        lines.append("Нет полных сумм для сравнения с предыдущим периодом.")
    alt = r.get("alternative")
    if alt:
        amount = _number(alt["change"]["absolute"], True)
        lines.append(
            f"Для сравнения за {_period(alt)} списано {_number(alt['cost'])} ₽, "
            f"за {_period(alt['previous'])} — {_number(alt['previous']['cost'])} ₽. "
            f"Изменение {amount} ₽ по проведённым актам."
        )
    elif r.get("suggested_period"):
        lines.append(
            f"Для сравнения можно проверить {_period(r['suggested_period'])}. "
            "Полная стоимость за этот период пока не подтверждена."
        )
    if r["revenue_share"] is not None:
        lines.append("Доля выручки — " + _number(r["revenue_share"]) + "%.")
    elif r["posted"]:
        lines.append("Доля выручки недоступна для этой выборки.")
    ranked = _top(r["by_venue"], "venue")
    if len(ranked) > 1:
        lines.extend(["", "По заведениям · наибольшие суммы", *ranked])
    elif ranked:
        lines.extend(["", *ranked])
    stores = _top(r["by_store"], "store")
    if stores and len(ranked) < 2:
        lines.extend(["", "По складам · наибольшие суммы", *stores])
    increases = [
        p
        for p in r["by_venue"]
        if (
            p.get("change", {}).get("absolute") is not None and Decimal(p["change"]["absolute"]) > 0
        )
    ]
    if increases:
        highest = max(increases, key=lambda p: Decimal(p["change"]["absolute"]))
        lines.append(
            f"{highest['venue']} · рост к прошлому периоду "
            f"{_number(highest['change']['absolute'], True)} ₽."
        )
    top = _top(r["top_products"], "product")
    if top:
        lines.extend(
            [
                "",
                "Товары по сумме списаний"
                + (" с известной стоимостью" if r["unknown_cost"] else ""),
                *top,
            ]
        )
    action = advice.strip()
    if (
        any(c.isdigit() for c in action)
        or len(action) > 400
        or (r["drafts"] and "экономи" in action.casefold())
    ):
        if r["unknown_cost"]:
            action = "Сверьте с iiko проведённые акты без стоимости, прежде чем оценивать динамику."
        elif r["drafts"]:
            action = "Уточните статус новых актов в iiko. После проведения сумма может измениться."
        elif top:
            action = "Сверьте причины списаний ведущих товаров с актами iiko."
        else:
            action = "Проверьте загрузку и статусы актов в iiko за выбранный период."
    if action:
        lines.extend(["", "Что проверить", action])
    return "\n".join(lines)
