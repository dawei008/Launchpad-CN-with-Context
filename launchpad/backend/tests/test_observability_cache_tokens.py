"""observability token counts include the prompt cache.

Strands emits each Bedrock call twice: the terminal provider span (``gen_ai.system=
aws.bedrock``) carries ``input_tokens`` / ``output_tokens`` only, and its wrapper chat span
(``gen_ai.system=strands-agents``) the same plus ``cache_read_input_tokens``,
``cache_write_input_tokens`` and ``total_tokens``. ``input_tokens`` excludes both cache counts;
``total_tokens`` = input + output + cache read + cache write. An aggregate that counts the
provider span only reads 0 cache reads / writes and misses them in every total.

The spans are hand-written (``tests/evaluation/handmade.py``, the ``CACHED`` session): one
trace whose model calls read AND write the cache, one that only reads it — each with a
provider call that has no wrapper, as an embedding call has.
"""

from __future__ import annotations

import json

import pytest

from app.core.db import SessionLocal
from app.services import observability as obs

from .conftest import ws_ctx
from .evaluation import handmade
from .test_observability import FakeLogs


def _trace(index: int, embedding_tokens: int) -> list[dict]:
    """The span records of one turn of the hand-written session, plus a provider call
    without a Strands wrapper."""
    trace_id = handmade.trace_id(index)
    spans = [x["record"] for x in handmade.CACHED["records"]
             if x["group"] != "runtime" and x["record"]["traceId"] == trace_id]
    agent = next(s for s in spans if s["name"].startswith("invoke_agent"))
    spans.append({**agent, "spanId": f"{index + 1:04x}{0xe:012x}", "parentSpanId": agent["spanId"],
                  "name": "text_completion example.embedding-v1", "kind": "CLIENT",
                  "attributes": {"session.id": handmade.CACHED_SESSION_ID,
                                 "gen_ai.operation.name": "text_completion",
                                 "gen_ai.system": "aws.bedrock",
                                 "gen_ai.request.model": "example.embedding-v1",
                                 "gen_ai.usage.input_tokens": embedding_tokens}})
    return [{**s, "durationNano": s["endTimeUnixNano"] - s["startTimeUnixNano"]} for s in spans]


TRACES = {"writes": _trace(0, 12), "reads": _trace(1, 7)}
USAGE = "gen_ai.usage."


def _usage(span):
    a = span["attributes"]
    return {k[len(USAGE):]: float(v) for k, v in a.items() if k.startswith(USAGE)}


def _calls(spans):
    """(provider spans, wrapper chat spans) — the two halves of a Strands LLM call."""
    def is_call(s):
        return s["attributes"].get("gen_ai.operation.name") in ("chat", "text_completion")
    providers = [s for s in spans if is_call(s)
                 and s["attributes"].get("gen_ai.system") != "strands-agents" and _usage(s)]
    wrappers = [s for s in spans if is_call(s)
                and s["attributes"].get("gen_ai.system") == "strands-agents" and _usage(s)]
    return providers, wrappers


def _truth(spans):
    """What the trace really used: every provider call's input / output, the cache counts from
    the wrappers — and its total = the wrappers' own total_tokens + the wrapper-less calls."""
    providers, wrappers = _calls(spans)
    wrapped = sum(_usage(w)["total_tokens"] for w in wrappers)
    wrapped_io = sum(_usage(w)["input_tokens"] + _usage(w)["output_tokens"] for w in wrappers)
    unwrapped = sum(_usage(p).get("input_tokens", 0) + _usage(p).get("output_tokens", 0)
                    for p in providers) - wrapped_io
    return {
        "input": round(sum(_usage(p).get("input_tokens", 0) for p in providers)),
        "output": round(sum(_usage(p).get("output_tokens", 0) for p in providers)),
        "cache_read": round(sum(_usage(w).get("cache_read_input_tokens", 0) for w in wrappers)),
        "cache_write": round(sum(_usage(w).get("cache_write_input_tokens", 0) for w in wrappers)),
        "total": round(wrapped + unwrapped),
    }


