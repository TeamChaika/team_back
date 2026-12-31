"""Tech-card folder API using synthetic catalog data only."""

from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import psycopg
import pytest
from fastapi import HTTPException
from psycopg.rows import dict_row

from app.core.config import Settings
from app.portal import create_portal
from app.web.repository import Repository
from app.web.settings import WebSettings
from tests.test_portal import USER, FakeRepository

ROOT = UUID(int=10)
CHILD = UUID(int=11)
OTHER = UUID(int=12)
ORPHAN = UUID(int=13)
CYCLE_A = UUID(int=14)
CYCLE_B = UUID(int=15)
MISSING = UUID(int=16)


class CatalogDB:
    def __init__(self):
        self.queries = []

    def execute(self, query, params=()):
        self.queries.append((query, params))
        if "FROM chaika.product_groups" in query:
            self.result = [
                {"id": ROOT, "parent_id": None, "name": "Root"},
                {"id": CHILD, "parent_id": ROOT, "name": "Child"},
                {"id": OTHER, "parent_id": None, "name": "Other"},
                {"id": ORPHAN, "parent_id": MISSING, "name": "Orphan"},
                {"id": CYCLE_A, "parent_id": CYCLE_B, "name": "Cycle A"},
                {"id": CYCLE_B, "parent_id": CYCLE_A, "name": "Cycle B"},
            ]
        elif "GROUP BY" in query:
            self.result = [
                {"group_id": CHILD, "count": 2},
                {"group_id": ORPHAN, "count": 1},
                {"group_id": CYCLE_B, "count": 3},
                {"group_id": None, "count": 4},
            ]
        elif "count(*) AS n" in query:
            self.result = {"n": 2}
        else:
            self.result = [
                {
                    "id": UUID(int=101),
                    "title": "Dish",
                    "product_id": UUID(int=102),
                    "date_from": date(2026, 1, 1),
                    "num": "A-1",
                    "group_id": CHILD,
                },
            ]
        return self

    def fetchall(self):
        return self.result

    def fetchone(self):
        return self.result


class CatalogRepository(Repository):
    def __init__(self):
        self.db = CatalogDB()

    @contextmanager
    def connection(self, **kwargs):
        yield self.db


def test_folder_counts_include_versions_and_ancestors_and_normalize_bad_links():
    repo = CatalogRepository()
    scope = FakeRepository().scope(USER)
    result = repo.resources(scope, "charts", view="folders")
    folders = {row["id"]: row for row in result["folders"]}
    assert result["total"] == 10
    assert result["ungrouped"] == 4
    assert folders[str(CHILD)] == {
        "id": str(CHILD),
        "parent_id": str(ROOT),
        "name": "Child",
        "count": 2,
    }
    assert folders[str(ROOT)]["count"] == 2
    assert folders[str(ORPHAN)]["parent_id"] is None
    assert folders[str(CYCLE_A)]["parent_id"] is None
    assert folders[str(CYCLE_A)]["count"] == 3
    assert folders[str(CYCLE_B)]["parent_id"] == str(CYCLE_A)
    assert folders[str(CYCLE_B)]["count"] == 3
    assert str(OTHER) not in folders
    assert len(repo.db.queries) == 2


def test_chart_list_filters_descendant_groups_and_escapes_literal_search():
    repo = CatalogRepository()
    scope = FakeRepository().scope(USER)
    result = repo.resources(scope, "charts", q="50%_\\", folder=ROOT)
    assert result["total"] == 2
    assert result["limit"] == 50 and result["offset"] == 0
    assert result["rows"][0]["num"] == "A-1"
    assert result["rows"][0]["group_id"] == str(CHILD)
    count_sql, count_params = repo.db.queries[-2]
    list_sql, list_params = repo.db.queries[-1]
    assert "g.id=ANY(%s::uuid[])" in count_sql
    assert count_params[0] == "%50\\%\\_\\\\%"
    assert set(count_params[1]) == {ROOT, CHILD}
    assert list_params[-1] == 0
    assert "p.num" in count_sql and "p.code" in count_sql
    assert "ORDER BY p.name IS NULL,p.name,t.product_id,t.date_from DESC,t.id" in list_sql


