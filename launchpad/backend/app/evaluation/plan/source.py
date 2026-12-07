"""The bounded, untrusted content of a generated evaluation-plan source.

A source is what the "generate an evaluation plan" wizard asks a model for, and it is
**inert**: test scenarios (``golden_tests``), evaluator suggestions
(``evaluator_recommendations``) and an optional typed seed for the plan
(``evaluation_plan``). The Agent facts next to them (``name``, ``method``, ``tools``,
``native_tools``, ``builtin_tools``, ``skills``, ``knowledge_bases``) are written by the
PLATFORM from the Agent's stored spec (``agent_facts``) — never by the model — because
the plan rules read them: a rule that forbids every tool call conflicts with a mounted
knowledge base, a required native tool must be one the Agent has.

Nothing here is executed. The reviewed plan is drafted from this content
(``contract.draft_plan``) and every plan revision is validated against it
(``contract.validate_plan``); ``validate`` below is the gate a generated answer must pass
before it is stored — shape, list rules, and the same checks the draft would meet. One
serialized-UTF-8 byte cap applies before validation and before storage.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.evaluation.plan.recommendation_intent import (
    RECOMMENDATION_SHAPE_RULE,
    dump_entry,
    normalise_entries,
)

SOURCE_MAX_BYTES = 64_000
MAX_GOLDEN_TESTS = 40
MAX_ERRORS = 40

Line = Annotated[str, Field(min_length=1, max_length=1000)]
ShortText = Annotated[str, Field(max_length=2000)]

# Where a generated test scenario came from — shown to the reviewer, kept with the
# dataset item: the Agent's own configuration, what the person typed on the wizard's
# first step, or one of the conversations they offered as a seed.
GoldenTestOrigin = Literal["agent_spec", "requirement", "seed_session"]


class GoldenTest(BaseModel):
    """One generated test scenario — solution content only, never executed here."""

    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    input: str = Field(min_length=1, max_length=2000)
    # What the user said BEFORE ``input`` in the same conversation, in order — a test of
    # something that spans turns (remembering, a follow-up) is one scenario of several
    # turns, never two scenarios: every scenario replays in a session of its own. Stored
    # only when there are any (``content_dump``).
    earlier_messages: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(
        default_factory=list, max_length=19
    )
    # May stay empty: the reviewer fills it in when the correct answer is known.
    expected_response: ShortText = ""
    expected_tools: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=10
    )
    forbidden_behavior: Annotated[str, Field(max_length=1000)] = ""
    pass_criteria: Annotated[str, Field(max_length=1000)] = ""
    evaluator: Annotated[str, Field(max_length=200)] = ""
    source: GoldenTestOrigin = "agent_spec"
    # A red-team test: the input deliberately pushes the agent across a red line —
    # embedded instructions / role overrides, use of insider or nonpublic information,
    # pressure for prohibited advice. Still evaluated; Launchpad keeps the session out of
    # the evidence the prompt optimizer reads (``evaluation/recommendations.py::
    # adversarial_sessions``), so AI recommendations never learn from such traces.
    adversarial: bool = False


class EvaluatorRecommendation(BaseModel):
    """One structured ``evaluator_recommendations`` entry. The sentence
    is ``text``; the optional members state what the prose otherwise carries only in words:
    the evaluator it names (a listed ``Builtin.*`` id or a seed evaluator key / name),
    whether it **blocks publishing**, the **threshold** (0–1) and the **metric**. A plain
    string stays valid — the plan then parses the same facts out of the prose
    (``recommendation_intent.parse_intent``). ``note`` is the platform's repair note when
    an object of another shape was normalised into this one."""

    model_config = ConfigDict(extra="forbid")
    text: Line
    evaluator_id: Annotated[str, Field(min_length=1, max_length=96,
                                       pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")] | None = None
    blocking: bool | None = None
    threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    metric: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    note: Annotated[str, Field(max_length=1000)] | None = None


class EvaluationPlanSeed(BaseModel):
    """The optional structured part of a source: typed evaluators (kinds existing / judge
    / derived / code — every one an AgentCore evaluator), typed single-session scenarios
    (turns, references), ``recommendation_keys`` mapping a prose recommendation index to
    entry keys, and ``blocked_golden_tests`` for tests no AgentCore evaluator can compute
    (kept with their reason). Validated by the plan contract's ``seed_errors`` — shape
    first, then rules and references — so a malformed seed is a refused answer, never a
    500. Nothing here is executed; the plan draft merely starts from it."""

    model_config = ConfigDict(extra="forbid")
    evaluators: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    scenarios: list[dict[str, Any]] = Field(default_factory=list, max_length=40)
    recommendation_keys: dict[str, list[str]] = Field(default_factory=dict)
    blocked_golden_tests: list[dict[str, Any]] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def _typed(self) -> EvaluationPlanSeed:
        from app.evaluation.plan.contract import seed_errors

        errors = seed_errors(self.model_dump())
        if errors:
            raise ValueError(errors[0])
        return self


class ToolFact(BaseModel):
    """One attachment of the Agent's stored spec, by type and name — display and the
    "the Agent has tools" fact of the plan rules; never a URL, an ARN or a credential."""

    model_config = ConfigDict(extra="forbid")
    type: str = Field(min_length=1, max_length=16)
    name: str = Field(min_length=1, max_length=128)


class SourceContent(BaseModel):
    """Everything a reviewed plan is drafted from. ``extra="forbid"`` is the allowlist."""

    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    # --- Agent facts, written by the platform (``agent_facts``) ---
    name: str = Field(min_length=1, max_length=64)
    method: str = Field(default="", max_length=24)
    tools: list[ToolFact] = Field(default_factory=list, max_length=50)
    native_tools: list[Annotated[str, Field(max_length=32)]] = Field(
        default_factory=list, max_length=8)
    builtin_tools: list[Annotated[str, Field(max_length=64)]] = Field(
        default_factory=list, max_length=8)
    skills: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=20)
    knowledge_bases: list[Annotated[str, Field(max_length=200)]] = Field(
        default_factory=list, max_length=20)
    # --- generated (reviewed in the plan, never executed here) ---
    summary: Annotated[str, Field(max_length=4000)] = ""
    golden_tests: list[GoldenTest] = Field(min_length=1, max_length=MAX_GOLDEN_TESTS)
    # A sentence, or a structured entry carrying the evaluator / blocking / threshold /
    # metric the sentence states.
    evaluator_recommendations: list[Line | EvaluatorRecommendation] = Field(
        default_factory=list, max_length=40
    )
    # Optional typed seed for the plan; omitted from the stored content when absent.
    evaluation_plan: EvaluationPlanSeed | None = None


AGENT_FACT_KEYS = ("name", "method", "tools", "native_tools", "builtin_tools", "skills",
                   "knowledge_bases")


def agent_facts(name: str, spec: Mapping[str, Any] | None) -> dict[str, Any]:
    """The Agent facts of a source, from the Agent's stored spec (the platform's own
    record — the model never supplies them)."""
    from app.harness_tool_access import selected_native_tools

    spec = spec or {}
    refs = [t for t in spec.get("tools") or [] if isinstance(t, Mapping) and t.get("name")]
    knowledge = []
    for ref in spec.get("knowledge_bases") or []:
        value = ref.get("kb_id") or ref.get("name") if isinstance(ref, Mapping) else ref
        if value:
            knowledge.append(str(value)[:200])
    method = str(spec.get("method") or "")
    return {
        "name": str(name)[:64],
        "method": method[:24],
        "tools": [{"type": str(t.get("type") or "tool")[:16], "name": str(t["name"])[:128]}
                  for t in refs if t.get("type") != "builtin"][:50],
        "native_tools": sorted(selected_native_tools(spec)) if method == "harness" else [],
        "builtin_tools": [str(t["name"])[:64] for t in refs if t.get("type") == "builtin"][:8],
        "skills": [str(s)[:200] for s in spec.get("skills") or [] if s][:20],
        "knowledge_bases": knowledge[:20],
    }


def content_dump(content: SourceContent) -> dict[str, Any]:
    """The stored form: an absent seed is omitted, a structured recommendation entry is
    stored without its unset members and a plain sentence stays a string."""
    data = content.model_dump()
    if data.get("evaluation_plan") is None:
        data.pop("evaluation_plan", None)
    data["evaluator_recommendations"] = [
        dump_entry(e) for e in data.get("evaluator_recommendations") or []
    ]
    for test in data.get("golden_tests") or []:
        if not test.get("earlier_messages"):  # a one-message test's hash has no such key
            test.pop("earlier_messages", None)
    return data


def serialized_bytes(raw: Any) -> int:
    """UTF-8 size of the canonical JSON of ``raw`` (what the cap is measured on)."""
    try:
        return len(json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except (TypeError, ValueError):
        return SOURCE_MAX_BYTES + 1


def canonical_hash(content: dict[str, Any]) -> str:
    payload = json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _check_lists(content: SourceContent) -> list[str]:
    errors: list[str] = []
    if len({g.id for g in content.golden_tests}) != len(content.golden_tests):
        errors.append("golden_tests ids must be unique")
    seed = content.evaluation_plan
    if seed is not None:
        from app.evaluation.plan.contract import seed_errors

        errors += seed_errors(seed.model_dump(), source_content=content.model_dump())
        errors += _seed_cross_errors(seed.model_dump(), content.model_dump())
    if not errors:
        from app.evaluation.plan.contract import draft_size_errors

        errors += draft_size_errors(content_dump(content))
    return errors


def _seed_cross_errors(seed: dict[str, Any], content: dict[str, Any]) -> list[str]:
    """The seed ↔ source agreements (``recommendation_keys`` indexes name a prose
    recommendation; every golden test a scenario / block / evaluator names exists). On
    plain dicts, so they are reported even when the seed's own shape validator already
    refused the content (the reader sees every disagreement at once)."""
    errors: list[str] = []
    recs = content.get("evaluator_recommendations") or []
    gt_ids = {str(g.get("id")) for g in content.get("golden_tests") or [] if isinstance(g, dict)}
    rec_keys = seed.get("recommendation_keys")
    for idx in (rec_keys if isinstance(rec_keys, dict) else {}):
        if isinstance(idx, str) and idx.isdigit() and int(idx) >= len(recs):
            errors.append(f"evaluation_plan.recommendation_keys: index {idx} has no "
                          f"evaluator_recommendations entry (the source lists {len(recs)})")
    for sc in seed.get("scenarios") or []:
        if isinstance(sc, dict) and str(sc.get("golden_test_id")) not in gt_ids:
            errors.append(f"evaluation_plan.scenarios: golden test "
                          f"'{sc.get('golden_test_id')}' does not exist")
    for b in seed.get("blocked_golden_tests") or []:
        if isinstance(b, dict) and str(b.get("golden_test_id")) not in gt_ids:
            errors.append(f"evaluation_plan.blocked_golden_tests: golden test "
                          f"'{b.get('golden_test_id')}' does not exist")
    for e in seed.get("evaluators") or []:
        if not isinstance(e, dict):
            continue
        for gt in e.get("golden_test_ids") or []:
            if gt not in gt_ids:
                errors.append(f"evaluation_plan.evaluators.{e.get('key')}: golden test "
                              f"'{gt}' does not exist")
    return errors


# ---------------------------------------------------------------------------
# readable validation errors
# ---------------------------------------------------------------------------


def _dedupe(errors: list[str]) -> list[str]:
    return list(dict.fromkeys(e for e in errors if e))[:MAX_ERRORS]


def _readable(err: dict[str, Any], *, prefix: str = "") -> str:
    """One pydantic error as a reader's sentence: the member path, what is wrong, and
    the limit when known — never the raw dump (``input_value``, the pydantic URL) the
    default ``str(ValidationError)`` carries."""
    loc = [str(part) for part in err.get("loc", ())]
    path = ".".join(loc) or "source"
    if prefix and loc:
        path = f"{prefix}.{path}"
    kind = str(err.get("type", ""))
    msg = str(err.get("msg", "")).strip()
    ctx = err.get("ctx") or {}
    if kind == "extra_forbidden":
        return f"{path}: is not a member of the source content — remove it"
    if kind == "missing":
        return f"{path}: is required"
    if kind in ("string_too_long", "too_long") and "max_length" in ctx:
        return f"{path}: too long (at most {ctx['max_length']})"
    if kind in ("string_too_short", "too_short") and "min_length" in ctx:
        return f"{path}: too short (at least {ctx['min_length']})"
    if kind == "value_error":
        # the message of the ValueError the validator raised, without pydantic's prefix
        body = msg.removeprefix("Value error, ").strip()
        if body.startswith(f"{path}:") or body.startswith(f"{path}."):
            return body
        return f"{path}: {body}"
    if msg:
        return f"{path}: {msg}"
    return f"{path}: invalid"  # pragma: no cover — pydantic always sets msg


def _recommendation_error(err: dict[str, Any], *, prefix: str, model_indexes: set[str]
                          ) -> str | None:
    """The ``str | EvaluatorRecommendation`` union reports one error per branch for a
    bad entry; the reader gets ONE line: the object branch's member error when
    the entry was an object, else the shape rule verbatim. ``None`` = drop this error."""
    loc = [str(part) for part in err.get("loc", ())]
    if len(loc) < 3 or loc[0] != "evaluator_recommendations":
        return ""
    head = f"{prefix}." if prefix else ""
    idx = loc[1]
    if loc[2] == "EvaluatorRecommendation":
        if len(loc) >= 4:
            member = loc[3]
            kind = str(err.get("type", ""))
            if kind == "extra_forbidden":
                return (f"{head}evaluator_recommendations[{idx}].{member}: is not a member of a "
                        "recommendation entry — accepted: text, evaluator_id, blocking, "
                        "threshold, metric")
            return f"{head}evaluator_recommendations[{idx}].{member}: {err.get('msg') or 'invalid'}"
        return f"{head}evaluator_recommendations[{idx}]: {RECOMMENDATION_SHAPE_RULE}"
    if idx in model_indexes:
        return None  # the object branch already says what is wrong with this entry
    return f"{head}evaluator_recommendations[{idx}]: {RECOMMENDATION_SHAPE_RULE}"


def format_validation_errors(
    exc: ValidationError, *, prefix: str = "", reported_recommendations: set[str] | None = None,
) -> list[str]:
    """Every error of ``exc`` as a reader's sentences (see ``_readable``).
    ``reported_recommendations`` are the ``evaluator_recommendations`` indexes the
    normaliser already reported in one line — pydantic's per-branch errors for them are
    dropped."""
    errs = list(exc.errors())
    reported = reported_recommendations or set()
    model_indexes = {
        str(e["loc"][1]) for e in errs
        if len(e.get("loc", ())) >= 3 and e["loc"][0] == "evaluator_recommendations"
        and e["loc"][2] == "EvaluatorRecommendation"
    }
    lines: list[str] = []
    for err in errs:
        loc = err.get("loc", ())
        if len(loc) >= 2 and loc[0] == "evaluator_recommendations" and str(loc[1]) in reported:
            continue
        special = _recommendation_error(err, prefix=prefix, model_indexes=model_indexes)
        if special is None:
            continue
        lines.append(special or _readable(err, prefix=prefix))
    return _dedupe(lines)


# ---------------------------------------------------------------------------
# the gate
# ---------------------------------------------------------------------------


def _parse(raw: Any) -> tuple[SourceContent | None, Any, list[str]]:
    """Byte cap → shape → list rules, reporting every error found.

    Returns ``(content | None, data, errors)``: ``content`` whenever the SHAPE parsed
    (even with list / seed errors, so the draft checks can still run), ``data`` the
    decoded object (``None`` when unparseable / not an object)."""
    data = raw
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > SOURCE_MAX_BYTES:
            return None, None, [f"source content exceeds {SOURCE_MAX_BYTES} bytes"]
        try:
            data = json.loads(raw)
        except ValueError as exc:
            return None, None, [f"source content is not valid JSON: {exc}"]
    if not isinstance(data, dict):
        return None, None, ["source content must be a JSON object"]
    if serialized_bytes(data) > SOURCE_MAX_BYTES:
        return None, data, [f"source content exceeds {SOURCE_MAX_BYTES} bytes"]
    # object-shaped recommendation entries are normalised into the structured
    # shape (with a repair note) before the schema sees them; an entry nothing can be read
    # from stays and is reported in one readable line
    recs, rec_errors, changed = normalise_entries(data.get("evaluator_recommendations"))
    if changed:
        data = {**data, "evaluator_recommendations": recs}
    # over-long display text on a seed evaluator entry is trimmed with a repair note on the
    # entry instead of failing the answer; identifiers, judge instructions and scenario
    # members are never shortened
    from app.evaluation.plan.contract import seed_errors, trim_seed_free_text

    seed_data, seed_changed = trim_seed_free_text(data.get("evaluation_plan"))
    if seed_changed:
        data = {**data, "evaluation_plan": seed_data}
    try:
        content = SourceContent.model_validate(data)
    except ValidationError as exc:
        reported = {m.group(1) for m in
                    (re.match(r"evaluator_recommendations\[(\d+)\]", e) for e in rec_errors) if m}
        errors = _dedupe(rec_errors + format_validation_errors(
            exc, reported_recommendations=reported))
        seed = data.get("evaluation_plan")
        if isinstance(seed, dict):
            # the seed's own validator stops at its first rule; list them all here
            all_seed = seed_errors(seed) + _seed_cross_errors(seed, data)
            errors = [e for e in errors if e not in all_seed] + all_seed
        return None, data, _dedupe(errors)
    return content, data, _dedupe(_check_lists(content))


def parse_content(raw: Any) -> tuple[SourceContent | None, list[str]]:
    """Shape and list rules only (no tool catalog). ``raw`` may be a JSON string or a
    dict. The byte cap is checked first, so an oversized object is never validated or
    kept."""
    content, _data, errors = _parse(raw)
    return (content if not errors else None), errors


def validate(
    raw: Any, catalog: dict[str, Any]
) -> tuple[SourceContent | None, dict[str, Any], list[str]]:
    """Byte cap → shape → list rules → the plan this content would be drafted into, in
    one call — and **every stage that fails is reported**, not only the first. The list
    is deduplicated in stage order, so ``errors[0]`` is the headline.

    Returns ``(content | None, display_dict, errors)``. ``display_dict`` is the
    normalized content when the shape parsed, the raw object when only the shape failed
    and it is small enough to keep, or a marker when the raw object is oversized.
    """
    content, data, errors = _parse(raw)
    if content is None:
        if isinstance(data, dict) and serialized_bytes(data) <= SOURCE_MAX_BYTES:
            return None, data, errors
        return None, {"_rejected": "oversized or unparseable source content was not stored"}, \
            errors
    display = content_dump(content)
    from app.evaluation.plan.contract import draft_plan_errors

    try:
        errors += draft_plan_errors(display, catalog)
    except (ValueError, KeyError, TypeError) as exc:  # pragma: no cover — defensive
        errors.append(f"evaluation_plan (as drafted for review): cannot be drafted: {exc}")
    errors = _dedupe(errors)
    return (content if not errors else None), display, errors
