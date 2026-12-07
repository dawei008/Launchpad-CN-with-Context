"""The local evaluation workbench (``backend/scripts/eval_workbench.py``, evaluation-engine.md
§26): its pure parts — text matching, the cache and its Logs client, the ledger / Insights
parsing, the metrics, the report — and one offline end-to-end run over hand-written session
files through the cache layer and the PRODUCTION provider."""

from __future__ import annotations

import atexit
import base64
import copy
import json
import shutil
import sys
import tempfile
import zlib
from pathlib import Path
from typing import Any

import pytest

BACKEND = Path(__file__).resolve().parents[2]
SCRIPTS = BACKEND / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import eval_workbench  # noqa: E402
from evalwb import corpus, fetch, judge, metrics, reconcile, report  # noqa: E402
from evalwb.cache import (  # noqa: E402,I001
    RUNTIME,
    SPANS,
    CachedLogs,
    RecordCache,
    SessionRecords,
    load_file,
)

from tests.evaluation import handmade  # noqa: E402

# The workbench reads session files. These are the hand-written sessions of ``handmade.py``
# written out once: one turn with a line of text next to its tool call; two turns, the
# first with three tool calls; three turns of which the last two fail.
_FILES = Path(tempfile.mkdtemp(prefix="handmade-sessions-"))
atexit.register(shutil.rmtree, _FILES, ignore_errors=True)


def _file(name: str, session: dict[str, Any]) -> str:
    path = _FILES / f"{name}.json"
    path.write_text(json.dumps(session, ensure_ascii=False), encoding="utf-8")
    return path.name


PREAMBLE = _file("one_turn", handmade.ONE_TURN)
TWO_TURN = _file("two_turn", handmade.SAME_CALL_ID)
FAILED_TURNS = _file("failed_turns", handmade.FAILED_TURNS)
FIXTURES = sorted(_FILES.glob("*.json"))


def _entry(name: str) -> SessionRecords:
    return load_file(_FILES / name)


# ── matching / normalisation ────────────────────────────────────────────────

def test_same_text_ignores_whitespace_and_block_joins():
    assert reconcile.same_text("已查到，\n给您 整理", "已查到，给您\n\n整理")
    assert not reconcile.same_text("我先查一下", "已查到，给您整理")
    assert not reconcile.same_text("", "answer")
    assert reconcile.same_text(None, "")


def test_same_text_is_a_prefix_match_only_when_the_console_truncated():
    origin = "x" * reconcile.CONSOLE_TEXT_CAP
    assert reconcile.same_text(origin + " and the rest", origin)
    assert not reconcile.same_text("abc and more", "abc")


def test_tool_oracle_prefers_the_agent_span_over_the_mcp_client_span():
    entry = _entry(PREAMBLE)
    (turn,) = reconcile.origin_turns(entry)
    assert turn.completed
    assert turn.tools == [handmade.GET_POLICY]
    # ADOT's MCP-client span under a gateway tool is also tagged execute_tool
    tool = handmade.GET_POLICY
    gateway = next(x for x in entry.records
                   if x["group"] == SPANS and reconcile.tool_name(x["record"]) == tool)
    mcp = copy.deepcopy(gateway)
    mcp["record"].update(name="mcp tools/call hr-database___get_employee",
                         scope={"name": "amazon.opentelemetry.distro.instrumentation.mcp"})
    mcp["record"]["attributes"]["gen_ai.tool.name"] = "hr-handbook___get_policy"
    mcp["record"]["spanId"] = "ffffffffffffffff"
    entry.records.append(mcp)
    (turn,) = reconcile.origin_turns(entry)
    assert turn.tools == [tool]
    assert [r.status for r in reconcile.reconcile_session(entry, "both").rows] == ["match"]


