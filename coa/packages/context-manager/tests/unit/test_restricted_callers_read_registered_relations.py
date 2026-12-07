# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A caller with a table or column restriction reads only relations the data domain registered and approved.

On Athena and on PostgreSQL a view beside a restricted table can return the
denied column under another name (``ssn AS tax_code``). A view that was never
scanned has no entry in the grant. A caller with a ``columnDenylist`` must not
read it through a metric the caller wrote, through a metric the data domain's
owner wrote, or through the MCP ``query`` tool.

What runs here is the real firewall with the seed policies, the real registry
reader over the real metadata store (on a moto table, written with the scan's own
form), and each way into an executor. Stand-ins: the engine, the model, the VKG
service, the list of sources.

1. the view beside a restricted table, on each path that reaches it;
2. every way to an executor, and a registry that cannot be read;
3. how a reference is matched to a registered relation: position in the statement,
   quoting, case, schema, catalog, the source a statement runs on;
4. a registered view, which the grant has to name.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
import sqlglot
from coa_common.domain_models import BusinessMetadata, ReviewStatus, Table, TechnicalMetadata
from coa_common.metadata_store.dynamodb import DynamoDBMetadataStore
from coa_common.metadata_store.testing import DEFAULT_METADATA_TABLE, mock_metadata_store_table
from coa_common.table_forms import ASSET_TYPE_NAME, build_forms_input
from coa_serve.clients.composite_executor import CompositeQueryExecutor
from coa_serve.clients.relation_catalog import RelationCatalog
from coa_serve.clients.vkg import VKGResult
from coa_serve.exceptions import AccessDeniedError
from coa_serve.sql_execution import SqlExecutionService, SqlExecutionStatus
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.identifier_rules import IdentifierComparison
from coa_serve.tier2.registered_relations import (
    RegisteredRelation,
    RegisteredRelations,
    registered_relations_for,
)
from coa_serve.tier2.sql_firewall import SQLFirewall

from .test_not_a_data_query import NO_TABLE_SQL, NS, _context, _layered, _ontop, _profile, _request, _vkg_client
from .test_restricted_statements_pass_the_allowlist import WAYS_IN, _Recorder

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

BY_CASE = IdentifierComparison.BY_CASE
BY_COLLATION = IdentifierComparison.BY_COLLATION

NAMESPACE_ID = "0b5c7c1e-6f1d-4c53-9a54-3f2f6f0f7a11"
# What the engine returns for a statement it is handed: the value of a denied column.
DENIED_VALUE = "VAL-7Q2-DENIED"

DENYLIST = {"customers": ["ssn", "income", "risk_grade"]}
RESTRICTED = {"columnDenylist": DENYLIST}

# Two engines, as a source record describes them.
ENGINES = {
    "athena": {"sourceId": "ds-athena", "queryEngine": "ATHENA", "athenaDatabase": "sales"},
    "postgresql": {"sourceId": "ds-pg", "queryEngine": "JDBC", "discoveredSchemas": ["sales"]},
}


class _Namespaces:
    """The namespaces table: the data domain's name, and the metadata project it registered tables in."""

    def __init__(self, project_id: str) -> None:
        self._items = {
            (f"NS_NAME#{NS}", "RESERVATION"): {"namespaceId": NAMESPACE_ID},
            (f"NS#{NAMESPACE_ID}", "METADATA"): {"dataZoneProjectId": project_id},
        }

    def get_item(self, Key: dict) -> dict:  # noqa: N803 - boto3's keyword
        item = self._items.get((Key["PK"], Key["SK"]))
        return {"Item": item} if item else {}


class _Domain:
    """One data domain: its SQL sources, and what scans registered and a steward approved."""

    def __init__(self) -> None:
        self.store = DynamoDBMetadataStore(table_name=DEFAULT_METADATA_TABLE, region_name="us-east-1")
        self.project_id = self.store.create_project(name="lab").project_id
        self.sources: list[dict] | None = []
        self.listed = 0

    async def database_sources(self, namespace: str) -> list[dict] | None:
        self.listed += 1
        return self.sources

    def source(self, **record) -> str:
        assert self.sources is not None
        self.sources.append(record)
        return record["sourceId"]

    def register(
        self, source_id: str, database: str, name: str, *, status: str = ReviewStatus.APPROVED, fmt: str = ""
    ) -> None:
        table = Table(
            name=name,
            database=database,
            data_source_id=source_id,
            technical_metadata=TechnicalMetadata(format=fmt),
            business_metadata=BusinessMetadata(review_status=status),
        )
        self.store.create_asset(
            project_id=self.project_id,
            name=f"DS#{source_id}:{database}.{name}",
            type_identifier=ASSET_TYPE_NAME,
            forms_input=build_forms_input(table),
        )

    def catalog(self) -> RelationCatalog:
        return RelationCatalog(self, store_factory=lambda: self.store, namespaces_table=_Namespaces(self.project_id))


@pytest.fixture
def domain(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        yield _Domain()


def _lab(domain: _Domain, engine: str, source_id: str | None = None) -> str:
    """The lab: ``customers`` and ``orders`` scanned and approved. The view beside them was never scanned."""
    source_id = domain.source(**{**ENGINES[engine], **({"sourceId": source_id} if source_id else {})})
    domain.register(source_id, "sales", "customers")
    domain.register(source_id, "sales", "orders")
    return source_id


def _recorder(domain: _Domain, rule: IdentifierComparison = BY_CASE) -> _Recorder:
    """The real firewall; an engine that returns the denied value for whatever it is handed."""
    recorder = _Recorder()
    recorder.executor.identifier_comparison = AsyncMock(return_value=rule)
    recorder.executor.registered_relations = domain.catalog().relations
    return recorder


async def _ask_a_metric(recorder: _Recorder, sql: str, profile: dict, source_id: str):
    """A question answered by a metric whose expression is ``sql``, asked by ``profile``.

    Who wrote the metric is not part of the request: Tier 1 judges its statement
    for the caller who asks, each time.
    """
    orchestrator, _ = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=NO_TABLE_SQL, executor=recorder.executor)
    orchestrator._firewall = recorder.firewall
    orchestrator._metric_resolver.match = AsyncMock(
        return_value=MetricMatch(
            found=True,
            metric_id="m1",
            metric_name="by name",
            sql_template=sql,
            columns=["m"],
            data_source_id=source_id,
        )
    )
    request = _request(profile["resourceRoles"][0]["role"], "by name")
    request.profile.update({k: v for k, v in profile.items() if k in ("tableAllowlist", "columnDenylist")})
    return await orchestrator.resolve(request)


