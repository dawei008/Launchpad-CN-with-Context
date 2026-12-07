#!/usr/bin/env python3
"""What the result files of iv.py and mcp.py must show, and the round that shows it.

    judge.py plan > plan.json        the round's plan file for `iv.py trials`
    judge.py plan --mcp              the round's arguments for mcp.py, and where each path's wait shows in the logs
    judge.py <result file> [...]     judge trials-*.json (iv.py) and mcp-*.json (mcp.py); exit 1 on any FAIL

Three cases, each a turn that arrives as AgentCore ends an idle runtime environment:

    A  chat / v1, the same conversation 901-906 s after the previous turn: a turn that is sent once fails after
       about 5 s with AgentCore's sentence. The back end sends it again; the turn is answered, 15-45 s after it was sent.
    B  the entry's MCP endpoint, both runtimes idle, 907-908 s: a call that is sent once ends with "The answer was
       interrupted" after 9 s. The entry keeps sending; the call is answered.
    C  a first call just after the old runtime environment ended (the tool path 909-912 s; the MCP endpoint with the
       MCP session kept busy, 908-912 s): `CM 424` with AgentCore's sentence unless it is waited out. It is waited out.

So every turn or call "after the wait" must be answered. One that is not is a FAIL, and it is marked `aws-text`
when what the caller read has AgentCore's words in it (that must not happen even when the wait runs out), or
`our-sentence` when it is one of the three sentences the products write themselves. Reads files only: no network,
no credentials, nothing from the deployment's variable file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# What AgentCore writes, in the forms a caller can come to read it.
AWS_WORDS = ("Received error", "CloudWatch", "RuntimeClientError", "An error occurred", "-32010", "CM 424", "from runtime")
# What the three products write themselves when the new runtime environment did not come in time.
OUR_SENTENCES = (
    "agent.runtime_starting",  # Launchpad back end (chat, /v1, the test invoke)
    "The service is starting. Ask again in a moment.",  # the entry, a first refusal
    "The answer was interrupted before it finished. Ask again.",  # the entry, after a cut
    "Context Manager was restarting and did not answer",  # the MCP service's client, after waiting
    "Context Manager was starting and did not take the call",  # the same, not sent again
)
# An answer in the window is late by the new runtime environment's start, 10-35 s. Later than this is
# worth a look (not a failure): the wait is bounded at 30 s after the first refusal plus one attempt.
SLOW_SECONDS = 60.0

# The round. One member per trial: every member has a question-service session of their own, and a
# trial must not be disturbed by another. The seconds are the ones of the three cases, plus one on each side.
PLAN: list[dict[str, Any]] = [
    # A: the agent's own runtime is the one that was idle (the same conversation).
    {"path": "chat", "user": "a", "idle": 898, "then_retry": 5},
    {"path": "chat", "user": "c", "idle": 901, "then_retry": 5},
    {"path": "chat", "user": "d", "idle": 904, "then_retry": 5},
    {"path": "chat", "user": "f", "idle": 906, "then_retry": 5},
    {"path": "v1", "user": "b", "idle": 902, "then_retry": 5},
    {"path": "v1", "user": "g", "idle": 905, "then_retry": 5},
    {"path": "v1", "user": "e", "idle": 908, "then_retry": 5},
    # C: gateway -> the dedicated MCP service -> the question service, whose session is the idle one.
    {"path": "tool", "user": "i", "idle": 909, "then_retry": 5},
    {"path": "tool", "user": "j", "idle": 910, "then_retry": 5},
    {"path": "tool", "user": "k", "idle": 911, "then_retry": 5},
    {"path": "tool", "user": "l", "idle": 912, "then_retry": 5},
]
# B (both runtimes idle) and C (the MCP session kept busy), at the entry's MCP endpoint, as member h.
MCP_ARGUMENTS = ["h", "903", "907", "908", "909", "910", "911", "k908", "k909", "k910", "k911", "k912"]

# Where each path's wait shows in the logs (logs.py events; the back end's lines are in its journal on the host).
LOG_LINES = {
    "chat": "back end journal: agentcore_runtime_not_ready sent_again=true -> agentcore_runtime_not_ready_recovered agentcore_resends=N",
    "v1": "back end journal: agentcore_runtime_not_ready sent_again=true -> agentcore_runtime_not_ready_recovered agentcore_resends=N",
    "tool": "MCP service: cm_invoke_stream_cut | cm_invoke_not_ready -> cm_invoke_stream_cut_recovered first=cut|refused; audit cm_stream_retries >= 1",
    "mcp": "entry: agentcore_answer_cut | agentcore_runtime_not_ready -> ..._recovered attempts=N; access line agentcore_resends, resend_status=200",
}


def classify(text: str) -> str:
    """What a caller that was not answered read: `aws-text`, `our-sentence` or `other`."""
    if any(word in text for word in AWS_WORDS):
        return "aws-text"
    if any(sentence in text for sentence in OUR_SENTENCES):
        return "our-sentence"
    return "other"


def _row(path: str, idle: Any, record: dict[str, Any] | None, answered: bool, text: str, stopped: str | None) -> dict[str, Any]:
    seconds = (record or {}).get("seconds")
    if stopped or record is None:
        verdict, note = "FAIL", f"not run: {stopped or 'no turn after the wait'}"
    elif answered:
        slow = isinstance(seconds, int | float) and seconds > SLOW_SECONDS
        verdict, note = "PASS", "slow" if slow else ""
    else:
        verdict, note = "FAIL", classify(text)
    return {"path": path, "idle": idle, "seconds": seconds, "verdict": verdict, "note": note, "read": text[:160] if verdict == "FAIL" else ""}


def judge_trials(document: dict[str, Any]) -> list[dict[str, Any]]:
    """iv.py: one row per trial, for its turn after the wait."""
    rows = []
    for trial in document.get("trials", []):
        spec = trial.get("spec") or {}
        after = next((t for t in trial.get("turns", []) if t.get("which") == "after the wait"), None)
        text = str((after or {}).get("text") or (after or {}).get("exception") or "")
        rows.append(_row(spec.get("path", "?"), trial.get("idle_seconds_before_the_turn", spec.get("idle")), after,
                         bool((after or {}).get("answered")), text, trial.get("stopped")))
    return rows


def judge_mcp(document: dict[str, Any]) -> list[dict[str, Any]]:
    """mcp.py: one row per MCP session, for its query after the wait."""
    rows = []
    for trial in document.get("trials", []):
        after = next((c for c in trial.get("calls", []) if c.get("which") == "after the wait"), None)
        record = after or {}
        text = " ".join(str(record.get(key) or "") for key in ("rpc_error", "text", "body", "exception"))
        answered = record.get("is_error") is False and not record.get("rpc_error")
        path = "mcp, MCP session kept busy" if trial.get("mcp_session_kept_busy") else "mcp, both idle"
        rows.append(_row(path, trial.get("idle_seconds_before_the_second_query", trial.get("wait_seconds")), after,
                         answered, text, trial.get("stopped")))
    return rows


def judge(document: dict[str, Any]) -> list[dict[str, Any]]:
    trials = document.get("trials") or []
    return judge_mcp(document) if any("calls" in trial for trial in trials) else judge_trials(document)


def main(arguments: list[str]) -> int:
    if arguments == ["plan"]:
        print(json.dumps(PLAN, indent=1))
        return 0
    if arguments == ["plan", "--mcp"]:
        print("python3 mcp.py " + " ".join(MCP_ARGUMENTS))
        for path, lines in LOG_LINES.items():
            print(f"{path:5} {lines}")
        return 0
    if not arguments:
        print(__doc__)
        return 2
    failed = 0
    for name in arguments:
        rows = judge(json.loads(Path(name).read_text(encoding="utf-8")))
        print(f"## {Path(name).name}")
        for row in rows:
            failed += row["verdict"] == "FAIL"
            print(f"{row['verdict']:4}  {row['path']:27} idle {row['idle']!s:>6}  {row['seconds']!s:>5} s  {row['note']}  {row['read']}".rstrip())
        if not rows:
            failed += 1
            print("FAIL  no trial in this file")
    if failed:
        print(f"result: FAIL ({failed} not answered)")
    else:
        print("result: PASS (every turn after the wait was answered)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
