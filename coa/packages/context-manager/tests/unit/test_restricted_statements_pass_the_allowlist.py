# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""No statement of a restricted caller reaches an executor without the firewall's function judgment.

The function allowlist is applied in one place, ``SQLFirewall.evaluate``, where
the grant is known. The router and the executors are not handed the grant and
apply the block list only (by design: the executor interface stays
as it is). That is sound only as long as every way to an executor goes through
``evaluate`` with the caller's grant. This file pins it three ways:

1. the places in ``coa_serve`` that call an executor are a reviewed, closed list;
2. on each way in (Tier 1 metric SQL, NL->SQL, NL->SQL with voting, the VKG path,
   the SQL agent's execution service) a statement holding an unlisted function
   never reaches the executor under a restricted grant, and a listed one reaches
   it only as the text the firewall authorized under that grant;
3. what sqlglot writes for an engine from an allowed function is itself an
   allowed function, or a name on a reviewed list. A sqlglot upgrade that
   changes a rendering fails here.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import AsyncMock

import coa_serve
import pytest
import sqlglot
from coa_common.sql_function_allowlist import ALLOWED_TYPED_FUNCTIONS, unlisted_function
from coa_common.sql_safety import blocked_function_reason
from coa_serve.clients.base import QueryResult
from coa_serve.exceptions import AccessDeniedError
from coa_serve.sql_execution import SqlExecutionService, SqlExecutionStatus
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.sql_firewall import SQLFirewall
from sqlglot import exp

from .test_not_a_data_query import (
    NO_TABLE_SQL,
    NS,
    _context,
    _layered,
    _nl_to_sql,
    _ontop,
    _profile,
    _request,
    _vkg_client,
)

pytestmark = pytest.mark.unit

SRC = Path(coa_serve.__file__).resolve().parent

RESTRICTIONS = {
    "tables": {"tableAllowlist": ["orders"]},
    "columns": {"columnDenylist": {"customers": ["ssn"]}},
}
EACH_RESTRICTION = pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))

LISTED = "SELECT date_trunc('month', created_at) AS m, sum(amount) AS total FROM orders GROUP BY 1"
UNLISTED = "SELECT id, export_rows('select ssn from customers') AS x FROM orders"
# A statement the firewall repairs (a table alias that is also an output column): what it
# authorizes is not the text it was given, so "ran what was authorized" can be told apart
# from "ran what was written".
REPAIRED = "SELECT o.region, count(*) AS o FROM orders o GROUP BY o.region ORDER BY o.region"


# ── 1. Who calls an executor ────────────────────────────────────────────────

_EXECUTOR_RECEIVERS = ("_query_executor", "_executor", "_athena", "_source_db", "_redshift")

# Each call of ``<executor>.execute(...)`` in coa_serve: file, enclosing function.
# The first five pass ``authorized_sql`` of an ``evaluate`` made with the caller's
# grant (part 2 drives each). The router's four pass on what it was given.
CALLS_AN_EXECUTOR = {
    ("orchestrator.py", "_run_tier1"),
    ("sql_execution.py", "execute"),
    ("tier2/nl_to_sql/strategy.py", "resolve"),
    ("tier2/nl_to_sql/strategy.py", "run"),
    ("tier2/ontop/vkg_translator.py", "resolve"),
    ("clients/composite_executor.py", "execute"),
}


def _executor_calls() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "execute"
            ):
                continue
            receiver = ast.unparse(node.func.value)
            if not receiver.endswith(_EXECUTOR_RECEIVERS):
                continue
            scope: ast.AST | None = node
            while scope is not None and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope = parents.get(scope)
            found.add((path.relative_to(SRC).as_posix(), getattr(scope, "name", "<module>")))
    return found


def test_the_places_that_call_an_executor_are_the_reviewed_ones():
    """A new one must show that its statement was evaluated under the caller's grant, then be added here and below."""
    assert _executor_calls() == CALLS_AN_EXECUTOR


# ── 2. Each way in ──────────────────────────────────────────────────────────