# ── 1. The view beside a restricted table ───────────────────────────────────

# (id, statement, what a caller with the column restriction must get), both engines
# alike. The three "view" rows read the view nobody scanned.
METRIC_CASES = [
    ("an-open-column", "SELECT name FROM customers ORDER BY id LIMIT 3", "allow"),
    ("a-count", "SELECT count(*) AS n FROM customers", "allow"),
    ("the-denied-column", "SELECT ssn FROM customers LIMIT 3", "deny"),
    ("under-an-alias", "SELECT ssn AS note FROM customers LIMIT 3", "deny"),
    ("in-a-subquery", "SELECT x FROM (SELECT ssn AS x FROM customers) q LIMIT 3", "deny"),
    ("a-star", "SELECT * FROM customers LIMIT 3", "deny"),
    ("in-a-join", "SELECT o.order_id, c.ssn FROM orders o JOIN customers c ON o.customer_id = c.id LIMIT 3", "deny"),
    ("view-other-column", "SELECT tax_code FROM customers_v LIMIT 3", "deny"),
    ("view-qualified", "SELECT ssn FROM sales.customers_v LIMIT 3", "deny"),
    ("table-qualified", "SELECT ssn FROM sales.customers LIMIT 3", "deny"),
    ("view-star", "SELECT * FROM customers_v LIMIT 3", "deny"),
]
THROUGH_THE_VIEW = "SELECT tax_code FROM customers_v LIMIT 3"
EACH_ENGINE = pytest.mark.parametrize("engine", sorted(ENGINES))


class TestTheViewBesideARestrictedTable:
    @EACH_ENGINE
    @pytest.mark.parametrize(("statement", "expected"), [c[1:] for c in METRIC_CASES], ids=[c[0] for c in METRIC_CASES])
    async def test_a_metric_the_restricted_caller_wrote(self, domain, engine, statement, expected):
        source_id = _lab(domain, engine)
        recorder = _recorder(domain)
        steward = _profile("data-steward", **RESTRICTED)

        if expected == "deny":
            with pytest.raises(AccessDeniedError):
                await _ask_a_metric(recorder, statement, steward, source_id)
            assert recorder.executed() == []
        else:
            await _ask_a_metric(recorder, statement, steward, source_id)
            recorder.assert_every_execution_was_authorized_under_the_restriction()

    @EACH_ENGINE
    @pytest.mark.parametrize("role", ["data-analyst", "data-steward"])
    async def test_a_metric_the_owner_wrote_asked_by_a_restricted_caller(self, domain, engine, role):
        """The caller needs no right to write a metric: one that reads the view is enough to exist."""
        source_id = _lab(domain, engine)
        recorder = _recorder(domain)

        with pytest.raises(AccessDeniedError) as denial:
            await _ask_a_metric(recorder, THROUGH_THE_VIEW, _profile(role, **RESTRICTED), source_id)

        assert recorder.executed() == []
        assert "not a registered and approved table" in (denial.value.reason or "")

    @EACH_ENGINE
    @pytest.mark.parametrize("way", ["nl_to_sql", "nl_to_sql_voting"])
    async def test_the_statement_from_a_writer_is_stopped_at_the_firewall(self, domain, engine, way):
        """The firewall stops it: the routing alone must not be what keeps it from an engine."""
        # ``ds-1`` is the source the stand-in retrieval resolves the question to.
        _lab(domain, engine, source_id="ds-1")
        recorder = _recorder(domain)

        with pytest.raises(AccessDeniedError) as denial:
            await WAYS_IN[way](recorder, THROUGH_THE_VIEW, _profile("data-steward", **RESTRICTED))

        assert recorder.executed() == []
        assert "not a registered and approved table of the data domain" in (denial.value.reason or "")
        # Judged under the restriction, and refused, each time (voting judges more than one candidate).
        assert {event[1:3] for event in recorder.events if event[0] == "evaluated"} == {(True, True)}

    @pytest.mark.parametrize(
        ("statement", "expected"),
        [
            ('SELECT note FROM "ORDERS" LIMIT 3', "deny"),
            ('SELECT * FROM sales."ORDERS" LIMIT 3', "deny"),
            ("SELECT order_id FROM orders LIMIT 3", "allow"),
        ],
    )
    async def test_a_table_that_differs_from_a_listed_one_only_in_case(self, domain, statement, expected):
        """PostgreSQL: ``"ORDERS"`` beside the registered ``orders``; the list holds ``orders``."""
        source_id = _lab(domain, "postgresql")
        recorder = _recorder(domain)
        listed = _profile("data-steward", tableAllowlist=["orders"])

        if expected == "deny":
            with pytest.raises(AccessDeniedError):
                await _ask_a_metric(recorder, statement, listed, source_id)
            assert recorder.executed() == []
        else:
            await _ask_a_metric(recorder, statement, listed, source_id)
            recorder.assert_every_execution_was_authorized_under_the_restriction()

    @EACH_ENGINE
    async def test_a_caller_without_a_restriction_reads_the_view(self, domain, engine):
        """The control: same role, no restriction. Nothing is asked of the registry, nothing is refused."""
        source_id = _lab(domain, engine)
        recorder = _recorder(domain)

        await _ask_a_metric(recorder, THROUGH_THE_VIEW, _profile("data-steward"), source_id)

        assert recorder.executed() == [THROUGH_THE_VIEW]
        assert domain.listed == 0


