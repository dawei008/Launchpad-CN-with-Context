# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The query trace store: the record, its redaction and size limit, the writer and the two reads.

Interface: ``docs/cn/interfaces/query-trace-history.md``.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock

import boto3
import pytest
from botocore.exceptions import ClientError, ConnectTimeoutError, ReadTimeoutError
from coa_serve import query_trace_store as qts
from coa_serve.query_trace_store import (
    CLOSING_STEP,
    MAX_ITEM_BYTES,
    REDACTED,
    ListQuery,
    Position,
    QueryTraceInput,
    QueryTraceStore,
    build_record,
    item_size,
    scrub_text,
)
from moto import mock_aws

pytestmark = pytest.mark.unit

NS = "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c"
OTHER_NS = "11111111-2222-4333-8444-555555555555"
START = datetime(2026, 11, 30, 9, 2, 11, 418000, tzinfo=UTC)


def _steps(n: int = 3, *, detail=None, status: str = "success") -> list[dict]:
    return [
        {
            "step": "t2.sql.generate",
            "status": status,
            "durationMs": 10 * (i + 1),
            "atMs": 100 * (i + 1),
            **({"detail": detail} if detail is not None else {}),
        }
        for i in range(n)
    ]


def _input(**overrides) -> QueryTraceInput:
    base = {
        "request_id": "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11",
        "namespace_id": NS,
        "started_at": START,
        "entry": "mcp",
        "subject": "user-1",
        "subject_label": "analyst@example.com",
        "question": "Return rate by region last month?",
        "status": "ok",
        "total_ms": 3412,
        "steps": _steps(),
        "answered_by": "tier2-sql",
        "answer": "East 4.2%, North 3.9%.",
        "sql": "SELECT region, rate FROM returns",
    }
    base.update(overrides)
    return QueryTraceInput(**base)


def _stored_steps(item: dict) -> list[dict]:
    return json.loads(item["steps"])


# ── The record ──────────────────────────────────────────────────────────────


class TestBuildRecord:
    def test_keys_and_fields_of_an_answered_query(self):
        item = build_record(_input(), retention_days=30)

        assert item["pk"] == f"NS#{NS}#D#20261130"
        assert item["sk"] == "2026-11-30T09:02:11.418Z#0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11"
        assert item["ts"] == "2026-11-30T09:02:11.418Z"
        assert item["ttl"] == int(START.timestamp()) + 30 * 86400
        assert item["schemaVersion"] == 1
        assert (item["entry"], item["mode"], item["answeredBy"], item["status"]) == (
            "mcp",
            "standard",
            "tier2-sql",
            "ok",
        )
        assert item["principal"] == "user-1"
        assert item["principalLabel"] == "analyst@example.com"
        assert item["question"] == "Return rate by region last month?"
        assert item["questionLower"] == "return rate by region last month?"
        assert item["answerPreview"] == "East 4.2%, North 3.9%."
        assert item["sql"] == "SELECT region, rate FROM returns"
        assert item["totalMs"] == 3412
        assert item["stepCount"] == 3
        assert item["truncated"] is False
        assert (item["askerViewSource"], item["askerViewOntology"]) == (True, True)
        for absent in ("errorType", "partial", "sessionId", "sparql", "originalStepCount"):
            assert absent not in item
        assert [s["atMs"] for s in _stored_steps(item)] == [100, 200, 300]
        # Only strings, whole numbers and booleans: nothing the DynamoDB serializer refuses (a float).
        assert all(isinstance(v, (str, int, bool)) for v in item.values())

    def test_the_day_partition_is_the_utc_day_of_the_start(self):
        late = datetime(2026, 12, 1, 7, 30, tzinfo=timezone_east8())
        item = build_record(_input(started_at=late))
        assert item["pk"].endswith("#D#20261130")
        assert item["ts"] == "2026-11-30T23:30:00.000Z"

    @pytest.mark.parametrize("days", [1, 30, 90])
    def test_ttl_follows_the_retention(self, days):
        assert build_record(_input(), days)["ttl"] == int(START.timestamp()) + days * 86400

    def test_answer_preview_is_the_first_1000_characters(self):
        item = build_record(_input(answer="答" * 1500))
        assert item["answerPreview"] == "答" * 1000

    @pytest.mark.parametrize(
        ("status", "error_type"),
        [
            ("timeout", "TimeoutError"),
            ("denied", "AccessDeniedError"),
            ("no_result", "NoResultError"),
            ("error", "InternalError"),
            ("cancelled", "ClientDisconnected"),
        ],
    )
    def test_a_query_without_an_answer_gets_a_closing_step_and_no_answer_fields(self, status, error_type):
        item = build_record(_input(status=status, error_type=error_type, total_ms=120004))

        steps = _stored_steps(item)
        assert steps[-1] == {"step": CLOSING_STEP, "status": status, "durationMs": 0, "atMs": 120004}
        assert item["stepCount"] == 4  # the three recorded steps and the marker
        assert item["errorType"] == error_type
        assert item["answeredBy"] == "none"
        for absent in ("answerPreview", "sql", "sparql"):
            assert absent not in item

    def test_an_answered_query_has_no_closing_step(self):
        assert CLOSING_STEP not in [s["step"] for s in _stored_steps(build_record(_input()))]

    def test_a_denied_query_stores_names_statuses_and_timing_but_no_detail(self):
        steps = [
            {"step": "t1.metric_match", "status": "miss", "durationMs": 5, "atMs": 6, "detail": {"query_length": 9}},
            {
                "step": "t2.sql.firewall",
                "status": "denied",
                "durationMs": 2,
                "atMs": 40,
                "toolUsed": "sql-firewall",
                "detail": {"reason": "table 'salaries' is not in the allow-list"},
            },
        ]
        item = build_record(_input(status="denied", error_type="AccessDeniedError", steps=steps))

        stored = _stored_steps(item)
        assert [s["step"] for s in stored] == ["t1.metric_match", "t2.sql.firewall", CLOSING_STEP]
        assert all("detail" not in s for s in stored)
        assert stored[1] == {
            "step": "t2.sql.firewall",
            "status": "denied",
            "durationMs": 2,
            "atMs": 40,
            "toolUsed": "sql-firewall",
        }
        assert "salaries" not in json.dumps(item, ensure_ascii=False)

    def test_the_working_answer_step_keeps_no_detail(self):
        steps = [
            {
                "step": "agentic_working_answer",
                "status": "success",
                "durationMs": 9,
                "atMs": 9,
                "detail": "The rate was 5%.",
            },
            {"step": "llm_synthesize", "status": "success", "durationMs": 9, "atMs": 20},
        ]
        stored = _stored_steps(build_record(_input(steps=steps)))
        assert stored[0] == {"step": "agentic_working_answer", "status": "success", "durationMs": 9, "atMs": 9}

    def test_a_step_nobody_classified_keeps_no_detail(self):
        steps = [
            {"step": "brand_new_step", "status": "success", "durationMs": 1, "atMs": 1, "detail": {"rows": [1, 2]}}
        ]
        stored = _stored_steps(build_record(_input(steps=steps)))
        assert stored == [{"step": "brand_new_step", "status": "success", "durationMs": 1, "atMs": 1}]

    def test_tool_steps_are_classified_by_family(self):
        for name in ("read_document", "nl_to_sql", "strategy:chunk_based_semantic"):
            assert qts.detail_class(name) is qts.DetailClass.TOOL_SUMMARY
        assert qts.detail_class("strategyX") is None

    def test_step_fields_are_kept_as_recorded(self):
        steps = [
            {
                "step": "t3.retrieve",
                "status": "success",
                "durationMs": 40,
                "atMs": 400,
                "parallelGroup": "t3.retrieve",
                "wallMs": 38,
                "toolUsed": "opensearch",
                "graphSeedMode": "keyword",
                "detail": {"sources": ["vector_search", "graph_traverse"], "confidence": 0.86},
            }
        ]
        assert _stored_steps(build_record(_input(steps=steps))) == steps

    def test_an_error_type_outside_the_list_is_stored_as_internal_error(self):
        # The field holds a type name; a message must not get in through it.
        item = build_record(
            _input(status="error", error_type="An error occurred (AccessDenied) for arn:aws:iam::1:role/x")
        )
        assert item["errorType"] == "InternalError"

    @pytest.mark.parametrize("field", ["status", "entry", "mode", "answered_by"])
    def test_a_value_outside_an_enumeration_falls_back(self, field):
        item = build_record(_input(**{field: "something else"}))
        fallback = {"status": "error", "entry": "api", "mode": "standard", "answered_by": "none"}[field]
        key = {"answered_by": "answeredBy"}.get(field, field)
        assert item[key] == fallback

    @pytest.mark.parametrize("bad", ["", "a b", "x" * 129, "id#1", None, {"a": 1}, 7])
    def test_an_id_that_cannot_be_a_key_is_refused(self, bad):
        with pytest.raises(ValueError):
            build_record(_input(request_id=bad))
        with pytest.raises(ValueError):
            build_record(_input(namespace_id=bad))

    @pytest.mark.parametrize("bad", ["", "a b", "x" * 129, {"a": 1}, 7])
    def test_a_session_id_that_is_not_an_id_is_left_out(self, bad):
        assert "sessionId" not in build_record(_input(session_id=bad))
        assert (
            build_record(_input(session_id="01JDXK4T6Q8Z3M5N7P9R2S4V6W"))["sessionId"] == "01JDXK4T6Q8Z3M5N7P9R2S4V6W"
        )

    def test_partial_is_stored_only_when_true(self):
        assert build_record(_input(partial=True))["partial"] is True
        assert "partial" not in build_record(_input(partial=False))


