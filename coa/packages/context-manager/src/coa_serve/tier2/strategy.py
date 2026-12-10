# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Tier 2 pluggable strategy architecture for structured query resolution.

Provides a Protocol-based extension point so the orchestrator can run
multiple structured-query strategies (Ontop VKG, direct NL-to-SQL, future
strategies) with configurable execution policies (sequential, parallel).

Usage::

    # Order is SEMANTIC: earlier strategies win ties (see _resolve_parallel).
    tier = StructuredQueryTier(strategies=[OntopStrategy(...), NLtoSQLStrategy(...)])
    result = await tier.resolve(query, namespace, context, option="best")
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import sqlglot
import structlog
from coa_common.constants import StructuredBackend

from ..exceptions import AccessDeniedError, AmbiguousReferenceError, ReadOnlyRequestError
from ..step_ids import StepId
from ..trace import TraceCollector
from .table_qualifier import resolves_to_cte

if TYPE_CHECKING:
    from ..deadline import Deadline
    from ..tier1.metric_resolver import DeclinedMetricContext

logger = structlog.get_logger(__name__)
# Outcomes that end the request whichever strategy reached them: a policy denial
# (403), an ambiguous-reference refusal (400), a request to change data (403).
_TERMINAL_ERRORS = (AccessDeniedError, AmbiguousReferenceError, ReadOnlyRequestError)


class StrategyOption(StrEnum):
    """Strategy selection values — used by client (options.strategy) and internally."""

    BEST = "best"  # Parallel: run both, return highest confidence
    ONTOP = "ontop"  # Only Ontop / identifies ontop strategy
    NL_TO_SQL = "nl_to_sql"  # Only NL→SQL / identifies nl_to_sql strategy
    ONTOP_FIRST = "ontop_first"  # Sequential: Ontop → NL→SQL fallback
    NL_TO_SQL_FIRST = "nl_to_sql_first"  # Sequential: NL→SQL → Ontop fallback
    DEEP_REASONING = "deep-reasoning"  # Only the bounded tool-use agent (opt-in; never a fallback)
    NL_TO_SPARQL = "nl_to_sparql"  # Only NL→SPARQL against an RDF_SPARQL source / identifies the graph strategy


DEFAULT_STRATEGY = StrategyOption.NL_TO_SQL_FIRST

LEGACY_STRATEGY_ALIASES = {"agentic": StrategyOption.DEEP_REASONING}
"""Deprecated ``options.strategy`` spellings that are accepted.

``agentic`` is the deprecated spelling of ``deep-reasoning``. Unmapped, it
would not 400 — it would fall out of
``Orchestrator._EXPLICIT_STRATEGY_OPTIONS`` and silently resolve to
``DEFAULT_STRATEGY``, running the cheap single-shot fallback chain while the caller
believed it had pinned the agent. Remove once no caller sends it.

Note ``options.mode="deep-reasoning"`` (``coa_serve.mode``) is a DIFFERENT knob on a
different axis: it replaces the whole T1→T2→T3 cascade with the Tier-3 reasoning
loop, whereas this selects which Tier-2 engine answers a structured query. Both
have the deprecated spelling ``agentic``; ``mode`` versus ``strategy`` is what
distinguishes them.
"""


def normalize_strategy_option(value: object) -> object:
    """Map a deprecated ``options.strategy`` spelling onto its member.

    Returns ``value`` unchanged when it is not a known deprecated spelling, including
    for non-string input — ``options`` is caller-controlled, so an unhashable value
    must not raise here.
    """
    if isinstance(value, str):
        return LEGACY_STRATEGY_ALIASES.get(value, value)
    return value


@dataclass
class StrategyResult:
    """Unified result from any Tier 2 strategy."""

    sql: str
    rows: list[dict]
    columns: list[str]
    confidence: float
    strategy_name: str  # StrategyOption value
    trace_steps: list[dict]
    ontop_assembly: bool = False  # True = use ontop assembler (includes sparql, ontology_version)
    data_source_id: str = ""
    row_count: int = 0
    truncated: bool = False
    sparql: str = ""  # SPARQL generated (Ontop / NL→SPARQL); empty for NL→SQL
    # Version of the ontology the VKG executed against (owl:versionInfo, read
    # off the VKG translate response). Empty when the strategy has no VKG leg
    # or the service could not name one.
    ontology_version: str = ""
    retrieved_tables: list[str] = field(default_factory=list)
    expanded_tables: list[str] = field(default_factory=list)
    # The writer's prompt named a metric's formula for a caller whose grant restricts
    # tables or columns (the formula passed Tier 1's judgement for that caller): what
    # the writer wrote holds what the metric's author wrote, and is not handed back.
    metric_formula_shown: bool = False


