# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Context Manager — Serve layer orchestration service.

Hosted on Bedrock AgentCore Runtime. The @app.entrypoint handler receives
queries from all consumer surfaces (Data Layer API Lambda, Playground SSE,
MCP) and coordinates downstream services through tiered resolution.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import time
import uuid
from typing import TYPE_CHECKING, Any

import structlog
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from coa_common.constants import validate_query_text
from coa_common.label_language import LabelPreference
from coa_common.language_tags import LanguageTagError
from coa_common.logging import setup_logging
from coa_common.sparql_config import graph_sources_enabled
from pydantic import ValidationError
from ulid import ULID

from .clients.athena import AthenaQueryExecutor
from .clients.composite_executor import CompositeQueryExecutor
from .clients.neptune import NeptuneGraphClient
from .clients.openai_compat import OpenAICompatLLMClient
from .clients.opensearch import OpenSearchVectorClient
from .clients.sparql_clients import SparqlClientCache
from .config import ServiceConfig, load_config
from .exceptions import (
    AccessDeniedError,
    DataSourceUnavailableError,
    NamespaceNotFoundError,
    NoResultError,
    QueryTranslationError,
    ReadOnlyRequestError,
    ServeError,
)
from .identity import (
    InboundIdentityError,
    display_principal,
    extract_jwt_claims,
    resolve_principal,
    resolve_user_id,
)
from .llm_usage import LlmUsageTracker, start_tracked_task
from .models import InvokeRequest, LlmUsageMetrics, TraceStep
from .namespace_language import bind_label_preference
from .namespace_readiness import NamespaceReadiness
from .orchestrator import Orchestrator
from .query_trace_actions import ACTIONS as QUERY_TRACE_ACTIONS
from .query_trace_actions import GET_ACTION as GET_QUERY_TRACE_ACTION
from .query_trace_actions import (
    Viewer,
    disabled_response,
    handle_get_query_trace,
    handle_list_query_traces,
)
from .query_trace_store import (
    ID_PATTERN,
    QueryTraceRecorder,
    QueryTraceStore,
    Status,
    entry_of,
    store_from_environment,
)
from .role_resolver import ResolvedProfile, resolve_profile
from .schema_visibility import (
    NO_VISIBILITY,
    SchemaVisibility,
    client_error_message,
    schema_visibility_scope,
    scrub_graph_traverse_response,
    scrub_query_result,
    scrub_trace_step,
    scrub_translate_response,
)
from .session_actions import (
    GET_RECENT_SESSION_ACTION,
    SESSION_READ_ACTIONS,
    handle_create_session,
    handle_delete_session,
    handle_get_recent_session,
    handle_get_session_history,
    handle_list_sessions,
    prepare_get_recent_session,
    prepare_get_session_history,
)
from .session_context import load_followup_context
from .session_metadata import SessionMetadataStore
from .sse_emitter import SSEEmitter
from .step_ids import StepId
from .tier1.metric_resolver import MetricResolver
from .tier2.identifier_rules import restricts_data
from .tier2.nl_to_sql.agentic_strategy import AgenticStrategy
from .tier2.nl_to_sql.sql_generator import SQLGenerator
from .tier2.nl_to_sql.strategy import NLtoSQLStrategy
from .tier2.ontop.nl_to_sparql import NLtoSPARQL
from .tier2.ontop.sparql_example_loader import FewShotExampleLoader
from .tier2.ontop.strategy import OntopStrategy
from .tier2.ontop.vkg_translator import VKGTranslator
from .tier2.sampled_values import SampledValues
from .tier2.skip.aoss_provenance import AossProvenanceEvaluator
from .tier2.sparql.nl_to_sparql import NativeNLtoSPARQL
from .tier2.sparql.strategy import SparqlStrategy
from .tier2.sql_firewall import SQLFirewall
from .tier2.strategy import StrategyOption, StructuredQueryTier
from .tier3.graph_traverser import GraphTraverser, is_traversable_uri
from .tier3.knowledge_retriever import (
    KnowledgeRetriever,
    _supporting_content_from_chunk,
    _validated_document_chunks,
)
from .tier3.synthesizer import Synthesizer

if TYPE_CHECKING:
    from .clients.sources_registry import SourcesRegistry
    from .deadline import Deadline
from .tier3.vector_retriever import VectorRetriever
from .trace import TraceCollector

setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
logger = structlog.get_logger(__name__)


@contextlib.asynccontextmanager
async def _lifespan(_app):
    """Release long-lived per-source SPARQL clients when the runtime shuts down."""
    yield
    if _sparql_client_cache is not None:
        await _sparql_client_cache.aclose()


app = BedrockAgentCoreApp(lifespan=_lifespan)

_config: ServiceConfig | None = None
_orchestrator: Orchestrator | None = None
_session_metadata: SessionMetadataStore | None = None
# Query trace history (deployment switch query_trace_history). None: no trace is
# written and the two read actions answer QueryTraceHistoryDisabled.
_query_trace_store: QueryTraceStore | None = None
_sources_registry: SourcesRegistry | None = None
_nl_to_sparql: NLtoSPARQL | None = None
_sparql_client_cache: SparqlClientCache | None = None
_init_lock = asyncio.Lock()
# Keeps a reference to fire-and-forget start-up tasks until they finish.
_background_tasks: set[asyncio.Task] = set()

# Hard upper bound on the per-request transport budget: max(10, min(env, 300)).
# The 300s cap is a deliberate ceiling — even a misconfigured RESOLVE_TIMEOUT_S
# env cannot let a request run unbounded (e.g. toward a Lambda/runtime ceiling),
# and a caller's options.timeoutMs can only NARROW this via Deadline.from_budget,
# never widen it. Floor of 10s keeps a pathological low env from starving requests.
RESOLVE_TIMEOUT_S = max(10, min(int(os.environ.get("RESOLVE_TIMEOUT_S", "120")), 300))
# How long an answer waits for its session to be marked as the most recent one.
_SESSION_TOUCH_TIMEOUT_S = 0.5


def _build_deadline(request) -> Deadline:
    """Build the request-scoped deadline for a query.

    The transport budget is ``RESOLVE_TIMEOUT_S`` — set per-transport by the
    deploying stack (REST/data-layer path vs the longer AgentCore/Playground
    path). The caller may narrow it via ``options.timeoutMs`` but never widen it.
    """
    from .deadline import Deadline

    return Deadline.from_budget(RESOLVE_TIMEOUT_S, request.options.get("timeoutMs"))


# Namespace format constraint — mirrors InvokeRequest.namespace so the 400/404
# split is consistent whether validation happens in the pre-gate below or the
# Pydantic model further down. Anchored so a partial match (e.g. an embedded
# valid substring inside "../../evil") does not accidentally pass.
_NAMESPACE_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")


def _register_sparql_strategy(
    strategies: list,
    *,
    graph_client,
    llm_client,
    sources_registry,
    vector_client,
    oss_ontology_index: str,
    firewall: SQLFirewall,
) -> SparqlStrategy | None:
    """Register the native SPARQL strategy when the graph-sources switch is on.

    Ships dark: with the switch off the list is untouched. Inserted just before Ontop,
    so in a mixed namespace the default chain runs NL→SQL, then NL→SPARQL, then
    Ontop: Ontop answers from the SQL mappings with a low measured accuracy. The
    runner only selects it for a namespace that has a graph source, or a request
    that pins it. ``firewall`` is the SQL strategies' own, so Cedar admits the same
    principals to the graph path as to the SQL path.
    """
    if not graph_sources_enabled():
        return None
    strategy = SparqlStrategy(
        translator=NativeNLtoSPARQL(graph_client=graph_client, llm_client=llm_client),
        sources_registry=sources_registry,
        vector_client=vector_client,
        oss_ontology_index=oss_ontology_index,
        namespace_authorizer=firewall,
    )
    ontop_at = next((i for i, s in enumerate(strategies) if getattr(s, "name", None) == StrategyOption.ONTOP), None)
    if ontop_at is None:
        strategies.append(strategy)
    else:
        strategies.insert(ontop_at, strategy)
    logger.info("sparql_strategy_registered")
    return strategy


def _build_llm_client(config: ServiceConfig) -> OpenAICompatLLMClient:
    """The LLM client: the model gateway's (an OpenAI-compatible endpoint). There is no other provider."""
    return OpenAICompatLLMClient(model_id=config.bedrock_model_id, region=config.bedrock_region)


