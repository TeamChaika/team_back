"""Scoped Revenue / Overview comparisons. Keep amounts and signs out of model arithmetic."""

import re
from decimal import Decimal

from app.web.assistant_answers import _number, _period
from app.web.assistant_periods import sales_scope, today_snapshot, with_alternative
from app.web.overview import change, comparison_bounds
from app.web.permissions import sections_for
from app.web.repository import serial

REVENUE_ACTION = """
Периоды, суммы и вклад всех заведений отобразит Dashboard. Ответь только одной практической
рекомендацией по данным sales_overview. Без заголовка, чисел, знаков процентов и списков.
Не придумывай причины. Если есть проверенная альтернатива, опирайся на неё.
"""


def revenue_question(question):
    # The built-in Dashboard prompt also works with providers omitting optional schema fields.
    return bool(
        re.fullmatch(
            r"(?:как изменилась |какая была |какая |динамика |изменение )?выручк[аи]"
            r"(?: по сети)? за (?:последни[ех] )?"
            r"(?:\d{1,2} д(?:ень|ня|ней)|семь дней|неделю)[?.!]*",
            " ".join(question.casefold().split()),
        )
    )


def _revenue(values):
    value = (values or {}).get("revenue")
    return Decimal(str(value)) if value is not None else None


def _venues(report, scope, comparable):
    result = []
    permitted = {str(key) for key in scope.ids}
    for venue in report.get("restaurants", []):
        key = str(venue.get("department_id") or "")
        if key and key not in permitted:
            continue
        label = " ".join((venue.get("department") or "").split())[:100]
        current = venue.get("totals") or {}
        value = _revenue(current)
        before = _revenue(venue.get("previous_totals"))
        delta = change(value, before) if comparable else change(None, None)
        result.append(
            {
                "department": label if label and label != key else "Без названия",
                "revenue": value,
                "previous_revenue": before,
                "cost_share": current.get("cost_share"),
                "markup": current.get("markup"),
                "revenue_delta": delta["absolute"],
                "revenue_change_pct": delta["percent"],
            }
        )
    return sorted(result, key=lambda r: (r["revenue_delta"] is None, -abs(r["revenue_delta"] or 0)))


def _project(data, scope, args):
    bundle, live = today_snapshot(data, scope, args)
    extra = {"compare": args.compare} if args.compare != "previous" else {}
    if bundle is not None:
        extra["live_bundle"] = bundle
    report = data.repo.overview(scope, args.start, args.end, "day", **extra)
    a, b = report["current"], report["previous"]
    prior_start, prior_end = comparison_bounds(args.start, args.end, args.compare)
    now, before = a.get("totals"), b.get("totals")

    def partial(period):
        return sorted(
            {
                str(r["date"])
                for r in period.get("partial_days", [])
                if str(r["date"]) != str(data.today)
            }
        )

    gaps, previous_gaps = partial(a), partial(b)
    issues = any(p.get("reconciliation_issues") for p in (a, b))
    complete, previous_complete = bool(a.get("complete")), bool(b.get("complete"))
    comparable = (
        complete
        and previous_complete
        and _revenue(now) is not None
        and _revenue(before) is not None
    )
    provisional = bool(live or gaps or previous_gaps or issues)
    changes = dict(report.get("changes") or {}) if complete and previous_complete else {}
    changes["revenue"] = (
        change(_revenue(now), _revenue(before)) if comparable else change(None, None)
    )
    venues = _venues(report, scope, comparable)
    return {
        "start": str(args.start),
        "end": str(args.end),
        "compare": args.compare,
        "previous_start": str(prior_start),
        "previous_end": str(prior_end),
        "current": now,
        "complete": complete,
        "previous": before,
        "previous_complete": previous_complete,
        "missing_dates": a.get("missing_dates", []),
        "previous_missing_dates": b.get("missing_dates", []),
        "coverage_gaps": gaps,
        "previous_coverage_gaps": previous_gaps,
        "requires_review": issues,
        "provisional": provisional,
        "live": live,
        "stale": bool(live and live["stale"]),
        "changes": changes,
        "venue_count": len(scope.ids),
        "restaurants": venues,
        "top_dishes": [
            {k: r.get(k) for k in ("dish_name", "quantity", "revenue", "change")}
            for r in report.get("top_dishes", [])[:5]
        ],
    }