# ── The caller reference ────────────────────────────────────────────────────

CALLER_REF = {"agentId": "hr-assistant", "sessionId": "0f8f2c0e-6c1b-4a57-9f0e-2f1d3b4c5d6e", "turn": 3}


class TestCallerRef:
    """What a calling system says about its own side: stored as a label, in the documented shape only (section 5.4)."""

    def test_a_reference_is_stored_as_given(self):
        item = build_record(_input(caller_ref=dict(CALLER_REF)))
        assert item["callerRef"] == CALLER_REF
        # A map of strings and a whole number: nothing the DynamoDB serializer refuses.
        assert all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in item["callerRef"].values())

    def test_without_one_the_record_has_no_such_attribute(self):
        assert "callerRef" not in build_record(_input())

    @pytest.mark.parametrize(
        ("given", "kept"),
        [
            # Each field stands alone.
            ({"agentId": "a-1"}, {"agentId": "a-1"}),
            ({"sessionId": "s-1"}, {"sessionId": "s-1"}),
            ({"turn": 0}, {"turn": 0}),
            ({"turn": 1_000_000}, {"turn": 1_000_000}),
            ({"agentId": "x" * 128}, {"agentId": "x" * 128}),
            # A field nobody documented is not stored; the others are.
            ({"agentId": "a-1", "workspace": "w", "note": "free text"}, {"agentId": "a-1"}),
            # A field that is not as documented is dropped alone.
            ({"agentId": "a 1", "sessionId": "s-1", "turn": 2}, {"sessionId": "s-1", "turn": 2}),
            ({"agentId": "a-1", "sessionId": "", "turn": 2}, {"agentId": "a-1", "turn": 2}),
            ({"agentId": "x" * 129, "turn": 2}, {"turn": 2}),
            ({"agentId": "a/1", "turn": 2}, {"turn": 2}),
            ({"agentId": "<b>a</b>", "turn": 2}, {"turn": 2}),
            ({"agentId": "a\n1", "turn": 2}, {"turn": 2}),
            ({"agentId": 7, "sessionId": ["s"], "turn": 2}, {"turn": 2}),
            # A caller that numbers nothing names its turn: an opaque id, at most 64 characters.
            ({"agentId": "a-1", "turn": "3"}, {"agentId": "a-1", "turn": "3"}),
            ({"turn": "t-5c1e_9"}, {"turn": "t-5c1e_9"}),
            ({"turn": "t" * 64}, {"turn": "t" * 64}),
            ({"agentId": "a-1", "turn": "t" * 65}, {"agentId": "a-1"}),
            ({"agentId": "a-1", "turn": "turn 3"}, {"agentId": "a-1"}),
            ({"agentId": "a-1", "turn": ""}, {"agentId": "a-1"}),
            ({"agentId": "a-1", "turn": "AKIA" + "IOSFODNN7EXAMPLE"}, {"agentId": "a-1"}),
            # The console's conversation ids hold underscores.
            ({"sessionId": "ses_88a0", "agentId": "agt_1"}, {"sessionId": "ses_88a0", "agentId": "agt_1"}),
            ({"agentId": "a-1", "turn": 3.0}, {"agentId": "a-1"}),
            ({"agentId": "a-1", "turn": True}, {"agentId": "a-1"}),
            ({"agentId": "a-1", "turn": -1}, {"agentId": "a-1"}),
            ({"agentId": "a-1", "turn": 1_000_001}, {"agentId": "a-1"}),
            # An id's characters also fit an ARN, an AWS host and a key id: never stored.
            ({"agentId": "arn:" + "aws-cn" + ":iam::" + "123456789012" + ":root", "turn": 2}, {"turn": 2}),
            (
                {"agentId": "runtime.bedrock-agentcore.cn-northwest-1." + "amazonaws" + ".com.cn", "turn": 2},
                {"turn": 2},
            ),
            ({"sessionId": "AKIA" + "IOSFODNN7EXAMPLE", "turn": 2}, {"turn": 2}),
            # But a run of twelve digits is an ordinary part of an id (the last group of a UUID).
            (
                {"sessionId": "0f8f2c0e-6c1b-4a57-9f0e-123456789012"},
                {"sessionId": "0f8f2c0e-6c1b-4a57-9f0e-123456789012"},
            ),
        ],
    )
    def test_only_what_is_exactly_as_documented_is_kept(self, given, kept):
        assert qts.caller_ref_of(given) == kept
        assert build_record(_input(caller_ref=given))["callerRef"] == kept

    @pytest.mark.parametrize(
        "nothing",
        [
            None,
            {},
            "hr-assistant",
            ["hr-assistant"],
            7,
            True,
            {"agentId": "a b"},
            {"turn": None},
            {"agent_id": "a-1", "session": "s-1"},
            {"agentId": {"nested": "a-1"}},
        ],
    )
    def test_a_reference_with_nothing_left_is_not_stored_and_never_an_error(self, nothing):
        assert qts.caller_ref_of(nothing) is None
        item = build_record(_input(caller_ref=nothing))
        assert "callerRef" not in item
        # The rest of the record is what it would be without one.
        assert item == build_record(_input())

    def test_it_changes_nothing_else_of_the_record(self):
        with_ref = build_record(_input(caller_ref=dict(CALLER_REF)))
        without = build_record(_input())
        assert {k: v for k, v in with_ref.items() if k != "callerRef"} == without

    def test_the_largest_reference_counts_towards_the_size_limit(self):
        largest = {"agentId": "a" * 128, "sessionId": "s" * 128, "turn": 1_000_000}
        item = build_record(_input(caller_ref=largest, steps=_steps(400, detail={"note": "x" * 400})))
        assert item["callerRef"] == largest
        assert item["truncated"] is True
        assert item_size(item) <= MAX_ITEM_BYTES
        # Counted at least at its real size (names and values).
        assert item_size({"callerRef": largest}) >= len("callerRef") + sum(
            len(k) + len(str(v)) for k, v in largest.items()
        )