async def _ensure_initialized():
    """Initialize config and orchestrator on first request."""
    global _config, _orchestrator
    global _session_metadata, _sources_registry, _nl_to_sparql, _sparql_client_cache, _query_trace_store
    if _orchestrator is not None:
        return
    async with _init_lock:
        if _orchestrator is not None:
            return
        config = await asyncio.to_thread(load_config)

        # Session metadata store (optional — requires SESSION_METADATA_TABLE)
        if config.session_metadata_table:
            _session_metadata = SessionMetadataStore(
                table_name=config.session_metadata_table,
                region=config.bedrock_region,
            )

        # Query trace store (optional — requires QUERY_TRACES_TABLE). Its clients are
        # created here and the write client's connection is opened in the background,
        # so the first query's trace does not pay for either (see query_trace_store).
        _query_trace_store = await asyncio.to_thread(store_from_environment, config.bedrock_region)
        if _query_trace_store is not None:
            _prewarm = asyncio.create_task(asyncio.to_thread(_query_trace_store.prewarm))
            _background_tasks.add(_prewarm)
            _prewarm.add_done_callback(_background_tasks.discard)
            logger.info("query_trace_history_enabled", retention_days=_query_trace_store.retention_days)

        # Build client layer
        neptune_client = NeptuneGraphClient(endpoint=config.neptune_endpoint)
        opensearch_client = OpenSearchVectorClient(endpoint=config.opensearch_endpoint)
        bedrock_client = _build_llm_client(config)
        # Imports llama-index (about 1s): off the event loop, and a broken install fails init.
        await asyncio.to_thread(bedrock_client.prime)
        # VKG endpoint used as template: "://vkg." is replaced with "://vkg-{ns}." per request

        from .clients.sources_registry import SourcesRegistry

        sources_registry = SourcesRegistry(
            table_name=config.data_sources_table,
            namespaces_table=os.environ.get("NAMESPACES_TABLE", ""),
            region=config.bedrock_region,
        )
        _sources_registry = sources_registry
        athena_executor = AthenaQueryExecutor(region=config.bedrock_region, sources_registry=sources_registry)

        # Single-vs-cross-source dispatcher. Direct JDBC is the default fast path
        # for single-source queries (one catalog, all-qualified tables, a resolvable
        # DATABASE source) because direct asyncpg (~20-50ms p50) avoids Athena's
        # federation cold-start; complex/federated/cross-source queries use Athena.
        # The composite only routes to JDBC after confirming the source is a
        # DATABASE source (has_jdbc_endpoint gate) — Glue-native/S3 sources always
        # use Athena. Built by default when a data-sources table is configured; set
        # SCL_DISABLE_JDBC_DISPATCH=true as an operational off-switch (composite
        # then degrades to Athena-only).
        source_db_executor = None
        jdbc_disabled = os.environ.get("SCL_DISABLE_JDBC_DISPATCH", "").lower() == "true"
        if not jdbc_disabled and config.data_sources_table:
            try:
                from .clients.source_db import SourceDBQueryExecutor

                source_db_executor = SourceDBQueryExecutor(
                    data_sources_table=config.data_sources_table,
                    region=config.bedrock_region,
                    sources_registry=sources_registry,
                )
                logger.info("jdbc_dispatch_enabled")
            except Exception as exc:
                logger.warning("source_db_executor_unavailable", error=type(exc).__name__)

        # Redshift Serverless executor for Glue/Iceberg sources that opt
        # into Redshift execution (queryEngine=REDSHIFT). Built by default when a
        # data-sources table is configured; set SCL_DISABLE_REDSHIFT_DISPATCH=true
        # as an operational off-switch (composite then routes those sources to
        # Athena). Other sources are not affected.
        redshift_executor = None
        redshift_disabled = os.environ.get("SCL_DISABLE_REDSHIFT_DISPATCH", "").lower() == "true"
        if not redshift_disabled and config.data_sources_table:
            try:
                from .clients.redshift_data import RedshiftDataAPIExecutor

                redshift_executor = RedshiftDataAPIExecutor(
                    sources_registry=sources_registry,
                    region=config.bedrock_region,
                )
                logger.info("redshift_dispatch_enabled")
            except Exception as exc:
                logger.warning("redshift_executor_unavailable", error=type(exc).__name__)

        query_executor = CompositeQueryExecutor(
            athena_executor=athena_executor,
            source_db_executor=source_db_executor,
            firewall=SQLFirewall(),
            sources_registry=sources_registry,
            redshift_executor=redshift_executor,
        )

        # Build tier resolvers
        metric_resolver = MetricResolver(neptune_client=neptune_client)
        # Load metrics from Neptune at startup; start() spawns a background
        # refresh task.
        asyncio.create_task(metric_resolver.start())
        # few-shot example loader (S3). Inert unless ONTOLOGY_BUCKET is set,
        # in which case namespace-scoped examples.json replaces the generic prompt
        # examples; missing file falls back gracefully.
        few_shot_loader = FewShotExampleLoader(
            bucket=os.environ.get("ONTOLOGY_BUCKET", ""),
            region=config.bedrock_region,
        )
        nl_to_sparql = NLtoSPARQL(
            graph_client=neptune_client,
            llm_client=bedrock_client,
            # enrich Tier-2 metric context with full Neptune metric defs.
            metric_resolver=metric_resolver,
            few_shot_loader=few_shot_loader,
        )
        _nl_to_sparql = nl_to_sparql
        firewall = SQLFirewall()
        vkg_translator = VKGTranslator(
            vkg_endpoint=config.vkg_endpoint,
            firewall=firewall,
            query_executor=query_executor,
            sources_registry=sources_registry,
        )
        vector_retriever = VectorRetriever(vector_client=opensearch_client)
        graph_traverser = GraphTraverser(graph_client=neptune_client)

        synthesizer = Synthesizer(bedrock_client=bedrock_client)

        # Lexical baseline retriever — only when TIER3_STRATEGY="lexical-baseline"
        from .clients.factory import build_lexical_retriever

        lexical_retriever = build_lexical_retriever(config)

        knowledge_retriever = KnowledgeRetriever(
            vector_retriever=vector_retriever,
            graph_traverser=graph_traverser,
            synthesizer=synthesizer,
            lexical_retriever=lexical_retriever,
        )

        # NL-to-SQL: Direct SQL generation via LLM with ontology retrieval + FK expansion
        sql_generator = SQLGenerator(
            llm_client=bedrock_client,
            vector_client=opensearch_client,
        )

        # Tier 2 strategies
        oss_ontology_index = os.environ.get("OSS_ONTOLOGY_INDEX", "")
        ontop_strategy = OntopStrategy(
            nl_to_sparql=nl_to_sparql,
            vkg_translator=vkg_translator,
            vector_client=opensearch_client,
            oss_ontology_index=oss_ontology_index,
        )
        nl_to_sql_strategy = NLtoSQLStrategy(
            sql_generator=sql_generator,
            firewall=firewall,
            query_executor=query_executor,
            oss_ontology_index=oss_ontology_index,
            # Backs the ontology-graph expansion of the retrieved tables, which is ON
            # by default (SERVE_NL2SQL_GRAPH_EXPAND turns it off deployment-wide,
            # options.flatGraphExpand per request); passing None here leaves the flat
            # path on retrieval alone rather than failing.
            graph_client=neptune_client,
            sources_registry=sources_registry,
        )
        # Bounded tool-use agent (iterative schema discovery → generate → execute →
        # self-correct). OPT-IN only: it runs solely when a request pins
        # options.strategy="deep-reasoning" — never as a fallback (see
        # StructuredQueryTier._strategies_for) — so registering it here does not
        # change the default nl_to_sql_first resolution path.
        agentic_strategy = AgenticStrategy(
            sql_generator=sql_generator,
            firewall=firewall,
            query_executor=query_executor,
            vector_client=opensearch_client,
            oss_ontology_index=oss_ontology_index,
            # Backs the opt-in explore_graph tool (SERVE_DEEP_REASONING_GRAPH_TRAVERSAL);
            # with the flag off the client is simply never used.
            graph_client=neptune_client,
        )
        strategies = [ontop_strategy, nl_to_sql_strategy, agentic_strategy]
        sparql_strategy = _register_sparql_strategy(
            strategies,
            graph_client=neptune_client,
            llm_client=bedrock_client,
            sources_registry=sources_registry,
            vector_client=opensearch_client,
            oss_ontology_index=oss_ontology_index,
            firewall=firewall,
        )
        _sparql_client_cache = sparql_strategy.client_cache if sparql_strategy is not None else None
        structured_query_tier = StructuredQueryTier(strategies=strategies)

        # Deep-reasoning Tier 3 path. Imported here so the serve module import stays
        # graphrag-free; a construction failure only logs a warning.
        #
        # Built AFTER structured_query_tier so the agentic registry can expose the
        # nl_to_sql tool over the same Tier-2 engine; per-namespace composition
        # gating withholds it at request time on document-only namespaces.
        agentic_retriever = None
        try:
            from .clients.base import ClientSet
            from .tier3.agentic.factory import build_agentic_retriever, build_stop_signal_config
            from .tier3.agentic.planner import BedrockStepPlanner

            agentic_clients = ClientSet(
                graph=neptune_client,
                vector=opensearch_client,
                llm=bedrock_client,
                query_executor=query_executor,
            )
            step_planner = BedrockStepPlanner(
                bedrock_client,
                stop_signals=build_stop_signal_config(config),
            )
            agentic_retriever = build_agentic_retriever(
                config,
                agentic_clients,
                step_planner,
                structured_query_tier=structured_query_tier,
                # Scopes the read_document tool to each namespace's DOCUMENTS sources.
                sources_registry=sources_registry,
            )
        except Exception as exc:
            logger.warning("agentic_retriever_unavailable", error=type(exc).__name__, error_msg=str(exc)[:200])

        # Per-query Tier-2 pruning for MIXED namespaces (which namespace-level
        # source-composition gating cannot rule out). On by default; set
        # SERVE_TIER2_SKIP_MODE=off to disable. Fail-open — see aoss_provenance.py.
        tier2_skip_evaluator = None
        if os.environ.get("SERVE_TIER2_SKIP_MODE", "aoss").lower() != "off" and oss_ontology_index:
            tier2_skip_evaluator = AossProvenanceEvaluator(
                vector_client=opensearch_client,
                sources_registry=sources_registry,
                oss_ontology_index=oss_ontology_index,
            )

        # A data domain with nothing published yet (no accepted ontology, no metric)
        # is told so before the cascade runs. Fail-open — see namespace_readiness.py.
        namespace_readiness = NamespaceReadiness(sources_registry, neptune_client)

        _orchestrator = Orchestrator(
            metric_resolver=metric_resolver,
            knowledge_retriever=knowledge_retriever,
            query_executor=query_executor,
            bedrock_client=bedrock_client,
            firewall=firewall,
            structured_query_tier=structured_query_tier,
            lexical_retriever_strategy=(
                config.lexical_retriever_strategy if config.tier3_strategy == "lexical-baseline" else None
            ),
            # Skip inapplicable tiers by namespace source composition (perf).
            # Reuses the same cached registry the executors use; fail-open.
            sources_registry=sources_registry,
            tier2_skip_evaluator=tier2_skip_evaluator,
            # Tier-3 URI-hop seeding: same vector client + ontology index the
            # Tier-2 strategies use, so a non-Latin query seeds graph traversal
            # from matched concept URIs instead of the ASCII keyword branch.
            vector_client=opensearch_client,
            oss_ontology_index=oss_ontology_index,
            agentic_retriever=agentic_retriever,
            tier3_deep_reasoning_default=(config.tier3_strategy == "deep-reasoning"),
            tier1_metric_timeout_s=config.tier1_metric_timeout_s,
            namespace_readiness=namespace_readiness,
        )
        _config = config
        logger.info(
            "context_manager_initialized",
            vkg_endpoint=config.vkg_endpoint,
        )


