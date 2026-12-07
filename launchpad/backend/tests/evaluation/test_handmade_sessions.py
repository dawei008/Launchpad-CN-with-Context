"""The extraction, on hand-written sessions: what a judge is handed is what was said.

The sessions are ``tests/evaluation/handmade.py`` — made up, in the shape Strands telemetry
has on AgentCore Runtime — and the expected turns are what each description says (prompt,
final answer, the tools that ran). Every session, and every edge shape made from one by a
``corpus_support`` transform, is replayed through the production ``LaunchpadSpansProvider``
in the three delivery modes (runtime group + ``aws/spans``, runtime group only, unified
inline events) and must come out as described: one turn per trace in time order, the turn's
own final answer (never a preamble, a tool result, replayed history or another turn's
text), the tools that ran. Recorded sessions are not in the repository
(``recorded_corpus.py``).
"""

from __future__ import annotations

from typing import Any

import pytest
from strands_evals.extractors.trace_extractor import TraceExtractor
from strands_evals.mappers import CloudWatchSessionMapper
from strands_evals.types.trace import AgentInvocationSpan, EvaluationLevel, ToolExecutionSpan

from app.services import observability
from app.services.strands_eval import engine_core, extraction_check
from app.services.strands_eval.spans_provider import SPANS_LOG_GROUP, LaunchpadSpansProvider
from tests.evaluation import corpus_support as cs
from tests.evaluation import handmade
from tests.evaluation.fakes import FakeJudge

norm = extraction_check.normalise
SESSIONS = {"hr": handmade.HR, "one-turn": handmade.ONE_TURN,
            "failed-turns": handmade.FAILED_TURNS, "same-call-id": handmade.SAME_CALL_ID,
            "retried": handmade.RETRIED, "cut-off": handmade.CUT_OFF,
            "skills": handmade.SKILLS}
# name → (base session, transform, the turns the edge shape is expected to come out as)
EDGES: dict[str, tuple[str, str, list[dict[str, Any]]]] = {
    # the turn dies after its tool call: no final model call — what was said is the line
    # the model wrote next to the call, never the handbook text the tool returned
    "one-turn-ends_after_tool": ("one-turn", "ends_after_tool", [
        {**handmade.ONE_TURN["expected"]["turns"][0], "answer": "Let me check the handbook."}]),
    # the final choice carries no text block: the answer is empty, not the preamble
    "one-turn-empty_final": ("one-turn", "empty_final", [
        {**handmade.ONE_TURN["expected"]["turns"][0], "answer": ""}]),
    # a restored microVM draws turn 1's span ids again in turn 2: the turns stay apart
    "hr-collide": ("hr", "collide", handmade.HR["expected"]["turns"]),
}
CASES = [(name, mode) for name in [*SESSIONS, *EDGES] for mode in cs.MODES]
PROBE_MIN = 12   # a normalised text long enough to mean something as a "contains" probe