class NotADataQuery(StrEnum):
    """Why a strategy judged that the question asks for no data, so that nothing is run.

    A strategy that reaches one of these leaves by returning ``None`` and names the
    kind on ``StrategyContext.not_a_data_query``. The sequential chain then tries no
    further strategy over the same backends (``StructuredQueryTier._resolve_sequential``):
    once one way of answering has found that there is no query to write, another one
    writing and running a query for the same question is what this prevents (a
    greeting would make the VKG path compile and run a statement that reads no table).

    ``NO_TABLE`` carries the same word as the SQL firewall's ``StatementRefusal`` and
    means the same statement shape. The firewall says it for a caller without
    ``viewSource`` (the schema-echo guard); for a caller who holds it the firewall
    allows such a statement, and the VKG path asks ``reads_no_stored_table`` before
    running it. ``NO_STATEMENT`` is the SQL writer answering without writing a
    statement at all.

    The firewall's other statement refusal, ``constant_projection``, is deliberately
    not a member. ``SELECT 'yes' FROM orders WHERE amount > 1000`` read a table of the
    grant: the statement is left (the firewall's own rule), but it is no
    evidence that the question asks for no data, so the next strategy still tries.

    A judgment is about the first statement a strategy produced. A strategy that
    wrote a data query, saw it fail and then ran out of ideas has judged nothing -
    NL->SQL's correction shot and the VKG path's rewritten query alike.
    """

    NO_TABLE = "no_table"
    NO_STATEMENT = "no_statement"


def judgment_of_refusal(refusal: object) -> NotADataQuery | None:
    """The judgment a firewall ``StatementRefusal`` amounts to, or None when it is none.

    Only ``no_table``: a statement that reads no stored table. Compared by value so
    that this module needs nothing from the firewall's.
    """
    return NotADataQuery.NO_TABLE if getattr(refusal, "value", None) == NotADataQuery.NO_TABLE.value else None


def not_a_data_query_step_detail(kind: NotADataQuery) -> dict[str, str]:
    """The trace detail of a step left because the question is not a data query: two fixed codes."""
    return {"skipped": "not_a_data_query", "kind": kind.value}


def reads_no_stored_table(sql: str | None) -> bool:
    """True when ``sql`` is one statement that reads no stored table.

    The question the firewall's schema-echo guard asks (its ``no_table`` refusal),
    asked by the dispatch for a statement the firewall ALLOWED because the caller
    holds ``viewSource``: a CTE reference and a row generator (``UNNEST``,
    ``generate_series``) read no stored data, a ``VALUES`` list is no table.
    ``tests/unit/test_not_a_data_query.py`` holds the two to the same answer.

    False for anything that cannot be read as one statement: in doubt the statement
    is run. Never an authorization check.
    """
    if not sql or not sql.strip():
        return False
    try:
        statements = sqlglot.parse(sql, read="trino")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return False
    if len(statements) != 1 or statements[0] is None:
        return False
    return not any(
        table.name and not isinstance(table.this, sqlglot.exp.Func) and not resolves_to_cte(table, on_any_engine=True)
        for table in statements[0].find_all(sqlglot.exp.Table)
    )


@dataclass
class StrategyContext:
    """Shared context passed to all strategies during resolution."""

    embedding: list[float] | None = None
    profile: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    trace: TraceCollector = field(default_factory=TraceCollector)
    model_id: str | None = None
    # Request-scoped time budget. None means "no deadline threaded" — strategies
    # then fall back to their fixed internal timeouts, so an
    # unwired call site degrades safely instead of erroring.
    deadline: Deadline | None = None
    # The governed metric Tier-1 matched but declined to execute, when its
    # residual-qualifier gate fired. None on every other path (no match, a clean
    # Tier-1 hit, or a caller that starts at Tier 2). Carries the authored formula
    # forward so Tier 2 extends the business's definition instead of reinventing it.
    declined_metric: DeclinedMetricContext | None = None
    # Whether a prompt may name a metric's formula for this caller, asked per metric
    # with its formula, declared dimensions and source: Tier 1's judgement of the
    # metric's statement (``Orchestrator._formula_readable``). Read only for a caller
    # whose grant restricts tables or columns; not given, such a caller's prompt names
    # no formula.
    formula_readable: Callable[[str, list[str], str], Awaitable[bool]] | None = None
    # Set by a strategy that returns None because the question is not a data query
    # (see ``NotADataQuery``); read by the sequential chain after that strategy.
    not_a_data_query: NotADataQuery | None = None


