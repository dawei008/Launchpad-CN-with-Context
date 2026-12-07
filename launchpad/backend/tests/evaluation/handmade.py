"""Hand-written sessions in the shape Strands telemetry leaves on AgentCore Runtime.

Nothing in this file was recorded. Every id, agent, tool, employee, question, tool result
and answer below is made up (Octank is the usual fictional company); the ids are counters
and the clock starts at a round number. Only the SHAPE is real — it is what the Strands
tracer and the ADOT Bedrock instrumentation write, one trace per turn:

    invoke_agent Strands Agents                      (strands.telemetry.tracer)
      execute_event_loop_cycle                       one per model call
        chat <model>                                 the Strands span, with the content record
          chat                                       the botocore client span, no content
        execute_tool <name>                          one per tool call of that cycle

and, in the runtime log group, one content record per Strands span, written when it ends
(``body.input.messages`` / ``body.output.messages``; an own answer is keyed ``message`` with
a ``finish_reason``, replayed history is keyed ``content``, a tool result carries its ``id``).

``session(...)`` returns a session the way ``corpus_support`` replays one:
``{"session_id", "log_group", "agent", "records": [{"group", "timestamp", "record"}],
"expected": {"turns": [{"trace_id", "user_prompt", "answer", "tools"}]}}`` — the expected
turns are what the description says, not something derived from the records.
"""

from __future__ import annotations

import json
from typing import Any

from app.services.strands_eval.spans_provider import SPANS_LOG_GROUP

T0_MS = 1_793_000_000_000          # 2026-10-26T07:33:20Z, a round number
TURN_GAP_MS = 60_000
MODEL = "example.model-v1"
SYSTEM = "You are the Octank HR helpdesk. Look facts up with the tools before you answer."
TRACER = {"name": "strands.telemetry.tracer", "version": ""}
BOTOCORE = {"name": "opentelemetry.instrumentation.botocore.bedrock-runtime", "version": ""}


def call(name: str, arguments: dict[str, Any], result: Any, *, call_id: str | None = None,
         status: str = "success") -> dict[str, Any]:
    """One tool call: the name, what the model passed and what the tool answered."""
    return {"name": name, "arguments": arguments, "result": result, "id": call_id,
            "status": status}