def timezone_east8():
    from datetime import timezone

    return timezone(timedelta(hours=8))


# ── Redaction ───────────────────────────────────────────────────────────────

_ARN = "arn:" + "aws-cn" + ":iam::" + "123456789012" + ":role/coa-dev-serve"
_HOST = "vpce-0a1b2c.execute-api.cn-northwest-1." + "amazonaws" + ".com.cn"
_KEY_ID = "AKIA" + "IOSFODNN7EXAMPLE"
_JWT = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXZhbHVl"


class TestScrub:
    @pytest.mark.parametrize(
        "secret",
        [
            _ARN,
            "arn:" + "aws" + ":dynamodb:us-east-1:" + "123456789012" + ":table/coa-dev-query-traces",
            _HOST,
            "search-coa.us-east-1.es." + "amazonaws" + ".com",
            "ip-10-0-3-17.cn-northwest-1.compute.internal",
            _KEY_ID,
            "ASIA" + "Y34FZKBOKMUTVV7A",
            _JWT,
        ],
    )
    def test_patterns_removed_from_details_and_from_the_answer_preview_alike(self, secret):
        for detail in (True, False):
            cleaned = scrub_text(f"failed calling {secret} twice", detail=detail)
            assert secret not in cleaned
            assert REDACTED in cleaned

    @pytest.mark.parametrize("value", ["123456789012", "10.0.3.17", "account 123456789012 at 172.31.4.9:443"])
    def test_account_ids_and_addresses_are_removed_from_details_only(self, value):
        assert value not in scrub_text(value, detail=True)
        # These two rules would blank business values in an answer.
        assert scrub_text(value, detail=False) == value

    @pytest.mark.parametrize(
        "harmless",
        [
            "orders, regions",
            "rowCount 12 in 1840 ms",
            "version 1.2.3",
            "2026-11-30T09:02:11.418Z",
            "1234567890123",  # 13 digits: not an account id
            "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c/raw/1a2b3c4d/03-east-hub-incident.md characters 0-1720",
            "上个月各地区的退货率是多少？",
        ],
    )
    def test_ordinary_detail_text_is_untouched(self, harmless):
        assert scrub_text(harmless) == harmless

    def test_every_string_of_a_detail_is_scrubbed_at_any_depth(self):
        steps = [
            {
                "step": "t2.sql.execute",
                "status": "error",
                "durationMs": 1,
                "atMs": 1,
                "detail": {
                    "error": "ClientError",
                    "tables": ["orders", _ARN],
                    "nested": {"host": _HOST, "list": [{"deep": f"key {_KEY_ID}"}]},
                    "account": "123456789012",
                    "rowCount": 12,
                    "ok": True,
                    "confidence": 0.86,
                },
            },
            {
                "step": "prefetch_sql",
                "status": "success",
                "durationMs": 1,
                "atMs": 2,
                "detail": f"called {_HOST} from 10.0.3.17",
            },
        ]
        item = build_record(_input(steps=steps))
        text = json.dumps(item, ensure_ascii=False)
        for secret in (_ARN, _HOST, _KEY_ID, "123456789012", "10.0.3.17"):
            assert secret not in text
        detail = _stored_steps(item)[0]["detail"]
        assert detail["tables"] == ["orders", REDACTED]
        assert (detail["rowCount"], detail["ok"], detail["confidence"]) == (12, True, 0.86)

    def test_question_and_answer_keep_business_numbers_and_the_answer_loses_an_arn(self):
        item = build_record(
            _input(
                question="Where is order 202611300001 shipped from 10.2.0.0?",
                answer=f"Order 202611300001 ships from warehouse 10.2.0.0. See {_ARN}.",
            )
        )
        assert item["question"] == "Where is order 202611300001 shipped from 10.2.0.0?"
        assert "202611300001" in item["answerPreview"]
        assert "10.2.0.0" in item["answerPreview"]
        assert _ARN not in item["answerPreview"]

    def test_step_names_and_statuses_are_scrubbed_too(self):
        steps = [{"step": f"tool {_ARN}", "status": _HOST, "durationMs": 1, "atMs": 1}]
        stored = _stored_steps(build_record(_input(steps=steps)))[0]
        assert _ARN not in stored["step"]
        assert _HOST not in stored["status"]

    def test_the_record_has_no_place_for_rows_chunks_prompts_or_messages(self):
        # What the builder is given is all it can store; none of these is a field of it.
        fields = set(QueryTraceInput.__dataclass_fields__)
        assert fields == {
            "request_id",
            "namespace_id",
            "started_at",
            "entry",
            "subject",
            "subject_label",
            "question",
            "status",
            "total_ms",
            "steps",
            "error_type",
            "session_id",
            "mode",
            "answered_by",
            "answer",
            "asker_view_source",
            "asker_view_ontology",
            "sql",
            "sparql",
            "partial",
            "caller_ref",
            # A question, not a prompt: the stand-alone form a follow-up was restated as.
            "interpreted_question",
            # How many rows the asker received: a number, never the rows.
            "row_count",
        }
        assert set(
            build_record(
                _input(
                    partial=True,
                    row_count=2,
                    session_id="s-1",
                    sparql="SELECT ?x {}",
                    caller_ref={"agentId": "a-1"},
                    interpreted_question="Return rate by region in the month before last?",
                )
            )
        ) == {
            "pk",
            "sk",
            "requestId",
            "namespaceId",
            "ts",
            "sessionId",
            "callerRef",
            "entry",
            "principal",
            "principalLabel",
            "mode",
            "answeredBy",
            "status",
            "totalMs",
            "stepCount",
            "truncated",
            "partial",
            "question",
            "questionLower",
            "interpretedQuestion",
            "answerPreview",
            "askerViewSource",
            "askerViewOntology",
            "sql",
            "rowCount",
            "sparql",
            "steps",
            "ttl",
            "schemaVersion",
        }