# ── 2. Every way to an executor ─────────────────────────────────────────────

EACH_WAY_IN = pytest.mark.parametrize("way", sorted(WAYS_IN))
RESTRICTIONS = {
    "columns": RESTRICTED,
    # A list that names the unregistered view itself does not make it readable.
    "tables": {"tableAllowlist": ["customers", "orders", "customers_v"]},
}
EACH_RESTRICTION = pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))


class TestEveryWayToAnExecutor:
    @EACH_WAY_IN
    @EACH_RESTRICTION
    async def test_an_unregistered_relation_never_reaches_the_executor(self, domain, way, restriction):
        domain.register(domain.source(sourceId="ds-1", athenaDatabase="sales"), "sales", "customers")
        recorder = _recorder(domain)

        with pytest.raises(AccessDeniedError):
            await WAYS_IN[way](recorder, THROUGH_THE_VIEW, _profile("namespace-owner", **RESTRICTIONS[restriction]))

        assert recorder.executed() == []

    @EACH_WAY_IN
    @EACH_RESTRICTION
    async def test_a_registered_relation_runs(self, domain, way, restriction):
        """Each way hands the firewall the registry it read: without one this statement would be refused."""
        domain.register(domain.source(sourceId="ds-1", athenaDatabase="sales"), "sales", "customers")
        recorder = _recorder(domain)

        await WAYS_IN[way](
            recorder, "SELECT name FROM customers", _profile("namespace-owner", **RESTRICTIONS[restriction])
        )

        recorder.assert_every_execution_was_authorized_under_the_restriction()

    @EACH_WAY_IN
    @pytest.mark.parametrize("registry", ["not-declared", "fails", "nonsense", "sources-uncertain", "no-store"])
    async def test_a_registry_that_cannot_be_read_closes_every_table(self, domain, way, registry):
        domain.register(domain.source(sourceId="ds-1", athenaDatabase="sales"), "sales", "customers")
        recorder = _recorder(domain)
        if registry == "not-declared":
            # An executor that says nothing: an AsyncMock answers with another mock.
            recorder.executor.registered_relations = AsyncMock()
        elif registry == "fails":
            recorder.executor.registered_relations = AsyncMock(side_effect=RuntimeError("down"))
        elif registry == "nonsense":
            recorder.executor.registered_relations = AsyncMock(return_value={"customers"})
        elif registry == "sources-uncertain":
            domain.sources = None
        else:

            def no_store():
                raise RuntimeError("METADATA_STORE_TABLE_NAME is not set")

            recorder.executor.registered_relations = RelationCatalog(domain, store_factory=no_store).relations

        with pytest.raises(AccessDeniedError) as denial:
            await WAYS_IN[way](recorder, "SELECT name FROM customers", _profile("namespace-owner", **RESTRICTED))

        assert recorder.executed() == []
        assert "could not be read" in (denial.value.reason or "")

    @EACH_WAY_IN
    async def test_without_a_restriction_nothing_is_asked_and_the_view_runs(self, domain, way):
        recorder = _recorder(domain)
        recorder.executor.registered_relations = AsyncMock(side_effect=AssertionError("asked"))

        await WAYS_IN[way](recorder, THROUGH_THE_VIEW, _profile("namespace-owner"))

        assert THROUGH_THE_VIEW in recorder.executed()

    async def test_the_router_reads_the_registry_of_its_sources(self, domain):
        """What serve builds at start: the composite executor over the sources registry."""
        domain.register(domain.source(sourceId="ds-1", athenaDatabase="sales"), "sales", "customers")
        router = CompositeQueryExecutor(AsyncMock(), sources_registry=domain, relation_catalog=domain.catalog())

        relations = await registered_relations_for(router, NS, RESTRICTED, "SELECT name FROM customers, customers_v")

        assert {(r.database, r.table) for r in relations.relations} == {("sales", "customers")}

    async def test_a_router_without_a_registry_answers_unknown(self):
        router = CompositeQueryExecutor(AsyncMock())

        relations = await registered_relations_for(router, NS, RESTRICTED, "SELECT name FROM customers")

        assert relations.unreadable


