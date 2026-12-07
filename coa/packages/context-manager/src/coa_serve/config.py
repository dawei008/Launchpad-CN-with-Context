# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Service configuration loaded from environment and SSM."""

from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import structlog
from coa_common import resolve_region

logger = structlog.get_logger(__name__)


def _valid_lexical_retriever_strategies() -> set[str]:
    """Return the valid ``RetrieverStrategy`` values for config validation.

    The enum is loaded directly from the ``strategies.py`` file (by path) rather
    than via a normal ``import``: importing ``coa_serve.lexical.strategies`` runs
    the ``lexical`` package ``__init__``, which eagerly imports
    ``baseline_retriever`` and pulls in ``graphrag_toolkit`` at config-load time.
    On a broken install, falls back to a set holding only the documented default.
    """
    fallback: set[str] = {"chunk_based_semantic"}

    strategies_path = Path(__file__).parent / "lexical" / "strategies.py"
    if not strategies_path.exists():
        logger.warning("lexical_strategies_module_missing", path=str(strategies_path))
        return fallback

    spec = importlib.util.spec_from_file_location("_lexical_strategies_for_config", strategies_path)
    if spec is None or spec.loader is None:
        logger.warning("lexical_strategies_spec_unavailable", path=str(strategies_path))
        return fallback

    module = importlib.util.module_from_spec(spec)
    # Register before exec: the strategies module uses `from __future__ import
    # annotations`, so dataclass field-type resolution looks the module up in
    # sys.modules by name while executing. Without this, exec_module raises
    # AttributeError on the frozen StrategySpec dataclass.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        return {strategy.value for strategy in module.RetrieverStrategy}
    except Exception as e:
        logger.warning("lexical_strategies_load_failed", error=str(e), error_type=type(e).__name__)
        return fallback
    finally:
        sys.modules.pop(spec.name, None)


@dataclass(frozen=True)
class ServiceConfig:
    """Immutable runtime configuration for the serve component (endpoints, tables, model ids)."""

    vkg_endpoint: str
    neptune_endpoint: str
    opensearch_endpoint: str
    bedrock_model_id: str
    bedrock_region: str
    data_sources_table: str
    metric_definitions_table: str
    session_metadata_table: str
    # Tier-1 curated metric SQL budget. Explicitly threaded to the executor so
    # this request path never inherits the protocol's 10-second method default.
    tier1_metric_timeout_s: int = 35
    # Standard-mode Tier-3 engine. "lexical-baseline" + topic_beam is the default
    # because topic_beam is the strongest single-shot strategy on the SEC-10-Q
    # benchmark (45.13% strict vs 34.36% for hand-rolled, 195 questions).
    tier3_strategy: Literal["hand-rolled", "lexical-baseline", "deep-reasoning"] = "lexical-baseline"
    lexical_retriever_strategy: str = "topic_beam"
    # Deep-reasoning Tier-3 budgets (used only when tier3_strategy == "deep-reasoning"
    # or a per-request options.mode=deep-reasoning). Range-validated at load; see
    # load_config.
    deep_reasoning_time_budget_s: int = 30
    deep_reasoning_max_steps: int = 5
    deep_reasoning_per_tool_timeout_s: int = 30
    deep_reasoning_max_fanout: int = 5
    # Wall-clock seconds reserved at session end for the final synthesis call, so
    # a late tool invocation cannot push synthesis past the time budget.
    deep_reasoning_synthesis_reserve_s: int = 8
    # Consecutive no-progress steps a sub-question loop tolerates before stopping
    # with no_new_information. Higher = more escalation attempts (switch tool,
    # reframe, switch modality) before giving up. 1 restores stop-on-first. Kept
    # low (2) so a wandering loop stops quickly instead of burning serial planner
    # round-trips for marginal gain — a longer streak rarely recovers accuracy
    # but does inflate latency.
    deep_reasoning_max_no_progress_steps: int = 2
    # Deep-reasoning early-stop signals, all off by default (prompts, model calls
    # and stop decisions then match a build without them). Read once at startup,
    # from their DEEP_REASONING_* names only (no AGENTIC_* alias).
    # Sufficiency confidence (0.0-1.0): a "that is enough" stop needs the planner's
    # reported confidence to be at least this. 0.0 disables the bar.
    deep_reasoning_sufficiency_min_confidence: float = 0.0
    # Answer-stability threshold (0.0-1.0): consecutive working answers whose
    # embedding cosine is at least this count as stable; enough stable steps in a
    # row stop the loop. 0.0 disables the signal.
    deep_reasoning_progress_similarity_threshold: float = 0.0
    # Stable steps in a row that stop the loop (1-20). Separate from
    # deep_reasoning_max_no_progress_steps, which only counts steps that retrieved
    # nothing new.
    deep_reasoning_stability_steps: int = 2
    # Record the per-reply stop signals (confidence, cosine, streak) in the trace
    # and logs even when both thresholds are 0, for offline threshold tuning.
    deep_reasoning_stop_telemetry: bool = False
    # Where the deep-reasoning Ontology_Lookup_Tool reads the per-namespace ontology.
    # "graph" (default) queries the live published RDF graph in Neptune via the
    # serve graph client — correct for document-induced namespaces, which have no
    # standalone .ttl file. "file" reads a serialized .ttl at
    # deep_reasoning_ontology_file (dev/test convenience); it requires a non-empty,
    # readable path.
    deep_reasoning_ontology_source: Literal["graph", "file"] = "graph"
    deep_reasoning_ontology_file: str = ""
    # How the ontology constrains edge-typed graph traversal. "soft_prior"
    # (default) treats the ontology's edge types as a PREFERENCE — ontology edges
    # are ordered first, but edge types the planner proposes beyond the ontology
    # are still traversed (the induced ontology is a heavily-pruned subset of the
    # graph's predicate vocabulary, so a hard allowlist starves traversal and drops
    # the majority of real edges). "strict" restores the allowlist (ontology edges
    # only), guarded so it never strips the request down to nothing.
    deep_reasoning_ontology_edge_mode: Literal["soft_prior", "strict"] = "soft_prior"