def test_unknown_folder_is_empty_and_ungrouped_includes_missing_group():
    repo = CatalogRepository()
    scope = FakeRepository().scope(USER)
    result = repo.resources(scope, "charts", folder=UUID(int=999))
    assert result["rows"] == [] and result["total"] == 0
    assert not any("count(*) AS n" in sql for sql, _ in repo.db.queries)
    repo.db.queries.clear()
    repo.resources(scope, "charts", folder="ungrouped")
    assert "p.group_id IS NULL OR g.id IS NULL" in repo.db.queries[-2][0]


def test_folder_view_rejects_document_status_filter():
    repo = CatalogRepository()
    with pytest.raises(HTTPException) as error:
        repo.resources(FakeRepository().scope(USER), "charts", view="folders", status="NEW")
    assert error.value.status_code == 422


def test_warehouse_restrictions_apply_to_both_tree_and_list_before_queries():
    repo = CatalogRepository()
    scope = FakeRepository().scope(USER)
    restricted = replace(scope, user={**scope.user, "warehouse_scope_mode": "selected"})
    for options in [{"view": "folders"}, {"folder": CHILD}, {"folder": "ungrouped"}]:
        with pytest.raises(HTTPException) as error:
            repo.resources(restricted, "charts", **options)
        assert error.value.status_code == 403
    assert repo.db.queries == []


def test_chart_queries_on_isolated_postgres():
    pgserver = pytest.importorskip("pgserver")
    with TemporaryDirectory(prefix="chaika-chart-folders-") as directory:
        server = pgserver.get_server(Path(directory) / "postgres", cleanup_mode="stop")
        try:
            with psycopg.connect(server.get_uri(), autocommit=True, row_factory=dict_row) as db:
                db.execute("CREATE SCHEMA chaika")
                db.execute(
                    "CREATE TABLE chaika.product_groups("
                    "source_id text,id uuid,parent_id uuid,name text)"
                )
                db.execute(
                    "CREATE TABLE chaika.products(source_id text,id uuid,name text,group_id uuid,"
                    "num text,code text)"
                )
                db.execute(
                    "CREATE TABLE chaika.assembly_charts(source_id text,id uuid,product_id uuid,"
                    "date_from date,date_to date,assembled_amount numeric,last_seen_at timestamptz)"
                )
                for group_id, parent, name in [
                    (ROOT, None, "Меню"),
                    (CHILD, ROOT, "Супы"),
                    (OTHER, None, "Пустая"),
                    (ORPHAN, MISSING, "Архив"),
                ]:
                    db.execute(
                        "INSERT INTO chaika.product_groups VALUES('primary',%s,%s,%s)",
                        (group_id, parent, name),
                    )
                dish, similar, orphan_product, unknown = [UUID(int=n) for n in (30, 31, 32, 33)]
                for product_id, name, group_id, num, code in [
                    (dish, "Борщ 50%_", CHILD, "А-1", "КОД-1"),
                    (similar, "Борщ 50xy", ROOT, "А-2", "КОД-2"),
                    (orphan_product, "Архивный", ORPHAN, None, None),
                    (unknown, "Без группы", MISSING, None, None),
                ]:
                    db.execute(
                        "INSERT INTO chaika.products VALUES('primary',%s,%s,%s,%s,%s)",
                        (product_id, name, group_id, num, code),
                    )
                for chart, product_id, from_date in [
                    (101, dish, "2026-01-01"),
                    (102, dish, "2026-02-01"),
                    (103, similar, "2026-01-01"),
                    (104, orphan_product, "2025-01-01"),
                    (105, unknown, "2026-01-01"),
                    (106, UUID(int=99), "2026-01-01"),
                ]:
                    db.execute(
                        "INSERT INTO chaika.assembly_charts "
                        "VALUES('primary',%s,%s,%s,NULL,1,now())",
                        (UUID(int=chart), product_id, from_date),
                    )
                db.execute(
                    "INSERT INTO chaika.product_groups VALUES('other',%s,NULL,'Tenant')",
                    (UUID(int=50),),
                )
                db.execute(
                    "INSERT INTO chaika.assembly_charts VALUES('other',%s,%s,'2026-01-01',"
                    "NULL,1,now())",
                    (UUID(int=150), dish),
                )

                class PostgresRepository(Repository):
                    @contextmanager
                    def connection(self, **kwargs):
                        yield db

                repo = object.__new__(PostgresRepository)
                scope = FakeRepository().scope(USER)
                folders = repo.resources(scope, "charts", view="folders")
                by_id = {row["id"]: row for row in folders["folders"]}
                assert folders["total"] == 6 and folders["ungrouped"] == 2
                assert by_id[str(ROOT)]["count"] == 3
                assert by_id[str(CHILD)]["count"] == 2
                assert by_id[str(ORPHAN)]["parent_id"] is None
                assert str(OTHER) not in by_id
                selected = repo.resources(scope, "charts", folder=CHILD)
                assert [row["id"] for row in selected["rows"]] == [
                    str(UUID(int=102)),
                    str(UUID(int=101)),
                ]
                assert all(row["group_id"] == str(CHILD) for row in selected["rows"])
                assert repo.resources(scope, "charts", q="50%_")["total"] == 2
                assert repo.resources(scope, "charts", q="КОД-1")["total"] == 2
                assert repo.resources(scope, "charts", q="А-1")["total"] == 2
                assert repo.resources(scope, "charts", q=str(dish))["total"] == 2
                assert repo.resources(scope, "charts", folder="ungrouped")["total"] == 2
                assert repo.resources(scope, "charts", folder=UUID(int=999))["total"] == 0
        finally:
            server.cleanup()