def _format_validation_errors(e: ValidationError) -> list[dict]:
    """Return field-level errors without leaking constraint internals."""
    errors = []
    for err in e.errors():
        errors.append(
            {
                "field": ".".join(str(loc) for loc in err["loc"]),
                "type": err["type"],
            }
        )
    return errors


def _error(status_code: int, message: str, request_id: str) -> dict:
    return {
        "message": message,
        "requestId": request_id,
        "statusCode": status_code,
    }


async def _handle_translate(payload: dict, request_id: str, profile: dict | None = None) -> dict:
    """NL-to-SPARQL translation only (no VKG execution).

    ``profile`` is the caller's grant for the namespace. The writer's prompt holds
    the sampled values of the properties, and what it writes is returned: the
    values of a column the grant denies are left out, and without a grant every
    sampled value is.
    """
    namespace = payload.get("namespace", "")
    try:
        query = validate_query_text(payload.get("query"))
    except ValueError:
        return _error(400, "invalid query", request_id)
    if not namespace:
        return _error(400, "namespace required", request_id)

    trace = TraceCollector()
    try:
        result = await asyncio.wait_for(
            _nl_to_sparql.translate(
                query,
                namespace,
                sampled_values=SampledValues.for_grant(profile) if profile is not None else None,
            ),
            timeout=RESOLVE_TIMEOUT_S,
        )
    except TimeoutError as e:
        raise QueryTranslationError("Translation timed out") from e
    except Exception as e:
        logger.error("translate_error", error=str(e), request_id=request_id)
        raise QueryTranslationError("Translation failed") from e

    # Replay full pipeline steps (context_assembly, llm_call, validation)
    if result.trace_steps:
        trace.add_dicts(result.trace_steps)

    if not result.sparql:
        raise QueryTranslationError("Could not generate SPARQL for this query")

    return {
        "sparqlQuery": result.sparql,
        "confidence": {"score": result.confidence, "rationale": ""},
        "trace": trace.steps_serializable,
        # Null by design: translation never touches the VKG, so no ontology
        # snapshot version applies.
        "ontologyVersion": None,
        "requestId": request_id,
        "statusCode": 200,
    }


# KBSearch ``topK`` bounds and default, per ``serve.smithy`` (@range(min: 1, max: 100)).
# The data-layer handler enforces the same values at the REST edge; both packages
# have a parity test against the model, so neither can drift from it.
KB_SEARCH_MIN_TOP_K = 1
KB_SEARCH_MAX_TOP_K = 100
KB_SEARCH_DEFAULT_TOP_K = 10

# KBSearch members the retriever cannot honour. ``sourceFilter`` would need a
# server-side k-NN filter on the chunk's document identity, whose field mapping
# in the chunk index is not one this service controls; filtering the top_k hits
# afterwards would return fewer (often zero) chunks while matching chunks exist
# further down the ranking. ``entityFilter`` has nothing to filter on: chunk hits
# carry no entity annotations. Both are rejected rather than ignored, so a caller
# never receives unfiltered results believing a filter was applied.
_KB_SEARCH_UNSUPPORTED_FILTERS = ("sourceFilter", "entityFilter")


def _require_int(value: Any, name: str, lo: int, hi: int) -> int:
    """Return ``value`` if it is a genuine integer in ``[lo, hi]``, else raise ``ValueError``.

    ``bool`` is rejected although it subclasses ``int``, and floats are not coerced
    (``int(1.5) == 1`` would change what the caller asked for). The message names
    the field and the range, never the rejected value.
    """
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise ValueError(f"Invalid {name}. Must be an integer from {lo} to {hi}.")
    return value


def _parse_kb_search_options(options: Any) -> tuple[int, float | None]:
    """Return ``(top_k, min_score)`` from kbSearch ``options``, or raise ``ValueError``.

    Validated here as well as at the REST edge because the MCP server invokes this
    action directly. Out-of-range values are rejected, not clamped. The messages
    name the field, never the rejected value.
    """
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("Invalid options. Must be an object.")
    top_k = options.get("topK")
    if top_k is None:
        top_k = KB_SEARCH_DEFAULT_TOP_K
    else:
        top_k = _require_int(top_k, "topK", KB_SEARCH_MIN_TOP_K, KB_SEARCH_MAX_TOP_K)
    min_score = options.get("minScore")
    if min_score is not None:
        if (
            isinstance(min_score, bool)
            or not isinstance(min_score, (int, float))
            or not math.isfinite(min_score)
            or min_score < 0
        ):
            raise ValueError("Invalid minScore. Must be a finite, non-negative number.")
        min_score = float(min_score)
    for name in _KB_SEARCH_UNSUPPORTED_FILTERS:
        if options.get(name):
            raise ValueError(f"{name} is not supported by kbSearch.")
    return top_k, min_score


async def _handle_kb_search(payload: dict, request_id: str) -> dict:
    """Vector search in OpenSearch — returns matching document chunks."""
    namespace = payload.get("namespace", "")
    options = payload.get("options", {})
    try:
        query = validate_query_text(payload.get("query"))
    except ValueError:
        return _error(400, "invalid query", request_id)
    if not namespace:
        return _error(400, "namespace required", request_id)

    try:
        top_k, min_score = _parse_kb_search_options(options)
    except ValueError as exc:
        return _error(400, str(exc), request_id)
    vector_retriever = _orchestrator._knowledge_retriever._vector
    bedrock_client = _orchestrator._bedrock_client

    if not vector_retriever or not bedrock_client:
        raise DataSourceUnavailableError("Vector search not configured")

    trace = TraceCollector()

    try:
        t0 = time.perf_counter()
        embedding = await bedrock_client.embed(query)
        embed_ms = int((time.perf_counter() - t0) * 1000)
        trace.record(StepId.QUERY_EMBED, "success", embed_ms, tool_used="bedrock")
    except Exception as e:
        logger.error("kb_search_embed_error", error=str(e), request_id=request_id)
        raise DataSourceUnavailableError("Embedding generation failed") from e

    try:
        t0 = time.perf_counter()
        chunks = await asyncio.wait_for(
            vector_retriever.search(embedding, namespace, top_k=top_k, max_top_k=KB_SEARCH_MAX_TOP_K),
            timeout=RESOLVE_TIMEOUT_S,
        )
        if min_score is not None:
            # Exact, not approximate: k-NN returns the top_k highest-scoring chunks,
            # so every chunk at or above the threshold that could have been returned
            # is in this set. Dropping the rest only shortens the list.
            chunks = [c for c in chunks if c.relevance_score >= min_score]
        search_ms = int((time.perf_counter() - t0) * 1000)
        # Report dropped evidence the same way the Tier-3 vector step does, so a
        # search that discarded provenance-less chunks never reads as complete.
        chunks, dropped_chunk_count = _validated_document_chunks(chunks)
        search_detail = f"{len(chunks)} chunks"
        if dropped_chunk_count:
            search_detail += f"; dropped {dropped_chunk_count} anonymous or malformed document chunks"
        trace.record(
            StepId.T3_VECTOR_SEARCH,
            "degraded" if dropped_chunk_count else "success",
            search_ms,
            detail=search_detail,
            tool_used="opensearch",
        )
    except TimeoutError as e:
        raise DataSourceUnavailableError("Vector search timed out") from e
    except DataSourceUnavailableError:
        raise
    except Exception as e:
        logger.error("kb_search_error", error=str(e), request_id=request_id)
        raise DataSourceUnavailableError("Vector search failed") from e

    return {
        # KBSearch chunks carry no `sourceDoc` / `label` keys: those deprecated
        # aliases are Tier 3's only and are not added here.
        "chunks": [_supporting_content_from_chunk(chunk, include_deprecated_aliases=False) for chunk in chunks],
        "trace": trace.steps_serializable,
        "queryEmbeddingModel": bedrock_client._embed_model_id,
        "requestId": request_id,
        "statusCode": 200,
    }