def env_with_legacy_name(name: str, default: str = "") -> str:
    """Read env var ``name``, honoring its deprecated ``AGENTIC`` spelling.

    Two env families have a deprecated spelling that differs by one substring:

    * Tier-3 execution mode — ``AGENTIC_*`` for ``DEEP_REASONING_*``
    * Tier-2 NL→SQL agent   — ``SERVE_AGENTIC_*`` for ``SERVE_DEEP_REASONING_*``

    Substituting ``DEEP_REASONING`` → ``AGENTIC`` covers both, since the ``SERVE_``
    prefix is untouched. A deployment that sets a deprecated name keeps working (with
    a warning) rather than silently reverting to the default — a silent revert would
    quietly change budgets and timeouts a tuned deployment depends on. Shared with
    :mod:`coa_serve.agents.sql_agent` so the deprecation policy lives in one place.
    Remove this fallback once no deployment sets the deprecated names.
    """
    raw = os.environ.get(name, "")
    if raw:
        return raw
    legacy = name.replace("DEEP_REASONING", "AGENTIC", 1)
    if legacy != name:
        raw = os.environ.get(legacy, "")
        if raw:
            logger.warning("deprecated_env_var", deprecated=legacy, use=name)
            return raw
    return default


def _read_env(name: str, *, legacy_alias: bool) -> str:
    """Read env var ``name``; with ``legacy_alias`` also its deprecated ``AGENTIC`` spelling.

    A setting that has no ``AGENTIC_*`` name passes ``legacy_alias=False``.
    """
    return env_with_legacy_name(name) if legacy_alias else os.environ.get(name, "")


def _parse_int_in_range(name: str, default: int, low: int, high: int, *, legacy_alias: bool = True) -> int:
    """Parse an int env var, falling back to ``default`` when absent/invalid/out-of-range.

    A malformed or out-of-range value logs a warning and returns ``default`` rather
    than raising, so a bad env var can never crash service startup.
    """
    raw = _read_env(name, legacy_alias=legacy_alias)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("invalid_int_config", name=name, value=raw, fallback=default)
        return default
    if not (low <= value <= high):
        logger.warning("int_config_out_of_range", name=name, value=value, low=low, high=high, fallback=default)
        return default
    return value


