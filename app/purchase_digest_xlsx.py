"""Excel workbook for one venue's daily procurement report."""

import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from uuid import UUID
from zoneinfo import ZoneInfo

from xlsxwriter import Workbook

MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
MOSCOW = ZoneInfo("Europe/Moscow")
KITCHEN = {"кухня", "заготовка", "пицца", "ролл", "кондитерка", "выпечка"}
DETAIL_HEADERS = (
    "Товар",
    "Разница за партию, ₽",
    "К прошлой цене, %",
    "Цена, ₽/ед.",
    "Прошлая цена, ₽/ед.",
    "Цена остатка до прихода, ₽/ед.",
    "К цене остатка, %",
    "Остаток на 09:00 МСК",
    "Ед.",
    "Пришло",
    "Сумма, ₽",
    "Поставщик",
    "Склад",
    "Приходная заведения",
    "Дата поставки",
    "Прошлая поставка",
    "Загружена, МСК",
    "Время оценки до прихода, МСК",
    "Прошлый объём",
    "Прошлая сумма, ₽",
    "Примечание",
)
REVIEW_HEADERS = (
    "Товар",
    "Причина",
    "Склад заведения",
    "Через склад",
    "Поставщик",
    "Приходная заведения",
    "Накладная поставщика",
    "Количество",
    "Ед.",
    "Цена передачи, ₽/ед.",
    "Сумма передачи, ₽",
    "Дата поставки",
    "Загружена, МСК",
)
SUMMARY_HEADERS = (
    "Склад или раздел",
    "Накладные",
    "Позиции",
    "Закуплено, ₽",
    "Сравнимых позиций",
    "Удорожание, ₽",
    "Снижение, ₽",
    "Отклонение, ₽",
)
MONEY = "#,##0.00"
DELTA = "+#,##0.00;-#,##0.00;0.00"
STOCK_REASONS = {
    "missing": "нет данных",
    "nonpositive": "остаток или стоимость ≤ 0",
    "invalid": "некорректные данные",
    "unit_mismatch": "другая единица измерения",
    "stale": "требуется пересчёт",
    "restricted": "нет доступа",
    "unavailable": "нет данных",
}


def _group(store):
    words = set(re.findall(r"[^\W_]+", store.casefold()))
    kitchen = not KITCHEN.isdisjoint(words)
    bar = "бар" in words
    if kitchen == bar:
        return "Другие склады"
    return "Кухня" if kitchen else "Бар"


def _formats(book):
    base = {"font_name": "Arial", "font_size": 10, "font_color": "#213949", "valign": "vcenter"}
    return {
        "title": book.add_format({**base, "bold": True, "font_size": 16}),
        "subtitle": book.add_format({**base, "font_color": "#537080"}),
        "body": book.add_format(base),
        "unit": book.add_format({**base, "align": "center"}),
        "header": book.add_format(
            {
                **base,
                "bold": True,
                "font_color": "#FFFFFF",
                "bg_color": "#173952",
                "text_wrap": True,
                "align": "center",
            }
        ),
        "money": book.add_format({**base, "num_format": MONEY}),
        "delta": book.add_format({**base, "num_format": DELTA}),
        "pct": book.add_format({**base, "num_format": "+0.0%;-0.0%;0.0%"}),
        "whole": book.add_format({**base, "num_format": "#,##0"}),
        "qty": book.add_format({**base, "num_format": "#,##0.0##"}),
        "date": book.add_format({**base, "num_format": r"dd\.mm\.yyyy hh:mm"}),
        "snapshot": book.add_format({**base, "num_format": r"dd\.mm\.yyyy hh:mm:ss"}),
        "note": book.add_format({**base, "font_color": "#537080", "text_wrap": True}),
        "missing": book.add_format({**base, "font_color": "#637986", "align": "right"}),
        "up": book.add_format({"bg_color": "#FBEBDC", "font_color": "#863C13"}),
        "down": book.add_format({"bg_color": "#E2F2EC", "font_color": "#166253"}),
        "total": book.add_format({**base, "bold": True, "top": 1, "top_color": "#173952"}),
        "total_money": book.add_format({**base, "bold": True, "top": 1, "num_format": MONEY}),
        "total_delta": book.add_format({**base, "bold": True, "top": 1, "num_format": DELTA}),
    }