# GraphTraverse bounds and defaults, per ``serve.smithy``. Enforced here as well as
# at the REST edge because the MCP server invokes this action directly.
GRAPH_TRAVERSE_MIN_DEPTH = 1
GRAPH_TRAVERSE_MAX_DEPTH = 5  # maxDepth @range(min: 1, max: 5)
GRAPH_TRAVERSE_DEFAULT_DEPTH = 2
GRAPH_TRAVERSE_MIN_RESULTS = 1
GRAPH_TRAVERSE_MAX_RESULTS = 1000  # maxResults @range(min: 1, max: 1000)
GRAPH_TRAVERSE_DEFAULT_RESULTS = 100
GRAPH_TRAVERSE_DIRECTIONS = frozenset({"outgoing", "incoming", "both"})  # enum TraversalDirection
# relationshipFilter: FilterValueList @length(max: 50) of FilterValue @length(min: 1, max: 2048)
_FILTER_VALUE_LIST_MAX_ITEMS = 50
_FILTER_VALUE_MAX_LENGTH = 2048


def _parse_graph_traverse_options(options: Any) -> tuple[str, int, int, str, tuple[str, ...]]:
    """Return ``(start_uri, max_depth, max_results, direction, relationship_filter)``.

    Out-of-range values are rejected, not clamped. Absent members take their
    documented defaults. Messages name the field, never the rejected value.

    Raises:
        ValueError: A member has the wrong type or is out of range.
    """
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise ValueError("Invalid options. Must be an object.")
    start_uri = options.get("startUri")
    if start_uri is None or start_uri == "":
        raise ValueError("startUri required in options")
    if not is_traversable_uri(start_uri):
        raise ValueError("Invalid startUri. Must be an http(s) or urn IRI of at most 2048 characters.")
    max_depth = options.get("maxDepth")
    max_depth = (
        GRAPH_TRAVERSE_DEFAULT_DEPTH
        if max_depth is None
        else _require_int(max_depth, "maxDepth", GRAPH_TRAVERSE_MIN_DEPTH, GRAPH_TRAVERSE_MAX_DEPTH)
    )
    max_results = options.get("maxResults")
    max_results = (
        GRAPH_TRAVERSE_DEFAULT_RESULTS
        if max_results is None
        else _require_int(max_results, "maxResults", GRAPH_TRAVERSE_MIN_RESULTS, GRAPH_TRAVERSE_MAX_RESULTS)
    )
    direction = options.get("direction")
    if direction is not None and (not isinstance(direction, str) or direction not in GRAPH_TRAVERSE_DIRECTIONS):
        raise ValueError(f"Invalid direction. Must be one of: {', '.join(sorted(GRAPH_TRAVERSE_DIRECTIONS))}.")
    relationship_filter = options.get("relationshipFilter")
    if relationship_filter is not None and (
        not isinstance(relationship_filter, list)
        or len(relationship_filter) > _FILTER_VALUE_LIST_MAX_ITEMS
        or not all(isinstance(v, str) and 1 <= len(v) <= _FILTER_VALUE_MAX_LENGTH for v in relationship_filter)
    ):
        raise ValueError(
            f"Invalid relationshipFilter. Must be a list of at most {_FILTER_VALUE_LIST_MAX_ITEMS} strings "
            f"of 1 to {_FILTER_VALUE_MAX_LENGTH} characters."
        )
    return start_uri, max_depth, max_results, direction or "both", tuple(relationship_filter or ())


async def _handle_graph_traverse(payload: dict, request_id: str, profile: ResolvedProfile | None = None) -> dict:
    """Graph traversal in Neptune — returns entities and relationships.

    A caller whose grant declares ``allowedMetrics`` traverses without the governed-metrics graph.
    """
    namespace = payload.get("namespace", "")
    if not namespace:
        return _error(400, "namespace required", request_id)
    try:
        start_uri, max_depth, max_results, direction, relationship_filter = _parse_graph_traverse_options(
            payload.get("options")
        )
    except ValueError as exc:
        return _error(400, str(exc), request_id)

    graph_traverser = _orchestrator._knowledge_retriever._graph

    if not graph_traverser:
        raise DataSourceUnavailableError("Graph traversal not configured")

    trace = TraceCollector()

    try:
        t0 = time.perf_counter()
        entities = await asyncio.wait_for(
            graph_traverser.traverse_graph(
                start_uri,
                namespace,
                max_hops=max_depth,
                direction=direction,
                relationship_filter=relationship_filter,
                max_results=max_results,
                **({"hide_governed": True} if profile is not None and profile.allowed_metrics is not None else {}),
            ),
            timeout=RESOLVE_TIMEOUT_S,
        )
        traverse_ms = int((time.perf_counter() - t0) * 1000)
        trace.record(
            StepId.T3_GRAPH_TRAVERSE,
            "success",
            traverse_ms,
            detail=f"{len(entities)} entities",
            tool_used="neptune",
        )
    except TimeoutError as e:
        raise DataSourceUnavailableError("Graph traversal timed out") from e
    except DataSourceUnavailableError:
        raise
    except Exception as e:
        logger.error("graph_traverse_error", error=str(e), request_id=request_id)
        raise DataSourceUnavailableError("Graph traversal failed") from e

    return {
        "entities": [
            {
                "uri": e.uri,
                "label": e.label,
                "type": e.type,
                "properties": e.properties,
            }
            for e in entities
        ],
        "relationships": [
            {
                "sourceUri": r.get("source_uri", ""),
                "predicateUri": r.get("predicate_uri", ""),
                "targetUri": r.get("target_uri", ""),
                "predicateLabel": r.get("predicate_label", ""),
            }
            for e in entities
            for r in e.relationships
            if r.get("source_uri") and r.get("predicate_uri") and r.get("target_uri")
        ],
        "trace": trace.steps_serializable,
        "requestId": request_id,
        "statusCode": 200,
    }


async def _streaming_session(
    payload: dict,
    session_user_id: str,
    namespace: str,
) -> tuple[str | None, bool, bool]:
    """The session of a streamed question: its id, whether the client named it, and whether it is registered.

    A request without a usable ``sessionId`` starts a session: serve hands out an
    id, which every event of the stream carries and the playground sends back with
    the next question. A session is registered in the session-metadata table under
    the caller (so the playground finds it again after a reload); a session id the
    caller has no record of is registered as a new session of theirs. The id is the
    client's and selects nothing by itself: the earlier turns a question is given
    are read by the asker's subject (``session_context``).

    Registration is best effort: without it the session still has an id.
    """
    sent = payload.get("sessionId")
    named = isinstance(sent, str) and bool(ID_PATTERN.fullmatch(sent))
    session_id: str | None = sent if named else None
    if not session_user_id:
        return session_id, named, False

    registered = False
    if _session_metadata:
        try:
            if session_id is None:
                # No title: the question's text is kept in one place, the query trace
                # history, under that table's retention.
                meta_record = await _session_metadata.create(session_user_id, namespace_id=namespace)
                session_id = meta_record.session_id
            elif not await _session_metadata.validate_ownership(session_user_id, session_id):
                await _session_metadata.create(session_user_id, namespace_id=namespace, session_id=session_id)
            registered = True
        except Exception as e:
            logger.warning("session_metadata_op_failed", error=str(e), exc_info=True)
    return session_id or str(ULID()), named, registered


async def _touch_session(session_user_id: str, session_id: str, namespace: str) -> None:
    """Mark a registered session as the caller's most recent one. Best effort and bounded."""
    if _session_metadata is None:
        return
    try:
        await asyncio.wait_for(
            _session_metadata.update_activity(session_user_id, session_id, namespace_id=namespace),
            timeout=_SESSION_TOUCH_TIMEOUT_S,
        )
    except Exception:
        logger.warning("session_activity_update_failed", session_id=session_id, exc_info=True)


def _elapsed_ms(start: float) -> int:
    """Milliseconds since ``start`` (a ``time.perf_counter()`` reading)."""
    return int((time.perf_counter() - start) * 1000)


def _llm_usage_tracker(request) -> LlmUsageTracker | None:
    """One tracker per request, only when the caller opted in (``options.includeLlmUsage``)."""
    return LlmUsageTracker() if request.options.get("includeLlmUsage") is True else None


def _llm_usage_metrics(tracker: LlmUsageTracker | None) -> LlmUsageMetrics | None:
    """Finalize the request's LLM usage into its typed shape."""
    if tracker is None:
        return None
    return LlmUsageMetrics.from_snapshot(tracker.snapshot())


def _llm_usage_payload(tracker: LlmUsageTracker | None) -> dict | None:
    """Finalize the request's LLM usage into its wire shape (None when not opted in)."""
    usage = _llm_usage_metrics(tracker)
    return usage.model_dump(by_alias=True, mode="json") if usage is not None else None