def _parse_float_in_range(name: str, default: float, low: float, high: float, *, legacy_alias: bool = True) -> float:
    """Parse a float env var, falling back to ``default`` when absent/invalid/out-of-range.

    A malformed or out-of-range value logs a warning and returns ``default`` rather
    than raising, so a bad env var can never crash service startup.
    """
    raw = _read_env(name, legacy_alias=legacy_alias)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("invalid_float_config", name=name, value=raw, fallback=default)
        return default
    if not (low <= value <= high):
        logger.warning("float_config_out_of_range", name=name, value=value, low=low, high=high, fallback=default)
        return default
    return value


_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})


def _parse_bool(name: str, default: bool, *, legacy_alias: bool = True) -> bool:
    """Parse a boolean env var (``true/1/yes/on`` or ``false/0/no/off``, any case).

    Absent or empty gives ``default``. Any other value logs a warning and gives
    ``default`` rather than raising, so a bad env var can never crash startup.
    """
    raw = _read_env(name, legacy_alias=legacy_alias).strip().lower()
    if not raw:
        return default
    if raw in _TRUE_VALUES:
        return True
    if raw in _FALSE_VALUES:
        return False
    logger.warning("invalid_bool_config", name=name, value=raw, fallback=default)
    return default


def load_config() -> ServiceConfig:
    """Load config from env vars. Called once at startup."""
    environment = os.environ.get("ENVIRONMENT", "local")
    tier1_metric_timeout_s = _parse_int_in_range("TIER1_METRIC_TIMEOUT_S", 35, 1, 300)
    logger.info(
        "config_loaded",
        tier1_metric_timeout_s=tier1_metric_timeout_s,
        environment=environment,
    )

    tier3_strategy = os.environ.get("TIER3_STRATEGY", "lexical-baseline")
    if tier3_strategy == "agentic":
        # Deprecated spelling of "deep-reasoning". Accepted so a deployment that
        # opted into the loop deployment-wide with it does not silently fall back to
        # the single-shot default.
        logger.warning("deprecated_tier3_strategy", deprecated="agentic", use="deep-reasoning")
        tier3_strategy = "deep-reasoning"
    if tier3_strategy not in ("hand-rolled", "lexical-baseline", "deep-reasoning"):
        logger.warning("invalid_tier3_strategy", value=tier3_strategy, fallback="lexical-baseline")
        tier3_strategy = "lexical-baseline"

    # Deep-reasoning Tier-3 budgets: validate-or-fallback within the documented ranges.
    deep_reasoning_time_budget_s = _parse_int_in_range("DEEP_REASONING_TIME_BUDGET_S", 30, 1, 300)
    deep_reasoning_max_steps = _parse_int_in_range("DEEP_REASONING_MAX_STEPS", 5, 1, 50)
    deep_reasoning_per_tool_timeout_s = _parse_int_in_range("DEEP_REASONING_PER_TOOL_TIMEOUT_S", 30, 1, 120)
    deep_reasoning_max_fanout = _parse_int_in_range("DEEP_REASONING_MAX_FANOUT", 5, 1, 20)
    deep_reasoning_synthesis_reserve_s = _parse_int_in_range("DEEP_REASONING_SYNTHESIS_RESERVE_S", 8, 0, 120)
    deep_reasoning_max_no_progress_steps = _parse_int_in_range("DEEP_REASONING_MAX_NO_PROGRESS_STEPS", 2, 1, 20)
    deep_reasoning_sufficiency_min_confidence = _parse_float_in_range(
        "DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE", 0.0, 0.0, 1.0, legacy_alias=False
    )
    deep_reasoning_progress_similarity_threshold = _parse_float_in_range(
        "DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD", 0.0, 0.0, 1.0, legacy_alias=False
    )
    deep_reasoning_stability_steps = _parse_int_in_range("DEEP_REASONING_STABILITY_STEPS", 2, 1, 20, legacy_alias=False)
    deep_reasoning_stop_telemetry = _parse_bool("DEEP_REASONING_STOP_TELEMETRY", False, legacy_alias=False)
    deep_reasoning_ontology_source = env_with_legacy_name("DEEP_REASONING_ONTOLOGY_SOURCE", "graph")
    if deep_reasoning_ontology_source not in ("graph", "file"):
        logger.warning(
            "invalid_deep_reasoning_ontology_source",
            value=deep_reasoning_ontology_source,
            fallback="graph",
        )
        deep_reasoning_ontology_source = "graph"
    deep_reasoning_ontology_file = env_with_legacy_name("DEEP_REASONING_ONTOLOGY_FILE", "")
    # A "file" source with no readable path is a misconfiguration (an empty path
    # makes rdflib parse the CWD → IsADirectoryError at invoke time). Fall back to
    # the graph source rather than ship a source that fails every lookup.
    if deep_reasoning_ontology_source == "file" and (
        not deep_reasoning_ontology_file or not Path(deep_reasoning_ontology_file).is_file()
    ):
        logger.warning(
            "deep_reasoning_ontology_file_invalid_falling_back_to_graph",
            path=deep_reasoning_ontology_file or "(unset)",
        )
        deep_reasoning_ontology_source = "graph"
    deep_reasoning_ontology_edge_mode = env_with_legacy_name("DEEP_REASONING_ONTOLOGY_EDGE_MODE", "soft_prior")
    if deep_reasoning_ontology_edge_mode not in ("soft_prior", "strict"):
        logger.warning(
            "invalid_deep_reasoning_ontology_edge_mode",
            value=deep_reasoning_ontology_edge_mode,
            fallback="soft_prior",
        )
        deep_reasoning_ontology_edge_mode = "soft_prior"

    # The FALLBACK is deliberately chunk_based_semantic, not topic_beam: the guard
    # fires when the value is absent from the registry's valid set, and that set
    # collapses to {"chunk_based_semantic"} when the registry itself cannot be
    # loaded (see _valid_lexical_retriever_strategies). Falling back to topic_beam
    # would "recover" to the value just rejected. chunk_based_semantic is the
    # registry's own DEFAULT_STRATEGY and its broken-install sentinel, so it is the
    # one value guaranteed to be resolvable.
    lexical_retriever_strategy = os.environ.get("LEXICAL_RETRIEVER_STRATEGY", "topic_beam")
    if lexical_retriever_strategy not in _valid_lexical_retriever_strategies():
        logger.warning(
            "invalid_lexical_retriever_strategy",
            value=lexical_retriever_strategy,
            fallback="chunk_based_semantic",
        )
        lexical_retriever_strategy = "chunk_based_semantic"

    return ServiceConfig(
        vkg_endpoint=os.environ.get("VKG_ENDPOINT", "http://vkg.local:8080"),
        neptune_endpoint=os.environ.get("NEPTUNE_ENDPOINT", ""),
        opensearch_endpoint=os.environ.get("OPENSEARCH_ENDPOINT", ""),
        bedrock_model_id=os.environ.get("BEDROCK_MODEL_ID", ""),
        bedrock_region=os.environ.get("BEDROCK_REGION", resolve_region()),
        data_sources_table=os.environ.get("DATA_SOURCES_TABLE", ""),
        metric_definitions_table=os.environ.get("METRIC_DEFINITIONS_TABLE", ""),
        session_metadata_table=os.environ.get("SESSION_METADATA_TABLE", ""),
        tier1_metric_timeout_s=tier1_metric_timeout_s,
        tier3_strategy=tier3_strategy,
        lexical_retriever_strategy=lexical_retriever_strategy,
        deep_reasoning_time_budget_s=deep_reasoning_time_budget_s,
        deep_reasoning_max_steps=deep_reasoning_max_steps,
        deep_reasoning_per_tool_timeout_s=deep_reasoning_per_tool_timeout_s,
        deep_reasoning_max_fanout=deep_reasoning_max_fanout,
        deep_reasoning_synthesis_reserve_s=deep_reasoning_synthesis_reserve_s,
        deep_reasoning_max_no_progress_steps=deep_reasoning_max_no_progress_steps,
        deep_reasoning_sufficiency_min_confidence=deep_reasoning_sufficiency_min_confidence,
        deep_reasoning_progress_similarity_threshold=deep_reasoning_progress_similarity_threshold,
        deep_reasoning_stability_steps=deep_reasoning_stability_steps,
        deep_reasoning_stop_telemetry=deep_reasoning_stop_telemetry,
        deep_reasoning_ontology_source=deep_reasoning_ontology_source,
        deep_reasoning_ontology_file=deep_reasoning_ontology_file,
        deep_reasoning_ontology_edge_mode=deep_reasoning_ontology_edge_mode,
    )