def _frame(sheet, formats, title, subtitle, headers, widths):
    sheet.hide_gridlines(2)
    sheet.set_default_row(19)
    sheet.set_row(0, 8)
    sheet.set_row(1, 27)
    sheet.write_string("A2", title, formats["title"])
    sheet.write_string("A3", subtitle, formats["subtitle"])
    sheet.set_row(3, 8)
    sheet.set_row(4, 32)
    sheet.write_row("A5", headers, formats["header"])
    for i, width in enumerate(widths):
        sheet.set_column(i, i, width)


def _highlight(sheet, cell_range, formats):
    start = cell_range.split(":")[0]
    for op, key in ((">", "up"), ("<", "down")):
        sheet.conditional_format(
            cell_range,
            {
                "type": "formula",
                "criteria": f"=AND(COUNT({start})=1,{start}{op}0)",
                "format": formats[key],
            },
        )


def _invoice_link(sheet, index, col, document_id, number):
    doc = UUID(str(document_id))
    sheet.write_url(
        index, col, f"https://dashboard.chaika.team/invoices/{doc}", string=f"№{number or '—'}"
    )


def _when(sheet, index, col, value, formats, *, snapshot=False):
    if not value:
        sheet.write_string(index, col, "—", formats["missing"])
        return
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo:
        stamp = stamp.astimezone(MOSCOW)
    sheet.write_datetime(index, col, stamp, formats["snapshot" if snapshot else "date"])


def _note(line):
    notes = []
    if line["prev_price"] is None:
        notes.append("Прошлая цена неизвестна" if line["prev_date"] else "Нет прошлой закупки")
    elif line.get("prev_count", 0) > 1:
        notes.append(
            f"Прошлая цена — средневзвешенная по накладным за одно время ({line['prev_count']})"
        )
    if line["prev_price"] == 0:
        notes.append("Прошлая цена 0 ₽, процент не рассчитан")
    for key, label in (("stock", "До прихода"), ("morning", "На 09:00")):
        reason = line.get(f"{key}_reason")
        if reason:
            notes.append(f"{label} — {STOCK_REASONS.get(reason, 'нет данных')}")
    return "\n".join(notes)


def _quantity(sheet, index, col, qty, formats):
    value = Decimal(qty)
    fmt = "whole" if value == value.to_integral_value() else "qty"
    sheet.write_number(index, col, float(value), formats[fmt])