def _with_llm_usage(payload: dict, tracker: LlmUsageTracker | None) -> dict:
    """Attach usage to an error payload so a failed request's known spend still counts."""
    usage = _llm_usage_payload(tracker)
    if usage is not None:
        payload["llmUsage"] = usage
    return payload


async def _schema_visibility(namespace: str, profile: dict) -> SchemaVisibility:
    """Resolve the caller's schema rights off the event loop (Cedar loads policies synchronously).

    Fails closed: with no orchestrator there is no policy to consult, so all
    schema is withheld.
    """
    if _orchestrator is None:
        return NO_VISIBILITY
    vis = await asyncio.to_thread(_orchestrator.schema_visibility, namespace, profile)
    if not isinstance(vis, SchemaVisibility):
        # Fail closed on anything but a real decision (a truthy stand-in must
        # never read as "may see all schema").
        logger.error("schema_visibility_unresolved", namespace=namespace, got=type(vis).__name__)
        return NO_VISIBILITY
    return vis


def _action_profile(namespace: str, resolved_profile: ResolvedProfile | None) -> dict:
    """The server-resolved profile for an isolated action (never the client-supplied one)."""
    profile: dict = {"namespace": namespace}
    if resolved_profile is not None:
        resolved_profile.inject_into(profile)
    return profile


async def _handle_blocking_query(request, request_id: str, recorder: QueryTraceRecorder | None = None):
    """Non-streaming query resolution. Yields a single result dict.

    The caller's schema visibility is resolved once here and published for the
    resolution (``SCHEMA_BLIND`` for the synthesizer, the decision itself for the
    orchestrator's artifact gates and the firewall), then reset.
    """
    schema_vis = await _schema_visibility(request.namespace, request.profile)
    with schema_visibility_scope(request.namespace, schema_vis):
        async with contextlib.aclosing(_resolve_blocking(request, request_id, schema_vis, recorder)) as events:
            async for event in events:
                yield event


async def _trace_failure(
    recorder: QueryTraceRecorder | None, trace: TraceCollector, status: Status, error_type: str, total_ms: int
) -> None:
    """Store the trace of a query that ended without a result (a no-op without the trace history)."""
    if recorder is not None:
        await recorder.failed(trace, status=status.value, error_type=error_type, total_ms=total_ms)


def _request_is_being_cancelled() -> bool:
    """Whether the task running this request was itself asked to stop (as against a task it awaits)."""
    task = asyncio.current_task()
    return task is None or task.cancelling() > 0


async def _resolve_blocking(
    request, request_id: str, schema_vis: SchemaVisibility, recorder: QueryTraceRecorder | None = None
):
    """Body of :func:`_handle_blocking_query`, run inside the visibility scope."""
    resolve_start = time.perf_counter()
    tracker = _llm_usage_tracker(request)
    # Owned here and handed to the orchestrator, so the steps finished before an
    # exception or the timeout are still at hand for the stored trace. The
    # orchestrator returns this collector's steps in the response.
    trace = TraceCollector()
    try:
        response = await asyncio.wait_for(
            start_tracked_task(_orchestrator.resolve(request, trace=trace, deadline=_build_deadline(request)), tracker),
            timeout=RESOLVE_TIMEOUT_S,
        )
    except TimeoutError:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.error("orchestrator_timeout", namespace=request.namespace, request_id=request_id)
        await _trace_failure(recorder, trace, Status.TIMEOUT, "TimeoutError", total_ms)
        yield _with_llm_usage(
            {
                "error": "TimeoutError",
                "message": "Query resolution timed out",
                "requestId": request_id,
                "statusCode": 504,
                "metadata": {"totalMs": total_ms},
            },
            tracker,
        )
        return
    except asyncio.CancelledError:
        total_ms = _elapsed_ms(resolve_start)
        if _request_is_being_cancelled():
            # The caller went away while the query ran, or the runtime is stopping (the
            # request task was cancelled). Nobody is left to answer: the steps so far are
            # stored without waiting, and the cancellation goes on. The
            # line is the only sign in this log that the request ended here.
            logger.warning("orchestrator_cancelled", request_id=request_id, total_ms=total_ms)
            if recorder is not None:
                recorder.abandoned(trace, total_ms=total_ms)
            raise
        # Nobody cancelled this request: the cancellation came out of the resolution
        # (a task it awaited was cancelled). The caller is still waiting, and letting
        # this go on would leave the response open without an event until the caller's
        # own timeout (the runtime framework ends a stream only on a result or an
        # exception). It is a failure like any other: a line, a trace, an error event.
        logger.error("orchestrator_cancelled_internally", request_id=request_id, total_ms=total_ms)
        await _trace_failure(recorder, trace, Status.ERROR, "InternalError", total_ms)
        yield _with_llm_usage(
            {
                "error": "InternalError",
                "message": "Query resolution failed",
                "requestId": request_id,
                "statusCode": 500,
                "metadata": {"totalMs": total_ms},
            },
            tracker,
        )
        return
    except AccessDeniedError as e:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.warning("orchestrator_access_denied", request_id=request_id, reason=e.reason)
        d = e.to_dict(request_id)
        d["metadata"] = {"totalMs": total_ms}
        await _trace_failure(recorder, trace, Status.DENIED, "AccessDeniedError", total_ms)
        yield _with_llm_usage(d, tracker)
        return
    except NoResultError as e:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.info("orchestrator_no_result", request_id=request_id, tier=e.tier)
        d = e.to_dict(request_id)
        d["metadata"] = {"totalMs": total_ms}
        await _trace_failure(recorder, trace, Status.NO_RESULT, "NoResultError", total_ms)
        yield _with_llm_usage(d, tracker)
        return
    except ReadOnlyRequestError as e:
        # A request to change data: refused, and filed as refused. The caller is told
        # so in the error's own fixed sentence (it names no statement and no table).
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.warning("orchestrator_read_only", request_id=request_id)
        d = e.to_dict(request_id)
        d["metadata"] = {"totalMs": total_ms}
        await _trace_failure(recorder, trace, Status.DENIED, e.error_type, total_ms)
        yield _with_llm_usage(d, tracker)
        return
    except ServeError as e:
        # Any other typed serve error (e.g. an ambiguous-reference refusal) carries
        # its own status code and a client-safe message — surface it verbatim rather
        # than collapsing it to a generic 500. Mirrors the streaming path's
        # `except ServeError` branch so the two transports return the same shape.
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.warning("orchestrator_serve_error", request_id=request_id, error_type=e.error_type, message=e.message)
        d = e.to_dict(request_id)
        d["message"] = client_error_message(e.error_type, e.message, schema_vis)
        d["metadata"] = {"totalMs": total_ms}
        await _trace_failure(recorder, trace, Status.ERROR, e.error_type, total_ms)
        yield _with_llm_usage(d, tracker)
        return
    except Exception as e:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.error("orchestrator_error", error_type=type(e).__name__, error_msg=str(e), request_id=request_id)
        await _trace_failure(recorder, trace, Status.ERROR, "InternalError", total_ms)
        yield _with_llm_usage(
            {
                "error": "InternalError",
                "message": "Query resolution failed",
                "requestId": request_id,
                "statusCode": 500,
                "metadata": {"totalMs": total_ms},
            },
            tracker,
        )
        return

    total_ms = int((time.perf_counter() - resolve_start) * 1000)
    response.result.metadata = {**(response.result.metadata or {}), "totalMs": total_ms}
    response.result.llm_usage = _llm_usage_metrics(tracker)
    response.requestId = request_id
    # Results-only for a schema-blind caller: withhold every schema-bearing
    # field, not only the SQL/SPARQL artifacts.
    scrub_query_result(response.result, schema_vis)
    if recorder is not None:
        await recorder.answered(trace, response.result, total_ms=total_ms, asker_visibility=schema_vis)
    yield response.model_dump(by_alias=True, exclude_none=True, mode="json")


async def _handle_streaming_query(
    payload: dict, request, request_id: str, session_user_id: str, recorder: QueryTraceRecorder | None = None
):
    """Streaming SSE query resolution. Yields SSE event strings.

    Visibility is resolved before any step is streamed (a step's detail can name
    tables or ontology edges, so it is scrubbed before it leaves) and published
    for the resolution as in :func:`_handle_blocking_query`.
    """
    schema_vis = await _schema_visibility(request.namespace, request.profile)
    with schema_visibility_scope(request.namespace, schema_vis):
        stream = _stream_query(payload, request, request_id, session_user_id, schema_vis, recorder)
        async with contextlib.aclosing(stream) as events:
            async for event in events:
                yield event