class RouteRepository(FakeRepository):
    def resources(
        self, scope, resource, start, end, q, offset, status=None, *, view=None, folder=None
    ):
        return {"view": view, "folder": str(folder) if folder else None}


def test_route_accepts_chart_options_and_rejects_other_resources():
    app = create_portal(
        Settings(_env_file=None),
        WebSettings(_env_file=None, anon_key="test"),
        repository=RouteRepository(),
    )
    route = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/api/resources/{resource}"
    )
    scope = FakeRepository().scope(USER)

    def request(resource, **options):
        params = dict(
            resource=resource,
            scope=scope,
            start=None,
            end=None,
            q="",
            offset=0,
            status=None,
            store_id=None,
            product_id=None,
            sort="sum",
            direction="desc",
            view=None,
            folder=None,
        )
        return route(**(params | options))

    assert request("charts", view="folders") == {"view": "folders", "folder": None}
    assert request("charts", folder=str(ROOT))["folder"] == str(ROOT)
    for resource, options in [
        ("charts", {"folder": "invalid"}),
        ("products", {"view": "folders"}),
        ("products", {"folder": "ungrouped"}),
        ("balances", {"view": "folders"}),
    ]:
        with pytest.raises(HTTPException) as error:
            request(resource, **options)
        assert error.value.status_code == 422


def test_plain_chart_route_keeps_legacy_repository_call():
    app = create_portal(
        Settings(_env_file=None),
        WebSettings(_env_file=None, anon_key="test"),
        repository=FakeRepository(),
    )
    route = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/api/resources/{resource}"
    )
    result = route(
        resource="charts",
        scope=FakeRepository().scope(USER),
        start=None,
        end=None,
        q="",
        offset=0,
        status=None,
        store_id=None,
        product_id=None,
        sort="sum",
        direction="desc",
        view=None,
        folder=None,
    )
    assert result == {"departments": [str(UUID(int=2))]}