def test_the_fixture_is_what_production_records():
    """The premise, as production writes it: provider spans carry no cache counts, and a
    wrapper's total_tokens is input + output + cache read + cache write (writes included)."""
    writes = 0
    for spans in TRACES.values():
        providers, wrappers = _calls(spans)
        assert providers and wrappers
        assert not any("cache_read_input_tokens" in _usage(p) for p in providers)
        for w in wrappers:
            u = _usage(w)
            assert u["total_tokens"] == (u["input_tokens"] + u["output_tokens"]
                                         + u.get("cache_read_input_tokens", 0)
                                         + u.get("cache_write_input_tokens", 0))
            writes += u.get("cache_write_input_tokens", 0) > 0
    assert writes == 2


@pytest.mark.parametrize("label, expected", [
    # two model calls of (40 in, 110 out, 1500 read, 300 written) and 12 embedding tokens
    ("writes", {"input": 92, "output": 220, "cache_read": 3000, "cache_write": 600,
                "total": 3912}),
    # one model call of (3000 in, 200 out, 8000 read) and 7 embedding tokens
    ("reads", {"input": 3007, "output": 200, "cache_read": 8000, "cache_write": 0,
               "total": 11207}),
])
def test_trace_detail_counts_the_cache_from_the_wrapper_spans(label, expected):
    spans = TRACES[label]
    trace_id = spans[0]["traceId"]
    assert _truth(spans) == expected
    fake = FakeLogs({f'filter traceId = "{trace_id}"': [
        {"@message": json.dumps(span)} for span in spans]})
    db = SessionLocal()
    meta = obs.get_trace(trace_id, "24h", db, ws_ctx(), logs=fake)["meta"]
    db.close()
    assert meta["tokens"] == expected


def _stats_row(spans):
    """The row the aggregate queries' `stats` return for these spans — the per-span terms of
    `_IS_LLM_FIELDS` (provider call → llm_*, wrapper chat span → wrap_cache_*) summed."""
    providers, wrappers = _calls(spans)
    return {
        "tokens_in": sum(_usage(p).get("input_tokens", 0) for p in providers),
        "tokens_out": sum(_usage(p).get("output_tokens", 0) for p in providers),
        "cache_read": "", "cache_write": "",  # the provider spans report none (null sum)
        "wrapper_cache_read": sum(_usage(w).get("cache_read_input_tokens", 0) for w in wrappers),
        "wrapper_cache_write": sum(_usage(w).get("cache_write_input_tokens", 0)
                                   for w in wrappers),
    }


@pytest.mark.parametrize("label", ["writes", "reads"])
def test_the_aggregate_rows_take_the_cache_from_the_wrappers(label):
    spans = TRACES[label]
    row = {k: str(v) for k, v in _stats_row(spans).items()}
    truth = _truth(spans)
    trace = obs._trace_row({**row, "traceId": spans[0]["traceId"]}, None, lambda s: s)
    assert trace["tokens"] == truth
    session = obs._session_row({**row, "session_id": "s" * 64}, lambda s: s, set())
    assert session["tokens"] == truth
    # the dashboard's per-model split is the trace rows' own tokens
    (model,) = obs.dashboard_of("24h", [{**trace, "model": "m"}], [], [])["tokens_by_model"]
    assert {k: model[k] for k in truth} == truth


def test_every_token_query_sums_the_wrapper_cache_counts():
    for query in (obs.q_trace_aggregates(), obs.q_session_aggregates()):
        assert "sum(wrap_cache_read) as wrapper_cache_read" in query
        assert "sum(wrap_cache_write) as wrapper_cache_write" in query
        assert "gen_ai.usage.cache_read_input_tokens" in query
    assert "is_wrap_call" in obs.q_trace_aggregates()


def test_a_provider_that_reports_its_own_cache_is_not_counted_twice():
    """A non-Strands provider span carrying the cache counts itself (no wrapper): its sums win."""
    row = {"tokens_in": "10", "tokens_out": "5", "cache_read": "100", "cache_write": "1",
           "wrapper_cache_read": "100", "wrapper_cache_write": "1"}
    assert obs._trace_row(row, None, lambda s: s)["tokens"] == {
        "input": 10, "output": 5, "cache_read": 100, "cache_write": 1, "total": 116}


# ── a model reached without the Bedrock SDK: the wrapper chat span is the only record ──────
# (LiteLLM-only console / DeepSeek Harness engine: every chat span
# is gen_ai.system=strands-agents, so the lists would show 0 LLM calls and 0 tokens.)