async def _stream_query(
    payload: dict,
    request,
    request_id: str,
    session_user_id: str,
    schema_vis: SchemaVisibility,
    recorder: QueryTraceRecorder | None = None,
):
    """Body of :func:`_handle_streaming_query`, run inside the visibility scope."""
    session_id, session_named, session_registered = await _streaming_session(
        payload=payload,
        session_user_id=session_user_id,
        namespace=request.namespace,
    )
    if recorder is not None:
        recorder.session_id = session_id
    # A follow-up: the asker's own earlier turns of the session the request names,
    # read with the rights the asker holds now. A session that starts here has none.
    followup = await load_followup_context(recorder, session_id if session_named else None, schema_vis)
    conversation_history = followup.history if followup is not None else None

    emitter = SSEEmitter(request_id, session_id)

    async def on_step(step: TraceStep) -> None:
        emitter.queue_step(scrub_trace_step(step, schema_vis))

    async def on_token(text: str) -> None:
        # Answer tokens can't be redacted reliably (an identifier can span
        # tokens), so a schema-blind caller gets only the redacted final answer
        # in the done event.
        if schema_vis.full:
            emitter.queue_token(text)

    trace = TraceCollector(on_record=on_step)
    if followup is not None:
        # How many turns the question was given, so that "why this answer" can be
        # told from the trace. A count: the turns' text is in their own records.
        trace.record(StepId.SESSION_CONTEXT, followup.status, followup.duration_ms, detail=followup.detail)
    resolve_start = time.perf_counter()
    tracker = _llm_usage_tracker(request)

    async def _run_resolve():
        try:
            response = await asyncio.wait_for(
                _orchestrator.resolve(
                    request,
                    trace=trace,
                    on_token=on_token,
                    conversation_history=conversation_history,
                    deadline=_build_deadline(request),
                ),
                timeout=RESOLVE_TIMEOUT_S,
            )
            await trace.flush()
            emitter.done()
            return response
        except AccessDeniedError:
            # Authorization denials must not leak the trace steps that led to the
            # denial: a T1_FIREWALL step's detail names the restricted tables.
            # `discard()` cancels pending step-emit tasks without delivering.
            trace.discard()
            emitter.close()
            raise
        except Exception:
            await trace.flush()
            emitter.close()
            raise

    resolve_task = start_tracked_task(_run_resolve(), tracker)

    try:
        async for event_str in emitter.stream():
            yield event_str
    except (asyncio.CancelledError, GeneratorExit):
        resolve_task.cancel()
        emitter.close()
        logger.info("sse_client_disconnected", request_id=request_id)
        if recorder is not None:
            # The client is gone: the steps so far are stored without waiting.
            recorder.abandoned(trace, total_ms=int((time.perf_counter() - resolve_start) * 1000))
        return

    try:
        await resolve_task
        response = resolve_task.result()
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        response.result.metadata = {**(response.result.metadata or {}), "totalMs": total_ms}
        response.result.llm_usage = _llm_usage_metrics(tracker)
        response.requestId = request_id
        response.sessionId = session_id
        # Scrubbed before it is emitted AND before the turn is recorded, so neither
        # a restored conversation nor a follow-up's context (both read the query
        # trace history) can surface what the live response withheld.
        scrub_query_result(response.result, schema_vis)
        if recorder is not None:
            # Before the done event: once it is out the client may close the stream,
            # and nothing after the yield is then certain to run.
            await recorder.answered(trace, response.result, total_ms=total_ms, asker_visibility=schema_vis)
        if session_registered and session_id:
            # Before the done event too: the playground restores the most recent session.
            await _touch_session(session_user_id, session_id, request.namespace)
        yield emitter.format_done(response.result)
    except TimeoutError:
        total_ms = int((time.perf_counter() - resolve_start) * 1000)
        logger.error("sse_timeout", request_id=request_id, total_ms=total_ms)
        await _trace_failure(recorder, trace, Status.TIMEOUT, "TimeoutError", total_ms)
        yield emitter.format_error(
            "TimeoutError", "Query resolution timed out", 504, llm_usage=_llm_usage_payload(tracker)
        )
    except AccessDeniedError as e:
        logger.warning("sse_access_denied", request_id=request_id, reason=e.reason)
        await _trace_failure(recorder, trace, Status.DENIED, "AccessDeniedError", _elapsed_ms(resolve_start))
        yield emitter.format_error("AccessDenied", "Access denied", 403, llm_usage=_llm_usage_payload(tracker))
    except NoResultError as e:
        logger.info("sse_no_result", request_id=request_id, tier=e.tier)
        await _trace_failure(recorder, trace, Status.NO_RESULT, "NoResultError", _elapsed_ms(resolve_start))
        yield emitter.format_error("NoResult", e.message, e.status_code, llm_usage=_llm_usage_payload(tracker))
    except ReadOnlyRequestError as e:
        logger.warning("sse_read_only", request_id=request_id)
        await _trace_failure(recorder, trace, Status.DENIED, e.error_type, _elapsed_ms(resolve_start))
        yield emitter.format_error(e.error_type, e.message, e.status_code, llm_usage=_llm_usage_payload(tracker))
    except ServeError as e:
        logger.warning("sse_serve_error", request_id=request_id, error_type=e.error_type, message=e.message)
        await _trace_failure(recorder, trace, Status.ERROR, e.error_type, _elapsed_ms(resolve_start))
        yield emitter.format_error(
            e.error_type,
            client_error_message(e.error_type, e.message, schema_vis),
            e.status_code,
            llm_usage=_llm_usage_payload(tracker),
        )
    except asyncio.CancelledError:
        logger.info("sse_resolve_cancelled", request_id=request_id)
        if recorder is not None:
            recorder.abandoned(trace, total_ms=_elapsed_ms(resolve_start))
    except Exception as exc:
        logger.error("sse_resolve_error", request_id=request_id, error_type=type(exc).__name__, exc_info=True)
        await _trace_failure(recorder, trace, Status.ERROR, "InternalError", _elapsed_ms(resolve_start))
        yield emitter.format_error(
            "InternalError", "Query resolution failed", 500, llm_usage=_llm_usage_payload(tracker)
        )


async def _bind_namespace_label_preference(
    namespace: str, namespace_present: bool | None, request_id: str
) -> dict | None:
    """Resolve the namespace language once and bind this request's label preference.

    Readers choose display labels from the namespace's immutable language.
    The existence gate has just read the
    namespace item, so the registry answers from that read. When the item is
    missing or unreadable the request fails closed rather than reading as
    English; only a deployment with no namespaces table at all (existence could
    not be checked, ``namespace_present is None``) proceeds untagged-first.

    Returns:
        ``None`` on success, else the error payload to yield.
    """
    from .clients.sources_registry import NamespaceLanguageUnavailableError

    if _sources_registry is None or namespace_present is not True:
        bind_label_preference(LabelPreference.untagged_first())
        return None
    try:
        language = await _sources_registry.namespace_language(namespace)
        preference = LabelPreference.untagged_first() if language is None else LabelPreference.for_namespace(language)
    except (NamespaceLanguageUnavailableError, LanguageTagError):
        logger.warning("namespace_language_unavailable_fail_closed", namespace=namespace, request_id=request_id)
        return DataSourceUnavailableError("Unable to read namespace language").to_dict(request_id)
    bind_label_preference(preference)
    return None


async def _authorize_namespace_access(
    namespace: str,
    jwt_user_id: str,
    jwt_email: str,
    jwt_groups: list[str],
    payload_profile: dict,
    request_id: str,
) -> tuple[ResolvedProfile | None, dict | None]:
    """Resolve the caller's roles and run the Cedar namespace-admission gate.

    The single namespace authorization point for every namespace-scoped surface —
    the isolated ``translate`` / ``kbSearch`` / ``graphTraverse`` actions AND the
    Tier-1/2/3 query path (CWE-862).

    JWT identity is authoritative; ``payload_profile`` userId/groups are a
    fallback used only when no JWT was forwarded (local/dev). Fails CLOSED: a
    grant-lookup error rejects the request, and Cedar itself denies a caller with
    no resolved roles in prod (``SCL_CEDAR_FAIL_OPEN_NO_ROLES`` governs the dev
    bypass).

    Both the grant lookup (DynamoDB) and the Cedar evaluation (``cedarpy`` plus a
    possible policy read) are blocking, so both are dispatched via
    ``asyncio.to_thread`` to keep them off the event loop.

    CANONICAL-ID CONSTRAINT: the decision is evaluated on the namespace string the
    caller sent, verbatim. The namespace-scoped seed policies match
    ``resourceRoles.contains({role, resourceUID: resource.id})`` and the control
    plane writes grants with ``resourceId`` = the namespace **UUID** (see
    ``grants/create_handler.py``), so a caller must pass the canonical id to be
    authorized. A namespace *name* therefore DENIES even for a granted principal.
    This fails closed: canonicalizing here without also canonicalizing the
    retrieval layer's tenant derivation would admit the caller and then read
    under a tenant derived from the unresolved name. The Playground, data-layer
    and MCP callers all send the id.

    Returns:
        ``(resolved_profile, None)`` when allowed — the resolved profile is handed
        back so the query path can reuse it instead of resolving a second time.
        ``(None, error_dict)`` when rejected — the caller must yield ``error_dict``
        and stop. A policy deny is a 403; an inability to evaluate the policy
        (grant lookup failed) is a retryable 502, so a transient DynamoDB fault
        is not reported to every caller as a permissions change.
    """
    upstream_user_id, upstream_groups = resolve_principal(payload_profile, jwt_user_id, jwt_email, jwt_groups)

    try:
        resolved = await asyncio.to_thread(
            resolve_profile, upstream_user_id, upstream_groups, namespace=namespace, email=jwt_email
        )
    except Exception:
        # A grant-lookup failure must never widen access — reject rather than
        # dispatch retrieval with an unresolved (empty) profile. Reported as a
        # retryable 502 (not 403) because the caller's permissions are unknown,
        # not denied: a DynamoDB blip must not look like mass access revocation.
        logger.warning("namespace_authz_resolve_failed", namespace=namespace, request_id=request_id, exc_info=True)
        return None, DataSourceUnavailableError("Unable to verify access").to_dict(request_id)

    gate_profile: dict[str, Any] = {}
    resolved.inject_into(gate_profile)
    decision = await asyncio.to_thread(_orchestrator.authorize_namespace, namespace, gate_profile)
    if decision.denied:
        logger.warning(
            "namespace_authz_denied",
            namespace=namespace,
            user_id=upstream_user_id or "unknown",
            request_id=request_id,
        )
        return None, AccessDeniedError(decision.reason or "not permitted to query this namespace").to_dict(request_id)

    return resolved, None