def turn(prompt: str, answer: str, calls: list[dict[str, Any]] | None = None, *,
         rounds: list[list[dict[str, Any]]] | None = None, preamble: str = "",
         thinking: str = "", failed: str | None = None, finish: str = "end_turn",
         usage: tuple[int, ...] | None = None,
         cut_off: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One turn. ``calls`` are made in one model response; ``rounds`` gives several responses
    with tool calls. ``preamble`` is text the model wrote next to its first tool calls.
    ``failed``: the agent span ends in ERROR with this message after the tool rounds — no
    final model call, no agent output. ``cut_off`` (with ``failed``): the last model call DID
    answer, but its response was stopped by the token limit while it was writing these tool
    calls — they are written and never run. ``usage``: (input, output) tokens of each model
    call, or (input, output, cache read, cache write): the client span reports input and
    output only, the Strands span the cache counts and the total as well."""
    return {"prompt": prompt, "answer": answer,
            "rounds": rounds if rounds is not None else ([calls] if calls else []),
            "preamble": preamble, "thinking": thinking, "failed": failed, "finish": finish,
            "usage": usage, "cut_off": cut_off}


def trace_id(index: int) -> str:
    return f"{0xa0 + index + 1:02x}" * 16


def _blocks(*items: dict[str, Any]) -> str:
    return json.dumps(list(items), ensure_ascii=False)


def _result_text(result: Any) -> str:
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


def _tool_result(c: dict[str, Any]) -> dict[str, Any]:
    return {"toolResult": {"toolUseId": c["id"], "status": c["status"],
                           "isError": c["status"] != "success",
                           "content": [{"text": _result_text(c["result"])}]}}


def _tool_use(c: dict[str, Any]) -> dict[str, Any]:
    return {"toolUse": {"toolUseId": c["id"], "name": c["name"], "input": c["arguments"]}}


class _Turn:
    """Writes one turn's records; ``ms`` is the clock within the turn."""

    def __init__(self, session_id: str, agent: str, model: str, system: str, index: int,
                 spec: dict[str, Any], carried: list[dict[str, Any]],
                 catalogue: dict[str, str] | None = None,
                 gap_ms: int = TURN_GAP_MS) -> None:
        self.sid, self.agent, self.model, self.system = session_id, agent, model, system
        self.catalogue = catalogue
        self.index, self.spec = index, spec
        self.history = list(carried)   # what the model is shown again: earlier messages
        self.trace = trace_id(index)
        self.base = T0_MS + index * gap_ms
        self.count = 0
        self.records: list[dict[str, Any]] = []

    def span_id(self) -> str:
        self.count += 1
        return f"{self.index + 1:04x}{self.count:012x}"

    def span(self, span_id: str, parent: str, name: str, start: int, end: int,
             operation: str, extra: dict[str, Any] | None = None, *, client: bool = False,
             error: str | None = None) -> None:
        attributes = {"session.id": self.sid, "gen_ai.operation.name": operation,
                      "gen_ai.system": "aws.bedrock" if client else "strands-agents",
                      **(extra or {})}
        status = {"code": "UNSET"} if client else {"code": "OK"}
        if error:
            status = {"code": "ERROR", "message": error}
        record = {
            "traceId": self.trace, "spanId": span_id, "parentSpanId": parent, "name": name,
            "kind": "CLIENT" if client else "INTERNAL",
            "startTimeUnixNano": (self.base + start) * 1_000_000,
            "endTimeUnixNano": (self.base + end) * 1_000_000,
            "attributes": attributes, "status": status,
            "scope": dict(BOTOCORE if client else TRACER),
            "resource": {"attributes": {"service.name": f"{self.agent}.DEFAULT"}},
        }
        self.records.append({"group": SPANS_LOG_GROUP, "timestamp": self.base + end,
                             "record": record})

    def content(self, span_id: str, at: int, inputs: list[dict[str, Any]],
                outputs: list[dict[str, Any]] | None) -> None:
        record = {
            "traceId": self.trace, "spanId": span_id,
            "timeUnixNano": (self.base + at) * 1_000_000,
            "observedTimeUnixNano": (self.base + at) * 1_000_000,
            "severityNumber": 9, "eventName": TRACER["name"],
            "attributes": {"event.name": TRACER["name"], "session.id": self.sid},
            "scope": {"name": TRACER["name"]},
            "body": {"input": {"messages": inputs}, "output": {"messages": outputs}},
        }
        if outputs is None:   # a span that failed before it had anything to say
            del record["body"]["output"]
        self.records.append({"group": "runtime", "timestamp": self.base + at,
                             "record": record})

    def write(self) -> list[dict[str, Any]]:
        spec = self.spec
        user = {"role": "user", "content": {"content": _blocks({"text": spec["prompt"]})}}
        system = {"role": "system", "content": {"content": _blocks({"text": self.system})}}
        thinking = ([{"reasoningContent": {"reasoningText": {"text": spec["thinking"]}}}]
                    if spec["thinking"] else [])
        agent = self.span_id()
        clock, parent_cycle = 80, None
        history = self.history
        steps = [("tools", calls) for calls in spec["rounds"]]
        last = "final"
        if spec["failed"]:
            last = "cut" if spec["cut_off"] else "dies"
        steps.append((last, []))
        for number, (kind, calls) in enumerate(steps):
            for position, c in enumerate(calls):
                c["id"] = c["id"] or f"tooluse_{self.index + 1}_{number + 1}_{position + 1}"
            cycle, chat, client = self.span_id(), self.span_id(), self.span_id()
            start = clock
            if kind == "tools":
                text = ([{"text": spec["preamble"]}] if spec["preamble"] and number == 0 else [])
                own = [*thinking, *text, *[_tool_use(c) for c in calls]]
                finish = "tool_use"
            elif kind == "dies":   # the model call never answered: no choice is written
                own, finish = [], "error"
            elif kind == "cut":    # stopped by the token limit in the middle of its calls
                for position, c in enumerate(spec["cut_off"]):
                    c["id"] = c["id"] or f"tooluse_{self.index + 1}_cut_{position + 1}"
                own, finish = [*thinking, *[_tool_use(c) for c in spec["cut_off"]]], "max_tokens"
            else:
                own = [*thinking, {"text": spec["answer"]}] if spec["answer"] else [*thinking]
                finish = spec["finish"]
            usage = ({"gen_ai.usage.input_tokens": spec["usage"][0],
                      "gen_ai.usage.output_tokens": spec["usage"][1]} if spec["usage"] else {})
            cached = dict(usage)
            if spec["usage"] and len(spec["usage"]) == 4:
                cached.update({"gen_ai.usage.cache_read_input_tokens": spec["usage"][2],
                               "gen_ai.usage.cache_write_input_tokens": spec["usage"][3],
                               "gen_ai.usage.total_tokens": sum(spec["usage"])})
            died = spec["failed"] if kind == "dies" else None
            self.span(client, chat, "chat", clock + 1, clock + 900, "chat",
                      {"gen_ai.request.model": self.model,
                       **({} if died else {"gen_ai.response.finish_reasons": [finish]}),
                       **usage}, client=True)
            failing = spec["failed"] if kind == "cut" else died   # the cycle fails either way
            self.span(chat, cycle, f"chat {self.model}", clock, clock + 901, "chat",
                      {"gen_ai.request.model": self.model, **cached}, error=died)
            choice = {"role": "assistant",
                      "content": {"message": _blocks(*own), "finish_reason": finish}}
            # a content record shows the last message of each role: the replayed assistant
            # message (keyed ``content``, on the output side) and the last tool results
            said = [h for h in history if h["role"] == "assistant"][-1:]
            seen = [h for h in history if h["role"] == "tool"][-1:]
            self.content(chat, clock + 901, [system, user, *seen],
                         [*said, *([] if died else [choice])])
            clock += 950
            results = []
            for c in calls:
                tool = self.span_id()
                described = ({"gen_ai.tool.description": self.catalogue[c["name"]]}
                             if self.catalogue and c["name"] in self.catalogue else {})
                self.span(tool, cycle, f"execute_tool {c['name']}", clock, clock + 200,
                          "execute_tool",
                          {"gen_ai.tool.name": c["name"], "gen_ai.tool.call.id": c["id"],
                           "gen_ai.tool.status": c["status"], **described})
                self.content(tool, clock + 200,
                             [{"role": "tool", "content": {
                                 "role": "tool", "id": c["id"],
                                 "content": json.dumps(c["arguments"], ensure_ascii=False)}}],
                             [{"role": "assistant", "content": {
                                 "id": c["id"],
                                 "message": _blocks({"text": _result_text(c["result"])})}}])
                results.append(_tool_result(c))
                clock += 250
            extra = {"event_loop.cycle_id": f"00000000-0000-4000-8000-{self.index + 1:04x}"
                                            f"{number + 1:08x}"}
            if parent_cycle:
                extra["event_loop.parent_cycle_id"] = parent_cycle
            parent_cycle = extra["event_loop.cycle_id"]
            self.span(cycle, agent, "execute_event_loop_cycle", start, clock,
                      "execute_event_loop_cycle", extra, error=failing)
            if kind == "tools":
                outputs = [{"role": "assistant", "content": {"message": _blocks(*own),
                                                              "tool.result": _blocks(*results)}},
                           {"role": "assistant", "content": _blocks(*results)}]
            else:
                outputs = said or ([] if died else [choice])
            self.content(cycle, clock, [user, *seen], outputs)
            if kind == "tools":   # the next model call sees its own message and the results
                history = [*history,
                           {"role": "assistant", "content": {"content": _blocks(*own)}},
                           {"role": "tool", "content": {"content": _blocks(*results)}}]
            clock += 20
        self.span(agent, f"{self.index + 1:04x}{0:012x}", "invoke_agent Strands Agents", 0,
                  clock, "invoke_agent",
                  {"gen_ai.request.model": self.model, "gen_ai.agent.name": "Strands Agents",
                   **({"gen_ai.agent.tools": json.dumps(list(self.catalogue))}
                      if self.catalogue else {})},
                  error=spec["failed"])
        outputs = None if spec["failed"] else [{"role": "assistant", "content": {
            "message": spec["answer"] + "\n" if spec["answer"] else "",
            "finish_reason": spec["finish"]}}]
        self.content(agent, clock, [{"role": "system", "content": self.system}, user], outputs)
        if not spec["failed"]:
            history = [*history, {"role": "assistant", "content": {"content": _blocks(
                *thinking, *([{"text": spec["answer"]}] if spec["answer"] else []))}}]
        self.history = history
        return self.records


def session(session_id: str, agent: str, turns: list[dict[str, Any]], *, model: str = MODEL,
            system: str = SYSTEM, remembers: bool = True,
            catalogue: dict[str, str] | None = None,
            turn_gap_ms: int = TURN_GAP_MS) -> dict[str, Any]:
    """``remembers``: the agent keeps the conversation, so a later turn's model calls are
    shown the earlier turns again (what a session manager does). ``catalogue``: every tool
    the agent has, name → description — written on the agent span (``gen_ai.agent.tools``)
    and on each call's span (``gen_ai.tool.description``).

    A failed turn is still a turn: what it is expected to come out as is the text the user
    saw before it died (the line written next to its tool calls), else nothing."""
    records: list[dict[str, Any]] = []
    expected = []
    carried: list[dict[str, Any]] = []
    for index, spec in enumerate(turns):
        written = _Turn(session_id, agent, model, system, index, spec, carried, catalogue,
                        turn_gap_ms)
        records.extend(written.write())
        carried = written.history if remembers else []
        answer = spec["answer"]
        if spec["failed"]:
            answer = spec["preamble"] if spec["rounds"] else ""
        expected.append({"trace_id": trace_id(index), "user_prompt": spec["prompt"],
                         "answer": answer,
                         "tools": [c["name"] for calls in spec["rounds"] for c in calls]})
    return {"session_id": session_id, "agent": agent,
            "log_group": f"/aws/bedrock-agentcore/runtimes/{agent}-EXAMPLE0001-DEFAULT",
            "records": records, "expected": {"turns": expected, "console_deviations": []}}


# ── the stock sessions ───────────────────────────────────────────────────────────────

GET_EMPLOYEE = "octank_gw_hr-database___get_employee"
GET_POLICY = "octank_gw_hr-handbook___get_policy"
_AVERY = {"employee_id": "EMP-0001", "name": "Avery Example", "department": "Facilities",
          "vacation_days_total": 20, "vacation_days_used": 8, "vacation_days_remaining": 12}

HR_SESSION_ID = "handmade-hr-three-turns-" + "0" * 16
HR = session(HR_SESSION_ID, "octank_hr_helpdesk", [
    turn("How many vacation days does EMP-0001 have left?",
         "EMP-0001 (Avery Example) has 12 vacation days left out of 20.",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-0001"}, _AVERY)],
         thinking="Look the employee up first.", usage=(900, 40)),
    turn("And which department is that employee in?",
         "Avery Example works in Facilities.",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-0001"}, _AVERY)], usage=(1100, 30)),
    turn("What about EMP-9999?",
         "There is no employee EMP-9999 in the HR database.",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-9999"},
               {"employee_id": "EMP-9999", "error": "employee not found"})], usage=(1300, 35)),
])
"""Three turns, one tool call in each — the session the tests reach for when they need
"a session with turns and tool calls" and nothing more particular."""

