"""空闲回收之后的“运行时还没准备好”：三处是同一条规则。

AgentCore 结束空闲约 15 分钟的运行环境。等新的运行环境的地方有三处，分属两个产品、三个互不依赖的包：
Launchpad 后端发一轮（``agentcore/runtime.py``）、COA 的入口（``coa_entry/agentcore.py``）、
专用 MCP 服务的问答客户端（``coa_mcp/clients/context_manager.py``）。它们不能共用代码，
所以这里按源码核对：同一个信号、同样的间隔、同一个时限、各自一句不带 AWS 原话的话；
验证脚本的判定（``idle-verify/judge.py``）也在这里对着没有这条规则时调用方读到的三种形状跑一遍。
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
LAUNCHPAD = REPO / "launchpad" / "backend" / "app" / "services" / "agentcore" / "runtime.py"
INVOKE = REPO / "launchpad" / "backend" / "app" / "services" / "invoke.py"
ENTRY = REPO / "coa" / "entry" / "src" / "coa_entry" / "agentcore.py"
ENTRY_CONFIG = REPO / "coa" / "entry" / "src" / "coa_entry" / "config.py"
MCP_CLIENT = REPO / "coa" / "packages" / "mcp-server" / "src" / "coa_mcp" / "clients" / "context_manager.py"
VERIFY = REPO / "integration" / "acceptance" / "idle-verify"


def constant(path: pathlib.Path, name: str) -> str:
    """源码里 ``name = <值>`` 一行的值（原样的文本）。"""
    found = re.findall(rf"^{re.escape(name)}(?:: [\w\[\], ]+)? = (.+)$", path.read_text(encoding="utf-8"), re.M)
    assert len(found) == 1, f"{path.name}: {name} 应当恰好定义一次，找到 {len(found)} 次"
    return found[0].strip()


def text_of(literal: str) -> str:
    return literal.removeprefix("b").strip("\"'")


def test_the_three_places_read_the_same_refusal() -> None:
    """信号只有一个：424（RuntimeClientError）并且原文里有 “(502) from runtime”。"""
    marks = {
        text_of(constant(LAUNCHPAD, "NOT_READY_MARK")),
        text_of(constant(ENTRY, "_NOT_READY_MARK")),
        text_of(constant(MCP_CLIENT, "_NOT_READY_MARK")),
    }
    assert marks == {"(502) from runtime"}
    assert constant(LAUNCHPAD, "NOT_READY_STATUS") == "424"
    assert constant(ENTRY, "_NO_RUNTIME_YET_STATUS") == "424"
    assert constant(MCP_CLIENT, "_NOT_THERE_YET_STATUSES") == "frozenset({424})"
    assert text_of(constant(LAUNCHPAD, "NOT_READY_ERROR_CODE")) == "RuntimeClientError"
    # MCP 协议的运行时把同一个错误写成 JSON-RPC 错误码（AWS 文档 “MCP protocol contract”）
    assert constant(ENTRY, "_JSONRPC_RUNTIME_CLIENT_ERROR") == "-32010"
    assert constant(ENTRY, "_JSONRPC_CONFLICT") == "-32005"


def test_the_three_places_wait_on_the_same_schedule() -> None:
    """被拒后 1 秒发第一次，之后每次隔 2 秒。"""
    first = {
        float(constant(LAUNCHPAD, "NOT_READY_FIRST_PAUSE_S")),
        float(constant(ENTRY, "_CUT_RESEND_PAUSE_SECONDS")),
        float(constant(MCP_CLIENT, "_REPLAY_PAUSE_S")),
    }
    between = {
        float(constant(LAUNCHPAD, "NOT_READY_BETWEEN_S")),
        float(constant(ENTRY, "_CUT_RESEND_BETWEEN_SECONDS")),
        float(constant(MCP_CLIENT, "_REPLAY_BETWEEN_S")),
    }
    assert first == {1.0} and between == {2.0}


def test_the_time_is_bounded_in_each_place() -> None:
    """Launchpad 和入口：第一次被拒 30 秒之后不再开始新的一次。专用服务的客户端在这次调用自己的预算之内。"""
    window = float(constant(LAUNCHPAD, "NOT_READY_WINDOW_S"))
    default = re.search(r"^    agentcore_cut_resend_seconds: float = ([\d.]+)$", ENTRY_CONFIG.read_text(encoding="utf-8"), re.M)
    assert default is not None and float(default.group(1)) == window == 30.0
    # 一次拒绝 4-5 秒回来，新的运行环境在旧的结束后 7-19 秒答得出。+1、+8、+15、+22、+29 秒各发一次，
    # 最后两次在 19 秒之后。
    starts, at = [], 0.0
    pause = 1.0
    while at + pause <= window:
        at += pause
        starts.append(at)
        at += 5.0
        pause = 2.0
    assert starts == [1.0, 8.0, 15.0, 22.0, 29.0] and sum(start > 19 for start in starts) == 2
    assert int(constant(MCP_CLIENT, "_REPLAY_MAX_ATTEMPTS")) == 12
    assert float(constant(MCP_CLIENT, "_REPLAY_MIN_REMAINING_S")) == 5.0
    # Launchpad 这一处没有开关：等待是发一轮的一部分
    settings = (REPO / "launchpad" / "backend" / "app" / "core" / "config.py").read_text(encoding="utf-8")
    assert "not_ready" not in settings.lower() and "runtime_starting" not in settings


def test_none_of_the_sentences_a_caller_reads_is_what_aws_wrote() -> None:
    sentences = {
        "launchpad": text_of(constant(LAUNCHPAD, "RUNTIME_STARTING_MESSAGE")),
        "entry": text_of(constant(ENTRY, "STARTING_MESSAGE")),
        "mcp client": text_of(constant(MCP_CLIENT, "NOT_READY_MESSAGE")),
    }
    for where, sentence in sentences.items():
        assert "start" in sentence, (where, sentence)
        for word in ("runtime", "Received", "CloudWatch", "424", "502", "RuntimeClientError", "AgentCore", "AWS"):
            assert word not in sentence, (where, word, sentence)
    # 控制台两种语言都有这一句
    for language, expected in (("en", "The agent is starting"), ("zh-CN", "Agent 正在启动")):
        catalogue = json.loads((REPO / "launchpad" / "frontend" / "src" / "locales" / language / "common.json").read_text(encoding="utf-8"))
        assert expected in catalogue["apiErrors"]["agent.runtime_starting"]


def test_only_the_turns_that_cannot_have_started_are_sent_again() -> None:
    """Launchpad 只对平台模板的 Agent 重发；COA 两层只对只读的调用重发。"""
    assert constant(INVOKE, "WAITS_FOR_ITS_RUNTIME") == 'frozenset({"zip_runtime", "harness"})'
    entry = ENTRY.read_text(encoding="utf-8")
    # 第一次被拒和切断之后用的是同一张名单
    assert entry.count("sent_again_after_a_cut(") == 3  # 定义、切断之后、第一次被拒
    assert constant(MCP_CLIENT, "_REPLAYABLE_ACTIONS") == 'frozenset({None, "translate", "kbSearch", "graphTraverse"})'


def test_every_step_of_the_wait_has_a_line_the_verification_reads() -> None:
    """重发、等到、没等到：三处各留一行；验证脚本读的就是这些名字。"""
    launchpad = LAUNCHPAD.read_text(encoding="utf-8")
    entry = ENTRY.read_text(encoding="utf-8")
    client = MCP_CLIENT.read_text(encoding="utf-8")
    for line in ("agentcore_runtime_not_ready ", "agentcore_runtime_not_ready_recovered ", "agentcore_runtime_not_ready_failed "):
        assert f'"{line}' in launchpad, line
    assert "agentcore_resends=%d" in launchpad
    for event in ('"agentcore_runtime_not_ready"', '"agentcore_runtime_not_ready_recovered"', 'stream_ended_by="runtime not ready"',
                  "agentcore_resends=resends"):
        assert event in entry, event
    for event in ('"cm_invoke_not_ready"', '"cm_invoke_stream_cut_recovered"', '"cm_invoke_stream_cut_not_recovered"', "first=met"):
        assert event in client, event
    assert 'STREAM_RETRIES_NOTE = "cm_stream_retries"' in client
    logs = (VERIFY / "logs.py").read_text(encoding="utf-8")
    readme = (VERIFY / "README.md").read_text(encoding="utf-8")
    for word in ("cm_invoke_not_ready", "agentcore_runtime_not_ready"):
        assert word in logs and word in readme, word


# ── 验证脚本的判定 ───────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def judge():
    spec = importlib.util.spec_from_file_location("idle_verify_judge", VERIFY / "judge.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


AWS_SENTENCE = "Received error (502) from runtime. Please check your CloudWatch logs for more information."


def _trial(path: str, idle: float, **after) -> dict:
    return {"spec": {"path": path, "idle": idle}, "idle_seconds_before_the_turn": idle,
            "turns": [{"which": "warm", "answered": True, "seconds": 9.9}, {"which": "after the wait", **after}]}


def test_the_results_without_the_rule_fail_and_are_marked_as_aws_text(judge) -> None:
    """没有这条规则时调用方读到的三种形状（A：对话；C：试调工具；B：入口 MCP），判定都是 FAIL，前两种标出 AWS 原话。"""
    a = _trial("chat", 904.0, answered=False, seconds=5.1,
               text=f"[error]  RuntimeClientError: An error occurred (RuntimeClientError) when calling the InvokeAgentRuntime operation: {AWS_SENTENCE}")
    c = _trial("tool", 911.0, answered=False, seconds=7.2,
               text=f'Error executing tool query: CM 424: Context Manager returned 424: {{"message":"{AWS_SENTENCE}"}}')
    rows = judge.judge({"trials": [a, c]})
    assert [(row["verdict"], row["note"]) for row in rows] == [("FAIL", "aws-text"), ("FAIL", "aws-text")]
    b = {"wait_seconds": 907, "mcp_session_kept_busy": False, "idle_seconds_before_the_second_query": 907.0,
         "calls": [{"which": "warm", "is_error": False},
                   {"which": "after the wait", "seconds": 9.3, "status": 200,
                    "rpc_error": '{"code": -32000, "message": "The answer was interrupted before it finished. Ask again."}'}]}
    (row,) = judge.judge({"trials": [b]})
    assert (row["verdict"], row["note"], row["path"]) == ("FAIL", "our-sentence", "mcp, both idle")


def test_turns_answered_after_the_idle_wait_pass_even_when_slow(judge, tmp_path, capsys) -> None:
    answered = _trial("chat", 904.0, answered=True, seconds=27.4, text="14746.50")
    slow = _trial("v1", 905.0, answered=True, seconds=71.0, text="14746.50")
    mcp = {"wait_seconds": 908, "mcp_session_kept_busy": True,
           "calls": [{"which": "after the wait", "seconds": 20.6, "is_error": False, "text": "14746.5"}]}
    assert [(r["verdict"], r["note"]) for r in judge.judge({"trials": [answered, slow]})] == [("PASS", ""), ("PASS", "slow")]
    assert [(r["verdict"], r["path"]) for r in judge.judge({"trials": [mcp]})] == [("PASS", "mcp, MCP session kept busy")]
    good = tmp_path / "trials-good.json"
    good.write_text(json.dumps({"trials": [answered]}), encoding="utf-8")
    assert judge.main([str(good)]) == 0 and "result: PASS" in capsys.readouterr().out


def test_a_turn_that_is_not_answered_fails_whatever_it_read(judge, tmp_path, capsys) -> None:
    """等不到时读到的是产品自己的一句话：仍然是 FAIL（没答上），但不是“AWS 原话”那种缺陷。"""
    ours = _trial("chat", 904.0, answered=False, seconds=39.0,
                  text="[error] agent.runtime_starting the agent is starting; ask again in a moment")
    tool = _trial("tool", 911.0, answered=False, seconds=45.0,
                  text="CM 503: Context Manager was restarting and did not answer within the call's time. This is temporary")
    stopped = {"spec": {"path": "v1", "idle": 902}, "turns": [], "stopped": "the warm turn did not answer"}
    rows = judge.judge({"trials": [ours, tool, stopped]})
    assert [(r["verdict"], r["note"]) for r in rows] == [
        ("FAIL", "our-sentence"), ("FAIL", "our-sentence"), ("FAIL", "not run: the warm turn did not answer")]
    bad = tmp_path / "trials-bad.json"
    bad.write_text(json.dumps({"trials": [ours]}), encoding="utf-8")
    empty = tmp_path / "trials-empty.json"
    empty.write_text(json.dumps({"trials": []}), encoding="utf-8")
    assert judge.main([str(bad)]) == 1 and judge.main([str(empty)]) == 1
    assert "result: FAIL" in capsys.readouterr().out


def test_the_verification_plan_gives_each_member_one_trial_and_covers_the_seconds_that_failed(judge) -> None:
    """每个成员只做一次试验（各有自己的问答服务会话）；失败过的秒数都在计划里。"""
    users = [trial["user"] for trial in judge.PLAN] + [judge.MCP_ARGUMENTS[0]]
    assert len(users) == len(set(users)) and set(users) <= set("abcdefghijkl")
    idle = {path: {t["idle"] for t in judge.PLAN if t["path"] == path} for path in ("chat", "v1", "tool")}
    assert {901, 904, 906} <= idle["chat"] and {902, 905} <= idle["v1"] and idle["tool"] == {909, 910, 911, 912}
    assert {"907", "908", "k910", "k912"} <= set(judge.MCP_ARGUMENTS)
    readme = (VERIFY / "README.md").read_text(encoding="utf-8")
    assert "python3 mcp.py " + " ".join(judge.MCP_ARGUMENTS) in readme