# ── Size limit ──────────────────────────────────────────────────────────────


class TestSizeLimit:
    def test_a_record_under_the_limit_is_not_cut(self):
        item = build_record(_input(steps=_steps(50, detail={"note": "x" * 300})))
        assert item["truncated"] is False
        assert item["stepCount"] == 50
        assert "originalStepCount" not in item
        assert item_size(item) <= MAX_ITEM_BYTES

    def test_stage_1_at_most_100_steps(self):
        # 150 steps with 300-character details: over 32 KB; the first 100 fit.
        item = build_record(_input(steps=_steps(150, detail={"note": "x" * 180})))
        assert item["truncated"] is True
        assert item["stepCount"] == 100
        assert item["originalStepCount"] == 150
        steps = _stored_steps(item)
        assert [s["atMs"] for s in steps] == [100 * (i + 1) for i in range(100)]
        assert all(s["detail"] == {"note": "x" * 180} for s in steps)  # nothing else was cut
        assert item_size(item) <= MAX_ITEM_BYTES

    def test_stage_1_keeps_the_closing_step_last(self):
        item = build_record(
            _input(status="timeout", error_type="TimeoutError", steps=_steps(150, detail={"note": "x" * 180}))
        )
        steps = _stored_steps(item)
        assert len(steps) == 100
        assert steps[-1]["step"] == CLOSING_STEP
        assert item["originalStepCount"] == 151

    def test_stage_2_detail_strings_to_200_characters(self):
        item = build_record(_input(steps=_steps(60, detail={"note": "y" * 480, "tables": ["z" * 400]})))
        assert item["truncated"] is True
        steps = _stored_steps(item)
        assert len(steps) == 60
        assert all(s["detail"] == {"note": "y" * 200 + "...", "tables": ["z" * 200 + "..."]} for s in steps)
        assert "originalStepCount" not in item
        assert item_size(item) <= MAX_ITEM_BYTES

    def test_stage_3_drops_details_of_successful_steps_oldest_first_and_keeps_failures(self):
        steps = _steps(100, detail={"a": "y" * 200, "b": "y" * 200})
        for index in (10, 60):
            steps[index] = {**steps[index], "status": "error", "detail": {"error": "TimeoutError", "why": "w" * 200}}
        steps[20] = {**steps[20], "status": "denied"}
        item = build_record(_input(steps=steps, sql="S" * 3000))

        assert item["truncated"] is True
        stored = _stored_steps(item)
        without = [i for i, s in enumerate(stored) if "detail" not in s]
        with_detail = [i for i, s in enumerate(stored) if "detail" in s]
        # A prefix of the successful steps lost its detail, the newest kept theirs.
        assert without and with_detail
        assert without == [i for i in range(max(without) + 1) if i not in (10, 20, 60)]
        for index in (10, 20, 60):
            assert "detail" in stored[index]
        # Stage 4 was not needed.
        assert item["sql"] == "S" * 3000
        assert item["answerPreview"] == "East 4.2%, North 3.9%."
        assert item_size(item) <= MAX_ITEM_BYTES

    def test_stage_4_cuts_the_answer_preview_and_the_statements(self):
        failing = _steps(100, detail={"error": "E" * 60}, status="error")
        item = build_record(_input(steps=failing, answer="A" * 1000, sql="S" * 9000, sparql="P" * 9000))

        assert item["truncated"] is True
        assert item["answerPreview"] == "A" * 200
        assert item["sql"] == "S" * 4000
        assert item["sparql"] == "P" * 4000
        assert all("detail" in s for s in _stored_steps(item))  # failed steps kept theirs through stage 3
        assert item_size(item) <= MAX_ITEM_BYTES

    def test_stage_5_drops_every_remaining_detail(self):
        failing = _steps(100, detail={"error": "E" * 200, "more": "M" * 200}, status="error")
        item = build_record(_input(steps=failing, answer="A" * 1000, sql="S" * 9000, sparql="P" * 9000))

        assert item["truncated"] is True
        assert all(set(s) == {"step", "status", "durationMs", "atMs"} for s in _stored_steps(item))
        assert item["stepCount"] == 100
        assert item_size(item) <= MAX_ITEM_BYTES

    def test_the_extreme_case_still_fits(self):
        # A 4,000-character question in a three-byte script is stored twice (as asked and lower-cased).
        steps = _steps(400, detail={"error": "E" * 400}, status="error")
        item = build_record(_input(question="问" * 4000, steps=steps, answer="答" * 1000, sql="S" * 9000))

        assert item_size(item) <= MAX_ITEM_BYTES
        assert item["truncated"] is True
        assert item["question"] == "问" * 4000
        assert item["originalStepCount"] == 400
        assert item["stepCount"] == len(_stored_steps(item))

    def test_item_size_counts_names_and_utf8_values(self):
        assert item_size({"ab": "cd"}) == 4
        assert item_size({"q": "问"}) == 1 + 3
        assert item_size({"flag": True}) == 5
        assert item_size({"n": 1234}) == 1 + 5


# ── Paging token ────────────────────────────────────────────────────────────


class TestPosition:
    def test_round_trip(self):
        for position in (Position("20261130"), Position("20261130", "2026-11-30T09:02:11.418Z#req-1")):
            assert Position.decode(position.encode()) == position

    @pytest.mark.parametrize(
        "token",
        [
            "",
            "not base64 !!",
            "e30",  # {}
            Position("2026113", "").encode(),
            Position("20261130", "x").encode(),
            Position("20261130", "2026-11-30T09:02:11.418Z#bad id").encode(),
            Position("20261130", "2026-11-30T09:02:11.418Z#" + "a" * 129).encode(),
            "A" * 2000,
            None,
            17,
        ],
    )
    def test_anything_else_is_refused(self, token):
        with pytest.raises(ValueError):
            Position.decode(token)

    @pytest.mark.parametrize(
        "position",
        [
            Position("\u0662\u0660\u0662\u0666\u0661\u0661\u0663\u0660", ""),
            Position("20261130", "\u0662\u0660\u0662\u0666-11-30T09:02:11.418Z#req-1"),
        ],
    )
    def test_digits_of_other_scripts_are_not_digits(self, position):
        with pytest.raises(ValueError):
            Position.decode(position.encode())

    def test_a_token_holds_a_position_only(self):
        import base64

        token = Position("20261130", "2026-11-30T09:02:11.418Z#req-1").encode()
        assert json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))) == {
            "d": "20261130",
            "s": "2026-11-30T09:02:11.418Z#req-1",
        }