def _is_service_identity(subject: str) -> bool:
    """Whether ``subject`` is one of the deployment's service identities of the MCP endpoint.

    From the deployment's configuration (``mcp_service_identities``, handed to serve with the
    trace history), not from the grants table: a person who was granted ``mcp-service-reader``
    is still a person, with their own history and their own entry labels.
    """
    return bool(subject) and _query_trace_store is not None and subject in _query_trace_store.service_subjects


def _query_trace_recorder(
    payload: dict,
    request,
    request_id: str,
    resolved_profile: ResolvedProfile | None,
    upstream_user_id: str,
    *,
    streaming: bool,
    delegated: bool = False,
) -> QueryTraceRecorder | None:
    """The recorder of this query's stored trace, or None when the deployment keeps none.

    Never raises: a query must not fail because of its trace.
    """
    if _query_trace_store is None:
        return None
    try:
        subject = (resolved_profile.user_id if resolved_profile is not None else "") or upstream_user_id or ""
        entry = entry_of(
            streaming=streaming,
            # Through a service runtime of the MCP endpoint: its own principal (one the
            # deployment configured) ...
            service_identity=_is_service_identity(subject),
            # ... or a user whose token it verified and handed on (by that token's
            # audience) - unless the REST function made the call: the console's token
            # names that audience as well (``entry_of``).
            delegated=delegated,
            # A label the MCP server and the data-layer function put in the request;
            # display only, it takes part in no authorization decision.
            hint=payload.get("entryHint"),
        )
        label = display_principal(request.profile) or subject
        if entry == "mcp-service":
            # A service identity has no e-mail: show the name the deployment gave it.
            label = _query_trace_store.service_labels.get(subject, label)
        return QueryTraceRecorder(
            _query_trace_store,
            request_id=request_id,
            namespace_id=request.namespace,
            entry=entry,
            subject=subject,
            subject_label=label,
            question=request.query,
            requested_mode=request.options.get("mode"),
            # What the calling system says about its own side (an agent, its
            # conversation, the turn). Self-reported: stored for display, read by
            # no decision; the store keeps only what fits the documented shape.
            caller_ref=payload.get("callerRef"),
            # A service identity has no playground conversation: it is given no
            # earlier turns, whatever else the request says. Decided by the
            # deployment's configuration, not by the token's audience: the console's
            # own token names the delegated audience too (it is issued to the same
            # client), so ``delegated`` cannot tell a playground question from an
            # agent's. The entry path can: an agent's query never streams.
            service_identity=_is_service_identity(subject),
        )
    except Exception as exc:
        logger.warning("query_trace_recorder_unavailable", request_id=request_id, error=type(exc).__name__)
        return None


async def _session_read(
    action: str,
    payload: dict,
    request_id: str,
    namespace: str,
    resolved_profile: ResolvedProfile | None,
    session_user_id: str,
) -> dict:
    """``getRecentSession`` / ``getSessionHistory`` past the admission gate of ``namespace``.

    The messages are the caller's own playground turns, read by the subject the
    gate resolved from the verified token (never by anything in the payload) and
    shown with the caller's CURRENT schema rights, which fail closed. A service
    identity has no playground conversation and is given no turns.
    """
    subject = resolved_profile.user_id if resolved_profile is not None else ""
    if _is_service_identity(subject):
        subject = ""
    visibility = NO_VISIBILITY
    if subject:
        try:
            visibility = await _schema_visibility(namespace, _action_profile(namespace, resolved_profile))
        except Exception:
            logger.warning("session_read_visibility_unresolved", namespace=namespace, exc_info=True)
    if action == GET_RECENT_SESSION_ACTION:
        if _session_metadata is None:
            return {"sessionId": None, "requestId": request_id, "statusCode": 204}
        return await handle_get_recent_session(
            request_id,
            namespace,
            session_user_id,
            _session_metadata,
            store=_query_trace_store,
            subject=subject,
            visibility=visibility,
        )
    return await handle_get_session_history(
        payload, request_id, namespace, store=_query_trace_store, subject=subject, visibility=visibility
    )


async def _query_trace_viewer(namespace: str, resolved_profile: ResolvedProfile | None) -> Viewer:
    """Who is asking for the trace history of ``namespace``, with their CURRENT rights.

    Everything comes from the profile the admission gate resolved from the verified
    token and the grants table; nothing from the payload. Each right fails closed
    (the Cedar probes answer False on any error), which narrows the viewer to their
    own records without step details.
    """
    profile = _action_profile(namespace, resolved_profile)
    can_manage, visibility = await asyncio.gather(
        asyncio.to_thread(_can_manage_namespace, namespace, profile),
        _schema_visibility(namespace, profile),
    )
    return Viewer(
        subject=resolved_profile.user_id if resolved_profile is not None else "",
        can_manage=can_manage,
        visibility=visibility,
        is_service=_is_service_identity(resolved_profile.user_id if resolved_profile is not None else ""),
        restricted=restricts_data(profile),
    )


def _can_manage_namespace(namespace: str, profile: dict) -> bool:
    """``manageNamespace`` on ``namespace`` for the principal in ``profile``; False on anything but a clear yes."""
    if _orchestrator is None:
        return False
    try:
        return _orchestrator.can_manage_namespace(namespace, profile) is True
    except Exception:
        logger.warning("query_trace_manage_probe_failed", namespace=namespace, exc_info=True)
        return False