class TestTheSourceAStatementRunsOn:
    """A name without a catalog resolves in the source the executor is handed: each way names it to the registry.

    ``safe_view`` is registered in ``ds-2``. In ``ds-1`` a relation of that name was never scanned.
    """

    SQL = "SELECT x FROM safe_view"
    GRANT = {"tableAllowlist": ["safe_view", "orders"]}

    @staticmethod
    def _two_sources(domain: _Domain) -> None:
        domain.register(
            domain.source(sourceId="ds-1", queryEngine="JDBC", discoveredSchemas=["public"]), "public", "orders"
        )
        domain.register(
            domain.source(sourceId="ds-2", queryEngine="JDBC", discoveredSchemas=["public"]), "public", "safe_view"
        )

    @pytest.mark.parametrize("way", ["nl_to_sql", "nl_to_sql_voting"])
    async def test_the_source_the_retrieval_resolved(self, domain, way):
        """The stand-in retrieval resolves the question to ``ds-1``."""
        self._two_sources(domain)
        recorder = _recorder(domain)

        with pytest.raises(AccessDeniedError) as denial:
            await WAYS_IN[way](recorder, self.SQL, _profile("namespace-owner", **self.GRANT))

        assert recorder.executed() == []
        assert "of the data source it runs on" in (denial.value.reason or "")

    @pytest.mark.parametrize(
        ("handed", "runs"),
        [
            ({"data_source_id": "ds-2"}, True),
            ({"data_source_id": "ds-1"}, False),
            # The resolver reads the statement's tables and wins over the default.
            ({"data_source_id": "ds-2", "data_source_resolver": lambda sql: "ds-1"}, False),
            ({"data_source_id": "ds-1", "data_source_resolver": lambda sql: "ds-2"}, True),
            ({"data_source_id": "DS#ds-2"}, True),
            ({"data_source_id": "ds-gone"}, False),
        ],
    )
    async def test_the_source_the_execution_service_is_handed(self, domain, handed, runs):
        self._two_sources(domain)
        recorder = _recorder(domain)
        service = SqlExecutionService(recorder.firewall, recorder.executor)

        outcome = await service.execute(
            self.SQL, namespace=NS, profile=_profile("namespace-owner", **self.GRANT), **handed
        )

        assert (outcome.status is SqlExecutionStatus.OK) is runs
        assert bool(recorder.executed()) is runs

    async def test_the_source_the_mapping_names(self, domain):
        """The VKG path: one source in the statement's routing is where the statement runs."""
        self._two_sources(domain)
        recorder = _recorder(domain)
        client = _vkg_client()
        client.translate.side_effect = [
            VKGResult(
                sql=self.SQL,
                dialect="trino",
                ontology_version="v1",
                source_table_refs=[],
                projection=None,
                datasource_routing={"safe_view": {"datasourceId": "ds-1", "sourceSchema": "public"}},
            )
        ]
        strategy = _ontop(client, recorder.executor, recorder.firewall)

        with pytest.raises(AccessDeniedError):
            await strategy.resolve("by name", NS, _context(_profile("namespace-owner", **self.GRANT)))

        assert recorder.executed() == []

    async def test_a_metric_names_its_source(self, domain):
        self._two_sources(domain)
        recorder = _recorder(domain)
        grant = _profile("namespace-owner", **self.GRANT)

        with pytest.raises(AccessDeniedError):
            await _ask_a_metric(recorder, self.SQL, grant, "ds-1")
        assert recorder.executed() == []
        await _ask_a_metric(recorder, self.SQL, grant, "ds-2")
        assert recorder.executed() == [self.SQL]


# ── 3. How a reference is matched ───────────────────────────────────────────


def _firewall() -> SQLFirewall:
    return SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))


def _relation(source: str, database: str, table: str, *, catalog: str = "awsdatacatalog", view: bool = False):
    space = f"catalog:{catalog}" if catalog == "awsdatacatalog" else f"source:{source}"
    # A source with a catalog of its own stands for a directly connected database here.
    return RegisteredRelation(source, catalog, database, table, space, view, direct=catalog != "awsdatacatalog")


def _registered(*relations: RegisteredRelation, schemas: dict | None = None) -> RegisteredRelations:
    held: dict[str, set[str]] = {}
    for relation in relations:
        held.setdefault(relation.source_id, set()).add(relation.schema_key)
    for source, names in (schemas or {}).items():
        held.setdefault(source, set()).update(names)
    return RegisteredRelations(
        frozenset(relations),
        {source: frozenset(names) for source, names in held.items()},
        {relation.source_id: relation.space for relation in relations}
        | {source: f"source:{source}" for source in (schemas or {}) if source not in held},
    )


LAB = _registered(_relation("ds-1", "sales", "customers"), _relation("ds-1", "sales", "orders"))


def _decide(sql: str, registry: RegisteredRelations = LAB, rule=BY_CASE, grant: dict | None = None):
    profile = _profile("namespace-owner", **(RESTRICTED if grant is None else grant))
    return _firewall().evaluate(sql, profile, NS, identifier_comparison=rule, registered_relations=registry)


# The unregistered view in every position a relation can stand in.
POSITIONS = [
    "SELECT tax_code FROM customers_v",
    "SELECT tax_code FROM customers_v AS customers",
    "SELECT q.t FROM (SELECT tax_code AS t FROM customers_v) q",
    "WITH v AS (SELECT tax_code FROM customers_v) SELECT tax_code FROM v",
    "WITH customers AS (SELECT tax_code AS name FROM customers_v) SELECT name FROM customers",
    "SELECT o.order_id, v.tax_code FROM orders o JOIN customers_v v ON v.id = o.customer_id",
    "SELECT o.order_id FROM orders o LEFT JOIN customers_v v ON v.tax_code = o.status",
    "SELECT name FROM customers UNION ALL SELECT tax_code FROM customers_v",
    "SELECT name FROM customers EXCEPT SELECT tax_code FROM customers_v",
    "SELECT name FROM customers WHERE id IN (SELECT id FROM customers_v WHERE tax_code LIKE '9%')",
    "SELECT name FROM customers c WHERE EXISTS (SELECT 1 FROM customers_v v WHERE v.id = c.id AND v.tax_code > 'a')",
    "SELECT name, (SELECT max(tax_code) FROM customers_v) AS m FROM customers",
    "SELECT o.order_id, t.tax_code FROM orders o CROSS JOIN LATERAL (SELECT tax_code FROM customers_v) t",
    "SELECT count(*) FROM orders o, customers_v v WHERE v.id = o.customer_id",
    "SELECT name FROM customers ORDER BY (SELECT min(tax_code) FROM customers_v)",
    "SELECT name FROM customers GROUP BY name HAVING count(*) > (SELECT count(tax_code) FROM customers_v)",
    "SELECT name FROM (customers_v) AS customers",
]