# ── The table (moto) ────────────────────────────────────────────────────────

TABLE = "coa-test-query-traces"


def _create_table():
    return boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName=TABLE,
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
            {"AttributeName": "requestId", "AttributeType": "S"},
            {"AttributeName": "principal", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "requestId-index",
                "KeySchema": [{"AttributeName": "requestId", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            },
            # As the serve stack declares it: a person's own records, newest first.
            {
                "IndexName": "principal-index",
                "KeySchema": [
                    {"AttributeName": "principal", "KeyType": "HASH"},
                    {"AttributeName": "sk", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": list(qts.OWN_INDEX_ATTRIBUTES)},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def store():
    with mock_aws():
        _create_table()
        yield QueryTraceStore(TABLE, region="us-east-1")


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _yesterday_at(hour: int, minute: int) -> datetime:
    """A fixed time of day, for a test that must know which UTC days its records fall on.

    Records are filed by the UTC day they started on, so "now, and fifty minutes
    back" is one day for most of the day and two just after midnight. Yesterday's
    date keeps every such record in the past and well inside the retention period.
    """
    return (datetime.now(UTC) - timedelta(days=1)).replace(hour=hour, minute=minute, second=0, microsecond=0)


def _position_after(started_at: datetime, request_id: str) -> Position:
    """The position the store hands out after a record: the record's own UTC day and sort key."""
    return Position(started_at.strftime("%Y%m%d"), f"{qts.iso_ms(started_at)}#{request_id}")


async def _put(store: QueryTraceStore, **overrides) -> str:
    return await store.write(_input(**overrides), wait_s=5)


@pytest.mark.asyncio
class TestWriteAndGet:
    async def test_a_written_record_is_read_back_whole(self, store):
        now = _now()
        assert (
            await _put(store, started_at=now, steps=_steps(2, detail={"confidence": 0.86, "tables": ["orders"]}))
            == "written"
        )

        item = await store.get(NS, "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11")
        assert item["question"] == "Return rate by region last month?"
        assert item["totalMs"] == Decimal(3412)
        assert _stored_steps(item)[0]["detail"] == {"confidence": 0.86, "tables": ["orders"]}
        assert store.counters == {"written": 1, "timeout": 0, "failed": 0, "skipped": 0}

    async def test_get_returns_none_for_an_unknown_id(self, store):
        assert await store.get(NS, "nope") is None

    async def test_a_record_of_another_namespace_is_never_returned_whatever_the_id(self, store):
        now = _now()
        await _put(store, started_at=now, namespace_id=OTHER_NS, request_id="shared-id", question="theirs")
        assert await store.get(NS, "shared-id") is None

        await _put(store, started_at=now, namespace_id=NS, request_id="shared-id", question="ours")
        assert (await store.get(NS, "shared-id"))["question"] == "ours"
        assert (await store.get(OTHER_NS, "shared-id"))["question"] == "theirs"

    async def test_many_records_of_other_namespaces_with_the_same_id_do_not_hide_ours(self, store):
        now = _now()
        await _put(store, started_at=now - timedelta(minutes=5), request_id="shared-id", question="ours")
        for i in range(40):
            await _put(store, started_at=now - timedelta(seconds=i), namespace_id=f"ns-{i}", request_id="shared-id")
        assert (await store.get(NS, "shared-id"))["question"] == "ours"

    async def test_the_newest_record_wins_when_an_id_was_reused_in_the_namespace(self, store):
        now = _now()
        await _put(store, started_at=now - timedelta(hours=1), request_id="again", question="first")
        await _put(store, started_at=now, request_id="again", question="second")
        assert (await store.get(NS, "again"))["question"] == "second"

    async def test_an_expired_record_is_not_returned_even_if_still_in_the_table(self, store):
        # Written 31 days ago with 30 days of retention: its ttl is in the past.
        await _put(store, started_at=_now() - timedelta(days=31), request_id="old")
        assert await store.get(NS, "old") is None

    async def test_an_id_that_cannot_be_stored_is_skipped_not_raised(self, store):
        assert await _put(store, request_id="bad id") == "skipped"
        assert store.counters["skipped"] == 1


class TestWriteClient:
    def test_the_write_client_has_its_own_short_timeouts_and_a_single_attempt(self):
        with mock_aws():
            store = QueryTraceStore(TABLE, region="us-east-1")
        config = store._write_table.meta.client.meta.config
        assert config.connect_timeout == qts.WRITE_CONNECT_TIMEOUT_S == 1.0
        assert config.read_timeout == qts.WRITE_READ_TIMEOUT_S == 1.0
        assert config.retries["total_max_attempts"] == 1
        # The reads use the shared customer-path policy, not the writer's.
        read = store._read_table.meta.client.meta.config
        assert (read.connect_timeout, read.read_timeout) == (2, 8)
        assert store._read_table.meta.client is not store._write_table.meta.client

    def test_the_wait_budget_is_a_quarter_of_a_second(self):
        assert qts.WRITE_WAIT_BUDGET_S == 0.25

    @pytest.mark.parametrize("days", [0, 91, -1])
    def test_a_retention_outside_1_to_90_falls_back_to_30(self, days):
        assert (
            QueryTraceStore(TABLE, retention_days=days, write_table=MagicMock(), read_table=MagicMock()).retention_days
            == 30
        )

    def test_prewarm_makes_one_cheap_read_on_the_write_client_and_never_raises(self):
        table = MagicMock()
        store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())
        store.prewarm()
        table.get_item.assert_called_once_with(Key={"pk": "PREWARM", "sk": "PREWARM"}, ProjectionExpression="pk")
        table.put_item.assert_not_called()

        table.get_item.side_effect = ConnectTimeoutError(endpoint_url="https://example.invalid")
        store.prewarm()  # logged, not raised

    def test_store_from_environment(self, monkeypatch):
        monkeypatch.delenv("QUERY_TRACES_TABLE", raising=False)
        assert qts.store_from_environment("us-east-1") is None
        monkeypatch.setenv("QUERY_TRACES_TABLE", "  ")
        assert qts.store_from_environment("us-east-1") is None

        monkeypatch.setenv("QUERY_TRACES_TABLE", TABLE)
        with mock_aws():
            assert qts.store_from_environment("us-east-1").retention_days == 30
            monkeypatch.setenv("QUERY_TRACE_RETENTION_DAYS", "14")
            assert qts.store_from_environment("us-east-1").retention_days == 14
            monkeypatch.setenv("QUERY_TRACE_RETENTION_DAYS", "a fortnight")
            assert qts.store_from_environment("us-east-1").retention_days == 30

    def test_service_labels_come_from_the_deployments_own_variable(self, monkeypatch):
        monkeypatch.setenv("QUERY_TRACES_TABLE", TABLE)
        monkeypatch.delenv("QUERY_TRACE_SERVICE_LABELS", raising=False)
        with mock_aws():
            assert qts.store_from_environment("us-east-1").service_labels == {}
            monkeypatch.setenv("QUERY_TRACE_SERVICE_LABELS", '{"sub-1": "launchpad", "sub-2": "ops-bot"}')
            assert qts.store_from_environment("us-east-1").service_labels == {"sub-1": "launchpad", "sub-2": "ops-bot"}

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", {}),
            ("not json", {}),
            ('["launchpad"]', {}),
            ('"launchpad"', {}),
            ('{"sub-1": 5, "sub-2": "ok"}', {"sub-2": "ok"}),
            ('{"sub-1": "<b>x</b>"}', {}),
            ('{"sub-1": "' + "x" * 65 + '"}', {}),
            ('{"sub-1": ""}', {}),
        ],
    )
    def test_a_service_label_that_is_not_a_plain_name_is_ignored(self, monkeypatch, raw, expected):
        monkeypatch.setenv("QUERY_TRACE_SERVICE_LABELS", raw)
        assert qts.service_labels_from_environment() == expected

    def test_the_service_subjects_are_the_keys_of_the_same_variable(self, monkeypatch):
        monkeypatch.setenv("QUERY_TRACES_TABLE", TABLE)
        monkeypatch.delenv("QUERY_TRACE_SERVICE_LABELS", raising=False)
        with mock_aws():
            assert qts.store_from_environment("us-east-1").service_subjects == frozenset()
            monkeypatch.setenv("QUERY_TRACE_SERVICE_LABELS", '{"sub-1": "launchpad", "sub-2": "ops-bot"}')
            assert qts.store_from_environment("us-east-1").service_subjects == {"sub-1", "sub-2"}

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", set()),
            ("not json", set()),
            ('["sub-1"]', set()),
            ('"sub-1"', set()),
            # A name that is no plain label loses the label, not the fact that this is a service identity.
            ('{"sub-1": 5, "sub-2": "ok"}', {"sub-1", "sub-2"}),
            ('{"sub-1": "<b>x</b>"}', {"sub-1"}),
            ('{"": "launchpad"}', set()),
        ],
    )
    def test_a_configured_subject_is_a_service_identity_whatever_its_name_looks_like(self, monkeypatch, raw, expected):
        monkeypatch.setenv("QUERY_TRACE_SERVICE_LABELS", raw)
        assert qts.service_subjects_from_environment() == expected

    def test_a_store_that_cannot_be_built_is_off_not_fatal(self, monkeypatch):
        monkeypatch.setenv("QUERY_TRACES_TABLE", TABLE)
        monkeypatch.setattr(qts.boto3, "resource", MagicMock(side_effect=RuntimeError("no region")))
        assert qts.store_from_environment(None) is None