def test_a_called_a2a_peers_spans_are_not_the_sessions_tool_calls():
    # a called A2A peer: its execute_tool span carries the propagated
    # trace + session.id but the peer runtime's service.name
    entry = _entry(PREAMBLE)
    own = next(x for x in entry.records if x["group"] == SPANS
               and reconcile.tool_name(x["record"]) == handmade.GET_POLICY)
    peer = copy.deepcopy(own)
    peer["record"].update(name="execute_tool calculator", spanId="eeeeeeeeeeeeeeee")
    peer["record"]["attributes"]["gen_ai.tool.name"] = "calculator"
    peer["record"].setdefault("resource", {"attributes": {}})["attributes"][
        "service.name"] = "peer_calculator_0a1b2c.DEFAULT"
    entry.records.append(peer)
    assert reconcile.own_services(entry)  # the runtime group's own service
    (turn,) = reconcile.origin_turns(entry)
    assert "calculator" not in turn.tools
    assert "eeeeeeeeeeeeeeee" not in reconcile.tool_spans(entry)


# ── cache layer ─────────────────────────────────────────────────────────────

def test_cache_round_trip_and_safe_file_names(tmp_path):
    cache = RecordCache(tmp_path / "c")
    entry = SessionRecords("sess#1:a@b", "/g", [{"timestamp": 1, "group": RUNTIME,
                                                "record": {"x": 1}}], meta={"window": [1, 2]})
    path = cache.save(entry)
    assert path.parent.name == "sessions" and "#" not in path.name and ":" not in path.name
    loaded = cache.load("sess#1:a@b")
    assert loaded.to_json() == entry.to_json() and loaded.meta == {"window": [1, 2]}
    assert cache.load("sess_1_a_b") is None  # the sanitised twin is a different session
    assert (tmp_path / "c").stat().st_mode & 0o777 == 0o700
    cache.save_json("runs", "default-r1", {"run": {"id": "r1"}})
    assert cache.load_json("runs", "default-r1") == {"run": {"id": "r1"}}
    assert cache.load_json("runs", "nope") is None


def test_a_fixture_is_a_cache_entry():
    entry = _entry(PREAMBLE)
    assert entry.session_id == handmade.ONE_TURN_SESSION_ID and entry.log_group
    assert entry.counts[RUNTIME] > 0 and entry.counts[SPANS] > 0


def _records() -> SessionRecords:
    def rec(ts, group, trace, span, **extra):
        body = {"traceId": trace, "spanId": span,
                "attributes": {"session.id": "s-0000001"}, **extra}
        return {"timestamp": ts, "group": group, "record": body}

    return SessionRecords("s-0000001", "/aws/rt-DEFAULT", [
        rec(3, SPANS, "t1", "b", parentSpanId="a", startTimeUnixNano=3),
        rec(1, RUNTIME, "t1", "a", body={"input": {}}),
        rec(2, SPANS, "t2", "c", startTimeUnixNano=2),
    ])


def _query(logs: CachedLogs, groups: list[str], query: str) -> list[list[dict[str, str]]]:
    qid = logs.start_query(logGroupNames=groups, startTime=0, endTime=1, queryString=query)
    out = logs.get_query_results(queryId=qid["queryId"])
    assert out["status"] == "Complete"
    return out["results"]


def test_cached_logs_answers_the_providers_queries_like_cloudwatch():
    entry = _records()
    logs = CachedLogs({entry.session_id: entry})
    content = "fields @message | filter attributes.session.id = 's-0000001' | sort @timestamp"
    both = [json.loads(r[0]["value"])["spanId"] for r in _query(logs, ["/x", SPANS], content)]
    assert both == ["a", "c", "b"]  # both groups, @timestamp order
    assert [json.loads(r[0]["value"])["spanId"] for r in _query(logs, ["/x"], content)] == ["a"]
    hierarchy = _query(logs, [SPANS], "fields spanId, parentSpanId, traceId | filter "
                                      "attributes.session.id = 's-0000001'")
    assert [{f["field"]: f["value"] for f in row} for row in hierarchy] == [
        {"spanId": "c", "traceId": "t2"}, {"spanId": "b", "parentSpanId": "a", "traceId": "t1"}]
    assert _query(logs, ["/x", SPANS], content.replace("s-0000001", "other")) == []