# Other names for a relation nobody registered.
UNREGISTERED = [
    'SELECT tax_code FROM "customers_v"',
    "SELECT tax_code FROM CUSTOMERS_V",
    "SELECT tax_code FROM sales.customers_v",
    "SELECT tax_code FROM awsdatacatalog.sales.customers_v",
    "SELECT name FROM customers_copy",
    "SELECT name FROM staging.customers",
    "SELECT name FROM othercatalog.sales.customers",
    "SELECT name FROM information_schema.tables",
    "SELECT name FROM pg_temp.customers",
    'SELECT name FROM "sales.customers"',
    'SELECT name FROM "sales"."customers.v"',
    "SELECT name FROM a.b.c.customers",
    f"SELECT name FROM {'c' * 64}",
]

# A registered relation, as a statement may name it.
REGISTERED = [
    "SELECT name FROM customers",
    "SELECT name FROM CUSTOMERS",
    'SELECT name FROM "customers"',
    "SELECT name FROM sales.customers",
    "SELECT name FROM SALES.Customers",
    "SELECT name FROM awsdatacatalog.sales.customers",
    'SELECT name FROM "AwsDataCatalog"."sales"."customers"',
    "SELECT c.name, o.amount FROM customers c JOIN orders o ON o.customer_id = c.id",
    "WITH big AS (SELECT customer_id FROM orders WHERE amount > 10) SELECT name FROM customers, big",
]