def _client_error(code: str) -> ClientError:
    message = "User: arn:" + "aws-cn" + ":sts::123456789012:assumed-role/x is not authorized"
    return ClientError({"Error": {"Code": code, "Message": message}}, "PutItem")


@pytest.mark.asyncio
class TestWriteNeverHurtsTheQuery:
    @pytest.mark.parametrize(
        ("failure", "outcome", "counter"),
        [
            (ConnectTimeoutError(endpoint_url="https://example.invalid"), "timeout", "timeout"),
            (ReadTimeoutError(endpoint_url="https://example.invalid"), "timeout", "timeout"),
            (_client_error("AccessDeniedException"), "failed", "failed"),
            (_client_error("ProvisionedThroughputExceededException"), "failed", "failed"),
            (_client_error("ResourceNotFoundException"), "failed", "failed"),
            (RuntimeError("boom"), "failed", "failed"),
        ],
    )
    async def test_every_failure_is_swallowed_and_counted_apart(self, failure, outcome, counter):
        table = MagicMock()
        table.put_item.side_effect = failure
        store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())

        assert await store.write(_input()) == outcome
        assert store.counters[counter] == 1
        assert sum(store.counters.values()) == 1

    async def test_failures_are_logged_with_distinct_events_and_no_message(self, capsys):
        import structlog

        for failure, event in (
            (ReadTimeoutError(endpoint_url="https://example.invalid/secret-host"), "query_trace_write_timeout"),
            (_client_error("AccessDeniedException"), "query_trace_write_failed"),
        ):
            table = MagicMock()
            table.put_item.side_effect = failure
            store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())
            with structlog.testing.capture_logs() as logs:
                # capture_logs is thread-local to the caller: run the worker inline.
                store._write_sync(_input())
            assert [entry["event"] for entry in logs] == [event]
            text = json.dumps(logs, default=str)
            assert "123456789012" not in text
            assert "secret-host" not in text
            assert "not authorized" not in text

    @pytest.mark.parametrize(
        ("failure", "name"),
        [
            # What the service answered, by its code: the type of all three is ClientError.
            (_client_error("AccessDeniedException"), "AccessDeniedException"),
            (_client_error("ResourceNotFoundException"), "ResourceNotFoundException"),
            (_client_error("ThrottlingException"), "ThrottlingException"),
            # Anything else by its type.
            (RuntimeError("table arn:" + "aws-cn" + ":dynamodb:x:123456789012:table/t"), "RuntimeError"),
            # A code that is not a plain name is not trusted to be one.
            (_client_error("Denied for arn:" + "aws-cn" + ":sts::123456789012:assumed-role/x"), "ClientError"),
            (_client_error(""), "ClientError"),
            (ClientError({"Error": {"Message": "no code"}}, "PutItem"), "ClientError"),
            (ClientError({}, "PutItem"), "ClientError"),
        ],
    )
    async def test_a_failed_write_is_logged_by_the_services_error_code_never_its_message(self, failure, name):
        """The alarm on write failures sends an operator to this line: it has to say what to fix."""
        import structlog

        table = MagicMock()
        table.put_item.side_effect = failure
        store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())
        with structlog.testing.capture_logs() as logs:
            assert store._write_sync(_input()) == "failed"
        (entry,) = logs
        assert (entry["event"], entry["error"]) == ("query_trace_write_failed", name)
        assert "123456789012" not in json.dumps(logs, default=str)
        assert qts.error_name(failure) == name

    async def test_a_failed_prewarm_is_logged_by_the_error_code_too(self):
        import structlog

        table = MagicMock()
        table.get_item.side_effect = _client_error("AccessDeniedException")
        store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())
        with structlog.testing.capture_logs() as logs:
            store.prewarm()
        (entry,) = logs
        assert (entry["event"], entry["error"]) == ("query_trace_store_prewarm_failed", "AccessDeniedException")
        assert "123456789012" not in json.dumps(logs, default=str)

    async def test_a_slow_write_is_given_up_after_the_wait_budget(self):
        release = threading.Event()
        table = MagicMock()
        table.put_item.side_effect = lambda **_: release.wait(5)
        store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())

        started = time.perf_counter()
        outcome = await store.write(_input())
        waited = time.perf_counter() - started
        release.set()

        assert outcome == "timeout"
        assert store.counters["timeout"] == 1
        assert 0.2 <= waited < 1.0  # the 250 ms budget, not the client's two seconds

    async def test_a_write_given_up_on_still_completes_on_its_thread(self):
        release = threading.Event()
        done = threading.Event()
        table = MagicMock()

        def slow_put(**_):
            release.wait(5)
            done.set()

        table.put_item.side_effect = slow_put
        store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())
        assert await store.write(_input(), wait_s=0.05) == "timeout"
        release.set()
        assert await asyncio.to_thread(done.wait, 5)
        for _ in range(50):
            if store.counters["written"]:
                break
            await asyncio.sleep(0.01)
        assert store.counters == {"written": 1, "timeout": 1, "failed": 0, "skipped": 0}

    async def test_building_the_record_runs_off_the_event_loop(self):
        seen: dict[str, str] = {}
        table = MagicMock()
        table.put_item.side_effect = lambda **_: seen.setdefault("thread", threading.current_thread().name)
        store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())
        assert await store.write(_input()) == "written"
        assert seen["thread"].startswith("query-trace-write")

    async def test_slow_reads_do_not_make_a_write_wait(self):
        """Reads and writes have a pool each. Four reads held for seconds, then a write."""
        release = threading.Event()
        read_table = MagicMock()
        read_table.query.side_effect = lambda **_: release.wait(10) and {"Items": []}
        store = QueryTraceStore(TABLE, write_table=MagicMock(), read_table=read_table)
        reads = [asyncio.ensure_future(store.get(NS, f"r-{i}")) for i in range(qts._READ_EXECUTOR._max_workers + 2)]
        await asyncio.sleep(0.05)  # every read thread is busy, two reads are queued
        try:
            started = time.perf_counter()
            outcome = await store.write(_input())
            waited = time.perf_counter() - started
        finally:
            release.set()
            await asyncio.gather(*reads)
        assert outcome == "written"
        assert waited < 0.2
        assert qts._READ_EXECUTOR is not qts._WRITE_EXECUTOR

    async def test_reads_run_on_the_read_pool(self):
        seen: dict[str, str] = {}
        read_table = MagicMock()
        read_table.query.side_effect = lambda **_: (
            seen.setdefault("t", threading.current_thread().name) and {"Items": []}
        )
        store = QueryTraceStore(TABLE, write_table=MagicMock(), read_table=read_table)
        await store.get(NS, "r-1")
        assert seen["t"].startswith("query-trace-read")
        seen.clear()
        await store.list(_query())
        assert seen["t"].startswith("query-trace-read")

    async def test_submit_does_not_wait(self):
        release = threading.Event()
        table = MagicMock()
        table.put_item.side_effect = lambda **_: release.wait(5)
        store = QueryTraceStore(TABLE, write_table=table, read_table=MagicMock())

        started = time.perf_counter()
        future = store.submit(_input())
        assert time.perf_counter() - started < 0.1
        release.set()
        assert await future == "written"