def test_cached_logs_filter_log_events_and_trace_narrowing():
    entry = _records()
    logs = CachedLogs({entry.session_id: entry})
    events = logs.filter_log_events(logGroupName="/aws/rt-DEFAULT", filterPattern='"s-0000001"')
    assert [json.loads(e["message"])["spanId"] for e in events["events"]] == ["a"]
    assert logs.filter_log_events(logGroupName="/other", filterPattern='"s-0000001"') == {
        "events": []}
    narrowed = CachedLogs({entry.session_id: entry}, trace="t2")
    content = "fields @message | filter attributes.session.id = 's-0000001'"
    assert [json.loads(r[0]["value"])["spanId"]
            for r in _query(narrowed, ["/x", SPANS], content)] == ["c"]


# ── fetch parsing (no AWS) ──────────────────────────────────────────────────

def test_insights_rows_become_cache_records_per_session():
    rows = [
        [{"field": "@timestamp", "value": "2026-10-23 14:13:25.784"},
         {"field": "@message", "value": json.dumps({"attributes": {"session.id": "s-1"}})}],
        [{"field": "@timestamp", "value": "2026-10-23 14:13:26.000"},
         {"field": "@message", "value": "not json"}],
        [{"field": "@timestamp", "value": "2026-10-23 14:13:27.000"},
         {"field": "@message", "value": json.dumps({"no": "session"})}],
    ]
    out = fetch.rows_to_records(rows, SPANS)
    assert list(out) == ["s-1"]
    assert out["s-1"][0]["timestamp"] == 1792764805784 and out["s-1"][0]["group"] == SPANS


def test_session_query_filters_like_the_provider_and_refuses_quotes():
    assert "attributes.session.id = 'abc'" in fetch.session_query(["abc"])
    assert "in ['a', 'b']" in fetch.session_query(["b", "a"])
    with pytest.raises(ValueError):
        fetch.session_query(["x' or 1=1"])


def test_host_payload_round_trip_and_truncation():
    payload = {"run": {"id": "r1", "log_source": None}, "agent": {"resource_id": "rt_ab-XYZ"}}
    line = fetch._MARK + base64.b64encode(zlib.compress(json.dumps(payload).encode())).decode()
    assert fetch.parse_host_output(f"noise\n{line}\n") == payload
    with pytest.raises(RuntimeError, match="truncated"):
        fetch.parse_host_output(line[:-40])
    with pytest.raises(RuntimeError, match="no run payload"):
        fetch.parse_host_output("Traceback …")
    assert fetch.run_log_group(payload) == "/aws/bedrock-agentcore/runtimes/rt_ab-XYZ-DEFAULT"
    payload["run"]["log_source"] = {"log_group_names": [SPANS, "/aws/custom"]}
    assert fetch.run_log_group(payload) == "/aws/custom"


def test_fetch_window_follows_the_run_creation_time():
    start, end = fetch.fetch_window("2026-10-23 14:13:15.578886", 168)
    assert start.isoformat().startswith("2026-10-23T14:03:15")
    assert (end - start).total_seconds() <= 26 * 3600


# ── reconciliation ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("mode", sorted(reconcile.MODES))
def test_reconcile_real_preamble_session_matches_the_console(mode):
    result = reconcile.reconcile_session(_entry(PREAMBLE), mode)
    assert [r.status for r in result.rows] == ["match"]
    assert result.rows[0].origin_answer.startswith("The handbook sets the meal allowance")
    assert result.order_ok and result.error is None


def test_reconcile_flags_a_preamble_extraction(monkeypatch):
    # the library's own mapper, through the workbench: the regression it exists to catch
    from strands_evals.mappers import CloudWatchSessionMapper

    from app.services.strands_eval.spans_provider import SPANS_LOG_GROUP, LaunchpadSpansProvider

    def old_provider(entry, sessions, mode):
        return LaunchpadSpansProvider(CachedLogs(sessions), [SPANS_LOG_GROUP, entry.log_group],
                                      mapper=CloudWatchSessionMapper())

    monkeypatch.setattr(reconcile, "provider_for", old_provider)
    result = reconcile.reconcile_session(_entry(PREAMBLE), "both")
    assert [r.status for r in result.rows] == ["MISMATCH"]
    assert "Let me check the handbook." in result.rows[0].extracted_answer
    summary = reconcile.m1_summary([result])
    assert (summary["matched"], summary["denominator"]) == (0, 1)


