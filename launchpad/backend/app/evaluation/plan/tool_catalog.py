"""The runtime tool names a generated plan is validated against.

A plan is generated for an EXISTING Agent, so the names come from the one place the
platform already derives them for the Evaluation console —
``app.evaluation.agent_tools.agent_tools(spec)``: the names the Agent calls its tools by,
fnmatch patterns for tools known only by their Gateway target / MCP server prefix, and
``open`` when the platform did not render the Agent's tools (BYOC, an imported runtime, a
generated runtime with its own code bundle or an MCP server) and so cannot list them.

``snapshot`` freezes that answer on the source row at generation time; every later check
(a member edit, the approval, the worker) reads the snapshot, so an Agent republished in
between does not silently change what a reviewed plan means. Observed calls never widen
the catalogue.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.evaluation.agent_tools import AgentTools, agent_tools
from app.templates.kb_support import KB_DEEP_TOOL_NAME, KB_TOOL_NAME

if TYPE_CHECKING:
    from app.evaluation.plan.contract import Scenario

# A name written with one of these is an attachment selector of the creation wizard, not
# a name the Agent calls anything by.
SELECTOR_PREFIXES = ("mcp:", "gateway:", "builtin:")


def snapshot(spec: Mapping[str, Any] | None) -> dict[str, Any]:
    """The Agent's runtime tool catalogue as stored on a source row."""
    tools = agent_tools(spec)
    return {
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "method": tools.method,
        "names": sorted(tools.names),
        "patterns": list(tools.patterns),
        "open": tools.open,
    }


def tools_of(catalog: Mapping[str, Any] | None) -> AgentTools:
    """The snapshot back as an ``AgentTools``. A missing / malformed snapshot is OPEN:
    nothing is refused on a catalogue the platform does not have."""
    catalog = catalog or {}
    names = catalog.get("names")
    patterns = catalog.get("patterns")
    if not isinstance(names, list) or not isinstance(patterns, list):
        return AgentTools(str(catalog.get("method") or ""), frozenset(), (), open=True)
    return AgentTools(
        str(catalog.get("method") or ""),
        frozenset(str(n) for n in names),
        tuple(str(p) for p in patterns),
        open=bool(catalog.get("open")),
    )


def support_tool_names(content: Mapping[str, Any]) -> set[str]:
    """Names the platform mounts for selected Skills and knowledge bases, independently
    of the Agent's ``tools``: the Skill loader of a Harness and the retrieval tools the
    renderers wire for every mounted knowledge base."""
    method = content.get("method") or ""
    names: set[str] = set()
    if method == "harness" and content.get("skills"):
        names.add("skills")
    if method in ("harness", "zip_runtime") and content.get("knowledge_bases"):
        names.update((KB_TOOL_NAME, KB_DEEP_TOOL_NAME))
    return names


def rule_catalog_errors(
    evaluators: list[Any], content: Mapping[str, Any], catalog: Mapping[str, Any],
    *, scenarios: Iterable[Scenario] = (),
) -> list[str]:
    """Check positive rules and scenario trajectories against the Agent's callables.

    An Agent can expose both reads and writes: narrow allowlists and named prohibitions
    remain valid. Scenarios are the runnable plan inputs; blocked golden tests are
    excluded. A nonempty trajectory is an expectation regardless of which evaluator uses
    it. An OPEN catalogue checks only that no attachment selector was written as a name.
    """
    positive_rules: list[tuple[str, list[str], bool]] = []
    for entry in evaluators:
        if entry.kind != "code":
            continue
        for check in entry.rules.checks:
            names = (
                check.allowed if check.type == "tool_set"
                else check.tools if check.type == "tool_sequence"
                else [check.tool] if check.type == "tool_count" and check.tool
                and (check.min or 0) > 0
                else []
            )
            if names:
                positive_rules.append((
                    f"evaluators.{entry.key}.rules.{check.id}", names, check.type == "tool_set",
                ))
    positive_rules.extend(
        (f"scenarios.{scenario.scenario_id}.expected_trajectory",
         scenario.expected_trajectory, False)
        for scenario in scenarios if scenario.expected_trajectory
    )
    if not positive_rules:
        return []
    tools = tools_of(catalog)
    errors = []
    for prefix, names, is_allowlist in positive_rules:
        field = "allowed" if is_allowlist else "required tools"
        selectors = sorted({n for n in names if n.startswith(SELECTOR_PREFIXES)})
        if selectors:
            errors.append(
                f"{prefix}: {field} contains attachment selectors, not runtime tool names: "
                f"{selectors}; use the exact names the Agent calls its tools by")
            continue
        if tools.open:
            continue
        unknown = sorted({n for n in names if tools.canonical(n) is None})
        omitted = (
            sorted(support_tool_names(content) - set(names)) if is_allowlist else []
        )
        if unknown:
            errors.append(
                f"{prefix}: {field} contains tools this Agent does not have: {unknown}; "
                f"use the exact names it calls its tools by (valid names: {tools.listing()})"
            )
        if omitted:
            errors.append(
                f"{prefix}: allowed omits mounted Skill/knowledge-base support tools: {omitted}"
            )
    return errors


def resolve_trajectory(names: list[str], catalog: Mapping[str, Any]) -> list[str]:
    """``names`` as the Agent's runtime callable names — a declared Gateway
    name of a Harness agent gains the ``launchpad_gw_`` alias prefix (and loses it for a
    generated runtime); every other name is kept. Unknown names are left for
    :func:`rule_catalog_errors` to refuse."""
    tools = tools_of(catalog)
    if tools.open:
        return list(names)
    return [tools.canonical(name) or name for name in names]