@app.entrypoint
async def invoke(payload: dict, context=None):
    """Main entrypoint — AgentCore @app.entrypoint streaming handler.

    All consumer surfaces (Lambda handlers, Playground SSE, MCP) route here.
    Payload follows the InvokeRequest schema.

    This is an async generator:
    - Non-streaming responses (session actions, data-layer): yield single dict, return
    - Streaming queries (Playground SSE): yield multiple SSE event strings

    Health checks use the built-in GET /ping endpoint per AgentCore protocol.
    """
    logger.info("invoke_entry", has_context=context is not None, payload_keys=list(payload.keys()) if payload else [])

    try:
        await _ensure_initialized()
    except Exception as e:
        logger.error("invoke_init_failed", error=str(e))
        yield {"error": "InternalError", "message": "Initialization failed", "statusCode": 500}
        return

    if _orchestrator is None:
        yield {"error": "InternalError", "message": "Service not ready", "statusCode": 503}
        return

    request_id = payload.get("requestId") or str(uuid.uuid4())

    # See identity.py for the full trust model explanation.
    try:
        _jwt_claims = extract_jwt_claims(context)
        _jwt_user_id, _jwt_email, _jwt_groups = _jwt_claims.user_id, _jwt_claims.email, _jwt_claims.groups
    except InboundIdentityError as exc:
        # IAM inbound (or a runtime half-switched to it): the caller forwarded no user token that verifies.
        # Nothing below may run for an unidentified caller, and no identity is taken from the payload. The
        # message is written for callers.
        logger.warning("invoke_unauthorized", request_id=request_id)
        if payload.get("stream", False):
            # Streaming callers accept only typed envelopes (see the admission gate below).
            yield SSEEmitter(request_id).format_error("Unauthorized", str(exc), 401)
        else:
            yield {"error": "Unauthorized", "message": str(exc), "requestId": request_id, "statusCode": 401}
        return
    if not context:
        logger.info("invoke_no_context", payload_keys=list(payload.keys()))

    action = payload.get("action")
    # The two actions that return a session's messages: checked here, answered past
    # the namespace admission gate below (the messages are turns of the query trace
    # history, and nobody is handed turns of a namespace they may no longer query).
    # Neither may fall through to the query path.
    session_user_id = ""
    if action in SESSION_READ_ACTIONS:
        session_user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        prepare = prepare_get_recent_session if action == GET_RECENT_SESSION_ACTION else prepare_get_session_history
        early = await prepare(payload, request_id, session_user_id, _session_metadata)
        if early is not None:
            yield early
            return

    if action == "createSession" and _session_metadata:
        user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        yield await handle_create_session(payload, request_id, user_id, _session_metadata)
        return

    if action == "listSessions" and _session_metadata:
        user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        yield await handle_list_sessions(payload, request_id, user_id, _session_metadata)
        return

    if action == "deleteSession" and _session_metadata:
        user_id = resolve_user_id(payload, _jwt_user_id, _jwt_email)
        yield await handle_delete_session(payload, request_id, user_id, _session_metadata)
        return

    # Query trace history: answered here when the deployment keeps none, and never
    # without a namespace (the gates below only run for one, and these two actions
    # must not fall through to the query path).
    if action in QUERY_TRACE_ACTIONS:
        if _query_trace_store is None:
            yield disabled_response(request_id)
            return
        if not payload.get("namespace"):
            yield {
                "error": "ValidationError",
                "message": "Invalid request payload",
                "details": [{"field": "namespace", "type": "missing"}],
                "requestId": request_id,
                "statusCode": 400,
            }
            return

    # Strip injectable ROLE fields only. Keep identity fields (userId, groups,
    # email) — the full-query path below needs them for resolve_profile().
    payload.setdefault("profile", {})
    for reserved in ("globalRoles", "resourceRoles", "sub", "tableAllowlist", "columnDenylist", "allowedMetrics"):
        payload["profile"].pop(reserved, None)

    # Query-bearing actions are validated before namespace lookup or any other
    # backend call. The full query path validates again through InvokeRequest;
    # this early gate protects isolated actions and prevents oversized input from
    # reaching synchronous Unicode segmentation.
    if action in (None, "translate", "kbSearch"):
        try:
            payload["query"] = validate_query_text(payload.get("query"))
        except ValueError:
            yield {
                "error": "ValidationError",
                "message": "Invalid request payload",
                "details": [{"field": "query", "type": "value_error"}],
                "requestId": request_id,
                "statusCode": 400,
            }
            return

    # Reject malformed namespaces (path traversal, spaces, special chars) with a
    # 400 BEFORE any downstream lookup, so callers get a validation error instead
    # of a 404 masking their input mistake. The regex matches the constraint on
    # InvokeRequest.namespace so behavior is identical between paths.
    namespace = payload.get("namespace", "")
    if namespace and not _NAMESPACE_PATTERN.fullmatch(namespace):
        yield {
            "error": "ValidationError",
            "message": "Invalid namespace format",
            "details": [{"field": "namespace", "type": "pattern_mismatch"}],
            "requestId": request_id,
            "statusCode": 400,
        }
        return

    # A request for a namespace that does not exist returns 404 rather than a
    # Tier-3 "no information available" 200. Session CRUD actions returned above
    # and are not gated. namespace_exists() returns None when it cannot check:
    # fail closed when the namespaces table is configured, proceed when it is not.
    if namespace and _sources_registry is not None:
        namespace_present = await _sources_registry.namespace_exists(namespace)
        if namespace_present is False:
            yield NamespaceNotFoundError(f"Namespace '{namespace}' not found").to_dict(request_id)
            return
        if namespace_present is None and _sources_registry.namespaces_configured:
            logger.warning("namespace_exists_indeterminate_fail_closed", namespace=namespace, request_id=request_id)
            yield DataSourceUnavailableError("Unable to verify namespace").to_dict(request_id)
            return
        language_error = await _bind_namespace_label_preference(namespace, namespace_present, request_id)
        if language_error is not None:
            yield language_error
            return

    # Single namespace admission gate (see _authorize_namespace_access). Session
    # CRUD actions returned above and are not gated (they are user-scoped). The
    # resolved profile is reused by the query path below.
    resolved_profile: ResolvedProfile | None = None
    if namespace:
        resolved_profile, authz_error = await _authorize_namespace_access(
            namespace, _jwt_user_id, _jwt_email, _jwt_groups, payload.get("profile", {}), request_id
        )
        if authz_error is not None:
            # Streaming callers (the web Playground) accept only typed envelopes
            # (`type` in {step, token, done, error, rows}); a flat error dict is
            # dropped by the client, so the user would see no error at all when a
            # namespace admission check denies the request. Blocking callers
            # (MCP, data-layer actions) read the flat shape and keep it.
            if payload.get("stream", False):
                # ``authz_error`` is always a ServeError.to_dict() (AccessDeniedError or
                # DataSourceUnavailableError), so the keys are present. The Tier-1/2
                # streaming deny path reports "AccessDenied"; keep one spelling for clients.
                error_name = authz_error["error"]
                client_name = "AccessDenied" if error_name == "AccessDeniedError" else error_name
                yield SSEEmitter(request_id).format_error(
                    client_name, authz_error["message"], authz_error["statusCode"]
                )
            else:
                yield authz_error
            return

    if action in SESSION_READ_ACTIONS:
        # Past the admission gate: the caller may query this namespace now. Their
        # own turns of the session, with the schema rights they hold now.
        yield await _session_read(action, payload, request_id, namespace, resolved_profile, session_user_id)
        return

    if action in QUERY_TRACE_ACTIONS and _query_trace_store is not None:
        # Past the admission gate: the caller may query this namespace. What of its
        # trace history they may see is decided from their current rights.
        try:
            viewer = await _query_trace_viewer(namespace, resolved_profile)
        except Exception:
            # The viewer's rights could not be resolved: unknown, not denied, and
            # nothing is read for them. Retryable, like a failed grant lookup.
            logger.warning("query_trace_viewer_unresolved", namespace=namespace, request_id=request_id, exc_info=True)
            yield DataSourceUnavailableError("Unable to verify access").to_dict(request_id)
            return
        handler = handle_get_query_trace if action == GET_QUERY_TRACE_ACTION else handle_list_query_traces
        yield await handler(payload, request_id, namespace, viewer, _query_trace_store)
        return

    try:
        if action == "translate":
            # Independent, so run concurrently; the scrub still applies to the
            # result, so a failed visibility check still withholds.
            action_profile = _action_profile(namespace, resolved_profile)
            translated, vis = await asyncio.gather(
                _handle_translate(payload, request_id, action_profile),
                _schema_visibility(namespace, action_profile),
            )
            yield scrub_translate_response(translated, vis)
            return
        if action == "kbSearch":
            yield await _handle_kb_search(payload, request_id)
            return
        if action == "graphTraverse":
            traversed, vis = await asyncio.gather(
                _handle_graph_traverse(payload, request_id, resolved_profile),
                _schema_visibility(namespace, _action_profile(namespace, resolved_profile)),
            )
            yield scrub_graph_traverse_response(traversed, vis)
            return
    except ServeError as e:
        yield e.to_dict(request_id)
        return

    try:
        request = InvokeRequest(
            query=payload.get("query", ""),
            namespace=payload.get("namespace", ""),
            profile=payload.get("profile", {}),
            options=payload.get("options", {}),
        )
    except ValidationError as e:
        logger.info("invoke_validation_error", errors=e.error_count(), request_id=request_id)
        yield {
            "error": "ValidationError",
            "message": "Invalid request payload",
            "details": _format_validation_errors(e),
            "requestId": request_id,
            "statusCode": 400,
        }
        return

    upstream_user_id, upstream_groups = resolve_principal(request.profile, _jwt_user_id, _jwt_email, _jwt_groups)
    _reserved_keys = (
        "userId",
        "groups",
        "globalRoles",
        "resourceRoles",
        "sub",
        "email",
        "tableAllowlist",
        "columnDenylist",
        "allowedMetrics",
    )
    injected = [k for k in _reserved_keys if k in request.profile and k not in ("userId", "groups", "email")]
    if injected:
        logger.warning(
            "client_role_injection_stripped",
            stripped_keys=injected,
            user_id=upstream_user_id or "unknown",
            request_id=request_id,
        )
    for reserved in _reserved_keys:
        request.profile.pop(reserved, None)
    if resolved_profile is not None:
        # Reuse the profile resolved for the admission gate above — same principal,
        # same namespace — so the query path does not repeat the grant lookup.
        resolved_profile.inject_into(request.profile)
    elif upstream_user_id:
        # Reached only when the admission gate did not run (no namespace on the
        # request), so this is the non-namespace-scoped fallback. Threaded for the
        # same reason as the gate's own lookup: resolve_profile does blocking
        # DynamoDB I/O and must not run on the event loop.
        resolved = await asyncio.to_thread(
            resolve_profile, upstream_user_id, upstream_groups, namespace=request.namespace, email=_jwt_email
        )
        resolved.inject_into(request.profile)

    logger.info(
        "invoke",
        namespace=request.namespace,
        query_length=len(request.query),
        request_id=request_id,
    )

    # If "stream": true in payload, yield SSE events progressively.
    # Otherwise yield a single dict (what MCP/data-layer callers read).
    stream_mode = payload.get("stream", False)

    # One stored trace per query that reaches resolution (None without the trace
    # history). The entry path and the principal are fixed here, before the query runs.
    recorder = _query_trace_recorder(
        payload,
        request,
        request_id,
        resolved_profile,
        upstream_user_id,
        streaming=bool(stream_mode),
        delegated=_jwt_claims.delegated,
    )

    # Bind the request id for the query, so log lines emitted deep in the
    # resolve path (merge_contextvars) carry it without threading it through.
    structlog.contextvars.bind_contextvars(request_id=request_id)
    try:
        if not stream_mode:
            async for event in _handle_blocking_query(request, request_id, recorder):
                yield event
            return

        session_user_id = _jwt_user_id or upstream_user_id
        async for event in _handle_streaming_query(payload, request, request_id, session_user_id, recorder):
            yield event
    finally:
        structlog.contextvars.unbind_contextvars("request_id")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