def test_reconcile_counts_a_leaked_failed_turn(monkeypatch):
    entry = _entry(FAILED_TURNS)
    real = reconcile.extracted_turns

    def leaking(task_output):
        turns = real(task_output)
        turns[2].answer = turns[0].answer  # turn 3 scored on turn 1's text
        turns[2].tools = []
        return turns

    monkeypatch.setattr(reconcile, "extracted_turns", leaking)
    result = reconcile.reconcile_session(entry, "both")
    statuses = [r.status for r in result.rows]
    assert statuses[0] == "match" and statuses[2] == "LEAK"
    assert result.leaks == 1 and reconcile.m1_summary([result])["leaks"] == 1


def test_reconcile_a_failed_turn_without_an_agent_span_is_not_an_error(monkeypatch):
    # a mapper may drop a failed turn's agent span: nothing is judged for it, which
    # is not an extraction error
    real = reconcile.extracted_turns

    def unjudged(task_output):
        turns = real(task_output)
        turns[2].answer, turns[2].prompt, turns[2].tools = None, "", []
        return turns

    monkeypatch.setattr(reconcile, "extracted_turns", unjudged)
    row = reconcile.reconcile_session(_entry(FAILED_TURNS), "both").rows[2]
    assert (row.status, row.prompt_ok, row.completed) == ("failed_turn", None, False)


def test_reconcile_missing_turn_and_provider_error(monkeypatch):
    entry = _entry(TWO_TURN)
    real = reconcile.extracted_turns
    monkeypatch.setattr(reconcile, "extracted_turns", lambda out: real(out)[:1])
    result = reconcile.reconcile_session(entry, "both")
    assert [r.status for r in result.rows] == ["match", "MISSING"]

    empty = SessionRecords(entry.session_id, entry.log_group, [])
    failed = reconcile.reconcile_session(empty, "both")
    assert failed.error and "SessionNotFound" in failed.error and failed.rows == []


def test_corpus_tags_and_error_turns(tmp_path):
    entry = _entry(FAILED_TURNS)
    result = reconcile.reconcile_session(entry, "both")
    prompts = [r.origin_prompt for r in result.rows]
    turns = [{"prompt": prompts[0], "delta_text": "ok", "error": None},
             {"prompt": prompts[1], "error": {"message": "SdkStreamError: x",
                                             "detail": {"error_type": "ReadTimeoutError"}}},
             {"prompt": prompts[2], "error": "runtime timeout"},
             {"prompt": "never reached the logs", "error": "boom"}]
    path = tmp_path / "results.jsonl"
    path.write_text(json.dumps({
        "session_id": entry.session_id, "agent_id": "a1", "agent": "probe-x",
        "start": "2026-10-23T16:20:20.421+00:00", "end": "2026-10-23T16:21:00+00:00",
        "tags": {"turns": 4, "ending": "runtime_timeout", "smoke": True}, "turns": turns}) + "\n")
    (session,) = corpus.load(path)
    start, end = corpus.window([session])
    assert (end - start).total_seconds() == 40 * 60 + 39.579
    tags = corpus.tag_breakdown([result], [session])
    assert set(tags) == {"agent", "turns", "ending"}  # smoke is not a dimension
    assert tags["ending"]["runtime_timeout"]["sessions"] == 1
    rows = corpus.error_turns([result], [session])
    assert [(r["turn"], r["in_logs"]) for r in rows] == [(2, True), (3, True), (4, False)]
    # judged = extracted AND not excluded by the code's own failed-turn rule
    assert [r["judged"] for r in rows[:2]] == [not r["excluded_by_engine"] for r in rows[:2]]
    assert not rows[2]["judged"] and not rows[2]["excluded_by_engine"]
    assert rows[0]["error"].startswith("ReadTimeoutError")
    summary = corpus.error_summary(rows)
    assert (summary["error_turns"], summary["in_logs"]) == (3, 2)
    assert summary["judged"] == sum(r["judged"] for r in rows)


# ── metrics ─────────────────────────────────────────────────────────────────

def _rec(evaluator, session, level, score, label, trace=None, span=None, error=None):
    return {"evaluator_id": evaluator, "session_id": session, "level": level, "score": score,
            "label": label, "trace_id": trace, "span_id": span, "error_type": error}


