"""Одна сессия и последовательные запросы в пределах одного процесса API."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4

from app.core.config import Settings
from app.integrations.iiko.client import CatalogDownload, IikoClient
from app.integrations.iiko.dictionaries import DictionaryKind
from app.integrations.iiko.errors import IikoError
from app.schemas.iiko import IikoAuthResponse, IikoSessionStatus
from app.schemas.iiko_cash_shifts import CashShiftFilter
from app.schemas.iiko_olap_sales import DailySalesQuery
from app.schemas.iiko_transfers import TransferStatus
from app.schemas.iiko_writeoffs import WriteoffStatus

logger = logging.getLogger(__name__)
SESSION_VALIDATION_INTERVAL_SECONDS = 3600


class IikoAuthService:
    def __init__(
        self, settings: Settings, client: IikoClient, *, connection_id: str = "primary"
    ) -> None:
        self._configured = settings.iiko_configured
        self._shared_read_sessions = settings.iiko_shared_read_sessions
        self._connection_id = connection_id
        self._client = client
        self._lock = asyncio.Lock()
        self._token: str | None = None
        self._unknown = False
        self._quarantine_details: dict[str, str] | None = None
        self._last_validation: float | None = None
        self._read_activity = {"logins": 0, "reads": 0, "probes": 0}

    def read_activity(self) -> dict[str, int]:
        """Successful upstream operations in this process, without tokens or payloads."""
        return dict(self._read_activity)

    def _quarantine(self, reason: str) -> None:
        self._unknown = True
        self._quarantine_details = {
            "outage_id": str(uuid4()),
            "reason": reason,
            "quarantined_at": datetime.now(UTC).isoformat(),
        }
        logger.warning(
            "iiko session quarantined connection_id=%s checked_at=%s reason=%s",
            self._connection_id,
            datetime.now(UTC).isoformat(),
            reason,
        )

    def quarantine_details(self) -> dict[str, str] | None:
        """Safe diagnostic identity for an explicitly reviewed recovery, never a token."""
        return (
            dict(self._quarantine_details) if self._unknown and self._quarantine_details else None
        )

    async def confirm_release(self, outage_id: str) -> IikoSessionStatus:
        """Only a protected operator route may acknowledge externally verified release."""
        async with self._lock:
            if (
                not self._shared_read_sessions
                or not self._unknown
                or self._token is not None
                or self._quarantine_details is None
                or self._quarantine_details["outage_id"] != outage_id
            ):
                raise IikoError(
                    "iiko_recovery_conflict",
                    "Подтверждение не соответствует текущему неизвестному сеансу без токена.",
                    status_code=409,
                )
            self._client.forget_session()
            self._unknown = False
            self._quarantine_details = None
            self._last_validation = None
            logger.warning(
                "iiko release manually confirmed connection_id=%s checked_at=%s outage_id=%s",
                self._connection_id,
                datetime.now(UTC).isoformat(),
                outage_id,
            )
            return self.status()

    def _require_known_session(self) -> None:
        if self._unknown:
            raise IikoError(
                "iiko_session_unknown",
                "Результат предыдущей операции неизвестен. Новый токен не запрашивается. "
                "Выполните logout; если токен не был получен, "
                "проверьте сессию у администратора iiko.",
                status_code=409,
            )

    def status(self) -> IikoSessionStatus:
        state = "unknown" if self._unknown else "token_cached" if self._token else "logged_out"
        return IikoSessionStatus(configured=self._configured, state=state)

    async def authenticate(self) -> IikoAuthResponse:
        async with self._lock:
            return await self._authenticate()

    async def _authenticate(self) -> IikoAuthResponse:
        if not self._configured:
            raise IikoError(
                "iiko_not_configured",
                "Заполните CHAIKA_IIKO_BASE_URL, CHAIKA_IIKO_LOGIN и CHAIKA_IIKO_PASSWORD.",
                status_code=503,
            )
        self._require_known_session()
        reused = self._token is not None
        if not reused:
            try:
                self._token = await self._client.authenticate()
                self._read_activity["logins"] += 1
                # A 401 during ordinary reads must not keep moving the check forward.
                if self._last_validation is None:
                    self._last_validation = monotonic()
            except IikoError as exc:
                if exc.outcome_unknown:
                    self._quarantine(exc.code)
                raise
            except asyncio.CancelledError:
                self._quarantine("auth_cancelled")
                raise
        return IikoAuthResponse(**self.status().model_dump(), reused=reused)

    async def finish_read(self) -> IikoSessionStatus:
        """Finish a reader without releasing a shared license or hiding quarantine."""
        async with self._lock:
            if not self._shared_read_sessions:
                return await self._logout()
            self._require_known_session()
            return self.status()

    def validation_due(self) -> bool:
        return (
            self._shared_read_sessions
            and not self._unknown
            and self._token is not None
            and self._last_validation is not None
            and monotonic() - self._last_validation >= SESSION_VALIDATION_INTERVAL_SECONDS
        )

    async def validate_active_session(self, *, enabled: bool = True) -> bool:
        """Probe a due, known token in memory; never allocate a session for an unused server."""
        async with self._lock:
            if not self.validation_due():
                return False
            if not enabled:
                await self._logout()
                return False
            # Failed probes are also rate-limited; a timeout or 403 cannot justify auth.
            self._last_validation = monotonic()
            for attempt in range(2):
                assert self._token is not None
                try:
                    await self._client.validate_session(self._token)
                    self._read_activity["probes"] += 1
                    return True
                except IikoError as exc:
                    if exc.upstream_status_code != 401:
                        raise
                    self._token = None
                    self._client.forget_session()
                    if attempt == 1:
                        raise
                    await self._authenticate()
            raise RuntimeError("Unreachable session validation state")

    async def download_products(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_products, destination)

    async def download_groups(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_groups, destination)

    async def download_stores(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_stores, destination)

    async def download_employees(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_employees, destination)

    async def download_employee_roles(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_employee_roles, destination)

    async def download_dictionary(
        self, destination: Path, *, kind: DictionaryKind
    ) -> CatalogDownload:
        return await self._download_catalog(
            partial(self._client.download_dictionary, kind=kind), destination
        )

    async def download_incoming_invoices(
        self,
        destination: Path,
        *,
        date_from: date,
        date_to: date,
        supplier_ids: list[UUID],
        revision_from: int,
    ) -> CatalogDownload:
        download = partial(
            self._client.download_incoming_invoices,
            date_from=date_from,
            date_to=date_to,
            supplier_ids=supplier_ids,
            revision_from=revision_from,
        )
        return await self._download_catalog(download, destination)

    async def download_outgoing_invoices(
        self, destination: Path, *, date_from: date, date_to: date
    ) -> CatalogDownload:
        return await self._download_catalog(
            partial(self._client.download_outgoing_invoices, date_from=date_from, date_to=date_to),
            destination,
        )

    async def download_all_assembly(
        self, destination: Path, *, business_date: date
    ) -> CatalogDownload:
        download = partial(self._client.download_all_assembly, business_date=business_date)
        return await self._download_catalog(download, destination)

    async def download_assembled(
        self,
        destination: Path,
        *,
        product_id: UUID,
        business_date: date,
        department_id: UUID | None = None,
    ) -> CatalogDownload:
        download = partial(
            self._client.download_assembled,
            product_id=product_id,
            business_date=business_date,
            department_id=department_id,
        )
        return await self._download_catalog(download, destination)

    async def download_counteragent_balances(
        self,
        destination: Path,
        *,
        timestamp: datetime,
        account_ids: list[UUID],
        counteragent_ids: list[UUID],
        department_ids: list[UUID],
    ) -> CatalogDownload:
        download = partial(
            self._client.download_counteragent_balances,
            timestamp=timestamp,
            account_ids=account_ids,
            counteragent_ids=counteragent_ids,
            department_ids=department_ids,
        )
        return await self._download_catalog(download, destination)

    async def download_store_balances(
        self,
        destination: Path,
        *,
        timestamp: datetime,
        department_ids: list[UUID],
        store_ids: list[UUID],
        product_ids: list[UUID],
    ) -> CatalogDownload:
        download = partial(
            self._client.download_store_balances,
            timestamp=timestamp,
            department_ids=department_ids,
            store_ids=store_ids,
            product_ids=product_ids,
        )
        return await self._download_catalog(download, destination)

    async def download_writeoffs(
        self,
        destination: Path,
        *,
        date_from: date,
        date_to: date,
        status: WriteoffStatus | None,
        revision_from: int,
    ) -> CatalogDownload:
        download = partial(
            self._client.download_writeoffs,
            date_from=date_from,
            date_to=date_to,
            status=status,
            revision_from=revision_from,
        )
        return await self._download_catalog(download, destination)

    async def download_transfers(
        self,
        destination: Path,
        *,
        date_from: date,
        date_to: date,
        status: TransferStatus | None,
        revision_from: int,
    ) -> CatalogDownload:
        download = partial(
            self._client.download_transfers,
            date_from=date_from,
            date_to=date_to,
            status=status,
            revision_from=revision_from,
        )
        return await self._download_catalog(download, destination)

    async def download_cash_shifts(
        self,
        destination: Path,
        *,
        open_date_from: date,
        open_date_to: date,
        department_ids: list[UUID],
        group_ids: list[UUID],
        status: CashShiftFilter,
        revision_from: int,
        limit: int | None = None,
        read_timeout: float | None = None,
    ) -> CatalogDownload:
        download = partial(
            self._client.download_cash_shifts,
            open_date_from=open_date_from,
            open_date_to=open_date_to,
            department_ids=department_ids,
            group_ids=group_ids,
            status=status,
            revision_from=revision_from,
            limit=limit,
            read_timeout=read_timeout,
        )
        return await self._download_catalog(download, destination)

    async def download_server_type(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_server_type, destination)

    async def download_replication_statuses(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_replication_statuses, destination)

    async def download_departments(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_departments, destination)

    async def download_corporate_groups(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_corporate_groups, destination)

    async def download_olap_sales_columns(
        self, destination: Path, *, limit: int | None = None, read_timeout: float | None = None
    ) -> CatalogDownload:
        return await self._download_catalog(
            partial(
                self._client.download_olap_sales_columns, limit=limit, read_timeout=read_timeout
            ),
            destination,
        )

    async def download_events(self, destination: Path, *, day: date) -> CatalogDownload:
        return await self._download_catalog(
            partial(self._client.download_events, day=day), destination
        )

    async def download_event_types(self, destination: Path) -> CatalogDownload:
        return await self._download_catalog(self._client.download_event_types, destination)

    async def download_daily_sales(
        self,
        destination: Path,
        *,
        query: DailySalesQuery,
        limit: int | None = None,
        read_timeout: float | None = None,
    ) -> CatalogDownload:
        download = partial(
            self._client.download_daily_sales, query=query, limit=limit, read_timeout=read_timeout
        )
        return await self._download_catalog(download, destination)

    async def _download_catalog(
        self, download: Callable[[str, Path], Awaitable[CatalogDownload]], destination: Path
    ) -> CatalogDownload:
        async with self._lock:
            await self._authenticate()
            for attempt in range(2):
                assert self._token is not None
                try:
                    result = await download(self._token, destination)
                    self._read_activity["reads"] += 1
                    return result
                except IikoError as exc:
                    if exc.upstream_status_code != 401:
                        raise
                    # 401 документирован как недействительная сессия; 403 сюда не относится.
                    self._token = None
                    self._client.forget_session()
                    if attempt == 1:
                        raise
                    await self._authenticate()
            raise RuntimeError("Unreachable catalog request state")

    async def _logout(self) -> IikoSessionStatus:
        if self._token is None:
            if self._unknown:
                raise IikoError(
                    "iiko_session_unknown",
                    "Токен неизвестен: подтвердить освобождение лицензии невозможно. "
                    "Проверьте сессию у администратора iiko перед перезапуском приложения.",
                    status_code=409,
                )
            return self.status()
        try:
            await self._client.logout(self._token)
        except IikoError as exc:
            self._quarantine(exc.code)
            raise
        except asyncio.CancelledError:
            self._quarantine("logout_cancelled")
            raise
        self._token = None
        self._last_validation = None
        self._unknown = False
        self._quarantine_details = None
        return self.status()

    async def logout(self) -> IikoSessionStatus:
        async with self._lock:
            return await self._logout()

    async def aclose(self) -> None:
        async with self._lock:
            try:
                await self._logout()
            except IikoError as exc:
                logger.warning("Выход из iiko при остановке не подтверждён: %s", exc.code)
            finally:
                await self._client.aclose()