@runtime_checkable
class StructuredQueryStrategy(Protocol):
    """Protocol for a pluggable Tier 2 strategy."""

    name: str
    # The structured backends whose classes this strategy can answer; the runner's
    # fallback chains keep a strategy only when these meet the namespace's backends.
    supported_backends: frozenset[StructuredBackend]

    async def resolve(self, query: str, namespace: str, context: StrategyContext) -> StrategyResult | None:
        """Resolve a query with this strategy, returning a result or None on miss."""
        ...


_PARALLEL_STRATEGY_TIMEOUT_S = 90

# Ceiling on rows returned to a caller. `_inject_limit` pushes this value into the
# SQL as a LIMIT (bounding the server-side scan) and `_get_results` pages up to it,
# so both move together. Capped at 10_000 because the result set is serialized as
# JSON across the Context Manager -> MCP -> client boundary with no payload guard.
MAX_RESULT_ROWS = 10_000

# A strategy result with zero rows is accepted as a truthful "no data" answer
# ONLY when the strategy was confident in its query. Below this confidence, an
# empty result is more likely a bad query than a genuinely empty answer, so we
# fall through to the next strategy (and ultimately Tier 3) instead of stopping.
EMPTY_RESULT_CONFIDENCE_FLOOR = 0.3


def capped_max_rows(options: dict[str, Any]) -> int:
    """Cap maxResults to the system maximum."""
    return min(options.get("maxResults", MAX_RESULT_ROWS), MAX_RESULT_ROWS)


# Upper bound on user-provided evidence/hint text folded into a generation prompt.
# Keeps token spend + prompt-injection surface bounded regardless of what the
# caller passes. Overridable via SERVE_EVIDENCE_MAX_CHARS for hard datasets.
_DEFAULT_EVIDENCE_MAX_CHARS = 500


def capped_evidence(evidence: str) -> str:
    """Truncate user-provided evidence to the configured character cap."""
    try:
        limit = max(0, int(os.environ.get("SERVE_EVIDENCE_MAX_CHARS", str(_DEFAULT_EVIDENCE_MAX_CHARS))))
    except (TypeError, ValueError):
        limit = _DEFAULT_EVIDENCE_MAX_CHARS
    return (evidence or "")[:limit]


# Empirically-ordered strategy precedence for parallel ("best") selection.
# LOWER number wins. Ordered by measured reliability on the 22-query TPC-H
# benchmark, NOT by architectural authority:
#     nl_to_sql  mean_f1 0.590, execution_rate 1.00
#     ontop      mean_f1 0.055, execution_rate 0.41
# Revisit this table when the VKG path improves — it is a statement about the
# current implementation, not about which approach is better in principle.
#
# nl_to_sparql only ever competes in a namespace that has a graph source, where it
# is the only strategy that can see graph classes; it ranks ahead of ontop, matching
# the fallback-chain order (nl_to_sql → nl_to_sparql → ontop).
_STRATEGY_PRECEDENCE: dict[str, int] = {
    StrategyOption.NL_TO_SQL: 0,
    StrategyOption.NL_TO_SPARQL: 1,
    StrategyOption.ONTOP: 2,
}

# Options that pin exactly one strategy by name.
_PINNABLE_STRATEGIES: frozenset[str] = frozenset(
    {StrategyOption.DEEP_REASONING, StrategyOption.ONTOP, StrategyOption.NL_TO_SQL, StrategyOption.NL_TO_SPARQL}
)

# Backends assumed for a namespace whose backends the caller did not supply: SQL.
_DEFAULT_BACKENDS: frozenset[StructuredBackend] = frozenset({StructuredBackend.SQL})


def _strategy_precedence(strategy_name: str) -> int:
    """Rank a strategy for deterministic tie-breaking (lower wins)."""
    return _STRATEGY_PRECEDENCE.get(strategy_name, len(_STRATEGY_PRECEDENCE))


# Ontop emits this when the SPARQL matches no R2RML mapping: a syntactically
# valid query carrying no data. It can come back with a confidence as high as
# 0.73, so neither the row count nor the confidence flags it.
_DEGENERATE_SQL_MARKERS = ("uselessVariable",)


def is_degenerate_result(result: StrategyResult) -> bool:
    """True when a strategy returned a structurally empty no-mapping query.

    Distinct from `is_low_confidence_empty`: this fires regardless of confidence,
    because the SQL itself proves nothing was resolved.
    """
    sql = result.sql or ""
    return any(marker in sql for marker in _DEGENERATE_SQL_MARKERS)