def test_metrics_units_compare_and_coverage():
    tool_spans = {"s1": ["t1:sp1", "t1:sp2"]}
    traces = {"s1": ["t1"], "s2": ["t2"]}
    ours = [_rec("H", "s1", "TRACE", 1.0, "Yes", trace="t1"),
            _rec("H", "s2", "TRACE", None, None, trace="t9", error="Boom"),  # not a unit
            _rec("T", "s1", "TOOL_CALL", 1.0, "Yes"), _rec("T", "s1", "TOOL_CALL", 0.0, "No"),
            _rec("G", "s1", "SESSION", 0.5, "Partly")]
    ref = [_rec("H", "s1", "TRACE", 0.5, "yes ", trace="t1"),
           _rec("H", "s2", "TRACE", 1.0, "Yes", trace="t2"),
           _rec("T", "s1", "TOOL_CALL", 1.0, "Yes", trace="t1", span="sp1"),
           _rec("T", "s1", "TOOL_CALL", 1.0, "Yes", span="sp2"),  # no trace: the one sp2
           _rec("G", "s1", "SESSION", 0.5, "Partly")]
    got = metrics.compare(metrics.units(ours, tool_spans), metrics.units(ref, tool_spans),
                          agent_traces=traces, tool_spans=tool_spans, sessions=["s1", "s2"])
    h = got["H"]
    assert (h["ours"], h["reference"], h["matched"], h["coverage_vs_reference"]) == (1, 2, 1, 0.5)
    assert (h["label_agree"], h["labelled"], h["mad"], h["bias"]) == (1, 1, 0.5, 0.5)
    assert (h["m4_scored"], h["m4_turns"], h["m4"]) == (1, 2, 0.5)  # 1 of 2 agent turns
    assert h["turn_mean_gap"] == 0.5
    assert (got["T"]["matched"], got["T"]["label_agree"], got["T"]["mad"]) == (2, 1, 0.5)
    assert (got["T"]["m4_turns"], got["G"]["m4_turns"]) == (2, 2)
    assert got["G"]["coverage_vs_reference"] == 1.0 and got["G"]["mad"] == 0.0
    only = metrics.compare(metrics.units(ours, tool_spans), metrics.units(ref, tool_spans), ["G"])
    assert list(only) == ["G"]
    scoped = metrics.units([_rec("T", "s1", "TOOL_CALL", 1, "Yes", span="trace:sp2")])
    assert list(scoped) == [("T", "s1", "trace:sp2")]


def test_metrics_tool_units_are_trace_scoped_when_span_ids_repeat():
    # 2 turns (run_sql + list_stations, then run_sql x2) with a snapshot-restored microVM
    # redrawing turn 1's span ids in turn 2
    tool_spans = {"s": ["ta:aa", "ta:bb", "tb:aa", "tb:bb"]}
    ours = [_rec("T", "s", "TOOL_CALL", 1.0, "Yes", trace="ta", span="aa"),
            _rec("T", "s", "TOOL_CALL", 1.0, "Yes", trace="ta", span="bb"),
            _rec("T", "s", "TOOL_CALL", 0.0, "No", trace="tb", span="aa"),
            _rec("T", "s", "TOOL_CALL", 1.0, "Yes", trace="tb", span="bb")]
    ref = [{**r, "score": 1.0 - r["score"] if r["trace_id"] == "ta" else r["score"],
            "label": {"Yes": "No", "No": "Yes"}[r["label"]] if r["trace_id"] == "ta"
            else r["label"]} for r in ours]
    mine = metrics.units(ours, tool_spans)
    assert sorted(u[2] for u in mine) == tool_spans["s"]  # 4 units, none collapsed
    got = metrics.compare(mine, metrics.units(ref, tool_spans), tool_spans=tool_spans,
                          sessions=["s"])["T"]
    # each call pairs with ITS reference row: turn a disagrees, turn b agrees
    assert (got["matched"], got["label_agree"], got["mad"]) == (4, 2, 0.5)
    assert (got["m4_scored"], got["m4_turns"]) == (4, 4)
    # a bare repeated span id without a trace cannot be placed — it is never paired by guess
    assert list(metrics.units([_rec("T", "s", "TOOL_CALL", 1.0, "Yes", span="aa")], tool_spans)) \
        == [("T", "s", ":aa")]


