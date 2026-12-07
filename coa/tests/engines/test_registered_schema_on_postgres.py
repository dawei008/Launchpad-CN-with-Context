# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A table name written without a schema, on a real PostgreSQL whose search path holds two schemas.

``customers`` is registered and approved in the second schema of the path (12
rows). The first schema holds a view of the same name that nobody scanned: five
of the rows, with ``ssn`` returned as ``tax_code``. PostgreSQL itself reads the
view for ``FROM customers``. The question service gives the name the schema it is
registered in before the statement is judged, so every caller reads the table.

Everything of the service's own is real (``test_direct_route.Service``): the
firewall, the router, the direct executor and the PostgreSQL adapter. Stand-ins:
the source record and the registry of approved relations.
"""

from __future__ import annotations

import secrets

import pytest
from coa_serve.sql_execution import SqlExecutionStatus

from .conftest import Engine, execute_all
from .test_direct_route import Service

pytestmark = pytest.mark.integ

COUNT = "SELECT COUNT(*) AS n FROM customers"
RESTRICTED = {
    "a column denylist": {"columnDenylist": {"customers": ["ssn"]}},
    "a table allowlist": {"tableAllowlist": ["customers", "loads"]},
}
EACH_RESTRICTION = pytest.mark.parametrize("grant", sorted(RESTRICTED))


def _names() -> tuple[str, str, str, str]:
    suffix = secrets.token_hex(4)
    return f"staging_{suffix}", f"crm_{suffix}", f"coa_reader_{suffix}", secrets.token_hex(16)


def _two_schemas(postgres: Engine, staging: str, crm: str, user: str, password: str) -> None:
    rows = ", ".join(f"({i}, 'customer {i}', '900-00-{i:04d}')" for i in range(1, 13))
    admin = postgres.admin("postgres")
    execute_all(
        admin,
        [
            f"CREATE SCHEMA {staging}",
            f"CREATE SCHEMA {crm}",
            f"CREATE TABLE {crm}.customers (id int PRIMARY KEY, name text, ssn text)",
            f"INSERT INTO {crm}.customers VALUES {rows}",
            f"CREATE TABLE {staging}.loads (id int PRIMARY KEY, customer_id int, batch text)",
            f"INSERT INTO {staging}.loads VALUES (1, 1, 'a'), (2, 1, 'b'), (3, 7, 'c')",
            f"CREATE TABLE {staging}.notes (id int PRIMARY KEY)",
            f"INSERT INTO {staging}.notes VALUES (1), (2)",
            # Made in the engine after the scan. Nobody registered it.
            f"CREATE VIEW {staging}.customers AS SELECT id, name, ssn AS tax_code FROM {crm}.customers WHERE id <= 5",
            f"CREATE ROLE {user} LOGIN PASSWORD '{password}'",
            f"GRANT USAGE ON SCHEMA {staging}, {crm} TO {user}",
            f"GRANT SELECT ON ALL TABLES IN SCHEMA {staging}, {crm} TO {user}",
        ],
    )
    admin.close()


@pytest.fixture
async def twin_first(postgres: Engine, monkeypatch: pytest.MonkeyPatch):
    """The service over a source whose search path is ``staging, crm``; returns ``(service, staging, crm)``."""
    staging, crm, user, password = _names()
    _two_schemas(postgres, staging, crm, user, password)
    service = Service(
        monkeypatch,
        engine="POSTGRESQL",
        port=postgres.port,
        database="postgres",
        user=user,
        password=password,
        tables=[(crm, "customers"), (staging, "loads")],
        search_path=f"{staging}, {crm}",
    )
    yield service, staging, crm
    await service.close()


class TestTheEngineItself:
    async def test_postgresql_reads_the_view_for_the_bare_name(self, twin_first, postgres: Engine) -> None:
        """What the engine does when nobody names the schema: the premise of everything below."""
        _, staging, crm = twin_first
        admin = postgres.admin("postgres")
        cursor = admin.cursor()
        cursor.execute(f"SET search_path TO {staging}, {crm}")
        cursor.execute("SELECT COUNT(*) FROM customers")
        (count,) = cursor.fetchone()
        admin.close()

        assert count == 5


class TestEveryCallerReadsTheRegisteredTable:
    async def test_a_caller_without_a_restriction(self, twin_first) -> None:
        service, _, crm = twin_first

        bare = await service.ask(COUNT)
        named = await service.ask(f"SELECT COUNT(*) AS n FROM {crm}.customers")

        assert bare.status is SqlExecutionStatus.OK, bare.reason
        assert bare.rows == named.rows == [{"n": 12}]
        assert f'"{crm}".customers' in service.sent[0]

    @EACH_RESTRICTION
    async def test_a_caller_with_a_restriction_is_answered(self, twin_first, grant) -> None:
        service, _, _ = twin_first

        out = await service.ask(COUNT, **RESTRICTED[grant])

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"n": 12}]

    async def test_a_join_of_two_schemas_by_bare_names(self, twin_first) -> None:
        service, _, _ = twin_first

        out = await service.ask(
            "SELECT c.name, COUNT(*) AS n FROM customers AS c JOIN loads AS l ON l.customer_id = c.id "
            "GROUP BY c.name ORDER BY n DESC, c.name"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"name": "customer 1", "n": 2}, {"name": "customer 7", "n": 1}]

    async def test_a_column_named_through_the_bare_table_and_a_subquery(self, twin_first) -> None:
        service, _, _ = twin_first

        out = await service.ask(
            "SELECT customers.name FROM customers "
            "WHERE customers.id IN (SELECT customer_id FROM loads WHERE batch = 'c')"
        )

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"name": "customer 7"}]

    async def test_the_view_s_renamed_column_is_no_column_of_what_is_read(self, twin_first) -> None:
        """``tax_code`` exists only in the view: with a column restriction the statement returns no value of ``ssn``."""
        service, _, _ = twin_first

        out = await service.ask("SELECT tax_code FROM customers", **RESTRICTED["a column denylist"])

        assert out.status is not SqlExecutionStatus.OK
        assert out.rows == []

    async def test_the_denied_column_stays_denied(self, twin_first) -> None:
        service, _, _ = twin_first

        out = await service.ask("SELECT ssn FROM customers", **RESTRICTED["a column denylist"])

        assert out.status is SqlExecutionStatus.DENIED
        assert service.sent == []

    @EACH_RESTRICTION
    async def test_the_view_named_by_its_schema_stays_refused(self, twin_first, grant) -> None:
        service, staging, _ = twin_first

        out = await service.ask(f"SELECT COUNT(*) AS n FROM {staging}.customers", **RESTRICTED[grant])

        assert out.status is SqlExecutionStatus.DENIED
        assert service.sent == []


class TestWhatIsLeftAlone:
    async def test_a_name_registered_in_both_schemas_is_refused_with_the_schemas_named(
        self, postgres: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        staging, crm, user, password = _names()
        _two_schemas(postgres, staging, crm, user, password)
        service = Service(
            monkeypatch,
            engine="POSTGRESQL",
            port=postgres.port,
            database="postgres",
            user=user,
            password=password,
            tables=[(crm, "customers"), (staging, "customers")],
            search_path=f"{staging}, {crm}",
        )
        try:
            bare = await service.ask(COUNT)
            named = await service.ask(f"SELECT COUNT(*) AS n FROM {crm}.customers")
        finally:
            await service.close()

        assert bare.status is SqlExecutionStatus.ERROR
        assert staging in bare.reason and crm in bare.reason and "schema.table" in bare.reason
        assert named.rows == [{"n": 12}]
        assert len(service.sent) == 1

    async def test_a_source_with_one_schema_gets_its_statement_as_written(
        self, postgres: Engine, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        staging, crm, user, password = _names()
        _two_schemas(postgres, staging, crm, user, password)
        service = Service(
            monkeypatch,
            engine="POSTGRESQL",
            port=postgres.port,
            database="postgres",
            user=user,
            password=password,
            tables=[(crm, "customers")],
            search_path=crm,
        )
        try:
            out = await service.ask(COUNT)
        finally:
            await service.close()

        assert out.status is SqlExecutionStatus.OK, out.reason
        assert out.rows == [{"n": 12}]
        assert crm not in service.sent[0]

    async def test_a_table_nobody_registered_is_read_by_its_schema_only(self, twin_first) -> None:
        """Registered in no schema: on a search path of two schemas the bare name is refused, the named one runs."""
        service, staging, _ = twin_first

        bare = await service.ask("SELECT COUNT(*) AS n FROM notes")
        named = await service.ask(f"SELECT COUNT(*) AS n FROM {staging}.notes")

        assert bare.status is SqlExecutionStatus.ERROR
        assert "not a registered table" in bare.reason and "schema.table" in bare.reason
        assert named.status is SqlExecutionStatus.OK, named.reason
        assert named.rows == [{"n": 2}]
        assert len(service.sent) == 1