# A refusal says which kind it is. RANGE: the question names a period the tables do not cover,
# so the tables are the authority and the refusal is final. FIELD: no column holds the measure,
# which a document may still answer, so the orchestrator lets it fall through to Tier 3 when the
# namespace has an unstructured source.
NOT_ANSWERABLE_RANGE = "range"
NOT_ANSWERABLE_FIELD = "field"
# UNMARKED: the refusal's statement shape without its prefix (``is_unmarked_literal_refusal_sql``).
# Recognised only with the OpenAI-compatible provider, and then handled like FIELD when the
# namespace has an unstructured source; otherwise it stays an ordinary row.
NOT_ANSWERABLE_UNMARKED = "unmarked"
# Every marker a writer is told to start a refusal with. A marker is for the layer that
# reads it: an asker is given a sentence instead (``plain_answers``).
NOT_ANSWERABLE_PREFIXES = {
    "NOT_ANSWERABLE_RANGE:": NOT_ANSWERABLE_RANGE,
    "NOT_ANSWERABLE_FIELD:": NOT_ANSWERABLE_FIELD,
}

# The only statement shape the writer is told to use for a refusal: a bare literal SELECT with
# one aliased column. Comments and a trailing semicolon are stripped before matching.
_NOT_ANSWERABLE_SQL_RE = re.compile(
    r"^select\s+'not_answerable_(?:range|field):(?:[^']|'')*'\s+as\s+\"?answer\"?$",
    re.IGNORECASE,
)
_SQL_LINE_COMMENT_RE = re.compile(r"--[^\n]*")


def is_bare_not_answerable_sql(sql: str | None) -> bool:
    """True when ``sql`` is exactly the writer's ``SELECT 'NOT_ANSWERABLE_…' AS answer`` refusal."""
    if not sql:
        return False
    flat = _SQL_LINE_COMMENT_RE.sub(" ", sql)
    flat = " ".join(flat.split()).rstrip(";").strip()
    return bool(_NOT_ANSWERABLE_SQL_RE.match(flat))


def _is_string_literal_projection(projection: sqlglot.exp.Expression) -> bool:
    node = projection.this if isinstance(projection, sqlglot.exp.Alias) else projection
    return isinstance(node, sqlglot.exp.Literal) and node.is_string


def is_unmarked_literal_refusal_sql(sql: str | None) -> bool:
    """True when ``sql`` is one table-less SELECT whose every projection is a bare string literal.

    ``SELECT 'Cannot determine: the schema has no such data' AS answer``: the shape the
    writer is told to use for a refusal, with a sentence of its own instead of the
    ``NOT_ANSWERABLE_…:`` prefix. Such a statement reads nothing, so its row is text the
    model wrote, not data. Anything that computes (``SELECT 1``, ``SELECT 2 + 2``,
    ``SELECT CURRENT_DATE``, ``SELECT 'a' || 'b'``), reads a table, or has a clause other
    than the projection list is not this shape. A property of the SQL only; which provider
    it counts for is decided in :func:`not_answerable_kind`.
    """
    if not sql or not sql.strip():
        return False
    try:
        statements = sqlglot.parse(sql, read="trino")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return False
    if len(statements) != 1 or type(statements[0]) is not sqlglot.exp.Select:
        return False
    select = statements[0]
    # Nothing but the projection list: no FROM, WITH, WHERE, LIMIT, DISTINCT or any other clause.
    if any(value for key, value in select.args.items() if key not in ("expressions", "kind")):
        return False
    projections = select.expressions
    return bool(projections) and all(_is_string_literal_projection(projection) for projection in projections)


# What a writer writes for a question that asks to change data rather than read it, whatever
# the change names (a value the column does not hold included). Not a refusal of the data: a
# strategy that reads it as its first statement refuses the request (``ReadOnlyRequestError``),
# as it refuses a first statement that would change data.
NOT_ANSWERABLE_WRITE_MARKER = "NOT_ANSWERABLE_WRITE"
# One string literal that opens with the marker, under any alias or none, and nothing else:
# no FROM, no clause, no second column. Read without the parser, as the other refusal shape is.
_WRITE_REQUEST_SQL_RE = re.compile(
    rf"""^select\s+'(?-i:{NOT_ANSWERABLE_WRITE_MARKER})[ \t]*[:：](?:[^']|'')*'"""
    r"""(?:\s+(?:as\s+)?(?:[a-z_][a-z0-9_]*|"[^"]+"))?$""",
    re.IGNORECASE,
)