def test_metrics_a_per_session_trace_row_is_the_last_turn_it_judged():
    # production judges the LAST agent turn and stamps the FIRST trace id
    rows = [_rec("H", "s1", "TRACE", 1.0, "Yes", trace="t1")]
    traces = {"s1": ["t1", "t2", "t3"]}
    units = metrics.units(rows, agent_traces=traces)
    assert list(units) == [("H", "s1", "t3")] and units[("H", "s1", "t3")]["_stamped_elsewhere"]
    per_turn = [_rec("H", "s1", "TRACE", 1.0, "Yes", trace=t) for t in ("t1", "t2", "t3")]
    assert sorted(u[2] for u in metrics.units(per_turn, agent_traces=traces)) == [
        "t1", "t2", "t3"]
    ref = [_rec("H", "s1", "TRACE", v, "Yes", trace=t) for t, v in (("t1", 0.0), ("t2", 0.5),
                                                                     ("t3", 1.0))]
    row = metrics.compare(units, metrics.units(ref), agent_traces=traces)["H"]
    assert (row["m4"], row["stamped_elsewhere"], row["turn_mean_gap"]) == (0.3333, 1, 0.5)


def test_agent_traces_and_tool_units_of_a_two_turn_session():
    entry = _entry(TWO_TURN)
    traces = reconcile.agent_traces(entry)
    assert len(traces) == 2
    spans = reconcile.tool_spans(entry)
    units = reconcile.tool_units(entry)
    assert len(units) == len(spans)
    assert all(unit.endswith(f":{span}") and unit.split(":")[0]
               for unit, span in zip(units, spans, strict=True))


# ── judge plumbing (no model call) ──────────────────────────────────────────

def test_judge_definitions_ground_truth_and_scrub():
    defs, skipped = judge.definitions(
        ["Builtin.Helpfulness", "Builtin.TrajectoryAnyOrderMatch", "cust_a", "cust_code",
         "cust_gone"],
        [{"id": "cust_a", "name": "A", "definition": "judge", "level": "TRACE",
          "instructions": "Rate {assistant_turn}", "rating_scale": [], "model_id": None,
          "base_evaluator_id": None, "lambda_arn": None, "lambda_timeout_s": None},
         {"id": "cust_code", "name": "C", "definition": "code", "level": "TRACE",
          "instructions": None, "rating_scale": [], "model_id": None,
          "base_evaluator_id": None, "lambda_arn": "arn:x", "lambda_timeout_s": 5}])
    assert [d["id"] for d in defs] == ["Builtin.Helpfulness", "Builtin.TrajectoryAnyOrderMatch",
                                       "cust_a"]
    assert defs[2]["instructions"] == "Rate {assistant_turn}"
    assert {s["id"] for s in skipped} == {"cust_code", "cust_gone"}
    payload = {"run": {"scenario_map": {"s1": {"scenario_id": "sc1"}, "s2": {}}},
               "dataset": {"items": [{"scenario_id": "sc1", "turns": [
                   {"input": "q", "expected_response": "a"}], "assertions": ["ok"]}]}}
    truth = judge.ground_truth(payload, ["s1", "s2"])
    assert list(truth) == ["s1"] and truth["s1"]["expected_response"] == "a"
    assert judge.ground_truth(None, ["s1"]) == {}
    judge._SECRETS.append("sk-secret-value")
    try:
        assert judge.scrub("key=sk-secret-value!") == "key=***!" and judge.scrub(3) == 3
    finally:
        judge._SECRETS.remove("sk-secret-value")


# ── report ──────────────────────────────────────────────────────────────────

