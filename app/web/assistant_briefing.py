"""Today's owner priorities from existing local reports. No automatic provider calls."""

from datetime import datetime, timedelta
from decimal import Decimal

from fastapi import HTTPException
from psycopg import Error as DatabaseError

from app.web.action_center import _negative_stock, _pending_documents, _price_increases
from app.web.coverage import ZONE
from app.web.permissions import finance_level, sections_for


def briefing_allowed(scope):
    return finance_level(scope.user) == "owner" and "overview" in sections_for(scope.user)


def _number(value):
    return f"{Decimal(str(value)):,.2f}".replace(",", " ").replace(".", ",")


def daily_briefing(data):
    if not briefing_allowed(data.scope):
        raise HTTPException(403, "Сводка доступна только владельцу с доступом к обзору.")
    now = datetime.now(ZONE)
    day = now.date() - timedelta(days=1)
    scope = data.report_scope()
    allowed = set(sections_for(scope.user))
    items = []

    def add(text, href, priority=False):
        items.append({"text": text, "href": href, "priority": priority})

    def read_section(title, href, load):
        try:
            load()
        except (DatabaseError, HTTPException, TimeoutError) as error:
            if isinstance(error, HTTPException) and error.status_code in {401, 403, 409}:
                raise
            add(title + " · данные временно недоступны", href, True)

    overview_url = f"/?start={day}&end={day}"

    def sales():
        report = data.repo.overview(scope, day, day, "day")
        current = report["current"]
        value = (current.get("totals") or {}).get("revenue")
        if not current.get("complete") or current.get("partial_days") or value is None:
            add("Продажи за вчера загружены не полностью", overview_url, True)
            return
        if current.get("reconciliation_issues"):
            add("Продажи за вчера требуют сверки", overview_url, True)
            return
        previous = report.get("previous", {})
        if (
            previous.get("complete") is False
            or previous.get("partial_days")
            or previous.get("reconciliation_issues")
        ):
            add("Вчера · выручка " + _number(value) + " ₽. Нет надёжного сравнения", overview_url)
            return
        delta = (report.get("changes", {}).get("revenue") or {}).get("percent")
        label = "Вчера · выручка " + _number(value) + " ₽"
        if delta is not None:
            label += f" ({Decimal(str(delta)):+.1f}% ко дню ранее)".replace(".", ",")
        add(label, overview_url, delta is not None and Decimal(str(delta)) < 0)
        declines = [
            (Decimal(str(change)), r["department"])
            for r in report.get("restaurants", [])
            if (change := (r.get("changes", {}).get("revenue") or {}).get("percent")) is not None
            and Decimal(str(change)) < 0
            and r.get("department")
        ]
        if declines:
            percentage, name = min(declines)
            percent = f"{percentage:.1f}".replace(".", ",")
            add(f"{name} · выручка за вчера {percent}% ко дню ранее", overview_url, True)

    def prices():
        for row in _price_increases(data.repo, scope)[:2]:
            add(
                f"{row['product']} · {row['store']} · +{_number(row['lot_delta'])} ₽ "
                "на партию к прошлой цене",
                f"/purchase-prices?kind=warehouse&sort=lot_desc&product={row['product_id']}"
                f"&store={row['store_id']}",
                True,
            )

    def stock():
        value = _negative_stock(data.repo, scope)
        if value["count"]:
            add(f"Отрицательных остатков · {value['count']}", "/balances", True)

    def documents():
        pending = _pending_documents(data.documents, scope, allowed)
        for key, label in (("transfers", "Перемещения"), ("writeoffs", "Списания")):
            if pending[key + "_available"] and pending[key]:
                add(f"{label} · ждут вашего решения {pending[key]}", "/" + key, True)

    read_section("Продажи", overview_url, sales)
    if "purchase-prices" in allowed:
        read_section("Закупки", "/purchase-prices", prices)
    if "balances" in allowed:
        read_section("Остатки", "/balances", stock)
    if data.documents is not None and {"writeoffs", "transfers"} & allowed:
        read_section("Документы", "/", documents)
    return {"day": str(day), "generated_at": now.isoformat(), "items": items}
