"""Short-lived intraday iiko snapshots, scoped before returning any rows to a user."""

import asyncio
import logging
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from time import monotonic
from uuid import UUID, uuid5

import httpx
import psycopg
from fastapi import HTTPException

from app.import_sales_review import METRICS, parse_review
from app.sync_references import configured_sources, reference_lock, shared_report_lock
from app.sync_sales_history import approved_templates, collect_day, error_code
from app.web.coverage import ZONE
from app.web.sync_policy import SyncPolicy, read_policy
from app.web.warehouse_analytics import require_department_report

log = logging.getLogger(__name__)


def fetch_day(settings, day: date):
    """Capture one immutable accounting date while the source scope is pinned."""
    source = configured_sources(settings)[0]
    shared = getattr(settings, "iiko_shared_read_sessions", False)
    with (
        psycopg.connect(
            settings.database_url.get_secret_value(),
            autocommit=True,
            connect_timeout=10,
            application_name="chaika-live-sales",
        ) as db,
        (shared_report_lock(db) if shared else reference_lock(db)),
    ):
        policy = read_policy(db)
        policy.require(policy.departments or [])
        template_id, templates = approved_templates(db)
        if policy.departments is not None:
            templates = deepcopy(templates)
            for template in templates.values():
                template["filters"]["Department.Id"] = {
                    "filterType": "IncludeValues",
                    "values": sorted(policy.departments),
                }
        if not shared:
            # Drop the collector's idle session before taking a separate licence.
            try:
                response = httpx.post(
                    "http://127.0.0.1:8010/api/v1/iiko/connections/primary/logout",
                    timeout=10,
                    trust_env=False,
                )
                response.raise_for_status()
                if response.json().get("state") != "logged_out":
                    raise ValueError("live_sales_logout_failed")
            except httpx.ConnectError:
                pass  # Standalone portal, no private collector session exists.
        with TemporaryDirectory(prefix="chaika-live-") as directory:
            root = Path(directory)

            async def collect():
                await asyncio.wait_for(
                    collect_day(settings, source, day, templates, template_id, root, Event()),
                    timeout=45,
                )

            asyncio.run(collect())
            bundle = parse_review(root, source.fingerprint, allow_discrepancies=True)
            bundle["sync_policy_key"] = policy.key
            if policy.departments is not None:
                for report in bundle["reports"].values():
                    report["rows"] = [
                        row for row in report["rows"] if policy.permits([row["Department.Id"]])
                    ]
            return bundle


def fetch_today(settings):
    return fetch_day(settings, datetime.now(ZONE).date())


