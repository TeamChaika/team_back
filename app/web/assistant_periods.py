"""Moscow reporting days and bounded, explicit alternatives for incomplete comparisons."""

import re
from datetime import date, datetime, timedelta

from fastapi import HTTPException

from app.web.coverage import ZONE

DAY = timedelta(days=1)
_ROLLING = re.compile(
    r"\b(?:последни[ех]|прошедши[ех]|за)\s+(?P<count>\d{1,3}|семь)\s+"
    r"(?:(?:заверш[её]нн|полн|закрыт)ых\s+)?(?:дней|дня|день|суток)\b"
    r"|\b(?:последн(?:юю|ей)|за)\s+недел[юи]\b"
)
_DATED = re.compile(
    r"\b\d{1,4}[./-]\d{1,2}\b|\b\d{1,2}\s+(?:янв|фев|мар|апр|мая|июн|июл|авг|сен|окт|ноя|дек)"
    r"|\b(?:начиная|позавчера|прошлую неделю|календарн\w*|с понедельника)\b"
)


def rolling_window(today, days=7, *, include_today=False):
    end = today if include_today else today - DAY
    return end - DAY * (days - 1), end


def requested_window(question, today):
    text = " ".join(question.casefold().split())
    matches = list(_ROLLING.finditer(text))
    if len(matches) != 1 or _DATED.search(text):
        return None
    count = matches[0]["count"]
    days = 7 if count in (None, "семь") else int(count)
    if not 1 <= days <= 31:
        return None
    include = "сегодня" in text and not re.search(
        r"без\s+(?:уч[её]та\s+)?сегодня|не (?:включая|учитывая) сегодня|исключая сегодня|по вчера",
        text,
    )
    return rolling_window(today, days, include_today=include)


def normalize_period(args, window, today):
    # Keep explicit dates and separate historical queries made during a comparison.
    if not window or not hasattr(args, "end") or args.end not in {today, today - DAY}:
        return args
    if args.start > args.end or (args.end - args.start).days >= 31:
        return args
    return args.model_copy(update={"start": window[0], "end": window[1]})


def sales_scope(data, args):
    scope = data.scope
    if (
        args.end == data.today
        and data.live_sales is not None
        and not scope.warehouse_restricted
        and not scope.selection_ids
        and hasattr(data.repo, "implicit_report_scope")
    ):
        try:
            return data.repo.implicit_report_scope(scope, sync_only=True, include_archived=False)
        except HTTPException as error:
            if error.status_code != 423:
                raise
    return data.report_scope()


def today_snapshot(data, scope, args):
    """Use the Overview cache. Do not send the raw manifest or service errors to the model."""
    if args.end != data.today:
        return None, None
    saved = {"source": "stored", "stale": True}
    if scope.warehouse_restricted:
        return None, {"source": "warehouse", "stale": True}
    if data.live_sales is None:
        return None, saved
    try:
        bundle, meta = data.live_sales.get(scope)
    except HTTPException as error:
        if error.status_code not in (423, 503):
            raise
        return None, saved
    if not bundle or str(bundle["manifest"]["business_date"]) != str(data.today):
        return None, saved
    live = {"source": "iiko_api", "stale": bool(meta.get("stale"))}
    if meta.get("observed_at"):
        observed = datetime.fromisoformat(str(meta["observed_at"]))
        if observed.tzinfo:
            live["as_of_msk"] = observed.astimezone(ZONE).strftime("%H:%M")
    return bundle, live


def needs_alternative(report):
    if report.get("error"):
        return False
    return any(
        item.get("complete") is False
        or item.get("previous_complete") is False
        or item.get("partial")
        or item.get("stale")
        or item.get("coverage_gaps")
        or item.get("previous_coverage_gaps")
        or item.get("unknown_cost")
        for item in (report, report.get("current") or {}, report.get("previous") or {})
    )


def with_alternative(args, read, today):
    """At most one extra report, same scope, method and duration. Never relabel a replacement."""
    result = read(args)
    if not needs_alternative(result):
        return result
    boundary = min(args.end, today)
    for key in (
        "missing_dates",
        "previous_missing_dates",
        "coverage_gaps",
        "previous_coverage_gaps",
    ):
        for gap in result.get(key, ()):
            day = date.fromisoformat(str(gap))
            if key.startswith("previous_") and getattr(args, "compare", None) == "yoy":
                day = day.replace(
                    year=day.year + 1, day=28 if (day.month, day.day) == (2, 29) else day.day
                )
            boundary = min(boundary, day)
    end = boundary - DAY
    start = end - (args.end - args.start)
    if start.year < 2001:
        return result
    trial = args.model_copy(update={"start": start, "end": end})
    result["suggested_period"] = {"start": str(start), "end": str(end)}
    try:
        alt = read(trial)
    except HTTPException as error:
        if error.status_code not in (413, 423, 503, 504):
            raise
        return result
    if (
        not alt.get("error")
        and not needs_alternative(alt)
        and not alt.get("provisional")
        and (
            alt.get("complete")
            or (alt.get("current") or {}).get("complete")
            or (alt.get("change") or {}).get("absolute") is not None
        )
        and ("restaurants" not in alt or alt["changes"]["revenue"]["absolute"] is not None)
    ):
        result["alternative"] = alt
    return result
