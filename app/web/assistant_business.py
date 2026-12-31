"""Small projections of the same P&L, personnel and shift reports used by Dashboard."""

from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

from app.web.assistant_periods import today_snapshot
from app.web.finance_ledger import FinanceLedger
from app.web.finance_routes import _finance_scope, _report
from app.web.indicators import IndicatorQuery
from app.web.overview import change
from app.web.telegram_shift import overview as shift_overview


def link(data, label, path, args):
    query = urlencode({"start": args.start, "end": args.end})
    data.source(
        {"kind": "link", "label": label, "href": path + ("&" if "?" in path else "?") + query}
    )


def _decimal(value):
    return None if value is None else Decimal(str(value))


def operating_result(data, args):
    granted = data.report_scope()
    allowed = set(granted.ids)
    venues = [v for v in granted.departments if v["id"] in allowed and v["type"] == "DEPARTMENT"]
    if args.venue.strip():
        venues = [
            v for v in venues if (v["name"] or "").casefold() == args.venue.strip().casefold()
        ]
        if len(venues) != 1:
            return {"error": "Уточните название одного доступного заведения."}
    if not venues:
        return {"error": "Нет доступных заведений для финансового отчёта."}
    scope = _finance_scope(replace(granted, selected=tuple(v["id"] for v in venues)))
    ledger = FinanceLedger(data.repo)

    def period(start, end):
        report = _report(scope, data.repo, ledger, data.live_sales, start, end)
        categories = report["by_category"]
        numbers = {
            k: report.get(k)
            for k in (
                "revenue",
                "cost",
                "gross_profit",
                "operating_profit",
                "complete",
                "provisional",
                "expenses",
                "direct_expenses",
                "allocated_expenses",
                "pending_expenses",
                "cash",
                "bank",
            )
        }
        if not categories:
            numbers["operating_profit"] = None
        return {
            **numbers,
            "start": str(start),
            "end": str(end),
            "expenses_recorded": bool(categories),
            "by_category": [
                {"category": r["category_name"], "amount": r["amount"]} for r in categories
            ],
        }

    current = period(args.start, args.end)
    previous = period(
        args.start - (args.end - args.start) - timedelta(days=1), args.start - timedelta(days=1)
    )
    differences = {
        k: change(_decimal(current[k]), _decimal(previous[k]))
        for k in ("revenue", "cost", "gross_profit", "operating_profit", "expenses")
    }
    if not current["expenses_recorded"] or not previous["expenses_recorded"]:
        differences["expenses"] = change(None, None)
    before = {r["category"]: Decimal(r["amount"]) for r in previous["by_category"]}
    after = {r["category"]: Decimal(r["amount"]) for r in current["by_category"]}
    categories = [
        {"category": name, "change": after.get(name, 0) - before.get(name, 0)}
        for name in sorted(before.keys() | after.keys())
    ]
    for part in (current, previous):
        part["by_category"].sort(key=lambda r: Decimal(r["amount"]), reverse=True)
        part["omitted_categories"] = max(0, len(part["by_category"]) - 20)
        part["by_category"] = part["by_category"][:20]
    link(data, "Прибыли и убытки", "/profit-loss", args)
    return {
        "venue": venues[0]["name"] if len(venues) == 1 else None,
        "venue_count": len(venues),
        "current": current,
        "previous": previous,
        "changes": differences,
        "category_changes": sorted(categories, key=lambda r: abs(r["change"]), reverse=True)[:15]
        if current["expenses_recorded"] and previous["expenses_recorded"]
        else None,
    }


def _team(data, args, scope):
    key = args.start, args.end, tuple(scope.ids)
    if key not in data.teams:
        bundle, live = today_snapshot(data, scope, args)
        extra = {"live_bundle": bundle} if bundle is not None else {}
        report = data.repo.sales(scope, "waiters", args.start, args.end, **extra)
        report = {**report, "live": live}
        groups = defaultdict(list)
        for row in report["rows"]:
            waiter = row["dimensions"].get("OrderWaiter.Name")
            groups[(row["department_id"], waiter)].append(row)
        rows = []
        for (venue_id, waiter), group in groups.items():
            totals = {}
            for metric in ("checks", "guests", "revenue", "discount", "return_sum"):
                amounts = [_decimal(row.get(metric)) for row in group]
                totals[metric] = sum(amounts) if None not in amounts else None
            checks = totals["checks"]
            average = (
                totals["revenue"] / checks
                if totals["revenue"] is not None and checks and checks > 0
                else None
            )
            rows.append(
                {
                    "_venue_id": venue_id,
                    "department": group[0].get("department"),
                    "waiter": waiter,
                    "average_check": average,
                    **totals,
                }
            )
        data.teams[key] = (report, rows)
    report, rows = data.teams[key]
    if args.venue.strip():
        rows = [
            r for r in rows if (r["department"] or "").casefold() == args.venue.strip().casefold()
        ]
    return report, rows


