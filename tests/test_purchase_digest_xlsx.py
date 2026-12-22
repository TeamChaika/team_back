from datetime import date
from decimal import Decimal
from io import BytesIO
from uuid import UUID
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from app.purchase_digest_xlsx import render_workbook


def cells(book, part):
    sheet = ET.fromstring(book.read(f"xl/worksheets/sheet{part}.xml"))
    strings = [s.findtext("{*}t") for s in ET.fromstring(book.read("xl/sharedStrings.xml"))]
    result = {}
    for cell in sheet.findall(".//{*}c"):
        value = cell.findtext("{*}v")
        result[cell.get("r")] = strings[int(value)] if cell.get("t") == "s" else value
    return result, sheet


def record(number, store, cost):
    price = Decimal(cost) / 2
    return {
        "doc": str(UUID(int=number)),
        "number": str(number),
        "product": "=FAKE()",
        "supplier": "Условный поставщик",
        "unit": "кг",
        "store": store,
        "qty": "2",
        "cost": cost,
        "prev_qty": "4",
        "prev_cost": "12",
        "prev_date": "2025-12-29T09:00:00",
        "prev_price": Decimal("3"),
        "prev_count": 1,
        "price": price,
        "lot_delta": Decimal(cost) - 6,
        "percent": (price / 3 - 1) * 100,
        "stock_price": Decimal("6"),
        "stock_percent": (price / 6 - 1) * 100,
        "stock_as_of": "2026-01-01T08:59:59",
        "morning_amount": Decimal("3.125"),
        "morning_at": "2026-01-07T09:00:00+03:00",
        "stamp": "2026-01-01T09:00:00+03:00",
        "noticed": "2026-01-06T10:00:00",
    }


def test_mixed_invoice_is_counted_once_with_cached_prices_and_actual_warehouses():
    rows = [
        record(1, "Цех Пицца", "9"),
        record(1, "Бар", "4"),
        record(2, "Общий склад", "6"),
    ]
    with ZipFile(
        BytesIO(
            render_workbook(
                {"venue": "Пример", "rows": rows, "direct_invoices": 2}, date(2026, 1, 7)
            )
        )
    ) as book:
        sheets = ET.fromstring(book.read("xl/workbook.xml")).findall("{*}sheets/{*}sheet")
        assert [s.get("name") for s in sheets] == ["Сводка", "Кухня", "Бар", "Другие склады"]
        summary, _ = cells(book, 1)
        assert summary["A2"] == "Пример"
        assert summary["A3"].endswith("7 января 2026")
        assert [float(summary[f"{col}9"]) for col in "BCDEFGH"] == [2, 3, 19, 3, 3, -2, 1]
        for index, row in enumerate(rows, start=2):
            details, sheet = cells(book, index)
            assert details["A6"] == "=FAKE()"
            assert sheet.find(".//{*}c[@r='A6']/{*}f") is None
            assert details["M6"] == row["store"]
            assert details["L6"] == row["supplier"]
            assert details["N6"] == "№" + row["number"]
            assert 4.9 < float(details["Q6"]) - float(details["O6"]) < 5.1
            assert float(details["O6"]) - float(details["P6"]) == 3
            assert float(details["R6"]) < float(details["O6"])
            assert float(details["E6"]) == 3
            assert float(details["F6"]) == 6
            assert float(details["H6"]) == 3.125
            assert "09:00" in details["H5"] and "7 января 2026" in details["A3"]
            assert not any("сети" in str(label) for label in details.values())
            assert sheet.find(".//{*}c[@r='B6']/{*}f") is not None
            assert sheet.find("{*}autoFilter").get("ref") == "A5:U6"
            links = ET.fromstring(book.read(f"xl/worksheets/_rels/sheet{index}.xml.rels"))
            assert links[0].get("Target") == "https://dashboard.chaika.team/invoices/" + row["doc"]