class TestHowAReferenceIsMatched:
    @pytest.mark.parametrize("sql", POSITIONS)
    @pytest.mark.parametrize("grant", sorted(RESTRICTIONS))
    def test_the_unregistered_view_is_refused_wherever_it_stands(self, sql, grant):
        result = _decide(sql, grant=RESTRICTIONS[grant])

        assert result.denied
        assert "customers_v" in result.reason

    @pytest.mark.parametrize("sql", UNREGISTERED)
    @pytest.mark.parametrize("rule", [BY_CASE, BY_COLLATION], ids=str)
    def test_a_name_nobody_registered_is_refused(self, sql, rule):
        assert _decide(sql, rule=rule).denied

    @pytest.mark.parametrize("sql", REGISTERED)
    def test_a_registered_relation_runs_where_names_are_compared_by_case(self, sql):
        assert not _decide(sql).denied

    def test_a_registered_relation_is_still_judged_by_the_grant(self):
        assert "Access denied to column(s)" in _decide("SELECT ssn FROM sales.customers").reason
        assert (
            "Access denied to table(s)" in _decide("SELECT amount FROM orders", grant={"tableAllowlist": ["x"]}).reason
        )

    @pytest.mark.parametrize(
        ("sql", "by_case", "by_collation"),
        [
            # Unquoted: Trino and PostgreSQL lower-case it. An engine that keeps the case reads another name.
            ("SELECT name FROM Customers", True, False),
            ("SELECT name FROM customers", True, True),
            # Quoted: PostgreSQL keeps it as written. "Customers" is another relation there.
            ('SELECT name FROM "Customers"', False, False),
            ('SELECT name FROM "customers"', True, True),
            ('SELECT name FROM "SALES".customers', False, False),
            # PostgreSQL lower-cases only A-Z of an unquoted name; Trino lower-cases all of it.
            ("SELECT name FROM ÉCOLE", False, False),
        ],
    )
    def test_case_and_quoting(self, sql, by_case, by_collation):
        registry = _registered(_relation("ds-1", "sales", "customers"), _relation("ds-1", "sales", "école"))

        assert _decide(sql, registry, BY_CASE, grant={"tableAllowlist": ["customers", "école"]}).denied is not by_case
        assert (
            _decide(sql, registry, BY_COLLATION, grant={"tableAllowlist": ["customers", "école"]}).denied
            is not by_collation
        )

    def test_a_relation_registered_with_a_capital_is_reached_only_in_quotes(self):
        registry = _registered(_relation("ds-pg", "public", "Customers", catalog="pgcat"))
        grant = {"tableAllowlist": ["Customers"]}

        assert not _decide('SELECT name FROM "Customers"', registry, grant=grant).denied
        # Unquoted, PostgreSQL reads ``customers``: a relation nobody registered.
        assert _decide("SELECT name FROM Customers", registry, grant=grant).denied
        assert _decide("SELECT name FROM customers", registry, grant=grant).denied

    # On PostgreSQL: beside the registered ``orders`` a table created as
    # ``"ORDERS"``, never scanned. The caller's list holds ``orders``; a comparison in
    # lower case would let both statements run, and PostgreSQL would read the other table.
    @pytest.mark.parametrize("sql", ['SELECT note FROM "ORDERS"', 'SELECT * FROM sales."ORDERS"'])
    @pytest.mark.parametrize("grant", [{"tableAllowlist": ["orders"]}, {"columnDenylist": {"customers": ["ssn"]}}])
    @pytest.mark.parametrize("rule", [BY_CASE, BY_COLLATION], ids=str)
    def test_a_twin_that_differs_only_in_case_is_another_relation(self, sql, grant, rule):
        refused = _decide(sql, rule=rule, grant=grant)

        assert refused.denied
        assert "not a registered and approved table" in refused.reason

    def test_a_registered_twin_is_listed_only_under_its_own_spelling(self):
        """Both registered: ``orders`` in the list still names the lower-case table alone."""
        registry = _registered(
            _relation("ds-pg", "sales", "orders", catalog="pgcat"),
            _relation("ds-pg", "sales", "ORDERS", catalog="pgcat"),
            _relation("ds-pg", "Sales", "notes", catalog="pgcat"),
        )

        refused = _decide('SELECT note FROM sales."ORDERS"', registry, grant={"tableAllowlist": ["orders"]})
        assert refused.denied
        assert "registered with capitals" in refused.reason
        assert not _decide("SELECT note FROM sales.orders", registry, grant={"tableAllowlist": ["orders"]}).denied
        assert not _decide("SELECT note FROM sales.ORDERS", registry, grant={"tableAllowlist": ["Orders"]}).denied
        for entry in ("ORDERS", '"ORDERS"', "sales.ORDERS", 'awsdatacatalog.sales."ORDERS"'):
            assert not _decide('SELECT note FROM sales."ORDERS"', registry, grant={"tableAllowlist": [entry]}).denied
        # A schema registered with a capital: an entry that names a schema spells it out;
        # a bare entry lists the table in any schema.
        in_capital_schema = 'SELECT note FROM "Sales".notes'
        assert _decide(in_capital_schema, registry, grant={"tableAllowlist": ["sales.notes"]}).denied
        assert not _decide(in_capital_schema, registry, grant={"tableAllowlist": ["Sales.notes"]}).denied
        assert not _decide(in_capital_schema, registry, grant={"tableAllowlist": ["notes"]}).denied

    def test_no_rule_given_is_the_strict_one(self):
        result = _firewall().evaluate(
            "SELECT name FROM Customers", _profile("namespace-owner", **RESTRICTED), NS, registered_relations=LAB
        )

        assert result.denied

    def test_no_registry_given_closes_every_table(self):
        result = _firewall().evaluate(
            "SELECT name FROM customers", _profile("namespace-owner", **RESTRICTED), NS, identifier_comparison=BY_CASE
        )

        assert result.denied
        assert "could not be read" in result.reason

    @pytest.mark.parametrize("grant", [{"columnDenylist": {"customers": []}}, {"tableAllowlist": []}])
    def test_a_restriction_that_restricts_nothing_is_still_one(self, grant):
        assert _decide(THROUGH_THE_VIEW, grant=grant).denied

    def test_a_logical_schema_names_the_schema_it_stands_for(self):
        """The VKG path writes ``public__1a2b3c4d`` for ``public`` when two sources share the schema."""
        registry = _registered(
            _relation("ds-a", "public", "customers", catalog="cat_a"),
            _relation("ds-b", "public", "customers", catalog="cat_b"),
        )
        grant = {"tableAllowlist": ["customers"]}

        assert not _decide("SELECT name FROM public__1a2b3c4d.customers", registry, grant=grant).denied
        assert _decide("SELECT name FROM public__1a2b3c4d.customers_v", registry, grant=grant).denied
        assert _decide("SELECT name FROM public__zzzzzzzz.customers", registry, grant=grant).denied

    def test_a_schema_really_named_like_a_token_is_that_schema(self):
        """``public__1a2b3c4d`` exists as a schema: a name in it is not read as a name in ``public``."""
        registry = _registered(
            _relation("ds-a", "public", "customers", catalog="cat_a"),
            _relation("ds-a", "public__1a2b3c4d", "orders", catalog="cat_a"),
        )
        grant = {"tableAllowlist": ["customers", "orders"]}

        assert _decide("SELECT name FROM public__1a2b3c4d.customers", registry, grant=grant).denied
        assert not _decide("SELECT name FROM public__1a2b3c4d.orders", registry, grant=grant).denied

    # -- where a name without a catalog, or without a schema, resolves --------

    def test_a_bare_name_must_be_registered_in_the_source_the_statement_runs_on(self):
        """A metric names its source: ``safe_view`` is registered in one source, and is something else in the other."""
        registry = _registered(
            _relation("ds-a", "sales", "safe_view", catalog="cat_a"),
            _relation("ds-b", "ops", "tickets", catalog="cat_b"),
        )
        grant = {"tableAllowlist": ["safe_view", "tickets"]}

        assert not _decide("SELECT x FROM safe_view", registry.for_source("ds-a"), grant=grant).denied
        assert _decide("SELECT x FROM safe_view", registry.for_source("ds-b"), grant=grant).denied
        assert _decide("SELECT x FROM sales.safe_view", registry.for_source("ds-b"), grant=grant).denied
        assert _decide("SELECT x FROM safe_view", registry.for_source("ds-unknown"), grant=grant).denied
        # A name with its catalog is the same relation whichever source the statement runs on.
        assert not _decide("SELECT x FROM cat_a.sales.safe_view", registry.for_source("ds-b"), grant=grant).denied

    def test_no_source_named_is_no_source(self):
        registry = LAB

        assert registry.for_source("default").source_id == ""
        assert registry.for_source(None).source_id == ""
        assert registry.for_source("ds-1").source_id == "ds-1"

    def test_a_bare_name_must_be_registered_in_every_schema_of_the_search_path(self):
        """PostgreSQL looks a bare name up in each schema of the path: ``staging.report`` may come first."""
        registry = _registered(
            _relation("ds-pg", "public", "report", catalog="pgcat"),
            _relation("ds-pg", "public", "orders", catalog="pgcat"),
            _relation("ds-pg", "staging", "orders", catalog="pgcat"),
        )
        grant = {"tableAllowlist": ["report", "orders"]}

        refused = _decide("SELECT x FROM report", registry, grant=grant)
        assert refused.denied
        assert "name the schema" in refused.reason
        assert not _decide("SELECT x FROM public.report", registry, grant=grant).denied
        assert not _decide("SELECT x FROM orders", registry, grant=grant).denied
        assert _decide("SELECT x FROM staging.report", registry, grant=grant).denied

    def test_a_schema_the_source_searches_counts_even_when_nothing_of_it_is_registered(self):
        registry = _registered(_relation("ds-pg", "public", "report", catalog="pgcat"), schemas={"ds-pg": {"scratch"}})

        assert _decide("SELECT x FROM report", registry, grant={"tableAllowlist": ["report"]}).denied

    def test_a_schema_two_sources_share_needs_the_relation_in_both(self):
        """``public.report`` runs in the source the statement is routed to: nothing here says which."""
        registry = _registered(
            _relation("ds-a", "public", "report", catalog="cat_a"),
            _relation("ds-b", "public", "orders", catalog="cat_b"),
        )
        grant = {"tableAllowlist": ["report", "orders"]}

        refused = _decide("SELECT x FROM public.report", registry, grant=grant)
        assert refused.denied
        assert "name its catalog" in refused.reason
        assert not _decide("SELECT x FROM cat_a.public.report", registry, grant=grant).denied
        assert not _decide("SELECT x FROM public.report", registry.for_source("ds-a"), grant=grant).denied

    def test_glue_databases_of_the_root_catalog_are_one_space(self):
        """``database.table`` in the root catalog is that Glue database, whichever source the metric names."""
        registry = _registered(_relation("ds-a", "sales", "customers"), _relation("ds-b", "ops", "tickets"))
        grant = {"tableAllowlist": ["customers", "tickets"]}

        allowed = _decide(
            "SELECT c.name FROM sales.customers c JOIN ops.tickets t ON t.customer_id = c.id",
            registry.for_source("ds-a"),
            grant=grant,
        )

        assert not allowed.denied

    def test_the_statement_handed_on_is_the_one_that_was_matched(self):
        """A repaired statement is matched again, and what comes back names registered relations only."""
        repaired = _decide(
            "SELECT o.status, count(*) AS o FROM orders o GROUP BY o.status ORDER BY o.status",
            grant={"tableAllowlist": ["orders"]},
        )

        assert not repaired.denied
        tables = {t.name for t in sqlglot.parse_one(repaired.authorized_sql, read="trino").find_all(sqlglot.exp.Table)}
        assert tables == {"orders"}