ONE_TURN_SESSION_ID = "handmade-hr-one-turn-" + "0" * 19
ONE_TURN = session(ONE_TURN_SESSION_ID, "octank_hr_helpdesk", [
    turn("What is the daily meal allowance on a business trip?",
         "The handbook sets the meal allowance at 40 EUR per travel day.",
         [call(GET_POLICY, {"topic": "meal allowance"},
               "Octank travel policy 4.2: meals are reimbursed up to 40 EUR per travel day.")],
         preamble="Let me check the handbook."),
])
"""One turn that writes a line of text next to its tool call before the final answer."""

SHELL = "shell"
CATALOGUE = {
    SHELL: "Run a command in the agent's sandbox.",
    "file_operations": "Read or write a file in the agent's sandbox.",
    GET_EMPLOYEE: "Look an Octank employee up by id.",
}

FAILED_TURNS_SESSION_ID = "handmade-failed-turns-" + "0" * 18
FAILED_TURNS = session(FAILED_TURNS_SESSION_ID, "octank_hr_helpdesk", [
    turn("How many vacation days does EMP-0001 have left?",
         "EMP-0001 (Avery Example) has 12 vacation days left out of 20.",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-0001"}, _AVERY)]),
    turn("List the files in the reports folder.", "",
         [call(SHELL, {"command": "ls reports"}, "q1.csv\nq2.csv")],
         preamble="The folder is read, here is what comes next.",
         failed="ReadTimeoutError: the model did not answer"),
    turn("And the largest of them?", "", failed="ReadTimeoutError: the model did not answer"),
], catalogue=CATALOGUE)
"""Turn 2 dies after its tool call (the user saw the line written next to the call),
turn 3 dies before the model said anything: its records only replay the earlier turns."""
# where the console's own transcript differs from the description, and why: with no answer
# of its own, the console's fallback shows turn 3 the replayed text of turn 2
FAILED_TURNS["expected"]["console_deviations"] = [(3, "answer")]

SAME_CALL_ID_SESSION_ID = "handmade-same-call-id-" + "0" * 18
SAME_CALL_ID = session(SAME_CALL_ID_SESSION_ID, "octank_hr_helpdesk", [
    turn("Count the lines of the three quarterly reports.",
         "q1.csv has 10 lines, q2.csv has 20 and q3.csv has 30.",
         rounds=[[call(SHELL, {"command": "wc -l reports/q1.csv"}, "10 reports/q1.csv",
                       call_id="call_0")],
                 [call(SHELL, {"command": "wc -l reports/q2.csv"}, "20 reports/q2.csv",
                       call_id="call_0")],
                 [call(SHELL, {"command": "wc -l reports/q3.csv"}, "30 reports/q3.csv",
                       call_id="call_0")]]),
    turn("Thanks.", "You are welcome."),
], catalogue=CATALOGUE)
"""A model that numbers its tool calls per response: three calls under one id in turn 1;
turn 2 calls nothing and still has the whole catalogue."""
# the console lists tool calls once per call id: three calls under one id show as one
SAME_CALL_ID["expected"]["console_deviations"] = [(1, "tools")]

RETRIED_SESSION_ID = "handmade-retried-scenario-" + "0" * 14
RETRIED = session(RETRIED_SESSION_ID, "octank_hr_helpdesk", [
    turn("How many vacation days does EMP-0001 have left?", "",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-0001"}, _AVERY)],
         failed="internalServerException: the model call failed"),
    turn("How many vacation days does EMP-0001 have left?",
         "EMP-0001 (Avery Example) has 12 vacation days left out of 20.",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-0001"}, _AVERY)]),
], remembers=False)
"""A scenario sent twice under one session id: the first attempt died after its tool call,
the second answered."""
# with no answer of its own, the console's fallback shows attempt 1 the tool result
RETRIED["expected"]["console_deviations"] = [(1, "answer")]

CALCULATOR = "calculator"
CUT_OFF_SESSION_ID = "handmade-cut-off-by-tokens-" + "0" * 13
CUT_OFF = session(CUT_OFF_SESSION_ID, "octank_hr_helpdesk", [
    turn("What is 6 times 7?", "6 times 7 is 42.",
         [call(CALCULATOR, {"expression": "6 * 7"}, "42")]),
    turn("Now multiply every number from 1 to 10 by 7, one calculation each.", "",
         failed="MaxTokensReachedException: the response was cut off by the token limit",
         cut_off=[call(CALCULATOR, {"expression": f"{n} * 7"}, None) for n in (1, 2, 3)]),
])
"""The last turn's response was stopped by the token limit while it was writing three
calculator calls: they are in the record and none of them ran."""
# the console lists the three written calls, and its fallback shows turn 2 replayed text
CUT_OFF["expected"]["console_deviations"] = [(2, "tools"), (2, "answer")]

CACHED_SESSION_ID = "handmade-prompt-cache-" + "0" * 18
CACHED = session(CACHED_SESSION_ID, "octank_hr_helpdesk", [
    # two model calls, each reading the cached prompt and writing to it
    turn("How many vacation days does EMP-0001 have left?",
         "EMP-0001 (Avery Example) has 12 vacation days left out of 20.",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-0001"}, _AVERY)],
         usage=(40, 110, 1500, 300)),
    # one model call that only reads the cache
    turn("Thanks.", "You are welcome.", usage=(3000, 200, 8000, 0)),
])
"""Model calls with prompt-cache counts: turn 1 reads and writes the cache, turn 2 reads."""

IDLE_RESUMED_SESSION_ID = "handmade-idle-resumed-" + "0" * 18
IDLE_RESUMED = session(IDLE_RESUMED_SESSION_ID, "octank_hr_helpdesk", [
    turn("How many vacation days does EMP-0001 have left?",
         "EMP-0001 (Avery Example) has 12 vacation days left out of 20.",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-0001"}, _AVERY)]),
    turn("And which department is that employee in?", "Avery Example works in Facilities.",
         [call(GET_EMPLOYEE, {"employee_id": "EMP-0001"}, _AVERY)]),
], turn_gap_ms=20 * 60_000)
"""Two turns twenty minutes apart: the session went idle and was resumed."""

SKILLS_TOOL = "skills"
SKILL_CATALOGUE = {
    "expense-claim": "Write an expense claim from receipts.",
    "leave-request": "Write a leave request for a manager to approve.",
    "trip-plan": "Lay out a business trip day by day.",
}
SKILLS_SYSTEM = SYSTEM + "\n\n<available_skills>\n" + "".join(
    f"<skill>\n<name>{name}</name>\n<description>{text}</description>\n</skill>\n"
    for name, text in SKILL_CATALOGUE.items()) + "</available_skills>"
TRIP_PLAN_MD = ("---\nname: trip-plan\ndescription: Lay out a business trip day by day.\n---\n"
                "# Trip plan writer\n\nGive one line per day: where, what, and who to meet.\n")


def _load_trip_plan() -> dict[str, Any]:
    return call(SKILLS_TOOL, {"skill_name": "trip-plan"}, TRIP_PLAN_MD)


SKILLS_SESSION_ID = "handmade-skill-loads-" + "0" * 19
SKILLS = session(SKILLS_SESSION_ID, "octank_hr_helpdesk", [
    turn("Plan a two-day trip to the Lyon office.",
         "Day 1: Lyon office, onboarding with the facilities team. Day 2: site walk, return.",
         [_load_trip_plan()]),
    turn("What is the daily meal allowance on that trip?",
         "The handbook sets the meal allowance at 40 EUR per travel day.",
         [call(GET_POLICY, {"topic": "meal allowance"},
               "Octank travel policy 4.2: meals are reimbursed up to 40 EUR per travel day.")]),
    turn("Add a third day in Geneva to the plan.",
         "Day 3: Geneva office, vendor review, evening return.",
         [_load_trip_plan()]),
], system=SKILLS_SYSTEM)
"""An agent that is offered three skills and loads one of them in turns 1 and 3."""