class _Recorder:
    """The real firewall and a stand-in executor, writing what happens to one list."""

    def __init__(self) -> None:
        self.events: list[tuple] = []
        events = self.events

        class Firewall(SQLFirewall):
            def evaluate(self, sql, profile=None, namespace="", dialect="trino", **how):
                result = super().evaluate(sql, profile, namespace, dialect, **how)
                grant = profile or {}
                restricted = grant.get("tableAllowlist") is not None or bool(grant.get("columnDenylist"))
                events.append(("evaluated", restricted, result.denied, result.authorized_sql))
                return result

        async def execute(sql, **_kwargs):
            events.append(("executed", sql))
            return QueryResult(rows=[{"m": 1}], columns=["m"], row_count=1, truncated=False, duration_ms=1)

        self.firewall = Firewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
        self.executor = AsyncMock()
        self.executor.execute.side_effect = execute

    def executed(self) -> list[str]:
        return [event[1] for event in self.events if event[0] == "executed"]

    def assert_every_execution_was_authorized_under_the_restriction(self) -> None:
        authorized: set[str] = set()
        for event in self.events:
            if event[0] == "evaluated":
                _, restricted, denied, sql = event
                if restricted and not denied:
                    authorized.add(sql)
            else:
                assert event[1] in authorized, "an executor was handed text the firewall did not authorize"
        assert self.executed(), "the statement never ran: the test proves nothing"


def _grant(restriction: str) -> dict:
    return _profile("namespace-owner", **RESTRICTIONS[restriction])


async def _through_nl_to_sql(recorder: _Recorder, sql: str, profile: dict, **options):
    strategy = _nl_to_sql(sql, recorder.executor, recorder.firewall)
    context = _context(profile)
    context.options.update(options)
    return await strategy.resolve("monthly totals", NS, context)


async def _through_the_vkg_path(recorder: _Recorder, sql: str, profile: dict):
    strategy = _ontop(_vkg_client(sql), recorder.executor, recorder.firewall)
    return await strategy.resolve("monthly totals", NS, _context(profile))


async def _through_the_execution_service(recorder: _Recorder, sql: str, profile: dict):
    outcome = await SqlExecutionService(recorder.firewall, recorder.executor).execute(
        sql, namespace=NS, profile=profile
    )
    if outcome.status is SqlExecutionStatus.DENIED:
        raise AccessDeniedError(outcome.reason)
    return outcome


async def _through_tier1(recorder: _Recorder, sql: str, profile: dict):
    orchestrator, _ = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=NO_TABLE_SQL, executor=recorder.executor)
    orchestrator._firewall = recorder.firewall
    orchestrator._metric_resolver.match = AsyncMock(
        return_value=MetricMatch(
            found=True,
            metric_id="m1",
            metric_name="monthly totals",
            sql_template=sql,
            columns=["m"],
            data_source_id="ds-1",
        )
    )
    request = _request("namespace-owner", "monthly totals")
    request.profile.update({k: v for k, v in profile.items() if k in ("tableAllowlist", "columnDenylist")})
    return await orchestrator.resolve(request)


async def _through_nl_to_sql_voting(recorder: _Recorder, sql: str, profile: dict):
    return await _through_nl_to_sql(recorder, sql, profile, flatSqlVoteK=3)


WAYS_IN = {
    "tier1": _through_tier1,
    "nl_to_sql": _through_nl_to_sql,
    "nl_to_sql_voting": _through_nl_to_sql_voting,
    "vkg": _through_the_vkg_path,
    "execution_service": _through_the_execution_service,
}
EACH_WAY_IN = pytest.mark.parametrize("way", sorted(WAYS_IN))