class LiveSales:
    def __init__(
        self, settings, *, fetch=fetch_today, clock=monotonic, policy_reader=None, report_day=None
    ):
        self.policy_reader = policy_reader or SyncPolicy
        self.policy_key = None
        self.settings, self.fetch, self.clock = settings, fetch, clock
        self.lock = Lock()
        self.bundle = None
        self.expires = 0.0
        self.last_success = 0.0
        self.stale = False
        self.report_day = report_day
        self.date_lock = Lock()
        self.previous = None

    def for_day(self, day: date):
        """A single dated cache never replaces the dashboard's ordinary today cache."""
        if self.report_day is not None:
            if day != self.report_day:
                raise HTTPException(422, "Дата снимка не может изменяться.")
            return self
        today = datetime.now(ZONE).date()
        if day == today:
            return self
        if day != today - timedelta(days=1):
            raise HTTPException(422, "Доступен только текущий или вчерашний календарный день.")
        with self.date_lock:
            if self.previous is None or self.previous.report_day != day:
                self.previous = LiveSales(
                    self.settings,
                    fetch=partial(fetch_day, day=day),
                    clock=self.clock,
                    policy_reader=self.policy_reader,
                    report_day=day,
                )
            return self.previous

    def get(self, scope=None):
        policy = self.policy_reader()
        if scope is not None and (
            not policy.permits(scope.ids) or policy.departments == frozenset()
        ):
            return None, {"source": "stored", "status": "sync_paused", "stale": True}
        policy.require(policy.departments or [])
        today = (self.report_day or datetime.now(ZONE).date()).isoformat()
        with self.lock:
            valid_day = (
                self.bundle
                and self.bundle["manifest"]["business_date"] == today
                and self.policy_key == policy.key
            )
            if valid_day and self.clock() < self.expires:
                return self.bundle, self.metadata(stale=self.stale)
            try:
                bundle = self.fetch(self.settings)
                if bundle["manifest"]["business_date"] != today:
                    raise ValueError("live_sales_day_changed")
            except Exception as error:
                current_policy = self.policy_reader()
                if current_policy.key != policy.key:
                    if scope is not None:
                        return None, {"source": "stored", "status": "sync_paused", "stale": True}
                    raise HTTPException(
                        423, "Настройки синхронизации изменились. Обновите отчёт."
                    ) from None
                if isinstance(error, HTTPException) and error.status_code == 423:
                    raise
                log.warning("Live sales refresh unavailable: %s", error_code(error))
                if valid_day and self.clock() - self.last_success < 1200:
                    # Don't turn yesterday or an unbounded old response into live data.
                    self.expires = min(self.clock() + 60, self.last_success + 1200)
                    self.stale = True
                    return self.bundle, self.metadata(stale=True)
                raise HTTPException(
                    503, "Сегодняшние данные iiko пока недоступны. Повторите запрос через минуту."
                ) from None
            if (
                bundle.get("sync_policy_key", policy.key) != policy.key
                or self.policy_reader().key != policy.key
            ):
                raise HTTPException(423, "Настройки синхронизации изменились. Обновите отчёт.")
            self.policy_key = policy.key
            self.bundle = bundle
            self.last_success = self.clock()
            self.stale = False
            self.expires = self.last_success + self.settings.live_sales_cache_seconds
            return bundle, self.metadata()

    def metadata(self, *, stale=False):
        return {
            "source": "iiko_api",
            "date": self.bundle["manifest"]["business_date"],
            "observed_at": max(r["info"]["received_at"] for r in self.bundle["reports"].values()),
            "stale": stale,
            "cache_seconds": self.settings.live_sales_cache_seconds,
        }


def report_rows(bundle, kind, scope, *, dish_id=None, dish_name=None):
    require_department_report(scope)
    visible = {str(i) for i in scope.ids}
    names = {str(d["id"]): d.get("name") for d in scope.departments}
    report = bundle["reports"][kind]
    result = []
    for ordinal, raw in enumerate(report["rows"]):
        if raw["Department.Id"] not in visible:
            continue
        if (
            kind == "discounts"
            and not str(raw.get("ItemSaleEventDiscountType") or "").strip()
            and not raw.get("DiscountSum")
        ):
            continue
        if dish_id is not None and raw.get("DishId") != dish_id:
            continue
        if dish_name is not None and (raw.get("DishId") or raw.get("DishName", "") != dish_name):
            continue
        result.append(
            {
                "business_date": datetime.fromisoformat(bundle["manifest"]["business_date"]).date(),
                "report_id": uuid5(bundle["id"], kind),
                "ordinal": ordinal,
                "department_id": UUID(raw["Department.Id"]),
                "department": names.get(raw["Department.Id"]),
                "observed_at": datetime.fromisoformat(report["info"]["received_at"]),
                "request": report["info"]["request"],
                "reviewed": False,
                "live": True,
                **{
                    key: Decimal(raw[field]) if raw.get(field) is not None else None
                    for key, field in METRICS.items()
                },
                "dimensions": {
                    key: raw[key] for key in report["info"]["request"]["groupByRowFields"]
                },
            }
        )
    return result


def report_coverage(bundle, kinds):
    return [
        {
            "business_date": datetime.fromisoformat(bundle["manifest"]["business_date"]).date(),
            "kind": kind,
            "reviewed": False,
            "checks": bundle["checks"],
            "department_filter": (
                bundle["reports"][kind]["info"]["request"].get("filters", {}).get("Department.Id")
            ),
            "observed_at": datetime.fromisoformat(bundle["reports"][kind]["info"]["received_at"]),
        }
        for kind in kinds
    ]