def test_zero_receipts_and_no_eligible_items_are_distinguishable():
    for direct, message in (
        (0, "Новых приходных накладных поставщиков нет."),
        (1, "В новых накладных нет позиций для отчёта."),
    ):
        with ZipFile(
            BytesIO(
                render_workbook(
                    {"venue": "Пример", "rows": [], "direct_invoices": direct}, date(2026, 1, 7)
                )
            )
        ) as book:
            summary, _ = cells(book, 1)
            assert summary["A10"] == message
            assert summary["H8"] == "—"
            assert cells(book, 2)[0]["A6"] == cells(book, 3)[0]["A6"]


def test_routed_purchase_uses_external_cost_and_opens_both_invoices():
    origin = str(UUID(int=51))
    row = {
        **record(3, "Склад Бар", "12"),
        "via": "Закупочный склад",
        "origin_doc": origin,
        "origin_number": "ВХ-51",
    }
    source = {"venue": "Ресторан", "rows": [row], "direct_invoices": 0, "routed_invoices": 1}
    with ZipFile(BytesIO(render_workbook(source, date(2026, 1, 7)))) as book:
        details, sheet = cells(book, 3)
        assert details["L6"] == row["supplier"]
        assert details["N5"] == "Приходная заведения"
        assert details["N6"] == "№3"
        assert details["V6"] == row["via"]
        assert details["W6"] == "№ВХ-51"
        assert float(details["D6"]) == 6
        assert sheet.find("{*}autoFilter").get("ref") == "A5:W6"
        links = ET.fromstring(book.read("xl/worksheets/_rels/sheet3.xml.rels"))
        assert [link.get("Target").rsplit("/", 1)[-1] for link in links] == [row["doc"], origin]
        summary, _ = cells(book, 1)
        assert [float(summary[f"{col}8"]) for col in "BCD"] == [1, 1, 12]


def test_warehouse_prices_are_independent_and_lot_deltas_sort_missing_values_last():
    first = {
        **record(1, "Кухня", "20"),
        "prev_date": None,
        "prev_price": None,
        "prev_qty": None,
        "prev_cost": None,
        "prev_count": 0,
        "lot_delta": None,
        "percent": None,
    }
    fall = {
        **record(2, "Кухня", "4"),
        "stock_price": None,
        "stock_percent": None,
        "stock_reason": "nonpositive",
        "morning_amount": Decimal("0"),
    }
    rise = {
        **record(3, "Кухня", "9"),
        "prev_count": 2,
        "morning_amount": None,
        "morning_reason": "missing",
        "morning_at": None,
    }
    flat = {
        **record(4, "Кухня", "6"),
        "stock_price": None,
        "stock_percent": None,
        "stock_reason": "stale",
        "stock_as_of": None,
        "morning_amount": Decimal("-0.4"),
    }
    source = {"venue": "Пример", "rows": [first, fall, rise, flat], "direct_invoices": 4}
    with ZipFile(BytesIO(render_workbook(source, date(2026, 1, 7)))) as book:
        rows, sheet = cells(book, 2)
        assert [rows[f"N{i}"] for i in range(6, 10)] == ["№3", "№4", "№2", "№1"]
        assert [float(rows[f"{col}6"]) for col in "BCDEFG"] == [3, 0.5, 4.5, 3, 6, -0.25]
        assert rows["H6"] == "—" and "09:00" in rows["U6"] and "2" in rows["U6"]
        assert float(rows["B7"]) == 0 and float(rows["H7"]) == -0.4
        assert rows["F7"] == rows["G7"] == "—"
        assert float(rows["H8"]) == 0 and rows["F8"] == rows["G8"] == "—"
        assert rows["B9"] == rows["C9"] == rows["E9"] == "—"
        assert float(rows["F9"]) == 6 and float(rows["G9"]) > 0
        for ref in ("B9", "C9", "E9", "G7", "G8"):
            assert sheet.find(f".//{{*}}c[@r='{ref}']/{{*}}f") is None
        summary, _ = cells(book, 1)
        assert [float(summary[f"{col}8"]) for col in "BCDEFGH"] == [4, 4, 39, 3, 3, -2, 1]