def team_sales(data, args, scope):
    report, rows = _team(data, args, scope)
    link(data, "Продажи по официантам", "/sales?kind=waiters", args)
    rows = [r for r in rows if args.waiter.casefold() in (r["waiter"] or "").casefold()]
    rows.sort(
        key=lambda r: (
            r[args.metric] is None,
            (r[args.metric] or 0) * (1 if args.ascending else -1),
        )
    )
    return {
        "start": args.start,
        "end": args.end,
        "complete": report["complete"],
        "provisional": bool(
            report["live"] or report.get("partial_days") or report.get("reconciliation_issues")
        ),
        "live": report["live"],
        "stale": bool(report["live"] and report["live"]["stale"]),
        "coverage_gaps": [
            str(r["date"])
            for r in report.get("partial_days", [])
            if str(r["date"]) != str(data.today)
        ],
        "missing_dates": report.get("missing_dates", []),
        "total_matches": len(rows),
        "employees": [{k: v for k, v in row.items() if k != "_venue_id"} for row in rows[:20]],
        "omitted": max(0, len(rows) - 20),
    }


def waiter_metrics(data, args, scope):
    # A name alone is ambiguous when it occurs in multiple restaurants.
    report, rows = _team(data, args, scope)
    matches = [r for r in rows if (r["waiter"] or "").casefold() == args.waiter.casefold()]
    if not report["complete"]:
        return {
            "complete": False,
            "start": args.start,
            "end": args.end,
            "missing_dates": report.get("missing_dates", []),
        }
    if len(matches) != 1:
        return {"error": "Нет полного отчёта или однозначного совпадения. Уточните официанта."}
    waiter = matches[0]
    query = IndicatorQuery(start=args.start, end=args.end, filters={"waiter": [waiter["waiter"]]})
    venue = next((v for v in scope.ids if str(v) == str(waiter["_venue_id"])), None)
    if venue is None:
        return {"error": "Заведение недоступно."}
    scoped = data.repo.scope(data.scope.user["id"], venue)
    response = data.indicators.get(scoped, query)
    link(data, "Показатели по официанту", "/indicators", args)
    if response["status"] != "ready":
        return {"status": response["status"], "error": "Показатели ещё не готовы. Повторите позже."}
    totals = response["current"]["totals"]
    return {
        "waiter": waiter["waiter"],
        "department": waiter["department"],
        "start": args.start,
        "end": args.end,
        "as_of": response.get("observed_at"),
        "complete": not response["current"].get("partial"),
        "partial": response["current"].get("partial"),
        "stale": response.get("stale", False),
        **{
            k: totals.get(k)
            for k in (
                "revenue",
                "checks",
                "average_check",
                "discount",
                "discount_percent",
                "return_sum",
            )
        },
    }


def shift_summary(payload):
    projection = shift_overview(payload)
    items = []
    for row in projection["venues"]:
        item = {"name": row["name"]}
        for kind in ("open", "closed"):
            part = row[kind]
            item[kind] = {
                k: part.get(k)
                for k in ("asOf", "count", "total", "discount", "complete", "state", "expired")
            }
        items.append(item)
    result = {"business_day": projection["day"], "venues": items}
    for kind in ("open", "closed"):
        valid = [
            item[kind]
            for item in items
            if item[kind]["complete"] and item[kind]["state"] == "ok" and not item[kind]["expired"]
        ]
        complete = bool(items) and len(valid) == len(items)
        summary = {"expected": len(items), "covered": len(valid), "complete": complete}
        for field in ("count", "total", "discount"):
            values = [entry[field] for entry in valid]
            value = sum(values) if values and None not in values else None
            summary["visible_" + field] = value
            summary[field] = value if complete else None
        result[kind] = summary
    return result
