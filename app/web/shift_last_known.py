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
    def _connection(self):
        with psycopg.connect(
            self.settings.database_url.get_secret_value(),
            connect_timeout=3,
            application_name="chaika-shift-last-known",
        ) as db:
            db.execute("SET LOCAL statement_timeout = '3000ms'")
            db.execute("SET LOCAL lock_timeout = '1000ms'")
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
