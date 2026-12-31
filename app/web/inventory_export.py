"""Download the same authorized snapshot as the inventory workspace."""

from io import BytesIO

import xlsxwriter

from app.web.inventory_model import totals
from app.web.inventory_service import turnover


def workbook(report, expenses):
    buffer = BytesIO()
    with xlsxwriter.Workbook(
        buffer, {"constant_memory": True, "strings_to_urls": False, "strings_to_formulas": False}
    ) as book:
        title = book.add_format({"font_size": 15, "bold": True, "font_color": "#104653"})
        head = book.add_format(
            {
                "bold": True,
                "font_color": "white",
                "bg_color": "#124557",
                "valign": "vcenter",
                "text_wrap": True,
            }
        )
        styles = {}
        for i, bg in enumerate(("#FFFFFF", "#EDF6F4")):
            for k, fmt in (
                ("t", "General"),
                ("q", "#,##0.000;[Red]-#,##0.000;0.000"),
                ("r", "#,##0.00;[Red]-#,##0.00;0.00"),
                ("p", "0.00%"),
            ):
                styles[i, k] = book.add_format(
                    {"num_format": fmt, "bg_color": bg, "valign": "vcenter"}
                )

        def sheet(name, cols, records, note):
            ws = book.add_worksheet(name)
            ws.hide_gridlines(2)
            ws.freeze_panes(4, 2)
            ws.set_row(0, 27)
            ws.set_row(3, 30)
            ws.merge_range(
                0,
                0,
                0,
                len(cols) - 1,
                f"{name}   /   {report['start']} — {report['end']}     ·     iiko",
                title,
            )
            ws.merge_range(1, 0, 1, len(cols) - 1, note)
            for i, (label, width, _) in enumerate(cols):
                ws.set_column(i, i, width)
                ws.write(3, i, label, head)
            r = 3
            for r, values in enumerate(records, 4):
                ws.set_row(r, 19)
                for j, (v, (_, _, kind)) in enumerate(zip(values, cols, strict=True)):
                    if v is not None and kind in ("q", "r"):
                        v = v / (1000 if kind == "q" else 100)
                    ws.write(r, j, v, styles[r % 2, kind])
            if r > 3:
                ws.autofilter(3, 0, r, len(cols) - 1)

        groups = report["groups"]
        base = [("Заведение", 24, "t"), ("Отдел", 14, "t")]
        item = [("Товар", 49, "t"), ("Артикул", 15, "t"), ("Ед.", 9, "t")]
        sign = [("Недостачи, ₽", 19, "r"), ("Излишки, ₽", 19, "r")]

        def summary(rows):
            for g in rows:
                value = turnover(expenses, g)
                yield [
                    g["venue"],
                    g["side"],
                    g["docs"],
                    g["dv"],
                    g["sv"],
                    g["matched"],
                    g["residual"],
                    g["loss"],
                    value,
                    g["loss"] / value if value and value > 0 else None,
                    g["remaining"],
                    g["regular"],
                ]

        sheet(
            "По отделам",
            base
            + [("Документов", 14, "t")]
            + sign
            + [
                ("Зачтено, ₽", 18, "r"),
                ("Без нехватки, ₽", 16, "r"),
                ("Итог, ₽", 18, "r"),
                ("Товарный расход, ₽", 22, "r"),
                ("Доля", 13, "p"),
                ("Регулярных после зачёта", 20, "t"),
                ("Сумма регулярных, ₽", 22, "r"),
            ],
            summary(groups),
            "После зачёта внутри артикула, единицы, заведения и отдела. Регулярные — от 3 месяцев. "
            "Пустая доля — нет подтверждённого расхода.",
        )
        sheet(
            "Месяцы",
            base
            + [("Месяц", 14, "t"), ("Документов", 14, "t")]
            + sign
            + [("Регулярные до зачёта, ₽", 23, "r"), ("Товаров с недостачей", 17, "t")],
            (
                [
                    g["venue"],
                    g["side"],
                    m["month"],
                    len(m["documents"]),
                    *(
                        [m["dv"], m["sv"], m["regular"], m["lack"]]
                        if m["documents"]
                        else [None] * 4
                    ),
                ]
                for g in groups
                for m in g["months"]
            ),
            "В месяце показаны суммы до зачёта. Пустые суммы означают отсутствие корректировок.",
        )
        sheet(
            "Товары",
            base
            + item
            + [
                ("Месяцев", 13, "t"),
                ("Подряд", 12, "t"),
                ("Месяцы нехватки", 48, "t"),
                ("Не хватило", 16, "q"),
                ("Излишек", 16, "q"),
                ("Баланс", 16, "q"),
            ]
            + sign
            + [("Итог, ₽", 18, "r")],
            (
                [
                    g["venue"],
                    g["side"],
                    t["name"],
                    t["code"],
                    t["unit"],
                    t["count"],
                    t["streak"],
                    ", ".join(t["months"]),
                    t["dq"],
                    t["sq"],
                    t["q"],
                    t["dv"],
                    t["sv"],
                    t["loss"],
                ]
                for g in groups
                for t in g["items"]
            ),
            "Внутри отдела товары идут по убыванию итога. Отрицательный баланс означает излишек.",
        )
        sheet(
            "Документы",
            base
            + item
            + [
                ("Склад", 30, "t"),
                ("Дата", 15, "t"),
                ("Документ", 17, "t"),
                ("Вид", 15, "t"),
                ("Количество", 16, "q"),
                ("Сумма, ₽", 16, "r"),
            ],
            (
                [
                    g["venue"],
                    g["side"],
                    t["name"],
                    t["code"],
                    t["unit"],
                    e["store"],
                    e["day"],
                    e["doc"],
                    "Недостача" if e["qty"] > 0 else "Излишек",
                    abs(e["qty"]),
                    abs(e["value"]),
                ]
                for g in groups
                for t in g["items"]
                for e in t["lines"]
            ),
            "Проведённые корректировки iiko. Количество и стоимость по модулю.",
        )

        def candidates():
            for g in groups:
                for p in g["pairs"]:
                    a, b = g["items"][p["a"]], g["items"][p["b"]]
                    for day, no, store in p["docs"]:
                        yield [
                            g["venue"],
                            g["side"],
                            a["name"],
                            a["code"],
                            b["name"],
                            b["code"],
                            day,
                            no,
                            store,
                        ]

        sheet(
            "Пары",
            base
            + [
                ("Недостача", 44, "t"),
                ("Артикул 1", 15, "t"),
                ("Излишек", 44, "t"),
                ("Артикул 2", 15, "t"),
                ("Дата", 15, "t"),
                ("Документ", 16, "t"),
                ("Склад", 30, "t"),
            ],
            candidates(),
            "Для проверки возможной пересортицы. Разные артикулы между собой не зачтены.",
        )
        sheet(
            "Расход",
            base
            + [
                ("Склад", 30, "t"),
                ("Себестоимость продаж, ₽", 22, "r"),
                ("Списания, ₽", 19, "r"),
                ("Реализация", 23, "t"),
            ],
            (
                [
                    s["venue"],
                    s["side"],
                    s["name"],
                    row.get("sale"),
                    row.get("write"),
                    "Нет данных"
                    if row.get("observed") is None
                    else "Есть"
                    if row["observed"]
                    else "Не найдена",
                ]
                for s in report["stores"]
                if (row := expenses.get(s["id"]))
            ),
            "По складам с инвентаризациями. Перемещения исключены. "
            "Пустая оценка — нет подтверждения.",
        )

        def venues():
            for venue in dict.fromkeys(g["venue_id"] for g in groups):
                rows = [g for g in groups if g["venue_id"] == venue]
                yield dict(
                    venue=rows[0]["venue"],
                    side="Выборка",
                    docs=sum(g["docs"] for g in rows),
                    stores=[k for g in rows for k in g["stores"]],
                    **totals([t for g in rows for t in g["items"]]),
                )

        sheet(
            "Заведения",
            base
            + [("Документов", 14, "t")]
            + sign
            + [
                ("Зачтено, ₽", 18, "r"),
                ("Без нехватки, ₽", 16, "r"),
                ("Итог, ₽", 18, "r"),
                ("Товарный расход, ₽", 22, "r"),
                ("Доля", 13, "p"),
                ("Регулярных после зачёта", 20, "t"),
                ("Сумма регулярных, ₽", 22, "r"),
            ],
            summary(venues()),
            "По выбранным складам и отделам. Зачёта между кухней и баром нет.",
        )
    return buffer.getvalue()