def _detail(book, formats, group, title, subtitle, records):
    sheet = book.add_worksheet(group)
    headers = DETAIL_HEADERS
    widths = (37, 17, 15, 15, 15, 21, 15, 17, 7, 13, 16, 30, 26, 21, 20, 20, 20, 24, 16, 17, 43)
    if any(line.get("via") for line in records):
        headers += ("Через склад", "Накладная поставщика")
        widths += (28, 24)
    _frame(
        sheet,
        formats,
        title,
        subtitle,
        headers,
        widths,
    )
    sheet.freeze_panes(5, 1)
    if not records:
        sheet.write_string("A6", "Нет новых позиций")
        return (0, 0, 0, 0, 0)

    spend = higher = lower = Decimal(0)
    compared = 0
    for index, line in enumerate(records, start=5):
        row = index + 1
        spend += Decimal(line["cost"])
        diff = line["lot_delta"]
        if diff is not None:
            compared += 1
            higher += max(0, diff)
            lower += min(0, diff)

        sheet.write_string(index, 0, line["product"], formats["body"])
        for col, expr, cached, key in (
            (1, f"ROUND((K{row}*S{row}-T{row}*J{row})/S{row},2)", diff, "delta"),
            (2, f"D{row}/E{row}-1", line["percent"], "pct"),
            (3, f"K{row}/J{row}", line["price"], "money"),
            (4, f"T{row}/S{row}", line["prev_price"], "money"),
            (6, f"D{row}/F{row}-1", line["stock_percent"], "pct"),
        ):
            if cached is None:
                sheet.write_string(index, col, "—", formats["missing"])
            else:
                value = cached / 100 if key == "pct" else cached
                sheet.write_formula(index, col, f"={expr}", formats[key], float(value))
        for col, field, key in (
            (5, "stock_price", "money"),
            (7, "morning_amount", "qty"),
            (9, "qty", "qty"),
            (10, "cost", "money"),
            (18, "prev_qty", "qty"),
            (19, "prev_cost", "money"),
        ):
            if line[field] is None:
                sheet.write_string(index, col, "—", formats["missing"])
            elif key == "qty":
                _quantity(sheet, index, col, line[field], formats)
            else:
                sheet.write_number(index, col, float(line[field]), formats[key])
        sheet.write_string(index, 8, line["unit"], formats["unit"])
        sheet.write_string(index, 11, line["supplier"] or "Не указан", formats["body"])
        sheet.write_string(index, 12, line["store"], formats["body"])
        _invoice_link(sheet, index, 13, line["doc"], line["number"])
        _when(sheet, index, 14, line["stamp"], formats)
        _when(sheet, index, 15, line["prev_date"], formats)
        _when(sheet, index, 16, line["noticed"], formats)
        _when(sheet, index, 17, line["stock_as_of"], formats, snapshot=True)
        note = _note(line)
        if note:
            sheet.write_string(index, 20, note, formats["note"])
            sheet.set_row(index, 19 * sum(1 + len(t) // 36 for t in note.splitlines()))
        if line.get("via"):
            sheet.write_string(index, 21, line["via"], formats["body"])
            _invoice_link(sheet, index, 22, line["origin_doc"], line["origin_number"])

    end = 5 + len(records)
    sheet.autofilter(4, 0, end - 1, len(headers) - 1)
    _highlight(sheet, f"B6:C{end}", formats)
    _highlight(sheet, f"G6:G{end}", formats)
    return spend, compared, higher, lower, higher + lower


def _review(book, formats, venue, date_label, records):
    sheet = book.add_worksheet("На сверку")
    _frame(
        sheet,
        formats,
        "Поступления на сверку",
        f"{venue} · {date_label}",
        REVIEW_HEADERS,
        (37, 46, 28, 26, 30, 22, 24, 14, 7, 19, 19, 21, 21),
    )
    sheet.freeze_panes(5, 1)
    for index, line in enumerate(records, start=5):
        sheet.write_string(index, 0, line["product"])
        sheet.write_string(index, 1, line["reason"])
        sheet.write_string(index, 2, line["store"])
        sheet.write_string(index, 3, line["via"])
        sheet.write_string(index, 4, line.get("supplier") or "Требует сверки")
        _invoice_link(sheet, index, 5, line["doc"], line["number"])
        if line.get("origin_doc"):
            _invoice_link(sheet, index, 6, line["origin_doc"], line.get("origin_number"))
        qty = Decimal(line["qty"]) if line.get("qty") is not None else None
        cost = Decimal(line["cost"]) if line.get("cost") is not None else None
        if qty is not None:
            _quantity(sheet, index, 7, qty, formats)
        sheet.write_string(index, 8, line["unit"])
        if cost is not None:
            if qty is not None and qty > 0 and cost >= 0:
                sheet.write_number(index, 9, float(cost / qty), formats["money"])
            sheet.write_number(index, 10, float(cost), formats["money"])
        _when(sheet, index, 11, line["stamp"], formats)
        _when(sheet, index, 12, line["noticed"], formats)
    sheet.autofilter(4, 0, 4 + len(records), len(REVIEW_HEADERS) - 1)


def render_workbook(source, day):
    venue = source["venue"]
    grouped = defaultdict(list)
    for line in source["rows"]:
        grouped[_group(line["store"])].append(line)
    labels = ["Кухня", "Бар"]
    if "Другие склады" in grouped:
        labels.append("Другие склады")
    date_label = f"{day.day} {MONTHS[day.month - 1]} {day.year}"
    buffer = BytesIO()
    with Workbook(
        buffer,
        {
            "in_memory": True,
            "strings_to_formulas": False,
            "strings_to_urls": False,
            "remove_timezone": True,
        },
    ) as book:
        formats = _formats(book)
        summary = book.add_worksheet("Сводка")
        _frame(
            summary,
            formats,
            venue,
            f"Отклонения закупочных цен · {date_label}",
            SUMMARY_HEADERS,
            (29, 14, 13, 19, 20, 18, 18, 19),
        )
        group_totals = []
        for i, group in enumerate(labels, start=5):
            records = sorted(
                grouped[group],
                key=lambda r: (r["lot_delta"] is None, -(r["lot_delta"] or 0)),
            )
            stores = {r["store"] for r in records}
            title = next(iter(stores)) if len(stores) == 1 else group
            subtitle = f"{venue} · {date_label} · Остатки на 09:00 МСК"
            totals = _detail(book, formats, group, title, subtitle, records)
            invoices = len({r["doc"] for r in records})
            group_totals.append((invoices, len(records), *totals))
            summary.write_string(i, 0, title, formats["body"])
            summary.write_number(i, 1, invoices, formats["whole"])
            last = 5 + len(records)
            diffs = f"'{group}'!B6:B{last}"
            expressions = (
                f"COUNTA('{group}'!A6:A{last})",
                f"SUM('{group}'!K6:K{last})",
                f"COUNT({diffs})",
                f'SUMIF({diffs},">0",{diffs})',
                f'SUMIF({diffs},"<0",{diffs})',
                f"SUM({diffs})",
            )
            for col, (formula, value) in enumerate(
                zip(expressions, (len(records), *totals), strict=True), start=2
            ):
                style = formats["whole" if col in (2, 4) else "money" if col == 3 else "delta"]
                if col >= 5 and not totals[1]:
                    summary.write_string(i, col, "—", formats["missing"])
                elif records:
                    summary.write_formula(i, col, "=" + formula, style, float(value))
                else:
                    summary.write_number(i, col, 0, style)

        footer = 5 + len(labels)
        summary.write_string(footer, 0, venue, formats["total"])
        summary.write_number(footer, 1, len({r["doc"] for r in source["rows"]}), formats["total"])
        for col, letter in enumerate("CDEFGH", start=2):
            if col >= 5 and not any(row[3] for row in group_totals):
                summary.write_string(footer, col, "—", formats["total"])
                continue
            total = sum(row[col - 1] for row in group_totals)
            style = "total" if col in (2, 4) else "total_money" if col == 3 else "total_delta"
            summary.write_formula(
                footer, col, f"=SUM({letter}6:{letter}{footer})", formats[style], float(total)
            )
        _highlight(summary, f"H6:H{footer + 1}", formats)
        review_rows = source.get("review_rows", [])
        if review_rows:
            _review(book, formats, venue, date_label, review_rows)
            summary.write_url(
                footer + 2,
                0,
                "internal:'На сверку'!A1",
                string=f"Позиций на сверку · {len(review_rows)}",
            )
        elif not source["rows"]:
            text = (
                "В новых накладных нет позиций для отчёта."
                if source["direct_invoices"] or source.get("routed_invoices")
                else "Новых приходных накладных поставщиков нет."
            )
            summary.write_string(footer + 2, 0, text)
        if source["rows"]:
            summary.write_string(
                footer + 4 if review_rows else footer + 2,
                0,
                "Разница за партию рассчитана по прошлой цене на том же складе. "
                "Без прошлой цены учитывается только сумма закупки.",
                formats["subtitle"],
            )
    return buffer.getvalue()
