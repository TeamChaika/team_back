"""Durable aggregates of the last successful open-order snapshot per cash register."""

from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TypedDict
from uuid import UUID

import psycopg

from app.core.config import Settings


class ShiftOpenAggregate(TypedDict):
    asOf: str
    count: int
    total: float | None


class PostgresShiftLastKnown:
    def __init__(self, settings: Settings):
        self.settings = settings

    @contextmanager
    def _connection(self, *, quick=False):
        with psycopg.connect(
            self.settings.database_url.get_secret_value(),
            connect_timeout=1 if quick else 3,
            application_name="chaika-shift-last-known",
        ) as db:
            db.execute(
                "SET LOCAL statement_timeout = '1000ms'"
                if quick
                else "SET LOCAL statement_timeout = '3000ms'"
            )
            db.execute(
                "SET LOCAL lock_timeout = '500ms'"
                if quick
                else "SET LOCAL lock_timeout = '1000ms'"
            )
            yield db

    def read(self, source: str, department_id: str | UUID) -> ShiftOpenAggregate | None:
        with self._connection() as db:
            row = db.execute(
                "SELECT observed_at, order_count, total FROM chaika.shift_open_last_known "
                "WHERE source = %s AND department_id = %s",
                (source, department_id),
            ).fetchone()
        if row is None:
            return None
        observed_at, count, total = row
        return {"asOf": observed_at.astimezone(UTC).isoformat(), "count": count, "total": total}

    def read_many(self, departments: dict[str, str | UUID]) -> dict[str, ShiftOpenAggregate]:
        """Load only the authorized source/department pairs in one bounded query."""
        if not departments:
            return {}
        with self._connection(quick=True) as db:
            rows = db.execute(
                "SELECT saved.source, saved.observed_at, saved.order_count, saved.total "
                "FROM chaika.shift_open_last_known saved "
                "JOIN unnest(%s::text[], %s::uuid[]) AS requested(source, department_id) "
                "ON saved.source=requested.source "
                "AND saved.department_id=requested.department_id",
                (list(departments), list(departments.values())),
            ).fetchall()
        return {
            source: {
                "asOf": observed_at.astimezone(UTC).isoformat(),
                "count": count,
                "total": total,
            }
            for source, observed_at, count, total in rows
        }

    def save(self, source: str, department_id: str | UUID, aggregate: ShiftOpenAggregate) -> None:
        observed_at = datetime.fromisoformat(aggregate["asOf"])
        if observed_at.utcoffset() is None:
            raise ValueError("Shift snapshot timestamp requires a timezone")
        with self._connection() as db:
            db.execute(
                """
                INSERT INTO chaika.shift_open_last_known AS last_known
                    (source, department_id, observed_at, order_count, total)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (source) DO UPDATE SET
                    department_id = EXCLUDED.department_id,
                    observed_at = EXCLUDED.observed_at,
                    order_count = EXCLUDED.order_count,
                    total = EXCLUDED.total
                WHERE EXCLUDED.observed_at > last_known.observed_at
                """,
                (source, department_id, observed_at, aggregate["count"], aggregate["total"]),
            )