def _report(m1_rows: list[dict[str, Any]]) -> dict[str, Any]:
    summary = {"matched": 1, "denominator": 1, "rate": 1.0, "completed": 1, "failed_turns": 0,
               "failed_wrong": 0, "leaks": 0, "extra": 0, "sessions": 1, "sessions_ok": 1}
    out = {"generated_at": "2026-10-23T00:00:00+00:00", "round": "1",
           "code": {"sha": "149e23642989abcd", "dirty": False, "backend": "/b"},
           "input": {"run": "fb8a7e230b11", "host": "default", "sessions": ["s1"],
                     "log_group": "/g", "source": "cache", "cache": "/c"},
           "m1": {"both": {"summary": summary, "sessions": [
               {"session_id": "s1" * 8, "order_ok": True, "error": None, "rows": m1_rows}]}},
           "comparisons": {"local_vs_recorded": {"Builtin.Helpfulness": {
               "level": "TRACE", "ours": 7, "reference": 7, "matched": 6,
               "coverage_vs_reference": 0.857, "labelled": 6, "label_agree": 3,
               "label_rate": 0.5, "scored": 6, "mad": 0.111, "bias": 0.05, "m4_scored": 6,
               "m4_turns": 7, "m4": 0.857, "turn_mean_gap": None, "stamped_elsewhere": 1}}}}
    out["ledger_row"] = report.ledger_row(out)
    return out


def test_report_ledger_row_has_the_ledger_columns():
    row = _report([])["ledger_row"]
    cells = [c.strip() for c in row.strip("|").split("|")]
    assert len(cells) == 12
    assert cells[:3] == ["1", "run fb8a7e230b11 (1 sessions, default)", "eval-wb @149e2364"]
    assert cells[5:9] == ["1/1 both", "n/a", "n/a", "n/a"]


def test_report_table_escapes_cells_and_write_scrubs_secrets(tmp_path):
    row = {"turn": 1, "trace_id": "6adb6b831eba", "status": "match", "prompt_ok": True,
           "tools_ok": False, "extracted_answer": "a|b\nc sk-secret-value",
           "origin_answer": "x" * 200, "extracted_tools": ["kb"], "origin_tools": []}
    data = _report([row])
    table = report.m1_table(data["m1"]["both"]["sessions"])
    assert "a\\|b c" in table and "1 / 0 DIFF" in table and "…" in table
    judge._SECRETS.append("sk-secret-value")
    try:
        md, js = report.write(data, tmp_path / "r")
    finally:
        judge._SECRETS.remove("sk-secret-value")
    assert "sk-secret-value" not in md.read_text() + js.read_text()
    assert "## M1 extraction vs origin logs — mode `both`" in md.read_text()
    assert json.loads(js.read_text())["ledger_row"] == data["ledger_row"]


# ── end to end, offline, over the hand-written session files ────────────────

def test_workbench_end_to_end_on_session_files(tmp_path, capsys):
    rc = eval_workbench.main([
        "--fixtures", *map(str, FIXTURES), "--offline", "--cache-dir", str(tmp_path / "cache"),
        "--modes", "both,runtime_only", "--report-dir", str(tmp_path / "report"),
        "--round", "t"])
    assert rc == 0
    out = json.loads((tmp_path / "report" / "report.json").read_text(encoding="utf-8"))
    assert set(out["m1"]) == {"both", "runtime_only"}
    whole = (handmade.ONE_TURN_SESSION_ID, handmade.SAME_CALL_ID_SESSION_ID)
    for block in out["m1"].values():
        by_session = {s["session_id"]: s for s in block["sessions"]}
        assert set(by_session) == {*whole, handmade.FAILED_TURNS_SESSION_ID}
        for sid in whole:  # completed turns: all match
            assert [r["status"] for r in by_session[sid]["rows"]] == ["match"] * len(
                by_session[sid]["rows"])
        failed = by_session[handmade.FAILED_TURNS_SESSION_ID]["rows"]
        assert failed[0]["status"] == "match" and failed[0]["completed"]
        assert all(not r["completed"] and r["status"] != "LEAK" for r in failed[1:])
        assert block["summary"]["completed"] == 4 and block["summary"]["leaks"] == 0
        assert block["summary"]["matched"] == 4
    assert out["code"]["backend"] == str(BACKEND)
    assert (tmp_path / "report" / "report.md").is_file()
    assert "M1 [both] 4/" in capsys.readouterr().out