def test_a_trace_with_wrapper_chat_spans_only_counts_them():
    row = {"llm_count": "0", "tokens_in": "0", "tokens_out": "0",
           "wrapper_llm_count": "2", "wrapper_in": "6430", "wrapper_out": "236",
           "wrapper_cache_read": "0", "wrapper_cache_write": "0"}
    trace = obs._trace_row({**row, "traceId": "t" * 32}, None, lambda s: s)
    assert trace["llm_count"] == 2
    assert trace["tokens"] == {"input": 6430, "output": 236, "cache_read": 0,
                               "cache_write": 0, "total": 6666}
    session = obs._session_row({**row, "llm_calls": "0", "session_id": "s" * 64},
                               lambda s: s, set())
    assert session["llm_calls"] == 2 and session["tokens"] == trace["tokens"]


def test_provider_spans_still_win_over_their_wrappers():
    """Bedrock through Strands emits both spans with identical counts — never summed twice."""
    row = {"llm_count": "2", "tokens_in": "100", "tokens_out": "10",
           "wrapper_llm_count": "2", "wrapper_in": "100", "wrapper_out": "10"}
    trace = obs._trace_row(row, None, lambda s: s)
    assert trace["llm_count"] == 2
    assert (trace["tokens"]["input"], trace["tokens"]["output"]) == (100, 10)


def test_the_list_queries_sum_the_wrapper_calls_and_tokens():
    for query in (obs.q_trace_aggregates(), obs.q_session_aggregates()):
        assert "sum(is_wrap_call) as wrapper_llm_count" in query
        assert "sum(wrap_in) as wrapper_in" in query and "sum(wrap_out) as wrapper_out" in query


def test_the_runtime_server_span_is_a_trace_entry_span():
    """A runtime trace has no parentless span in aws/spans (the AgentCore service's parent span
    is not delivered there), so the entry span is also the SERVER span; a nested agent call
    adds a second one, hence distinct trace ids for the counts."""
    assert '(not ispresent(parentSpanId) or kind = "SERVER")' in obs.q_root_spans()
    # the dashboard counts the trace list's rows: one row per trace id
    assert "by traceId" in obs.q_trace_aggregates()


def test_no_query_defines_a_stats_alias_twice():
    """Logs Insights refuses a query whose stats define one alias twice ("Ephemeral field is
    already defined") — a shared stats fragment must not ride into a query that has its own."""
    import re

    queries = {
        "trace_aggregates": obs.q_trace_aggregates(),
        "session_aggregates": obs.q_session_aggregates(),
        "tool_calls_by_trace": obs.q_tool_calls_by_trace(), "root_spans": obs.q_root_spans(),
    }
    for name, query in queries.items():
        stats = query[query.index("| stats"):] if "| stats" in query else ""
        aliases = re.findall(r"\)\s+as\s+(\w+)", stats)
        twice = sorted({a for a in aliases if aliases.count(a) > 1})
        assert not twice, (name, twice)


# ── aws/spans is account-wide: only AgentCore runtime traffic is agent traffic ─────────────

def test_the_lists_keep_only_traces_and_sessions_with_a_runtime_span():
    for query in (obs.q_trace_aggregates(), obs.q_session_aggregates()):
        assert "sum(is_runtime) as runtime_spans" in query
        assert query.index("| filter runtime_spans > 0") > query.index("| stats")
        assert '"aws_bedrock_agentcore") as is_runtime' in query


def test_the_span_level_views_filter_on_the_runtime_platform():
    runtime = 'resource.attributes.cloud.platform = "aws_bedrock_agentcore"'
    assert runtime in obs.q_tool_calls_by_trace()
    # the newest-N roots window drops other platforms' entry spans; a root of unknown
    # platform (an external A2A caller) stays, and an explicit trace-id join is not narrowed
    assert f"({runtime} or not ispresent(resource.attributes.cloud.platform))" in obs.q_root_spans()
    assert runtime not in obs.q_root_spans(["a" * 32])


def test_no_filter_compares_strcontains_to_a_number():
    """Logs Insights answers "Query cannot be compiled" to `strcontains(...) = 1` in a filter."""
    import re

    for query in (obs.q_trace_aggregates(), obs.q_session_aggregates(), obs.q_root_spans(),
                  obs.q_tool_calls_by_trace()):
        for line in query.splitlines():
            if line.lstrip().startswith(("| filter", "and ")):
                assert not re.search(r"strcontains\([^)]*\)\s*[=>]\s*\d", line), line