def test_first_receipt_not_dropped_or_counted_as_a_zero_change():
    item = {
        **record(1, "Бар", "20"),
        "prev_date": None,
        "prev_price": None,
        "prev_qty": None,
        "prev_cost": None,
        "prev_count": 0,
        "lot_delta": None,
        "percent": None,
        "morning_amount": None,
        "stock_price": None,
        "stock_percent": None,
        "morning_reason": "unit_mismatch",
        "stock_reason": "unit_mismatch",
    }
    source = {"venue": "Пример", "rows": [item], "direct_invoices": 1}
    with ZipFile(BytesIO(render_workbook(source, date(2026, 1, 7)))) as book:
        rows, _ = cells(book, 3)
        assert float(rows["D6"]) == 10 and rows["N6"] == "№1"
        assert rows["B6"] == rows["F6"] == rows["H6"] == "—"
        assert "единиц" in rows["U6"].lower()
        summary, _ = cells(book, 1)
        assert [float(summary[f"{col}8"]) for col in "BCDE"] == [1, 1, 20, 0]
        assert all(summary[f"{col}8"] == "—" for col in "FGH")


def test_zero_previous_price_has_a_lot_change_without_dividing_by_zero():
    item = {
        **record(1, "Бар", "32.84"),
        "prev_price": Decimal(0),
        "prev_cost": "0",
        "lot_delta": Decimal("32.84"),
        "percent": None,
    }
    source = {"venue": "Пример", "rows": [item], "direct_invoices": 1}
    with ZipFile(BytesIO(render_workbook(source, date(2026, 1, 7)))) as book:
        rows, sheet = cells(book, 3)
        assert float(rows["B6"]) == 32.84 and float(rows["E6"]) == 0
        assert rows["C6"] == "—" and sheet.find(".//{*}c[@r='C6']/{*}f") is None


def test_review_sheet_separates_unresolved_and_inconsistent_receipts():
    no_match = {
        **record(3, "Склад Бар", "130"),
        "supplier": None,
        "via": "=Проверка()",
        "reason": "Исходная накладная не найдена",
    }
    no_history = {
        **record(4, "Кухня", "0"),
        "qty": "0",
        "via": "Закупочный склад",
        "origin_doc": str(UUID(int=55)),
        "origin_number": "ВХ-55",
        "reason": "Некорректная сумма или количество",
    }
    source = {
        "venue": "Ресторан",
        "rows": [],
        "direct_invoices": 0,
        "routed_invoices": 2,
        "review_rows": [no_match, no_history],
    }
    with ZipFile(BytesIO(render_workbook(source, date(2026, 1, 7)))) as book:
        sheets = ET.fromstring(book.read("xl/workbook.xml")).findall("{*}sheets/{*}sheet")
        assert [s.get("name") for s in sheets] == ["Сводка", "Кухня", "Бар", "На сверку"]
        summary, summary_xml = cells(book, 1)
        assert "2" in summary["A10"]
        assert summary_xml.find(".//{*}hyperlink[@ref='A10']").get("location") == "'На сверку'!A1"
        assert [float(summary[f"{col}8"]) for col in "BCDE"] == [0] * 4
        assert all(summary[f"{col}8"] == "—" for col in "FGH")
        detail, sheet = cells(book, 4)
        assert detail["B6"] == no_match["reason"]
        assert detail["D6"] == no_match["via"]
        assert sheet.find(".//{*}c[@r='D6']/{*}f") is None
        assert detail["E6"] == "Требует сверки"
        assert detail["F6"] == "№3"
        assert "G6" not in detail
        assert float(detail["J6"]) == 65
        assert float(detail["K6"]) == 130
        assert detail["B7"] == no_history["reason"]
        assert detail["E7"] == no_history["supplier"]
        assert detail["G7"] == "№ВХ-55"
        assert "J7" not in detail