def _case(name: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    if name in SESSIONS:
        session = SESSIONS[name]
        return session, session["records"], session["expected"]["turns"]
    base, transform, expected = EDGES[name]
    session = SESSIONS[base]
    return session, cs.TRANSFORMS[transform](session["records"]), expected


def _extracted(data: Any) -> list[dict[str, Any]]:
    turns = []
    for trace in data["trajectory"].traces:
        agent = next((s for s in trace.spans if isinstance(s, AgentInvocationSpan)), None)
        if agent is None:
            continue
        turns.append({"trace_id": trace.trace_id, "user_prompt": agent.user_prompt,
                      "answer": agent.agent_response,
                      "tools": [s.tool_call.name for s in trace.spans
                                if isinstance(s, ToolExecutionSpan)]})
    return turns


def _tool_results(session: dict[str, Any], records: list[dict[str, Any]]) -> list[str]:
    turns = observability.eval_tool_turns_from_content_logs(
        "g", session["session_id"], None, None, logs=cs.GroupLogs(records))
    return [t["text"] for t in turns if t["role"] == "TOOL_RESULT" and t.get("text")]


@pytest.mark.parametrize(("name", "mode"), CASES)
def test_the_turns_come_out_as_described(name, mode):
    session, records, expected = _case(name)
    data = cs.provider_data(session, records, mode)
    got = _extracted(data)
    assert [t["trace_id"] for t in got] == [t["trace_id"] for t in expected]
    tool_texts = [norm(t) for t in _tool_results(session, records)]
    for index, (turn, want) in enumerate(zip(got, expected, strict=True), 1):
        where = f"{name}/{mode} turn {index}"
        assert norm(turn["user_prompt"]) == norm(want["user_prompt"]), where
        assert norm(turn["answer"]) == norm(want["answer"]), where
        assert turn["tools"] == want["tools"], where
        answer, wanted = norm(turn["answer"]), norm(want["answer"])
        for other_index, other in enumerate(expected, 1):
            probe = norm(other["answer"])
            if other_index != index and len(probe) >= PROBE_MIN and probe not in wanted:
                assert probe not in answer, f"{where}: carries turn {other_index}'s answer"
        for probe in tool_texts:
            if len(probe) >= PROBE_MIN and probe not in wanted:
                assert probe not in answer, f"{where}: carries a tool result"
    assert norm(data["output"]) == norm(expected[-1]["answer"])
    # the SESSION judges' history is the same per-turn answers, in the same order
    history = TraceExtractor(EvaluationLevel.SESSION_LEVEL).extract(data["trajectory"])
    assert [norm(h.agent_response.text) for h in history.session_history] == [
        norm(t["answer"]) for t in expected]


@pytest.mark.parametrize("name", sorted(SESSIONS))
def test_the_description_is_what_the_console_transcript_shows(name):
    # the independent derivation from the runtime content records — the records the console
    # reads — arrives at the described turns; where the console's own transcript shows
    # something else, the session says which turn and field, and nothing else differs
    session = SESSIONS[name]
    turns, deviations = cs.expected_turns(session["records"], session["session_id"])
    assert turns == session["expected"]["turns"]
    assert [(d["turn"], d["field"]) for d in deviations] == (
        session["expected"]["console_deviations"])
    for turn in turns:   # the described calls are the executions the spans record
        assert turn["tools"] == cs.executed_tools(session["records"], turn["trace_id"])


@pytest.mark.parametrize("name", sorted(SESSIONS))
def test_a_session_reconciles_ok_against_its_own_transcript(name):
    session = SESSIONS[name]
    data = cs.provider_data(session, session["records"], "both")
    ref = extraction_check.reference(extraction_check.SOURCE_CHAT_LEDGER,
                                     [t["answer"] for t in session["expected"]["turns"]])
    result = extraction_check.session_check(data, ref)
    assert result["status"] == "ok", result
    assert result["turns_checked"] == len(session["expected"]["turns"])


class _LibraryMapper(CloudWatchSessionMapper):
    """The library's mapper unchanged: the extraction without the product's own rules."""


def test_the_preamble_session_catches_the_library_mappers_extraction():
    # the session has teeth: the unmodified mapper scores the line written next to the tool
    # call instead of the final answer, and the reconciliation flags it
    session = handmade.ONE_TURN
    provider = LaunchpadSpansProvider(cs.GroupLogs(session["records"]),
                                      [session["log_group"], SPANS_LOG_GROUP],
                                      mapper=_LibraryMapper())
    data = provider.get_evaluation_data(session["session_id"])
    ref = extraction_check.reference(extraction_check.SOURCE_REPLAY,
                                     [t["answer"] for t in session["expected"]["turns"]])
    assert extraction_check.session_check(data, ref)["status"] == "mismatch"


@pytest.mark.parametrize(("name", "mode"), [(n, m) for n in sorted(SESSIONS) for m in cs.MODES
                                           if n != "cut-off"])   # its one result is "42"
def test_tool_results_never_reappear_as_assistant_text(name, mode):
    # ADOT files an execute_tool record's result ({"message", "id"}) under body.output as an
    # assistant message; re-emitted as ASSISTANT text, a judge would read a tool's output as
    # words the agent wrote. A tool result keeps its tool role.
    from strands_evals.types.trace import (
        AssistantMessage,
        InferenceSpan,
        TextContent,
        ToolResultContent,
        UserMessage,
    )

    session = SESSIONS[name]
    data = cs.provider_data(session, session["records"], mode)
    tool_texts = {norm(t) for t in _tool_results(session, session["records"])}
    tool_texts = {t for t in tool_texts if len(t) >= PROBE_MIN}
    assert tool_texts
    answers = {norm(t["answer"]) for t in session["expected"]["turns"]}
    assistant_texts, results = [], []
    for trace in data["trajectory"].traces:
        for span in trace.spans:
            if not isinstance(span, InferenceSpan):
                continue
            for message in span.messages:
                for part in message.content:
                    if isinstance(message, AssistantMessage) and isinstance(part, TextContent):
                        assistant_texts.append(norm(part.text))
                    if isinstance(message, UserMessage) and isinstance(part, ToolResultContent):
                        results.append(norm(part.content))
    leaked = [t for t in assistant_texts if t in tool_texts and t not in answers]
    assert leaked == [], f"{name}/{mode}: tool results as assistant text"
    assert set(results) & tool_texts   # the results are still there, under the tool role


@pytest.mark.parametrize("evaluator", ["Builtin.ToolSelectionAccuracy",
                                       "Builtin.ToolParameterAccuracy"])
def test_a_result_unit_is_trace_and_span_never_the_bare_span_id(evaluator):
    # a snapshot-restored microVM draws the same span-id sequence in every turn: rows carry
    # the bare id, so only (trace_id, span_id) names one call
    session = handmade.HR
    records = cs.collide(session["records"])
    provider = LaunchpadSpansProvider(cs.GroupLogs(records),
                                      [session["log_group"], SPANS_LOG_GROUP])
    evaluators = engine_core.EvaluatorSet([{"id": evaluator}], lambda *_a, **_k: FakeJudge())
    rows = engine_core.evaluate_session(provider, session["session_id"], evaluators, None,
                                        job_id="j", sleep=lambda _s: None)
    units = [(r["trace_id"], r["span_id"]) for r in rows]
    assert len(rows) == 3 and all(trace and span for trace, span in units)
    assert len({span for _t, span in units}) < len(units)   # bare ids collide
    assert len(set(units)) == len(units)                    # the pair never does


def _turns(data: Any) -> list[tuple[str, str]]:
    return [(s.user_prompt, s.agent_response) for t in data["trajectory"].traces
            for s in t.spans if isinstance(s, AgentInvocationSpan)]


def _tools(data: Any) -> list[list[Any]]:
    return [[s for s in t.spans if isinstance(s, ToolExecutionSpan)]
            for t in data["trajectory"].traces]


@pytest.mark.parametrize("mode", ["both", "runtime_only"])
def test_failed_turns_never_inherit_an_earlier_turns_text(mode):
    # turn 2 died after its tool call: it is scored on the text the user saw. Turn 3 died
    # with no choice at all — its records only replay the earlier turns — and scores ""
    session = handmade.FAILED_TURNS
    data = cs.provider_data(session, session["records"], mode)
    answers = [a for _p, a in _turns(data)]
    assert answers[0].startswith("EMP-0001 (Avery Example) has 12 vacation days")
    assert answers[1].strip() == "The folder is read, here is what comes next."
    assert answers[2] == ""
    assert data["output"] == ""


@pytest.mark.parametrize("mode", ["both", "runtime_only"])
def test_tool_calls_come_from_the_turns_own_execute_tool_records(mode):
    # turn 3 called nothing — its only records replay the earlier calls as history; a
    # turn's tool calls are its own execute_tool records
    session = handmade.FAILED_TURNS
    data = cs.provider_data(session, session["records"], mode)
    calls = _tools(data)
    assert [[s.tool_call.name for s in turn] for turn in calls] == [
        [handmade.GET_EMPLOYEE], [handmade.SHELL], []]
    assert all(s.tool_result.content and s.tool_call.tool_call_id for turn in calls for s in turn)
    agents = [s for t in data["trajectory"].traces for s in t.spans
              if isinstance(s, AgentInvocationSpan)]
    # available_tools is the agent's whole catalogue where the span records say so, not the
    # calls — a turn that called nothing still lists every tool; without span records
    # (runtime logs only) it is the tools the turn called
    if mode == "both":
        assert all([c.name for c in a.available_tools] == list(handmade.CATALOGUE)
                   for a in agents)
    else:
        assert [sorted(c.name for c in a.available_tools) for a in agents] == [
            [handmade.GET_EMPLOYEE], [handmade.SHELL], []]


@pytest.mark.parametrize("mode", ["both", "runtime_only"])
def test_repeated_tool_call_ids_keep_every_call_and_its_own_result(mode):
    # a model that numbers its calls `call_0` in every response: three calls under one id
    # are three calls, each with its own arguments and its own result
    session = handmade.SAME_CALL_ID
    data = cs.provider_data(session, session["records"], mode)
    first = _tools(data)[0]
    assert [s.tool_call.name for s in first] == [handmade.SHELL] * 3
    assert {s.tool_call.tool_call_id for s in first} == {"call_0"}
    assert [s.tool_result.content for s in first] == [
        "10 reports/q1.csv", "20 reports/q2.csv", "30 reports/q3.csv"]
    assert [s.tool_call.arguments["command"] for s in first] == [
        "wc -l reports/q1.csv", "wc -l reports/q2.csv", "wc -l reports/q3.csv"]


def test_available_tools_are_the_agents_whole_catalogue_with_descriptions():
    # the tool judges are handed every tool the agent had, with descriptions
    # (gen_ai.agent.tools on invoke_agent, gen_ai.tool.description on execute_tool) — not
    # only the tools a turn called
    session = handmade.SAME_CALL_ID
    data = cs.provider_data(session, session["records"], "both")
    agents = [s for t in data["trajectory"].traces for s in t.spans
              if isinstance(s, AgentInvocationSpan)]
    assert len(agents) == 2
    for agent in agents:   # turn 2 called nothing and still sees all three
        assert [c.name for c in agent.available_tools] == list(handmade.CATALOGUE)
    described = {c.name: c.description for c in agents[0].available_tools}
    assert described[handmade.SHELL] == handmade.CATALOGUE[handmade.SHELL]   # it was called


# ── skills: what the agent was offered, what it loaded ───────────────────────────────

def test_a_loaded_skills_body_is_never_assistant_text():
    from strands_evals.types.trace import AssistantMessage, InferenceSpan, TextContent

    session = handmade.SKILLS
    for mode in cs.MODES:
        data = cs.provider_data(session, session["records"], mode)
        texts = [part.text for trace in data["trajectory"].traces for span in trace.spans
                 if isinstance(span, InferenceSpan) for message in span.messages
                 if isinstance(message, AssistantMessage) for part in message.content
                 if isinstance(part, TextContent)]
        assert not any("# Trip plan writer" in t for t in texts), mode


@pytest.mark.parametrize("mode", cs.MODES)
def test_the_offered_skills_catalogue_reaches_the_session(mode):
    # AgentSkills injects <available_skills> as a system-message text block; a Session of
    # user / assistant messages only would leave parse_available_skills with [] and the
    # skill judges without the alternatives — the system prompt rides on each turn
    from strands_evals.extractors.skills import parse_available_skills

    session = handmade.SKILLS
    data = cs.provider_data(session, session["records"], mode)
    offered = {s.name for s in parse_available_skills(data["trajectory"])}
    assert offered == set(handmade.SKILL_CATALOGUE), offered
    agents = [s for t in data["trajectory"].traces for s in t.spans
              if isinstance(s, AgentInvocationSpan)]
    assert all(a.system_prompt and "<available_skills>" in a.system_prompt for a in agents)


def test_skill_judges_get_the_catalogue():
    import json

    session = handmade.SKILLS
    provider = LaunchpadSpansProvider(cs.GroupLogs(session["records"]),
                                      [session["log_group"], SPANS_LOG_GROUP])
    data = provider.get_evaluation_data(session["session_id"])
    case = engine_core.evaluation_data(session["session_id"], data, None)
    units = engine_core.tool_cases(case, engine_core.turn_cases(case))
    assert units and all({s["name"] for s in c.metadata["available_skills"]}
                         == set(handmade.SKILL_CATALOGUE) for _u, c in units)
    judge = FakeJudge()
    evaluators = engine_core.EvaluatorSet([{"id": "Builtin.SkillSelectionAccuracy"}],
                                          lambda *_a, **_k: judge)
    engine_core.evaluate_session(provider, session["session_id"], evaluators, None,
                                 job_id="j", sleep=lambda _s: None)
    prompt = json.dumps([c["messages"] for c in judge.calls], ensure_ascii=False)
    assert all(name in prompt for name in handmade.SKILL_CATALOGUE), "no catalogue"


@pytest.mark.parametrize("mode", cs.MODES)
@pytest.mark.parametrize("evaluator", ["Builtin.SkillSelectionAccuracy",
                                       "Builtin.SkillInstructionFollowing"])
def test_each_skill_load_is_its_own_result_stamped_with_its_call(mode, evaluator):
    # the same skill loaded in turn 1 and again in turn 3: two rows, each on its own trace
    # and span, and each row's task is the turn that triggered the load
    import json

    session = handmade.SKILLS
    groups = {"runtime_only": [session["log_group"]]}.get(
        mode, [session["log_group"], SPANS_LOG_GROUP])
    records = cs.to_unified(session["records"]) if mode == "unified" else session["records"]
    provider = LaunchpadSpansProvider(cs.GroupLogs(records), groups)
    data = provider.get_evaluation_data(session["session_id"])
    traces = data["trajectory"].traces
    loads = [(k, s) for k, t in enumerate(traces) for s in t.spans
             if isinstance(s, ToolExecutionSpan) and s.tool_call.name == handmade.SKILLS_TOOL]
    assert [k for k, _s in loads] == [0, 2]
    judge = FakeJudge()
    evaluators = engine_core.EvaluatorSet([{"id": evaluator}], lambda *_a, **_k: judge)
    rows = engine_core.evaluate_session(provider, session["session_id"], evaluators, None,
                                        job_id="j", sleep=lambda _s: None)
    assert [r["trace_id"] for r in rows] == [traces[k].trace_id for k, _s in loads]
    assert [r["span_id"] for r in rows] == [s.span_info.span_id.rsplit(":", 1)[-1]
                                            for _k, s in loads]
    assert all(r["tool_name"] == handmade.SKILLS_TOOL for r in rows)
    assert len({r["id"] for r in rows}) == 2
    prompts = [json.dumps(c["messages"], ensure_ascii=False) for c in judge.calls]
    expected = session["expected"]["turns"]
    if evaluator == "Builtin.SkillSelectionAccuracy":   # ## Task = the triggering turn
        assert len(prompts) == 2
        assert expected[0]["user_prompt"][:24] in prompts[0]
        assert expected[2]["user_prompt"][:24] in prompts[1]
        assert expected[2]["user_prompt"][:24] not in prompts[0]


def test_inline_events_that_are_not_messages_change_nothing():
    # unified telemetry: a span may carry events that are no message of the conversation (an
    # exception event, a custom one), and a span may carry nothing else — neither becomes a
    # message, and the turns come out the same
    session = handmade.ONE_TURN
    unified = cs.to_unified(session["records"])
    plain = _extracted(cs.provider_data(session, session["records"], "unified"))
    noisy = []
    for x in unified:
        record = dict(x["record"])
        if record.get("events"):
            record["events"] = [*record["events"],
                                {"name": "exception", "timeUnixNano": record["endTimeUnixNano"],
                                 "attributes": {"exception.type": "ExampleError"}}]
        elif record["name"] == "chat":   # the client span: an event, and no message at all
            record["events"] = [{"name": "example.heartbeat",
                                 "timeUnixNano": record["endTimeUnixNano"], "attributes": {}}]
        noisy.append({**x, "record": record})
    provider = LaunchpadSpansProvider(cs.GroupLogs(noisy), [session["log_group"], SPANS_LOG_GROUP])
    assert _extracted(provider.get_evaluation_data(session["session_id"])) == plain
    assert plain == session["expected"]["turns"]


def test_text_that_only_looks_like_a_part_list_is_kept_as_text():
    assert observability._part_list_text("[draft] not a JSON list") == "[draft] not a JSON list"
