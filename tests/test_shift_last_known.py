"""Exercise the durable shift fallback against a disposable PostgreSQL only."""

from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from app.core.config import Settings
from app.web.shift_last_known import PostgresShiftLastKnown

SOURCE = "POS-TERIYAKI"
DEPT, REMAPPED = UUID(int=1), UUID(int=2)


@pytest.fixture(scope="module")
def store_settings(tmp_path_factory):
    pgserver = pytest.importorskip("pgserver", reason="Disposable PostgreSQL required")
    server = pgserver.get_server(
        tmp_path_factory.mktemp("shift-last-known-pg"), cleanup_mode="stop"
    )
    try:
        url = server.get_uri()
        with psycopg.connect(url) as admin:
            admin.execute("CREATE ROLE anon")
            admin.execute("CREATE ROLE authenticated")
            admin.execute("CREATE ROLE chaika_backend LOGIN NOBYPASSRLS")
            admin.execute("CREATE SCHEMA chaika")
            admin.execute("GRANT USAGE ON SCHEMA chaika TO chaika_backend, anon, authenticated")
            admin.execute(
                Path(__file__)
                .resolve()
                .parents[1]
                .joinpath("supabase/migrations/20261130223000_shift_open_last_known.sql")
                .read_text()
            )
        yield Settings(
            _env_file=None, database_url=SecretStr(make_conninfo(url, user="chaika_backend"))
        )
    finally:
        server.cleanup()


def test_last_known_is_durable_monotonic_and_bound_to_department(store_settings):
    store = PostgresShiftLastKnown(store_settings)
    assert store.read(SOURCE, DEPT) is None
    observed = {"asOf": "2026-11-30T09:00:00+03:00", "count": 2, "total": 510.50}
    store.save(SOURCE, DEPT, observed)

    restarted = PostgresShiftLastKnown(store_settings)
    expected = {**observed, "asOf": "2026-11-30T06:00:00+00:00"}
    assert restarted.read(SOURCE, str(DEPT)) == expected
    assert restarted.read(SOURCE, REMAPPED) is None
    assert restarted.read("POS5", DEPT) is None
    assert restarted.read_many({SOURCE: DEPT, "POS5": DEPT}) == {SOURCE: expected}
    assert restarted.read_many({SOURCE: REMAPPED}) == {}

    restarted.save(SOURCE, REMAPPED, {"asOf": expected["asOf"], "count": 1, "total": None})
    assert restarted.read(SOURCE, REMAPPED) is None
    assert restarted.read(SOURCE, DEPT) == expected

    replacement = {"asOf": "2026-11-30T06:00:01+00:00", "count": 1, "total": None}
    restarted.save(SOURCE, REMAPPED, replacement)
    store.save(SOURCE, DEPT, observed)
    assert store.read(SOURCE, DEPT) is None
    assert store.read(SOURCE, REMAPPED) == replacement
    assert store.read_many({SOURCE: REMAPPED}) == {SOURCE: replacement}


def test_save_rejects_timestamp_without_timezone():
    store = PostgresShiftLastKnown(Settings(_env_file=None))
    with pytest.raises(ValueError, match="timezone"):
        store.save(SOURCE, DEPT, {"asOf": "2026-11-30T09:00:00", "count": 0, "total": 0.0})


def test_permissions_and_supported_sources(store_settings):
    with psycopg.connect(store_settings.database_url.get_secret_value()) as db:
        assert db.execute(
            "SELECT relrowsecurity, relforcerowsecurity, "
            "has_table_privilege('anon', oid, 'SELECT'), "
            "has_table_privilege('authenticated', oid, 'SELECT'), "
            "has_table_privilege('chaika_backend', oid, 'DELETE'), "
            "has_column_privilege('chaika_backend', oid, 'source', 'UPDATE') "
            "FROM pg_class WHERE oid = 'chaika.shift_open_last_known'::regclass"
        ).fetchone() == (True, True, False, False, False, False)

    store = PostgresShiftLastKnown(store_settings)
    with pytest.raises(psycopg.errors.CheckViolation):
        store.save("unknown", DEPT, {"asOf": "2026-11-30T06:00:00Z", "count": 0, "total": 0.0})