# ── Listing ─────────────────────────────────────────────────────────────────


async def _seed(store: QueryTraceStore, count: int, *, start: datetime, step: timedelta, **overrides) -> list[str]:
    """``count`` records going back in time from ``start``; returns their ids, newest first."""
    ids = []
    for i in range(count):
        request_id = f"{overrides.get('prefix', 'r')}-{i:04d}"
        fields = {k: v for k, v in overrides.items() if k != "prefix"}
        await _put(store, started_at=start - step * i, request_id=request_id, **fields)
        ids.append(request_id)
    return ids


def _query(**overrides) -> ListQuery:
    now = _now()
    base = {"namespace_id": NS, "start": now - timedelta(days=30), "end": now + timedelta(minutes=1), "limit": 50}
    base.update(overrides)
    return ListQuery(**base)


async def _all_pages(store: QueryTraceStore, **overrides) -> tuple[list[str], int]:
    ids: list[str] = []
    pages = 0
    position = None
    while True:
        page = await store.list(_query(position=position, **overrides))
        pages += 1
        ids.extend(item["requestId"] for item in page.items)
        if page.next_position is None:
            return ids, pages
        position = page.next_position
        assert pages < 200


@pytest.mark.asyncio
class TestList:
    async def test_newest_first_across_days_with_a_token_per_page(self, store):
        # 30 records, one every 5 hours: more than six days.
        ids = await _seed(store, 30, start=_now(), step=timedelta(hours=5))

        first = await store.list(_query(limit=12))
        assert [i["requestId"] for i in first.items] == ids[:12]
        assert first.next_position is not None

        seen, pages = await _all_pages(store, limit=12)
        assert seen == ids
        assert pages >= 3

    async def test_a_summary_carries_no_steps_answer_or_statements(self, store):
        await _put(store, started_at=_now(), sparql="SELECT ?x {}", steps=_steps(2, detail={"tables": ["orders"]}))
        (item,) = (await store.list(_query())).items
        assert set(item) <= set(qts.SUMMARY_ATTRIBUTES)
        for absent in (
            "steps",
            "answerPreview",
            "sql",
            "sparql",
            "questionLower",
            "askerViewSource",
            "askerViewOntology",
        ):
            assert absent not in item
        assert item["question"] == "Return rate by region last month?"

    async def test_a_summary_carries_the_caller_reference_when_the_record_has_one(self, store):
        # One reading of the clock: read twice, a second can begin between the two, the records
        # then start in the same second and are listed by their ids, the other way round.
        now = _now()
        await _put(store, request_id="with-ref", started_at=now, caller_ref=dict(CALLER_REF))
        await _put(store, request_id="without", started_at=now - timedelta(seconds=1))
        with_ref, without = (await store.list(_query())).items
        assert {k: int(v) if k == "turn" else v for k, v in with_ref["callerRef"].items()} == CALLER_REF
        assert "callerRef" not in without
        # And the record read back whole has it too.
        stored = await store.get(NS, "with-ref")
        assert stored["callerRef"]["agentId"] == "hr-assistant"

    async def test_only_the_namespace_asked_for(self, store):
        now = _now()
        await _put(store, started_at=now, request_id="ours")
        await _put(store, started_at=now, request_id="theirs", namespace_id=OTHER_NS)
        assert [i["requestId"] for i in (await store.list(_query())).items] == ["ours"]
        assert [i["requestId"] for i in (await store.list(_query(namespace_id=OTHER_NS))).items] == ["theirs"]

    async def test_the_time_range_is_inclusive_and_exact(self, store):
        now = _now()
        ids = await _seed(store, 10, start=now, step=timedelta(hours=1))
        page = await store.list(_query(start=now - timedelta(hours=6), end=now - timedelta(hours=2)))
        assert [i["requestId"] for i in page.items] == ids[2:7]

    @pytest.mark.parametrize(
        ("filters", "expected"),
        [
            ({"entry": "playground"}, ["c", "a"]),
            ({"status": "timeout"}, ["d"]),
            ({"answered_by": "tier3"}, ["c"]),
            ({"subject": "user-2"}, ["d", "b"]),
            ({"entry": "mcp", "subject": "user-2"}, ["b"]),
            ({"question_contains": "退货"}, ["b"]),
            ({"question_contains": "REVENUE"}, ["c", "a"]),
            ({"question_contains": "nothing like it"}, []),
        ],
    )
    async def test_filters(self, store, filters, expected):
        now = _now()
        rows = [
            ("a", {"entry": "playground", "question": "Monthly revenue by region"}),
            ("b", {"entry": "mcp", "subject": "user-2", "question": "上个月各地区的退货率是多少？"}),
            ("c", {"entry": "playground", "answered_by": "tier3", "question": "Why did Revenue drop?"}),
            ("d", {"entry": "api", "subject": "user-2", "status": "timeout", "error_type": "TimeoutError"}),
        ]
        for i, (request_id, fields) in enumerate(rows):
            await _put(store, started_at=now - timedelta(minutes=10 * (len(rows) - i)), request_id=request_id, **fields)

        ids, _ = await _all_pages(store, **filters)
        assert ids == expected

    async def test_expired_records_are_left_out(self, store):
        now = _now()
        await _put(store, started_at=now, request_id="live")
        await _put(store, started_at=now - timedelta(days=30, hours=1), request_id="expired")
        page = await store.list(_query(start=now - timedelta(days=31)))
        assert [i["requestId"] for i in page.items] == ["live"]

    async def test_one_request_reads_at_most_2000_records_and_the_search_continues_by_token(self, store, monkeypatch):
        # 30 records, a cap of 10 read per request: a filter matching the 2 oldest needs 3 requests.
        monkeypatch.setattr(qts, "LIST_MAX_RECORDS_READ", 10)
        monkeypatch.setattr(qts, "_LIST_QUERY_PAGE", 4)
        now = _now()
        ids = await _seed(store, 28, start=now, step=timedelta(minutes=1))
        await _put(store, started_at=now - timedelta(minutes=40), request_id="match-1", question="needle one")
        await _put(store, started_at=now - timedelta(minutes=41), request_id="match-2", question="needle two")

        first = await store.list(_query(question_contains="needle"))
        assert first.items == []
        assert first.next_position is not None  # not finished: nothing found YET
        assert first.scanned == 10

        found, pages = await _all_pages(store, question_contains="needle")
        assert found == ["match-1", "match-2"]
        # Three requests read the 30 records; a fourth, empty one follows when the
        # third stopped exactly at its cap (the store cannot know nothing is left).
        assert pages in (3, 4)

        # Without a filter the same cap pages through everything, nothing lost or repeated.
        everything, _ = await _all_pages(store, limit=50)
        assert everything == [*ids, "match-1", "match-2"]

    async def test_the_real_cap_is_2000(self):
        assert qts.LIST_MAX_RECORDS_READ == 2000

    async def test_a_page_stops_when_its_time_is_up(self, store, monkeypatch):
        await _seed(store, 5, start=_now(), step=timedelta(minutes=1))
        monkeypatch.setattr(qts, "LIST_TIME_BUDGET_S", 0.0)
        page = await store.list(_query())
        assert page.items == []
        assert page.next_position is not None
        assert page.scanned == 0

    async def test_an_empty_range_is_answered_without_a_query(self, store):
        """DynamoDB refuses BETWEEN with its bounds the wrong way round (moto does not)."""
        now = _now()
        await _seed(store, 2, start=now, step=timedelta(minutes=1))
        store._read_table = MagicMock()
        page = await store.list(_query(start=now + timedelta(minutes=10), end=now + timedelta(minutes=5)))
        assert (page.items, page.next_position, page.scanned) == ([], None, 0)
        store._read_table.query.assert_not_called()

    async def test_the_last_page_ends_with_no_token(self, store):
        await _seed(store, 3, start=_now(), step=timedelta(minutes=1))
        page = await store.list(_query(limit=50))
        assert len(page.items) == 3
        assert page.next_position is None

    @pytest.mark.parametrize(
        "newest",
        [_yesterday_at(12, 0), _yesterday_at(0, 5)],
        ids=["records-of-one-day", "records-across-midnight"],
    )
    async def test_a_position_outside_the_range_never_reaches_the_table_as_a_start_key(self, store, newest):
        """DynamoDB refuses a start key outside the key condition (moto does not): it must not be sent.

        At a fixed time of day, not at the moment the test runs: the six records
        reach fifty minutes back, and each position names the UTC day of its own
        record, as the store's do. Once with all of them on one day, once with the
        newest just after midnight and the range on the day before.
        """
        ids = await _seed(store, 6, start=newest, step=timedelta(minutes=10))
        started = [newest - timedelta(minutes=10) * i for i in range(6)]
        # The positions built here are the ones the store hands out.
        first = await store.list(_query(start=started[5], end=newest, limit=1))
        assert first.next_position == _position_after(started[0], ids[0])

        sent: list[dict] = []
        real_query = store._read_table.query

        def spy(**kwargs):
            sent.append(kwargs)
            return real_query(**kwargs)

        store._read_table.query = spy
        # Records 2 and 3 are inside the range; 0 and 1 are newer, 4 and 5 older.
        low, high = newest - timedelta(minutes=35), newest - timedelta(minutes=15)

        # Below the range (older than "from"): nothing more on that day.
        below = _position_after(started[5], ids[5])
        page = await store.list(_query(start=low, end=high, position=below))
        assert (page.items, page.next_position) == ([], None)

        # Above the range (newer than "to"): the range is read from its top, whether
        # the position is on the range's own day or on the one after it.
        for newer in (0, 1):
            above = _position_after(started[newer], ids[newer])
            page = await store.list(_query(start=low, end=high, position=above))
            assert [i["requestId"] for i in page.items] == ids[2:4]

        # Inside: continues below it.
        inside = _position_after(started[2], ids[2])
        page = await store.list(_query(start=low, end=high, position=inside))
        assert [i["requestId"] for i in page.items] == ids[3:4]

        assert len(sent) >= 3
        for kwargs in sent:
            start_key = kwargs.get("ExclusiveStartKey")
            if start_key:
                assert qts.iso_ms(low) <= start_key["sk"] <= qts.iso_ms(high) + "#~"
        # Only the position inside the range was sent as a start key.
        assert [k["ExclusiveStartKey"]["sk"] for k in sent if k.get("ExclusiveStartKey")] == [inside.sort_key]

    async def test_the_namespace_comes_from_the_query_never_from_the_token(self, store):
        now = _now()
        await _seed(store, 3, start=now, step=timedelta(minutes=1), namespace_id=OTHER_NS, prefix="theirs")
        await _seed(store, 3, start=now, step=timedelta(minutes=1), prefix="ours")
        theirs = await store.list(_query(namespace_id=OTHER_NS, limit=1))
        # A position taken from another namespace's listing only moves within OUR partitions.
        page = await store.list(_query(position=theirs.next_position))
        assert all(i["requestId"].startswith("ours") for i in page.items)