def is_write_request_sql(sql: str | None) -> bool:
    """True when ``sql`` is the writer's ``SELECT 'NOT_ANSWERABLE_WRITE: …' AS answer``.

    One table-less SELECT of one string literal (any alias or none) that starts with
    the marker. A value read from a table is data whatever it starts with, and a
    statement with more columns or a clause is not this shape. Comments and a
    trailing semicolon are stripped before matching.
    """
    if not sql:
        return False
    flat = _SQL_LINE_COMMENT_RE.sub(" ", sql)
    flat = " ".join(flat.split()).rstrip(";").strip()
    return bool(_WRITE_REQUEST_SQL_RE.match(flat))


def not_answerable_kind(result: StrategyResult) -> str | None:
    """The refusal kind (``range`` or ``field``) when a strategy answered that the data cannot answer.

    The refusal is exactly one row with one ``answer`` cell that starts with
    ``NOT_ANSWERABLE_RANGE:`` or ``NOT_ANSWERABLE_FIELD:``, produced by a bare literal
    ``SELECT '...' AS answer`` statement. All three must hold, so a real data row whose value
    happens to start with the prefix is not taken for a refusal.

    The SQL writer is told to return this row for a period the tables do not cover or a measure
    no column holds, and the SPARQL path builds the same row. It wins only when no other strategy
    produced a real answer (see ``_resolve_parallel``). Whether the confidence floor keeps it
    depends on the kind (see the orchestrator's Tier-2 gate). Returns None for anything else.
    """
    if len(result.rows) != 1:
        return None
    if not is_bare_not_answerable_sql(result.sql):
        if is_unmarked_literal_refusal_sql(result.sql):
            return NOT_ANSWERABLE_UNMARKED
        return None
    first = result.rows[0]
    if isinstance(first, dict):
        if len(first) != 1:
            return None
        key, value = next(iter(first.items()))
        if str(key).lower() != "answer":
            return None
    elif isinstance(first, (list, tuple)):
        if len(first) != 1:
            return None
        value = first[0]
    else:
        return None
    if not isinstance(value, str):
        return None
    text = value.lstrip()
    for prefix, kind in NOT_ANSWERABLE_PREFIXES.items():
        if text.startswith(prefix):
            return kind
    return None


# What a refusal is about, as an asker is told it. TABLE: the question names a table or view the
# data domain cannot be asked about. The prompts name RANGE and FIELD only; a writer also writes
# TABLE, another suffix of its own, or none (``NOT_ANSWERABLE: …``), and those are UNKNOWN.
NOT_ANSWERABLE_TABLE = "table"
NOT_ANSWERABLE_UNKNOWN = "unknown"
_NOT_ANSWERABLE_SUFFIX_KINDS = {
    "RANGE": NOT_ANSWERABLE_RANGE,
    "FIELD": NOT_ANSWERABLE_FIELD,
    "TABLE": NOT_ANSWERABLE_TABLE,
}