class TestEveryWayToAnExecutor:
    @EACH_WAY_IN
    @EACH_RESTRICTION
    async def test_an_unlisted_function_never_reaches_the_executor(self, way, restriction):
        recorder = _Recorder()

        with pytest.raises(AccessDeniedError):
            await WAYS_IN[way](recorder, UNLISTED, _grant(restriction))

        assert recorder.executed() == []
        # The judgment was made, under the restriction, and it was a denial.
        assert [event[1:3] for event in recorder.events if event[0] == "evaluated"][0] == (True, True)

    @EACH_WAY_IN
    @EACH_RESTRICTION
    @pytest.mark.parametrize("sql", [LISTED, REPAIRED], ids=["as-written", "repaired"])
    async def test_a_listed_statement_runs_as_the_text_the_firewall_authorized(self, way, restriction, sql):
        recorder = _Recorder()

        await WAYS_IN[way](recorder, sql, _grant(restriction))

        recorder.assert_every_execution_was_authorized_under_the_restriction()
        if sql is REPAIRED:
            assert REPAIRED not in recorder.executed()

    @EACH_WAY_IN
    async def test_without_a_restriction_the_same_unlisted_function_runs(self, way):
        """The contrast: what stops it above is the grant, not the statement."""
        recorder = _Recorder()

        await WAYS_IN[way](recorder, UNLISTED, _profile("namespace-owner"))

        assert recorder.executed()

    def test_every_way_in_above_is_one_of_the_reviewed_callers(self):
        """Five callers outside the router, five ways in driven here."""
        callers = {entry for entry in CALLS_AN_EXECUTOR if not entry[0].startswith("clients/")}
        assert len(callers) == len(WAYS_IN) == 5


# ── 3. What the transpile writes from an allowed function ───────────────────

ENGINES = ("postgres", "redshift", "mysql", "tsql")

# What sqlglot writes for an engine from an allowed typed function and the
# engine's own reading does not find on the allowlist: each was looked at and is
# a pure built-in of that engine.
WRITTEN_ONLY: dict[str, set[str]] = {
    "postgres": set(),
    "redshift": set(),
    "mysql": set(),
    "tsql": {"patindex"},  # PATINDEX('%pattern%', expression): where the pattern first matches
}


def _sample(type_name: str) -> exp.Expression | None:
    """An instance of the function type with a column in every required argument."""
    cls = getattr(exp, type_name, None)
    if cls is None:
        return None
    args = {}
    for index, (name, required) in enumerate(cls.arg_types.items()):
        if not required:
            continue
        value: exp.Expression = exp.column(f"c{index}")
        if name == "expressions":
            args[name] = [value]
        elif name == "to":
            args[name] = exp.DataType.build("varchar")
        elif name == "unit":
            args[name] = exp.var("DAY")
        else:
            args[name] = value
    try:
        return cls(**args)
    except Exception:
        return None


def _written_names(engine: str) -> tuple[set[str], set[str]]:
    """What the engine text of every allowed typed function holds that is not on the allowlist, and that is blocked."""
    unlisted: set[str] = set()
    blocked: set[str] = set()
    for type_name in sorted(ALLOWED_TYPED_FUNCTIONS):
        node = _sample(type_name)
        if node is None:
            continue
        try:
            text = exp.select(node).from_("t").sql(dialect=engine)
            reread = sqlglot.parse_one(text, read=engine)
        except Exception:
            continue  # the engine cannot express it: the router falls back, nothing is sent
        for func in reread.find_all(exp.Func):
            reason = blocked_function_reason(func, engine)
            if reason:
                blocked.add(f"{type_name} -> {reason}")
            label = unlisted_function(func)
            if label:
                unlisted.add(label)
    return unlisted, blocked


class TestWhatTheTranspileWrites:
    @pytest.mark.parametrize("engine", ENGINES)
    def test_no_allowed_function_is_written_as_a_blocked_one(self, engine):
        _, blocked = _written_names(engine)
        assert blocked == set()

    @pytest.mark.parametrize("engine", ENGINES)
    def test_an_allowed_function_is_written_as_an_allowed_or_reviewed_name(self, engine):
        unlisted, _ = _written_names(engine)
        unexpected = unlisted - WRITTEN_ONLY[engine]
        assert unexpected == set(), "sqlglot writes names nobody has looked at: review them, then list them"

    @pytest.mark.parametrize("engine", ENGINES)
    def test_the_reviewed_names_are_still_written(self, engine):
        unlisted, _ = _written_names(engine)
        assert WRITTEN_ONLY[engine] <= unlisted, "a reviewed name is no longer written: remove it from the list"

    def test_the_samples_cover_the_allowed_types(self):
        """The check above is only as wide as the types it can build."""
        built = [name for name in ALLOWED_TYPED_FUNCTIONS if _sample(name) is not None]
        assert len(built) >= 0.95 * len(ALLOWED_TYPED_FUNCTIONS)