class _Ssm:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> dict[str, Any]:  # noqa: N803
        self.calls.append(Name)
        return {"Parameter": {"Value": " sk-offline-judge-key \n"}}


class _CnSession:
    def __init__(self) -> None:
        self.ssm, self.clients = _Ssm(), []

    def client(self, name: str) -> Any:
        self.clients.append(name)
        assert name == "ssm", f"--offline must not open {name}"
        return self.ssm


def test_offline_judge_still_reads_the_providers_key_from_cn_ssm(tmp_path, monkeypatch):
    # --offline = no Logs / ledger fetch; the judges' key read still needs the CN session
    from app.services.model_credential import provider_row

    key_env = provider_row("modelgw")["api_key_env"]
    monkeypatch.setenv(key_env, "before")  # restored by monkeypatch after the test
    opened: list[_CnSession] = []
    monkeypatch.setattr(fetch, "cn_session", lambda: opened.append(_CnSession()) or opened[-1])
    try:
        rc = eval_workbench.main([
            "--fixtures", str(_FILES / TWO_TURN), "--offline", "--judge",
            "--evaluators", "Builtin.TrajectoryAnyOrderMatch", "--cache-dir",
            str(tmp_path / "c"), "--report-dir", str(tmp_path / "r")])
    finally:
        judge._SECRETS[:] = [x for x in judge._SECRETS if x != "sk-offline-judge-key"]
    assert rc == 0
    assert len(opened) == 1 and opened[0].clients == ["ssm"]  # lazily, SSM only
    # the literal, not the function's own answer: this script runs against the real
    # account, and a name without the suffix is another environment's parameter
    assert opened[0].ssm.calls == ["launchpad-modelgw-t1-api-key"]
    import os
    assert os.environ[key_env] == "sk-offline-judge-key"
    out = json.loads((tmp_path / "r" / "report.json").read_text(encoding="utf-8"))
    assert out["judge"]["evaluators"] == ["Builtin.TrajectoryAnyOrderMatch"]
    assert out["judge"]["records"]


def test_offline_without_judge_never_opens_a_cn_session(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch, "cn_session", lambda: pytest.fail("no CN session expected"))
    rc = eval_workbench.main(["--fixtures", str(_FILES / PREAMBLE),
                              "--offline", "--cache-dir", str(tmp_path / "c"),
                              "--report-dir", str(tmp_path / "r")])
    assert rc == 0


def test_workbench_offline_without_cache_refuses(tmp_path, capsys):
    rc = eval_workbench.main(["--sessions", "abcdef123456", "--log-group", "/g", "--offline",
                              "--cache-dir", str(tmp_path)])
    assert rc == 2 and "not cached" in capsys.readouterr().err


def test_workbench_help_says_what_each_calibration_run_does(capsys):
    with pytest.raises(SystemExit):
        eval_workbench.parse_args(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "--calibration-mini drift watch: the mini-set (base variant only)" in text
    assert "--calibration-injection judge the wrong sides as is" in text
    assert "--self-preference every calibration question answered by each" in text


def test_workbench_args_validation():
    with pytest.raises(SystemExit):
        eval_workbench.parse_args([])
    with pytest.raises(SystemExit):
        eval_workbench.parse_args(["--sessions", "a"])
    args = eval_workbench.parse_args(["--run", "r1", "--judge", "--sessions", "a,b", "c"])
    assert args.judge and args.sessions == ["a", "b", "c"] and args.modes == ["both"]


def test_cache_entries_are_not_mutated_by_a_run():
    entry = _entry(PREAMBLE)
    before = copy.deepcopy(entry.records)
    reconcile.reconcile_session(entry, "both")
    assert entry.records == before


def test_the_judge_key_is_the_registered_providers_and_an_unregistered_model_reads_nothing():
    """`judge.load_provider_key` reads SSM in the real account: only the parameter the
    model's registry row names, and nothing at all for a model the registry does not list."""

    class NoSession:
        def client(self, name):
            raise AssertionError(f"no {name} client may be opened for an unregistered model")

    with pytest.raises(RuntimeError, match="not in the model registry"):
        judge.load_provider_key(NoSession(), "global.unregistered.model")