def sales_summary(data, args):
    scope = sales_scope(data, args)
    result = with_alternative(args, lambda p: _project(data, scope, p), data.today)
    for key, r in (("Основной", result), ("Сопоставимый", result.get("alternative"))):
        if not r:
            continue
        overview = "overview" in sections_for(scope.user)
        path = "/?" if overview else "/sales?kind=daily&"
        href = path + f"start={r['start']}&end={r['end']}"
        if args.compare == "yoy" and overview:
            href += "&compare=yoy"
        data.source(
            {
                "kind": "link",
                "label": "Обзор продаж" if key == "Основной" else "Сопоставимый период",
                "href": href,
            }
        )
    return serial(result)


def _delta(amount, percent):
    value = _number(amount, True) + " ₽"
    return value + (" (" + _number(percent, True) + "%)" if percent is not None else "")


def _figures(r):
    current = _period(r)
    old = _period({"start": r["previous_start"], "end": r["previous_end"]})
    now, before = _revenue(r["current"]), _revenue(r["previous"])
    delta = r["changes"]["revenue"]
    lines = []
    if r.get("live"):
        meta = r["live"]
        origin = "iiko" if meta["source"] == "iiko_api" else "сохранённые данные"
        if meta.get("as_of_msk"):
            origin += " на " + meta["as_of_msk"] + " МСК"
        lines.append("Сегодняшний день ещё идёт, итог предварительный · " + origin + ".")
        if meta["stale"]:
            lines.append("Свежесть данных за сегодня не подтверждена.")
    if r["coverage_gaps"] or r["previous_coverage_gaps"]:
        days = r["previous_coverage_gaps"] + r["coverage_gaps"]
        lines.append("Предварительные данные за " + ", ".join(days) + ".")
    if r["requires_review"]:
        lines.append("Есть расхождения в отчётах iiko. Сравнение предварительное.")
    if delta["absolute"] is not None:
        lines.append(f"Выручка за {current} — {_number(now)} ₽. За {old} — {_number(before)} ₽.")
        lines.append("Изменение " + _delta(delta["absolute"], delta["percent"]) + ".")
        rows = r["restaurants"]
        if rows:
            lines.append(f"\nВклад заведений · с продажами {len(rows)} из {r['venue_count']}")
            for row in rows:
                detail = (
                    _delta(row["revenue_delta"], row["revenue_change_pct"])
                    if row["revenue_delta"] is not None
                    else "нет данных для сравнения"
                )
                lines.append(f"• {row['department']} · {detail}")
    else:
        for period, total, complete, missing in (
            (current, now, r["complete"], r["missing_dates"]),
            (old, before, r["previous_complete"], r["previous_missing_dates"]),
        ):
            if complete and total is not None:
                lines.append(f"Выручка за {period} — {_number(total)} ₽.")
            else:
                extra = " Пропуски за " + ", ".join(map(str, missing)) + "." if missing else ""
                lines.append(f"За {period} нет полных данных." + extra)
    return lines


def revenue_reply(report, advice):
    lines = _figures(report)
    if report.get("alternative"):
        lines.extend(
            ["\nСопоставимый период по загруженным данным", *_figures(report["alternative"])]
        )
    elif report.get("suggested_period"):
        lines.append(
            "Для сравнения можно проверить период "
            + _period(report["suggested_period"])
            + ". Его полнота пока не подтверждена."
        )
    suggestion = " ".join(advice.split())
    if suggestion and len(suggestion) <= 400 and not re.search(r"\d|[%₽]", suggestion):
        lines.append("\n" + suggestion)
    return "\n".join(lines)