# The marker as a family: ``NOT_ANSWERABLE`` as a word of its own, with any suffix or none, and
# the colon after it when there is one. A list of the suffixes the prompts name does not hold
# what a model writes.
NOT_ANSWERABLE_MARKER_RE = re.compile(
    r"(?<![A-Za-z0-9_])NOT_ANSWERABLE(?:_([A-Za-z0-9_]*[A-Za-z0-9]))?(?![A-Za-z0-9_])[ \t]*[:：]?[ \t]*",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class NotAnswerableMarker:
    """A writer's refusal as an asker is to be told it: what it is about, and the writer's own words."""

    # ``range``, ``field``, ``table`` or ``unknown``: never the writer's suffix itself.
    kind: str
    # The row's text after the marker.
    reason: str


def not_answerable_marker(result: StrategyResult) -> NotAnswerableMarker | None:
    """The refusal a writer marked with ``NOT_ANSWERABLE``, whatever suffix it gave the marker, else None.

    One row with one cell that starts with the marker, from a statement that reads
    no table and projects string literals only (the shape the writer is told to
    refuse in). Such a row is text the model wrote, so it is for this layer, and an
    asker is given a sentence instead (``plain_answers``). A value read from a
    table is data, whatever it starts with.

    This is about what the asker reads. Where the result goes next (final, or on to
    Tier 3) is still decided by :func:`not_answerable_kind`, which knows the two
    kinds the prompts name and treats every other literal row as unmarked.
    """
    if len(result.rows) != 1:
        return None
    if not is_bare_not_answerable_sql(result.sql) and not is_unmarked_literal_refusal_sql(result.sql):
        return None
    first = result.rows[0]
    if isinstance(first, dict):
        cells = list(first.values())
    elif isinstance(first, (list, tuple)):
        cells = list(first)
    else:
        return None
    if len(cells) != 1 or not isinstance(cells[0], str):
        return None
    text = cells[0].strip()
    match = NOT_ANSWERABLE_MARKER_RE.match(text)
    if match is None:
        return None
    kind = _NOT_ANSWERABLE_SUFFIX_KINDS.get((match.group(1) or "").upper(), NOT_ANSWERABLE_UNKNOWN)
    return NotAnswerableMarker(kind=kind, reason=text[match.end() :].strip())


def is_not_answerable_result(result: StrategyResult) -> bool:
    """True when a strategy returned a refusal row of either kind (see ``not_answerable_kind``)."""
    return not_answerable_kind(result) is not None


def is_low_confidence_empty(result: StrategyResult) -> bool:
    """True when a result returned no rows AND the strategy had low confidence.

    Such a result is treated as a miss (fall through to the next strategy /
    Tier 3) rather than a final answer, since a low-confidence query that
    returns nothing is more likely wrong than genuinely empty. A confident
    empty result (>= floor) is kept as a valid "no data found" answer.
    """
    return result.row_count == 0 and result.confidence < EMPTY_RESULT_CONFIDENCE_FLOOR


def _backends_of(strategy: StructuredQueryStrategy) -> frozenset[StructuredBackend]:
    """The backends ``strategy`` answers; SQL when it does not say (as ``_strategies_for`` reads a namespace)."""
    backends = getattr(strategy, "supported_backends", None)
    return backends if isinstance(backends, frozenset) and backends else _DEFAULT_BACKENDS


def _failed_step_id(strategy_name: str) -> str:
    """Trace step ID for an abandoned strategy, namespaced by its family."""
    families = {StrategyOption.NL_TO_SQL: "sql", StrategyOption.NL_TO_SPARQL: "sparql"}
    return f"t2.{families.get(strategy_name, 'vkg')}.failed"


class StructuredQueryTier:
    """Runs registered strategies with sequential fallback or parallel execution.

    Constructed once with the full strategy list. Call ``resolve()`` with an
    option to control per-request behavior (which strategies, sequential vs parallel).
    """

    def __init__(self, strategies: list[StructuredQueryStrategy]):
        """Store the ordered strategy list used for fallback/parallel resolution.

        Args:
            strategies: Registered Tier-2 strategies, in fallback priority order.
        """
        self._strategies = list(strategies)

    async def resolve(
        self,
        query: str,
        namespace: str,
        context: StrategyContext,
        *,
        option: str | StrategyOption = DEFAULT_STRATEGY,
        structured_backends: frozenset[StructuredBackend] | None = None,
    ) -> StrategyResult | None:
        """Execute strategies for the given option. Returns first successful result, or None.

        ``structured_backends`` are the namespace's backends (``SourceComposition``);
        the fallback chains keep only strategies serving one of them. ``None`` means
        SQL.
        """
        strategies = self._strategies_for(option, structured_backends)
        if option == StrategyOption.BEST:
            return await self._resolve_parallel(query, namespace, context, strategies)
        return await self._resolve_sequential(query, namespace, context, strategies)

    def _strategies_for(
        self, option: str, structured_backends: frozenset[StructuredBackend] | None = None
    ) -> list[StructuredQueryStrategy]:
        """Select and order strategies based on the option and the namespace's backends.

        A pinned strategy runs as asked — caller intent is never overridden by
        backend selection. Every chain keeps only strategies whose backends meet the
        namespace's, in registration order: a SQL-only namespace never runs the
        SPARQL strategy, a graph-only one never runs the SQL ones, and a mixed one
        runs all of them, each gated to its own classes by the T-Box gate.
        """
        # Normalize here as well as in the orchestrator: a direct caller (test,
        # benchmark harness) reaching resolve(option=...) with the deprecated
        # spelling must still get the agent, not the fallback chain.
        option = normalize_strategy_option(option)
        if option in _PINNABLE_STRATEGIES:
            # The deep-reasoning agent is opt-in only: it runs solely when pinned here,
            # never as a fallback in any of the sequential/parallel paths below.
            return [s for s in self._strategies if s.name == option]
        backends = structured_backends if structured_backends is not None else _DEFAULT_BACKENDS
        fallback = [
            s for s in self._strategies if s.name != StrategyOption.DEEP_REASONING and s.supported_backends & backends
        ]
        if option == StrategyOption.ONTOP_FIRST:
            # Stable sort: matching strategy moves to front; others keep insertion order.
            return sorted(fallback, key=lambda s: s.name != StrategyOption.ONTOP)
        if option == StrategyOption.NL_TO_SQL_FIRST:
            return sorted(fallback, key=lambda s: s.name != StrategyOption.NL_TO_SQL)
        # "best" or unrecognized — use all in configured order
        if option != StrategyOption.BEST:
            logger.debug("strategy_option_passthrough", option=option)
        return fallback

    async def _resolve_sequential(
        self, query: str, namespace: str, context: StrategyContext, strategies: list[StructuredQueryStrategy]
    ) -> StrategyResult | None:
        attempted: list[str] = []
        # When the chain includes NL→SPARQL, a non-empty result below the floor does not
        # end it: the orchestrator discards it unless Tier 2 is pinned, so stopping on it
        # would starve NL→SPARQL. The best such result is kept and returned only when no
        # later strategy does better, so a pinned Tier 2 still gets an answer. Without
        # NL→SPARQL in the chain, that result ends it.
        defers = any(s.name == StrategyOption.NL_TO_SPARQL for s in strategies)
        deferred: StrategyResult | None = None
        # Backends over which a strategy has judged the question not a data query
        # (``NotADataQuery``). A later strategy that serves only those is not tried:
        # it would write, and maybe run, a query for a question that asks for none.
        # A strategy over another backend still is - the SQL writer speaks for the
        # tables it was shown, not for a graph source.
        judged: frozenset[StructuredBackend] = frozenset()
        for strategy in strategies:
            if judged and _backends_of(strategy) <= judged:
                logger.info("strategy_not_tried_not_a_data_query", strategy=strategy.name, attempted=attempted)
                continue
            attempted.append(strategy.name)
            context.not_a_data_query = None
            try:
                result = await strategy.resolve(query, namespace, context)
                if result is None and isinstance(context.not_a_data_query, NotADataQuery):
                    logger.info(
                        "strategy_not_a_data_query",
                        strategy=strategy.name,
                        kind=context.not_a_data_query.value,
                        attempted=attempted,
                    )
                    judged = judged | _backends_of(strategy)
                    continue
                if result is not None:
                    if is_low_confidence_empty(result):
                        logger.info(
                            "strategy_low_confidence_empty",
                            strategy=strategy.name,
                            confidence=result.confidence,
                            attempted=attempted,
                        )
                        context.trace.record(
                            _failed_step_id(strategy.name),
                            "failed",
                            0,
                            detail={
                                "strategy": strategy.name,
                                "reason": "empty_low_confidence",
                                "confidence": result.confidence,
                            },
                        )
                        continue
                    if defers and result.confidence < EMPTY_RESULT_CONFIDENCE_FLOOR:
                        logger.info(
                            "strategy_low_confidence_deferred",
                            strategy=strategy.name,
                            confidence=result.confidence,
                            row_count=result.row_count,
                            attempted=attempted,
                        )
                        context.trace.record(
                            _failed_step_id(strategy.name),
                            "failed",
                            0,
                            detail={
                                "strategy": strategy.name,
                                "reason": "low_confidence",
                                "confidence": result.confidence,
                            },
                        )
                        if deferred is None or result.confidence > deferred.confidence:
                            deferred = result
                        continue
                    logger.info(
                        "strategy_resolved",
                        strategy=strategy.name,
                        confidence=result.confidence,
                        row_count=result.row_count,
                        attempted=attempted,
                    )
                    return result
            except Exception as e:
                logger.warning(
                    "strategy_failed",
                    strategy=strategy.name,
                    error=type(e).__name__,
                    message=str(e)[:200],
                )
                if isinstance(e, _TERMINAL_ERRORS):
                    # Terminal outcomes, not strategy misses: they must reach the client.
                    raise
                # Record a visible step so the trace explains why this strategy
                # was abandoned and the next one tried (avoids silent transitions
                # when a strategy raises before recording its own failure step).
                context.trace.record(
                    _failed_step_id(strategy.name),
                    "failed",
                    0,
                    detail={"strategy": strategy.name, "error": type(e).__name__},
                )
                continue
        if deferred is not None:
            logger.info(
                "strategy_resolved_low_confidence",
                strategy=deferred.strategy_name,
                confidence=deferred.confidence,
                attempted=attempted,
            )
            return deferred
        logger.info("strategy_all_failed", attempted=attempted)
        return None

    async def _resolve_parallel(
        self, query: str, namespace: str, context: StrategyContext, strategies: list[StructuredQueryStrategy]
    ) -> StrategyResult | None:
        # Each parallel strategy gets isolated context to avoid shared-state races.
        per_strategy_contexts = [
            StrategyContext(
                embedding=context.embedding,
                profile=dict(context.profile),
                options=dict(context.options),
                trace=TraceCollector(),
                model_id=context.model_id,
                deadline=context.deadline,
                # Frozen dataclass, so the shared reference carries no race — and it
                # must be copied here or the parallel path silently loses the
                # governed definition the sequential path gets.
                declined_metric=context.declined_metric,
                formula_readable=context.formula_readable,
            )
            for _ in strategies
        ]

        async def _run_with_timeout(strategy: StructuredQueryStrategy, ctx: StrategyContext) -> StrategyResult | None:
            return await asyncio.wait_for(strategy.resolve(query, namespace, ctx), timeout=_PARALLEL_STRATEGY_TIMEOUT_S)

        results = await asyncio.gather(
            *[_run_with_timeout(s, ctx) for s, ctx in zip(strategies, per_strategy_contexts, strict=True)],
            return_exceptions=True,
        )

        # Re-raise terminal exceptions (see _resolve_sequential).
        for r in results:
            if isinstance(r, _TERMINAL_ERRORS):
                raise r
            if isinstance(r, BaseException) and not isinstance(r, Exception):
                raise r

        errors = [
            (s.name, type(r).__name__, str(r)[:100])
            for s, r in zip(strategies, results, strict=True)
            if isinstance(r, Exception)
        ]
        if errors:
            logger.warning(
                "tier2_parallel_errors",
                errors=[{"strategy": n, "error": t, "message": m} for n, t, m in errors],
            )

        valid_with_ctx = [
            (r, ctx) for r, ctx in zip(results, per_strategy_contexts, strict=True) if isinstance(r, StrategyResult)
        ]
        acceptable = [
            (r, ctx) for r, ctx in valid_with_ctx if not is_low_confidence_empty(r) and not is_degenerate_result(r)
        ]
        if not acceptable:
            if valid_with_ctx:
                logger.info(
                    "tier2_parallel_all_low_confidence_empty",
                    candidates=[r.strategy_name for r, _ in valid_with_ctx],
                )
                # Record a visible failure step per abandoned candidate so the
                # trace explains why Tier 2 fell through (mirrors the sequential
                # path); the per-strategy isolated traces are otherwise dropped.
                for r, _ in valid_with_ctx:
                    context.trace.record(
                        _failed_step_id(r.strategy_name),
                        "failed",
                        0,
                        detail={
                            "strategy": r.strategy_name,
                            "reason": "empty_low_confidence",
                            "confidence": r.confidence,
                        },
                    )
            return None
        # Pick by deterministic precedence, not LLM self-reported confidence: model
        # self-assessments within noise of each other would swap the winner between
        # identical requests. Confidence is only an admission floor. The precedence
        # is empirical (NL→SQL measurably outperforms Ontop), not architectural.
        # A NOT_ANSWERABLE refusal ranks below every real answer, so another strategy's rows beat
        # it; it wins only when no strategy produced a real answer (it is then final).
        acceptable.sort(
            key=lambda pair: (
                is_not_answerable_result(pair[0]),
                _strategy_precedence(pair[0].strategy_name),
                -pair[0].confidence,
            )
        )
        winner, winner_ctx = acceptable[0]
        logger.info(
            "tier2_parallel_winner",
            strategy=winner.strategy_name,
            confidence=winner.confidence,
            selected_by="precedence",
            candidates=[{"strategy": r.strategy_name, "confidence": r.confidence} for r, _ in acceptable],
        )
        # Merge winner's trace steps into caller's trace (via record() so on_record callback fires for UI)
        for step in winner_ctx.trace.steps:
            context.trace.record(
                step.step,
                step.status,
                step.duration_ms,
                detail=step.detail,
                tool_used=step.tool_used,
                parallel_group=step.parallel_group,
                wall_ms=step.wall_ms,
            )
        # Emit a synthetic step so the UI knows which strategy was chosen
        context.trace.record(StepId.T2_STRATEGY_SELECTED, "success", 0, detail={"strategy": winner.strategy_name})
        logger.info(
            "tier2_parallel_resolved",
            winner=winner.strategy_name,
            winner_confidence=winner.confidence,
            candidates=[
                {"strategy": r.strategy_name, "confidence": r.confidence, "row_count": r.row_count}
                for r, _ in valid_with_ctx
            ],
        )
        return winner