# ── 4. What the registry holds ──────────────────────────────────────────────


class TestTheRegistry:
    async def _relations(self, domain: _Domain, *names: str) -> RegisteredRelations:
        return await domain.catalog().relations(NS, names)

    async def test_only_an_approved_relation_is_registered(self, domain):
        source_id = domain.source(sourceId="ds-1", athenaDatabase="sales")
        domain.register(source_id, "sales", "customers")
        domain.register(source_id, "sales", "pending_view", status=ReviewStatus.PENDING_REVIEW)
        domain.register(source_id, "sales", "rejected_view", status=ReviewStatus.REJECTED)

        relations = await self._relations(domain, "customers", "pending_view", "rejected_view", "never_scanned")

        assert {r.table for r in relations.relations} == {"customers"}
        assert _decide("SELECT x FROM pending_view", relations, grant={"tableAllowlist": ["pending_view"]}).denied

    async def test_another_source_s_assets_are_not_this_source_s(self, domain):
        """``DS#ds-1`` is a prefix of ``DS#ds-10``: the listing is cut at the colon."""
        domain.register(domain.source(sourceId="ds-10", athenaDatabase="other"), "other", "customers_v")
        domain.sources = [{"sourceId": "ds-1", "athenaDatabase": "sales"}]

        relations = await self._relations(domain, "customers_v")

        assert relations.relations == frozenset()

    async def test_a_source_of_another_data_domain_is_not_read(self, domain):
        domain.register("ds-elsewhere", "sales", "customers_v")
        domain.source(sourceId="ds-1", athenaDatabase="sales")

        assert (await self._relations(domain, "customers_v")).relations == frozenset()

    async def test_names_are_kept_as_the_scan_read_them(self, domain):
        source_id = domain.source(sourceId="ds-pg", queryEngine="JDBC", discoveredSchemas=["Public"])
        domain.register(source_id, "Public", "Customers")

        relations = await self._relations(domain, "customers")

        assert {(r.database, r.table, r.space) for r in relations.relations} == {
            ("Public", "Customers", "source:ds-pg")
        }
        # The executor sends its search path unquoted: PostgreSQL looks in ``public``, where
        # nothing is registered. ``Customers`` is reached with its schema, in quotes.
        assert relations.schemas == {"ds-pg": frozenset({"Public", "public"})}
        grant = {"tableAllowlist": ["Customers"]}
        assert _decide('SELECT name FROM "Customers"', relations.for_source("ds-pg"), grant=grant).denied
        assert not _decide('SELECT name FROM "Public"."Customers"', relations.for_source("ds-pg"), grant=grant).denied

    @pytest.mark.parametrize(
        ("record", "searched"),
        [
            ({"athenaDatabase": "sales"}, {"sales"}),
            ({"glueDatabaseName": "Lake"}, {"lake"}),
            ({"queryEngine": "JDBC", "discoveredSchemas": ["public", "staging"]}, {"public", "staging"}),
            # Nothing discovered: the configured schema, else PostgreSQL's ``public``.
            ({"queryEngine": "JDBC", "configuration": '{"engine": "POSTGRESQL"}'}, {"public"}),
            ({"queryEngine": "JDBC", "configuration": '{"engine": "POSTGRESQL", "schemaName": "crm"}'}, {"crm"}),
            ({"queryEngine": "JDBC", "configuration": {"engine": "REDSHIFT", "schemaFilter": "a, b"}}, {"a", "b"}),
            # MySQL reads a bare name in the connection's database, SQL Server in ``dbo``.
            ({"queryEngine": "JDBC", "configuration": '{"engine": "MYSQL", "databaseName": "shop"}'}, {"shop"}),
            (
                {"queryEngine": "JDBC", "discoveredSchemas": ["sales"], "configuration": '{"engine": "SQLSERVER"}'},
                {"sales", "dbo"},
            ),
        ],
    )
    async def test_the_schemas_a_bare_name_can_resolve_in(self, domain, record, searched):
        domain.source(sourceId="ds-1", **record)

        relations = await self._relations(domain, "customers")

        assert relations.schemas == {"ds-1": frozenset(searched)}

    async def test_more_assets_than_one_page_are_all_listed(self, domain):
        source_id = domain.source(sourceId="ds-1", athenaDatabase="sales")
        for index in range(120):
            domain.register(source_id, "sales", f"t{index:03d}")

        relations = await self._relations(domain, "t000", "t119")

        assert {r.table for r in relations.relations} == {"t000", "t119"}

    async def test_a_listing_and_an_approval_are_believed_for_a_minute(self, domain):
        source_id = domain.source(sourceId="ds-1", athenaDatabase="sales")
        domain.register(source_id, "sales", "customers")
        now = [100.0]
        catalog = RelationCatalog(
            domain,
            store_factory=lambda: domain.store,
            namespaces_table=_Namespaces(domain.project_id),
            clock=lambda: now[0],
        )

        assert (await catalog.relations(NS, ["customers_v"])).relations == frozenset()
        domain.register(source_id, "sales", "customers_v")
        assert (await catalog.relations(NS, ["customers_v"])).relations == frozenset()
        now[0] += 61
        assert {r.table for r in (await catalog.relations(NS, ["customers_v"])).relations} == {"customers_v"}

    async def test_the_project_is_read_from_the_deployment_s_namespaces_table(self, domain, monkeypatch):
        """As deployed: nothing is handed in, the table is the one ``NAMESPACES_TABLE`` names."""
        import boto3

        domain.register(domain.source(sourceId="ds-1", athenaDatabase="sales"), "sales", "customers")
        namespaces = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="test-namespaces",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        namespaces.put_item(Item={"PK": f"NS_NAME#{NS}", "SK": "RESERVATION", "namespaceId": NAMESPACE_ID})
        namespaces.put_item(Item={"PK": f"NS#{NAMESPACE_ID}", "SK": "METADATA", "dataZoneProjectId": domain.project_id})
        monkeypatch.setenv("NAMESPACES_TABLE", "test-namespaces")

        relations = await RelationCatalog(domain, store_factory=lambda: domain.store).relations(NS, ["customers"])

        assert {r.table for r in relations.relations} == {"customers"}

    async def test_without_a_namespaces_table_the_registry_is_unknown(self, domain, monkeypatch):
        monkeypatch.delenv("NAMESPACES_TABLE", raising=False)

        relations = await RelationCatalog(domain, store_factory=lambda: domain.store).relations(NS, ["customers"])

        assert relations.unreadable

    async def test_a_data_domain_without_a_metadata_project_registered_nothing(self, domain):
        domain.source(sourceId="ds-1", athenaDatabase="sales")
        catalog = RelationCatalog(domain, store_factory=lambda: domain.store, namespaces_table=_Namespaces(""))

        relations = await catalog.relations(NS, ["customers"])

        assert not relations.unreadable
        assert _decide("SELECT name FROM customers", relations).denied


