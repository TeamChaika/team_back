"""Read-only report client for the private loopback collector."""

import asyncio
import hashlib
import os
from pathlib import Path

import httpx

from app.integrations.iiko.client import CatalogDownload
from app.integrations.iiko.errors import IikoError
from app.schemas.iiko import IikoSessionStatus

READS = "http://127.0.0.1:8010/api/v1/reads/"
TRANSFER_MARGIN_SECONDS = 5


async def wait_for_collector():
    """Warm the portal in the background only after the private API has started."""
    async with httpx.AsyncClient(trust_env=False, timeout=1) as client:
        for _ in range(16):
            try:
                if (await client.get("http://127.0.0.1:8010/api/v1/health")).status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.5)
    return False


def read_source(settings) -> str:
    base = str(settings.iiko_base_url).rstrip("/")
    return hashlib.sha256(f"{base}\n{settings.iiko_login}".encode()).hexdigest()


def _options(settings, transport):
    secret = settings.sync_api_key.get_secret_value()
    if not secret or not settings.iiko_shared_read_sessions:
        raise IikoError("iiko_collector_disabled", "Общее подключение iiko недоступно.")
    return {
        "base_url": READS,
        "headers": {"X-Sync-Key": secret, "X-Read-Source": read_source(settings)},
        "trust_env": False,
        "follow_redirects": False,
        "transport": transport,
    }


def _require_success(response):
    if response.status_code == 409:
        raise IikoError("iiko_session_unknown", "Сессия iiko требует проверки.", status_code=409)
    if response.status_code != 200:
        raise IikoError(
            f"iiko_collector_http_{response.status_code}", "Сборщик iiko не вернул отчёт."
        )


def _limits(limit, timeout):
    return {"X-Read-Limit": str(limit), "X-Read-Timeout": str(timeout)}


def _validate(raw, response, limit):
    actual = hashlib.sha256(raw).hexdigest()
    if len(raw) > limit or response.headers.get("X-Read-SHA256") != actual:
        raise IikoError("iiko_invalid_report", "Ответ сборщика iiko не прошёл проверку.")
    return CatalogDownload(size_bytes=len(raw), sha256=actual)


class SharedReports:
    """Async SALES snapshots. Never authenticate directly if the collector fails."""

    def __init__(self, settings, *, transport=None):
        self._limit = settings.iiko_olap_sales_max_response_bytes
        self._budget = _limits(self._limit, settings.iiko_olap_sales_timeout_seconds)
        self._http = httpx.AsyncClient(
            timeout=settings.iiko_olap_sales_timeout_seconds
            + settings.iiko_timeout_seconds
            + TRANSFER_MARGIN_SECONDS,
            **_options(settings, transport),
        )

    async def download_daily_sales(self, destination: Path, *, query) -> CatalogDownload:
        async with self._http.stream(
            "POST", "sales", json=query.iiko_body(), headers=self._budget
        ) as response:
            _require_success(response)
            raw = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                raw.extend(chunk)
                if len(raw) > self._limit:
                    raise IikoError("iiko_olap_sales_too_large", "Слишком большой отчёт.")
            result = _validate(raw, response, self._limit)
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        return result

    async def finish_read(self) -> IikoSessionStatus:
        response = await self._http.post("finish", timeout=10)
        _require_success(response)
        state = IikoSessionStatus.model_validate_json(response.content)
        if not state.configured or state.state == "unknown":
            raise IikoError("iiko_session_unknown", "Сессия iiko требует проверки.")
        return state

    async def aclose(self):
        await self._http.aclose()


class ShiftReports:
    """Only closed orders and cash shifts. iikoFront is a different protocol."""

    def __init__(self, settings, *, transport=None):
        self._http = httpx.Client(**_options(settings, transport))
        self._margin = settings.iiko_timeout_seconds + TRANSFER_MARGIN_SECONDS

    def read(self, endpoint, *, params, document, timeout, limit):
        if endpoint == "v2/reports/olap":
            kind, body = "sales", document
        elif endpoint == "v2/reports/olap/columns":
            kind, body = "columns", {}
        elif endpoint == "v2/cashshifts/list":
            kind = "cash"
            body = {
                "open_date_from": params["openDateFrom"],
                "open_date_to": params["openDateTo"],
                "department_id": [params["departmentId"]],
                "group_id": [params["groupId"]],
                "status": params["status"],
                "revision_from": int(params["revisionFrom"]),
            }
        else:
            raise IikoError("iiko_unsupported_report", "Недоступный вид отчёта.")
        try:
            # Cash checks come after OLAP (session already warm) and share a 5s deadline.
            client_budget = timeout if kind == "cash" else timeout + self._margin
            with self._http.stream(
                "POST", kind, json=body, headers=_limits(limit, timeout), timeout=client_budget
            ) as response:
                _require_success(response)
                raw = bytearray()
                for chunk in response.iter_bytes(chunk_size=65536):
                    raw.extend(chunk)
                    if len(raw) > limit:
                        raise IikoError("iiko_report_too_large", "Слишком большой отчёт.")
                _validate(raw, response, limit)
        except httpx.HTTPError:
            raise IikoError("iiko_collector_unavailable", "Сборщик iiko недоступен.") from None
        return bytes(raw)

    def close(self):
        self._http.close()