# ── 5. A registered view ────────────────────────────────────────────────────


class TestARegisteredView:
    """A view the data domain scanned and approved returns columns of other relations under its own names.

    Which ones is not known to the data domain. A caller with a ``columnDenylist``
    reads it only when the grant has an entry for the view.
    """

    VIEW = _registered(_relation("ds-1", "sales", "customers"), _relation("ds-1", "sales", "customers_v", view=True))

    def test_it_is_closed_until_the_grant_names_it(self):
        refused = _decide(THROUGH_THE_VIEW, self.VIEW)

        assert refused.denied
        assert "is a view, and the column restriction has no entry for it" in refused.reason

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT id FROM customers_v",
            "SELECT c.name FROM customers c JOIN customers_v v ON v.id = c.id",
            "SELECT name FROM customers WHERE id IN (SELECT id FROM sales.customers_v)",
        ],
    )
    def test_whatever_the_statement_reads_of_it(self, sql):
        assert _decide(sql, self.VIEW).denied

    def test_an_entry_for_the_view_opens_it_and_is_enforced(self):
        grant = {"columnDenylist": {**DENYLIST, "sales.customers_v": ["tax_code", "ssn", "income"]}}

        assert not _decide("SELECT id, name FROM customers_v", self.VIEW, grant=grant).denied
        assert _decide(THROUGH_THE_VIEW, self.VIEW, grant=grant).denied
        assert _decide("SELECT * FROM customers_v", self.VIEW, grant=grant).denied

    def test_an_entry_that_denies_nothing_is_the_grantor_s_statement_that_nothing_is_denied(self):
        grant = {"columnDenylist": {**DENYLIST, "sales.customers_v": []}}

        assert not _decide(THROUGH_THE_VIEW, self.VIEW, grant=grant).denied

    def test_a_table_list_names_the_view_itself(self):
        assert not _decide(THROUGH_THE_VIEW, self.VIEW, grant={"tableAllowlist": ["customers_v"]}).denied
        assert _decide(THROUGH_THE_VIEW, self.VIEW, grant={"tableAllowlist": ["customers"]}).denied

    @pytest.mark.parametrize(
        ("fmt", "is_view"),
        [
            ("VIRTUAL_VIEW", True),
            ("VIEW", True),
            ("MATERIALIZED VIEW", True),
            ("parquet", False),
            ("EXTERNAL_TABLE", False),
            ("", False),
        ],
    )
    async def test_what_a_scan_stored_says_which_relation_is_a_view(self, domain, fmt, is_view):
        """Glue's table type of a view is stored as the format when the table has no classification."""
        domain.register(domain.source(sourceId="ds-1", athenaDatabase="sales"), "sales", "customers_v", fmt=fmt)

        relations = await domain.catalog().relations(NS, ["customers_v"])

        assert [r.is_view for r in relations.relations] == [is_view]

    @pytest.mark.parametrize("way", sorted(WAYS_IN))
    async def test_on_every_way_in(self, domain, way):
        source_id = domain.source(sourceId="ds-1", athenaDatabase="sales")
        domain.register(source_id, "sales", "customers")
        domain.register(source_id, "sales", "customers_v", fmt="VIRTUAL_VIEW")
        recorder = _recorder(domain)

        with pytest.raises(AccessDeniedError):
            await WAYS_IN[way](recorder, THROUGH_THE_VIEW, _profile("namespace-owner", **RESTRICTED))

        assert recorder.executed() == []
