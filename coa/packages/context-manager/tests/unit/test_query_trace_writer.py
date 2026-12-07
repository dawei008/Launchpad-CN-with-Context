# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""One stored trace per query that reaches resolution, through the real entrypoint.

Every entry path, every way a query ends, and the rule above all others: the
query's own answer is the same, and as fast, whatever happens to its trace.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from coa_serve.auth import TokenClaims
from coa_serve.exceptions import AccessDeniedError, NoResultError, QueryTranslationError
from coa_serve.models import ConfidenceScore, InvokeResponse, QueryResult
from coa_serve.query_trace_store import CLOSING_STEP, ID_PATTERN, QueryTraceStore
from coa_serve.role_resolver import ResolvedProfile
from coa_serve.schema_visibility import FULL_VISIBILITY, NO_VISIBILITY, SchemaVisibility

from .test_main import _bypass_namespace_admission as _bypass_namespace_admission  # noqa: F401  (autouse fixture)
from .test_main import _invoke_collect
from .test_main import config as config  # noqa: F401  (fixture)

pytestmark = pytest.mark.unit

NS = "demo"
SECRET_TABLE = "salaries_restricted"
STEPS = (
    ("t1.metric_match", "miss", {"query_length": 12}),
    ("t2.sql.generate", "success", {"confidence": 0.86, "tables": ["orders"]}),
    ("t2.sql.firewall", "denied", {"reason": f"table '{SECRET_TABLE}' is not in the allow-list"}),
)


def _result(trace, **overrides) -> QueryResult:
    fields = {
        "tier": 2,
        "confidence": ConfidenceScore(score=0.85, rationale="high"),
        "trace": trace.steps if trace is not None else [],
        "result_rows": [{"region": "East", "rate": 0.042}],
        "synthesized_answer": "East 4.2%.",
        "metadata": {"strategy": "nl_to_sql"},
    }
    fields.update(overrides)
    return QueryResult(**fields).with_raw_artifacts(query_used="SELECT region, rate FROM orders", sparql=None)


def _resolver(*, steps=STEPS[:2], raises: BaseException | None = None, hang: bool = False, result=None, started=None):
    """A stand-in for ``Orchestrator.resolve`` that records steps on the caller's collector."""

    async def resolve(request, trace=None, on_token=None, conversation_history=None, deadline=None):
        for name, status, detail in steps:
            trace.record(name, status, 5, detail=detail)
        if started is not None:
            started.set()
        if hang:
            await asyncio.sleep(3600)
        if raises is not None:
            raise raises
        return InvokeResponse(result=result(trace) if result else _result(trace))

    return resolve


class _Table:
    """A stand-in for the DynamoDB table: keeps what was put."""

    def __init__(self, *, fail: BaseException | None = None, block: threading.Event | None = None):
        self.items: list[dict] = []
        self._fail = fail
        self._block = block

    def put_item(self, Item):  # noqa: N803  (the boto3 keyword)
        if self._block is not None:
            self._block.wait(10)
        if self._fail is not None:
            raise self._fail
        self.items.append(Item)

    def get_item(self, **_):
        return {}


@pytest.fixture
def serve(config):  # noqa: F811
    """The serve module with a stub orchestrator and no trace store; restores what it changed."""
    import coa_serve.main as main_mod

    saved = (
        main_mod._config,
        main_mod._orchestrator,
        main_mod._session_metadata,
        main_mod._sources_registry,
        main_mod._query_trace_store,
    )
    main_mod._config = config
    main_mod._orchestrator = MagicMock()
    main_mod._orchestrator.resolve = _resolver()
    main_mod._session_metadata = main_mod._sources_registry = None
    main_mod._query_trace_store = None
    with patch("coa_serve.main._ensure_initialized", new_callable=AsyncMock):
        yield main_mod
    (
        main_mod._config,
        main_mod._orchestrator,
        main_mod._session_metadata,
        main_mod._sources_registry,
        main_mod._query_trace_store,
    ) = saved


def _enable(main_mod, table: _Table | None = None) -> _Table:
    table = table or _Table()
    main_mod._query_trace_store = QueryTraceStore("t", write_table=table, read_table=MagicMock())
    # The deployment's configured service identities of the MCP endpoint (two of them here).
    main_mod._query_trace_store.service_subjects = frozenset({"svc-sub-1", "svc-sub-2"})
    return table


async def _written(table: _Table, count: int = 1) -> list[dict]:
    """The records put so far, waiting for a write that was not awaited."""
    for _ in range(200):
        if len(table.items) >= count:
            break
        await asyncio.sleep(0.01)
    return table.items


def _steps(item: dict) -> list[dict]:
    return json.loads(item["steps"])


def _as(profile: ResolvedProfile):
    """Run the request as this resolved principal (the admission gate's answer)."""
    return patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=(profile, None))


QUERY = {"query": "return rate by region", "namespace": NS}


# ── Off ─────────────────────────────────────────────────────────────────────


class TestSwitchOff:
    async def test_no_store_no_recorder_no_write(self, serve):
        seen = {}

        async def resolve(request, **kwargs):
            seen.update(kwargs)
            return InvokeResponse(result=_result(kwargs["trace"]))

        serve._orchestrator.resolve = resolve
        with patch("coa_serve.main.QueryTraceRecorder") as recorder:
            result = await _invoke_collect(dict(QUERY))
            streamed = await _invoke_collect({**QUERY, "stream": True})

        assert result["result"]["tier"] == 2
        assert streamed["type"] == "done"  # no step was recorded: the one event
        recorder.assert_not_called()
        # The collector is the entrypoint's on both paths, with or without the store.
        assert seen["trace"] is not None

    async def test_the_store_is_built_only_from_the_table_variable(self, monkeypatch):
        from coa_serve.query_trace_store import store_from_environment

        monkeypatch.delenv("QUERY_TRACES_TABLE", raising=False)
        assert store_from_environment("us-east-1") is None


# ── What is stored, by entry path ───────────────────────────────────────────


class TestEntryPaths:
    @pytest.mark.parametrize(
        ("extra", "entry"),
        [
            ({}, "api"),
            ({"entryHint": "api"}, "api"),
            ({"entryHint": "mcp"}, "mcp"),
            ({"entryHint": "playground"}, "api"),  # only serve decides that
            ({"entryHint": "mcp-service"}, "api"),  # and that
            ({"entryHint": {"x": 1}}, "api"),
            ({"stream": True}, "playground"),
            ({"stream": True, "entryHint": "mcp"}, "playground"),
        ],
    )
    async def test_entry_of_a_user_query(self, serve, extra, entry):
        table = _enable(serve)
        await _invoke_collect({**QUERY, **extra})
        (item,) = await _written(table)
        assert item["entry"] == entry

    async def test_a_service_identity_is_filed_as_mcp_service_under_its_one_principal(self, serve):
        table = _enable(serve)
        service = ResolvedProfile(
            user_id="svc-sub-1", resource_roles=[{"role": "mcp-service-reader", "resourceUID": NS}]
        )
        with _as(service):
            # What the MCP server sends for every caller, the service runtime included.
            await _invoke_collect({**QUERY, "entryHint": "mcp"})
            await _invoke_collect({**QUERY, "entryHint": "mcp"})

        first, second = await _written(table, 2)
        for item in (first, second):
            assert item["entry"] == "mcp-service"
            assert item["principal"] == "svc-sub-1"
            assert item["principalLabel"] == "svc-sub-1"  # no e-mail claim
        assert first["requestId"] != second["requestId"]

    async def test_a_service_identity_is_shown_by_the_name_the_deployment_gave_it(self, serve):
        table = _enable(serve)
        serve._query_trace_store.service_labels = {"svc-sub-1": "launchpad"}
        service = ResolvedProfile(
            user_id="svc-sub-1", resource_roles=[{"role": "mcp-service-reader", "resourceUID": NS}]
        )
        unnamed = ResolvedProfile(
            user_id="svc-sub-2", resource_roles=[{"role": "mcp-service-reader", "resourceUID": NS}]
        )
        with _as(service):
            await _invoke_collect({**QUERY, "entryHint": "mcp"})
        with _as(unnamed):
            await _invoke_collect({**QUERY, "entryHint": "mcp"})
        named, bare = await _written(table, 2)
        assert (named["principal"], named["principalLabel"], named["entry"]) == (
            "svc-sub-1",
            "launchpad",
            "mcp-service",
        )
        assert (bare["principal"], bare["principalLabel"]) == ("svc-sub-2", "svc-sub-2")

    async def test_the_service_name_is_for_service_entries_only(self, serve):
        """A label in the map does not rename a person: who is a service identity is ``service_subjects``."""
        table = _enable(serve)
        serve._query_trace_store.service_labels = {"sub-analyst": "launchpad"}
        analyst = ResolvedProfile(
            user_id="sub-analyst",
            email="analyst@example.com",
            resource_roles=[{"role": "data-analyst", "resourceUID": NS}],
        )
        with _as(analyst):
            await _invoke_collect(dict(QUERY))
            await _invoke_collect({**QUERY, "stream": True})
        for item in await _written(table, 2):
            assert item["principalLabel"] == "analyst@example.com"

    @pytest.mark.parametrize("role", ["mcp-service-reader", "ontology-analyst"])
    async def test_a_person_granted_the_services_role_is_still_a_person(self, serve, role):
        """Decided by configuration, not by a role: the grant does not turn a user into a service identity."""
        table = _enable(serve)
        person = ResolvedProfile(
            user_id="sub-analyst",
            email="analyst@example.com",
            resource_roles=[{"role": role, "resourceUID": NS}],
        )
        with _as(person):
            await _invoke_collect({**QUERY, "entryHint": "mcp"})
            await _invoke_collect(dict(QUERY))
        by_mcp, direct = await _written(table, 2)
        assert (by_mcp["entry"], direct["entry"]) == ("mcp", "api")
        for item in (by_mcp, direct):
            assert (item["principal"], item["principalLabel"]) == ("sub-analyst", "analyst@example.com")

    async def test_a_configured_service_identity_is_one_whatever_it_is_granted(self, serve):
        """The other direction: the configured principal with an ordinary role is still filed as the service."""
        table = _enable(serve)
        serve._query_trace_store.service_labels = {"svc-sub-1": "launchpad"}
        service = ResolvedProfile(user_id="svc-sub-1", resource_roles=[{"role": "data-analyst", "resourceUID": NS}])
        with _as(service):
            await _invoke_collect({**QUERY, "entryHint": "mcp"})
        (item,) = await _written(table)
        assert (item["entry"], item["principal"], item["principalLabel"]) == ("mcp-service", "svc-sub-1", "launchpad")

    async def test_without_configured_service_identities_nobody_is_one(self, serve):
        table = _enable(serve)
        serve._query_trace_store.service_subjects = frozenset()
        holder = ResolvedProfile(
            user_id="svc-sub-1", resource_roles=[{"role": "mcp-service-reader", "resourceUID": NS}]
        )
        with _as(holder):
            await _invoke_collect({**QUERY, "entryHint": "mcp"})
        (item,) = await _written(table)
        assert item["entry"] == "mcp"

    async def test_a_user_whose_token_a_service_runtime_handed_on_is_filed_as_mcp_service_under_their_own_name(
        self, serve
    ):
        """Launchpad with a user: the entry says how the query came in, the principal says who asked."""
        table = _enable(serve)
        analyst = ResolvedProfile(
            user_id="sub-analyst",
            email="analyst@example.com",
            resource_roles=[{"role": "data-analyst", "resourceUID": NS}],
        )
        serve._query_trace_store.service_labels = {"svc-sub-1": "launchpad"}
        handed_on = TokenClaims(user_id="sub-analyst", email="analyst@example.com", groups=[], delegated=True)
        with _as(analyst), patch("coa_serve.main.extract_jwt_claims", return_value=handed_on):
            await _invoke_collect({**QUERY, "entryHint": "mcp", "callerRef": {"agentId": "a-1", "turn": "t-1"}})
        (item,) = await _written(table)
        assert (item["entry"], item["principal"], item["principalLabel"]) == (
            "mcp-service",
            "sub-analyst",
            "analyst@example.com",
        )
        assert item["callerRef"] == {"agentId": "a-1", "turn": "t-1"}

    async def test_a_console_users_rest_query_is_the_rest_entry_not_a_service_runtimes(self, serve):
        """A person calling REST ``POST /namespaces/{id}/query`` with the console's token
        is not filed under "MCP (service identity)". The console's token
        names the delegated audience too (both audiences hang on its one client), so the token
        alone cannot tell this call from an agent's; who made the blocking call can - the REST
        function labels its requests ``api``, the MCP server ``mcp``, and neither label is the
        caller's to choose."""
        table = _enable(serve)
        analyst = ResolvedProfile(
            user_id="sub-analyst",
            email="analyst@example.com",
            resource_roles=[{"role": "data-analyst", "resourceUID": NS}],
        )
        serve._query_trace_store.service_labels = {"svc-sub-1": "launchpad"}
        console = TokenClaims(user_id="sub-analyst", email="analyst@example.com", groups=[], delegated=True)
        with _as(analyst), patch("coa_serve.main.extract_jwt_claims", return_value=console):
            await _invoke_collect({**QUERY, "entryHint": "api"})
        (item,) = await _written(table)
        assert (item["entry"], item["principal"], item["principalLabel"]) == (
            "api",
            "sub-analyst",
            "analyst@example.com",
        )

    @pytest.mark.parametrize("hint", ["mcp", "mcp-service", "playground", None, {"x": 1}])
    async def test_a_handed_on_token_is_a_service_runtimes_unless_the_rest_function_says_it_is_its_own(
        self, serve, hint
    ):
        """Without the REST function's label the delegated audience decides."""
        table = _enable(serve)
        analyst = ResolvedProfile(
            user_id="sub-analyst",
            email="analyst@example.com",
            resource_roles=[{"role": "data-analyst", "resourceUID": NS}],
        )
        handed_on = TokenClaims(user_id="sub-analyst", email="analyst@example.com", groups=[], delegated=True)
        extra = {} if hint is None else {"entryHint": hint}
        with _as(analyst), patch("coa_serve.main.extract_jwt_claims", return_value=handed_on):
            await _invoke_collect({**QUERY, **extra})
        (item,) = await _written(table)
        assert item["entry"] == "mcp-service"

    async def test_a_configured_service_identity_is_a_service_runtimes_whatever_the_label(self, serve):
        """The deployment's own principal: no label moves it, the REST function's included."""
        table = _enable(serve)
        service = ResolvedProfile(
            user_id="svc-sub-1", resource_roles=[{"role": "mcp-service-reader", "resourceUID": NS}]
        )
        serve._query_trace_store.service_labels = {"svc-sub-1": "launchpad"}
        with _as(service), patch.object(serve, "_is_service_identity", lambda subject: subject == "svc-sub-1"):
            await _invoke_collect({**QUERY, "entryHint": "api"})
        (item,) = await _written(table)
        assert (item["entry"], item["principalLabel"]) == ("mcp-service", "launchpad")

    @pytest.mark.parametrize("hint", ["mcp", "mcp-service", None])
    async def test_the_same_user_with_their_own_web_token_is_not(self, serve, hint):
        """Only the verified token decides: no label in the request makes a query a service runtime's."""
        table = _enable(serve)
        analyst = ResolvedProfile(
            user_id="sub-analyst",
            email="analyst@example.com",
            resource_roles=[{"role": "data-analyst", "resourceUID": NS}],
        )
        own = TokenClaims(user_id="sub-analyst", email="analyst@example.com", groups=[])
        extra = {} if hint is None else {"entryHint": hint}
        with _as(analyst), patch("coa_serve.main.extract_jwt_claims", return_value=own):
            await _invoke_collect({**QUERY, **extra})
        (item,) = await _written(table)
        assert item["entry"] == ("mcp" if hint == "mcp" else "api")

    async def test_the_response_does_not_carry_the_reference(self, serve):
        _enable(serve)
        result = await _invoke_collect({**QUERY, "callerRef": {"agentId": "hr-assistant"}})
        assert "hr-assistant" not in json.dumps(result)

    async def test_principal_and_label_come_from_the_resolved_profile_not_the_payload(self, serve):
        table = _enable(serve)
        analyst = ResolvedProfile(
            user_id="sub-analyst",
            email="analyst@example.com",
            resource_roles=[{"role": "data-analyst", "resourceUID": NS}],
        )
        with _as(analyst):
            await _invoke_collect({**QUERY, "profile": {"userId": "someone-else", "email": "boss@example.com"}})
        (item,) = await _written(table)
        assert item["principal"] == "sub-analyst"
        assert item["principalLabel"] == "analyst@example.com"


# ── What is stored, by outcome ──────────────────────────────────────────────


class TestBlockingOutcomes:
    async def test_an_answered_query(self, serve):
        table = _enable(serve)
        result = await _invoke_collect({**QUERY, "requestId": "req-ok"})

        (item,) = await _written(table)
        assert result["requestId"] == item["requestId"] == "req-ok"
        assert (item["status"], item["answeredBy"], item["mode"]) == ("ok", "tier2-sql", "standard")
        assert item["question"] == "return rate by region"
        assert item["namespaceId"] == NS
        assert item["answerPreview"] == "East 4.2%."
        assert item["totalMs"] == result["result"]["metadata"]["totalMs"]
        steps = _steps(item)
        assert [s["step"] for s in steps] == ["t1.metric_match", "t2.sql.generate"]
        assert steps[1]["detail"] == {"confidence": 0.86, "tables": ["orders"]}
        assert all(isinstance(s["atMs"], int) and s["atMs"] >= 0 for s in steps)
        assert "errorType" not in item
        # Rows are in the answer, never in the record.
        assert "0.042" not in json.dumps(item, default=str)

    async def test_the_statement_is_stored_even_though_the_response_withholds_it(self, serve):
        table = _enable(serve)
        result = await _invoke_collect(dict(QUERY))
        (item,) = await _written(table)
        assert "queryUsed" not in result["result"]
        assert item["sql"] == "SELECT region, rate FROM orders"

    @pytest.mark.parametrize(
        "visibility",
        [
            FULL_VISIBILITY,
            NO_VISIBILITY,
            SchemaVisibility(source=False, ontology=True),  # a service identity
            SchemaVisibility(source=True, ontology=False),
        ],
    )
    @pytest.mark.parametrize("stream", [False, True], ids=["non-streaming", "streaming"])
    async def test_the_record_says_which_schema_rights_the_asker_had(self, serve, visibility, stream):
        """The answer was scrubbed for exactly these rights, so they decide who may read the preview later."""
        table = _enable(serve)
        serve._orchestrator.schema_visibility.return_value = visibility
        await _invoke_collect({**QUERY, "stream": stream})
        (item,) = await _written(table)
        assert (item["askerViewSource"], item["askerViewOntology"]) == (visibility.source, visibility.ontology)

    async def test_deep_reasoning_and_partial(self, serve):
        table = _enable(serve)
        serve._orchestrator.resolve = _resolver(
            steps=(("agentic_session_start", "success", "why late?"), ("llm_synthesize", "success", None)),
            result=lambda trace: _result(trace, tier=3, execution_mode="deep-reasoning", partial=True, metadata={}),
        )
        await _invoke_collect({**QUERY, "options": {"mode": "deep-reasoning"}})
        (item,) = await _written(table)
        assert (item["mode"], item["answeredBy"], item["partial"]) == ("deep-reasoning", "deep-reasoning", True)

    @pytest.mark.parametrize(
        ("overrides", "answered_by"),
        [
            ({"tier": 1, "metadata": {}}, "tier1"),
            ({"tier": 2, "metadata": {"strategy": "ontop"}}, "tier2-vkg"),
            ({"tier": 2, "metadata": {"strategy": "nl_to_sparql"}}, "tier2-sparql"),
            ({"tier": 2, "metadata": {"strategy": "deep-reasoning"}}, "tier2-sql"),
            ({"tier": 3, "metadata": {}}, "tier3"),
        ],
    )
    async def test_answering_tier(self, serve, overrides, answered_by):
        table = _enable(serve)
        serve._orchestrator.resolve = _resolver(result=lambda trace: _result(trace, **overrides))
        await _invoke_collect(dict(QUERY))
        (item,) = await _written(table)
        assert item["answeredBy"] == answered_by

    async def test_a_timed_out_query_keeps_the_steps_that_finished(self, serve, monkeypatch):
        table = _enable(serve)
        monkeypatch.setattr(serve, "RESOLVE_TIMEOUT_S", 0.05)
        serve._orchestrator.resolve = _resolver(hang=True)

        result = await _invoke_collect(dict(QUERY))

        assert result["statusCode"] == 504
        assert set(result) == {"error", "message", "requestId", "statusCode", "metadata"}  # unchanged
        (item,) = await _written(table)
        assert (item["status"], item["errorType"], item["answeredBy"]) == ("timeout", "TimeoutError", "none")
        steps = _steps(item)
        assert [s["step"] for s in steps] == ["t1.metric_match", "t2.sql.generate", CLOSING_STEP]
        assert steps[-1] == {"step": CLOSING_STEP, "status": "timeout", "durationMs": 0, "atMs": item["totalMs"]}
        assert steps[1]["detail"] == {"confidence": 0.86, "tables": ["orders"]}
        assert item["totalMs"] == result["metadata"]["totalMs"]
        for absent in ("answerPreview", "sql"):
            assert absent not in item

    async def test_a_denied_query_stores_no_detail_at_all(self, serve):
        table = _enable(serve)
        serve._orchestrator.resolve = _resolver(steps=STEPS, raises=AccessDeniedError(f"table {SECRET_TABLE} denied"))

        result = await _invoke_collect(dict(QUERY))

        assert result["statusCode"] == 403
        (item,) = await _written(table)
        assert (item["status"], item["errorType"]) == ("denied", "AccessDeniedError")
        steps = _steps(item)
        assert [s["step"] for s in steps] == ["t1.metric_match", "t2.sql.generate", "t2.sql.firewall", CLOSING_STEP]
        assert [s["status"] for s in steps] == ["miss", "success", "denied", "denied"]
        assert all("detail" not in s for s in steps)
        text = json.dumps(item, default=str)
        assert SECRET_TABLE not in text
        assert "orders" not in text

    async def test_no_result(self, serve):
        table = _enable(serve)
        serve._orchestrator.resolve = _resolver(raises=NoResultError("No result for the requested tier", tier=2))
        result = await _invoke_collect(dict(QUERY))
        assert result["statusCode"] == 404
        (item,) = await _written(table)
        assert (item["status"], item["errorType"]) == ("no_result", "NoResultError")
        assert _steps(item)[-1]["step"] == CLOSING_STEP

    async def test_a_typed_serve_error_keeps_its_type_and_never_its_message(self, serve):
        table = _enable(serve)
        serve._orchestrator.resolve = _resolver(
            raises=QueryTranslationError(f"could not translate: column x of {SECRET_TABLE}")
        )
        result = await _invoke_collect(dict(QUERY))
        assert result["statusCode"] == 400
        (item,) = await _written(table)
        assert (item["status"], item["errorType"]) == ("error", "QueryTranslationError")
        assert SECRET_TABLE not in json.dumps(item, default=str)
        assert "could not translate" not in json.dumps(item, default=str)

    async def test_an_unexpected_exception_is_internal_error_without_its_text(self, serve):
        table = _enable(serve)
        account_text = "ClientError: role arn:" + "aws-cn" + ":iam::123456789012:role/x at 10.0.3.17"
        serve._orchestrator.resolve = _resolver(raises=RuntimeError(account_text))
        result = await _invoke_collect(dict(QUERY))
        assert result["statusCode"] == 500
        (item,) = await _written(table)
        assert (item["status"], item["errorType"]) == ("error", "InternalError")
        text = json.dumps(item, default=str)
        for fragment in ("123456789012", "10.0.3.17", "ClientError", "RuntimeError"):
            assert fragment not in text

    async def test_a_cancelled_non_streaming_query_leaves_a_cancelled_record_and_stays_cancelled(self, serve):
        """The caller of a non-streaming query went away (the request task is cancelled)."""
        table = _enable(serve)
        started = asyncio.Event()
        serve._orchestrator.resolve = _resolver(hang=True, started=started)

        task = asyncio.ensure_future(_invoke_collect({**QUERY, "entryHint": "api"}))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        (item,) = await _written(table)
        assert (item["entry"], item["status"], item["errorType"]) == ("api", "cancelled", "ClientDisconnected")
        assert [s["step"] for s in _steps(item)] == ["t1.metric_match", "t2.sql.generate", CLOSING_STEP]

    async def test_a_request_refused_before_resolution_has_no_record(self, serve):
        table = _enable(serve)
        assert (await _invoke_collect({"query": "", "namespace": NS}))["statusCode"] == 400
        assert (await _invoke_collect({"query": "q", "namespace": "bad namespace!"}))["statusCode"] == 400
        denied = (None, AccessDeniedError("not permitted to query this namespace").to_dict("r"))
        with patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=denied):
            assert (await _invoke_collect(dict(QUERY)))["statusCode"] == 403
        await asyncio.sleep(0.05)
        assert table.items == []

    async def test_one_record_per_query(self, serve):
        table = _enable(serve)
        for _ in range(3):
            await _invoke_collect(dict(QUERY))
        items = await _written(table, 3)
        assert len(items) == 3
        assert len({i["requestId"] for i in items}) == 3

    async def test_a_request_id_that_cannot_be_a_key_is_skipped_and_the_query_still_answers(self, serve):
        table = _enable(serve)
        result = await _invoke_collect({**QUERY, "requestId": "not a valid id!"})
        assert result["result"]["tier"] == 2
        await asyncio.sleep(0.05)
        assert table.items == []
        assert serve._query_trace_store.counters["skipped"] == 1


class TestStreamingOutcomes:
    @staticmethod
    def _events(results, kind):
        return [e for e in results if isinstance(e, dict) and e.get("type") == kind]

    async def test_an_answered_query_is_stored_before_the_done_event(self, serve):
        table = _enable(serve)
        order: list[str] = []
        original = table.put_item
        table.put_item = lambda Item: (order.append("put"), original(Item))[1]  # noqa: N803

        from coa_serve.main import invoke

        async for event in invoke({**QUERY, "stream": True}):
            if isinstance(event, dict) and event.get("type") == "done":
                order.append("done")

        assert order == ["put", "done"]
        (item,) = table.items
        assert (item["entry"], item["status"], item["answeredBy"]) == ("playground", "ok", "tier2-sql")
        assert [s["step"] for s in _steps(item)] == ["t1.metric_match", "t2.sql.generate"]
        # Stored with its detail although this (schema-blind) asker was streamed none.
        assert _steps(item)[1]["detail"] == {"confidence": 0.86, "tables": ["orders"]}
        assert "sessionId" not in item

    async def test_the_session_id_of_a_playground_session_is_stored(self, serve):
        table = _enable(serve)
        await _invoke_collect({**QUERY, "stream": True, "sessionId": "01JDXK4T6Q8Z3M5N7P9R2S4V6W"})
        (item,) = await _written(table)
        assert item["sessionId"] == "01JDXK4T6Q8Z3M5N7P9R2S4V6W"

    async def test_a_question_without_a_session_starts_one_and_stores_its_id(self, serve):
        """Serve hands out the id; the stream's events and the record carry the same one."""
        table = _enable(serve)
        events = await _invoke_collect({**QUERY, "stream": True, "profile": {"userId": "u-1"}})
        (item,) = await _written(table)
        (done,) = self._events(events, "done")
        assert done["sessionId"] == item["sessionId"]
        assert ID_PATTERN.fullmatch(item["sessionId"])

    @pytest.mark.parametrize(
        ("raises", "status", "error_type", "code"),
        [
            (AccessDeniedError("denied"), "denied", "AccessDeniedError", 403),
            (NoResultError("none", tier=3), "no_result", "NoResultError", 404),
            (QueryTranslationError("bad"), "error", "QueryTranslationError", 400),
            (RuntimeError("boom"), "error", "InternalError", 500),
        ],
    )
    async def test_failures(self, serve, raises, status, error_type, code):
        table = _enable(serve)
        serve._orchestrator.resolve = _resolver(steps=STEPS, raises=raises)

        results = await _invoke_collect({**QUERY, "stream": True})

        results = results if isinstance(results, list) else [results]
        (error,) = self._events(results, "error")
        assert error["payload"]["statusCode"] == code
        (item,) = await _written(table)
        assert (item["entry"], item["status"], item["errorType"]) == ("playground", status, error_type)
        steps = _steps(item)
        assert [s["step"] for s in steps][-1] == CLOSING_STEP
        assert len(steps) == 4
        if status == "denied":
            assert all("detail" not in s for s in steps)
            assert SECRET_TABLE not in json.dumps(item, default=str)

    async def test_timeout(self, serve, monkeypatch):
        table = _enable(serve)
        monkeypatch.setattr(serve, "RESOLVE_TIMEOUT_S", 0.05)
        serve._orchestrator.resolve = _resolver(hang=True)
        results = await _invoke_collect({**QUERY, "stream": True})
        results = results if isinstance(results, list) else [results]
        assert self._events(results, "error")[0]["payload"]["statusCode"] == 504
        (item,) = await _written(table)
        assert (item["status"], item["errorType"]) == ("timeout", "TimeoutError")
        assert [s["step"] for s in _steps(item)] == ["t1.metric_match", "t2.sql.generate", CLOSING_STEP]

    async def test_a_client_that_disconnects_leaves_a_cancelled_record_with_the_steps_so_far(self, serve):
        table = _enable(serve)
        started = asyncio.Event()
        serve._orchestrator.resolve = _resolver(hang=True, started=started)

        from coa_serve.main import invoke

        stream = invoke({**QUERY, "stream": True})
        first = await stream.__anext__()  # a step event: the query is running
        assert first is not None
        await started.wait()
        await stream.aclose()  # the client goes away

        (item,) = await _written(table)
        assert (item["entry"], item["status"], item["errorType"], item["answeredBy"]) == (
            "playground",
            "cancelled",
            "ClientDisconnected",
            "none",
        )
        assert [s["step"] for s in _steps(item)] == ["t1.metric_match", "t2.sql.generate", CLOSING_STEP]
        await asyncio.sleep(0.05)
        assert len(table.items) == 1


# ── The trace never hurts the query ─────────────────────────────────────────


def _strip_timing(result: dict) -> dict:
    copy = json.loads(json.dumps(result))
    copy.pop("requestId", None)
    copy.get("result", {}).get("metadata", {}).pop("totalMs", None)
    copy.get("metadata", {}).pop("totalMs", None)
    return copy


class TestTheRecordIsFiledUnderTheIdTheClientWasGiven:
    """The Playground links to the detail page with the ``requestId`` of its answer and the namespace it sent."""

    @staticmethod
    async def _stream(payload: dict) -> list[dict]:
        results = await _invoke_collect(payload)
        return results if isinstance(results, list) else [results]

    @pytest.mark.parametrize(
        "supplied", [None, "3f6b0c1e-2a4d-4e8a-9b1c-3d2e1f0a9b8c"], ids=["generated", "the web app's own uuid"]
    )
    async def test_streaming(self, serve, supplied):
        table = _enable(serve)
        payload = {**QUERY, "stream": True, **({"requestId": supplied} if supplied else {})}
        events = await self._stream(payload)
        (done,) = [e for e in events if e.get("type") == "done"]
        (item,) = await _written(table)
        assert item["requestId"] == done["requestId"]
        assert {e["requestId"] for e in events} == {item["requestId"]}  # every event of the stream carries it
        if supplied:
            assert item["requestId"] == supplied
        assert item["namespaceId"] == payload["namespace"] == NS
        assert item["sk"].endswith(f"#{item['requestId']}")
        assert item["pk"].startswith(f"NS#{NS}#D#")

    @pytest.mark.parametrize("supplied", [None, "3f6b0c1e-2a4d-4e8a-9b1c-3d2e1f0a9b8c"], ids=["generated", "supplied"])
    async def test_non_streaming(self, serve, supplied):
        table = _enable(serve)
        payload = {**QUERY, **({"requestId": supplied} if supplied else {})}
        result = await _invoke_collect(payload)
        (item,) = await _written(table)
        assert item["requestId"] == result["requestId"]
        if supplied:
            assert item["requestId"] == supplied
        assert item["namespaceId"] == NS

    @pytest.mark.parametrize("stream", [True, False], ids=["streaming", "non-streaming"])
    async def test_a_failed_query_too(self, serve, stream):
        table = _enable(serve)
        serve._orchestrator.resolve = _resolver(raises=NoResultError("none", tier=2))
        results = await self._stream({**QUERY, "stream": stream})
        returned = results[-1]["requestId"]
        (item,) = await _written(table)
        assert (item["requestId"], item["namespaceId"], item["status"]) == (returned, NS, "no_result")

    async def test_the_stored_record_is_found_again_by_that_id_and_namespace(self, serve):
        """End to end with a real (moto) table: ask in the Playground, open the trace with what came back."""
        import boto3
        from moto import mock_aws

        from .test_query_trace_store import TABLE, _create_table

        with mock_aws():
            _create_table()
            assert boto3.resource("dynamodb", region_name="us-east-1").Table(TABLE).item_count == 0
            serve._query_trace_store = QueryTraceStore(TABLE, region="us-east-1")
            events = await self._stream({**QUERY, "stream": True})
            (done,) = [e for e in events if e.get("type") == "done"]
            found = await serve._query_trace_store.get(NS, done["requestId"])
            assert found is not None
            assert found["question"] == QUERY["query"]
            assert await serve._query_trace_store.get("another-namespace", done["requestId"]) is None


class TestOneRecordPerQuery:
    """Whatever is called on a recorder after its record is written does nothing."""

    @staticmethod
    def _recorder(store):
        from coa_serve.query_trace_store import QueryTraceRecorder

        return QueryTraceRecorder(
            store, request_id="r-1", namespace_id=NS, entry="playground", subject="u", subject_label="u", question="q"
        )

    @staticmethod
    def _trace():
        from coa_serve.trace import TraceCollector

        trace = TraceCollector()
        trace.record("t1.metric_match", "miss", 1)
        return trace

    async def test_a_cancellation_after_the_answer_does_not_overwrite_the_ok_record(self, serve):
        """A streamed answer is recorded, then the request is cancelled while the turn is persisted."""
        table = _enable(serve)
        recorder = self._recorder(serve._query_trace_store)
        trace = self._trace()
        await recorder.answered(trace, _result(trace), total_ms=5, asker_visibility=FULL_VISIBILITY)
        recorder.abandoned(trace, total_ms=9)
        await recorder.failed(trace, status="error", error_type="InternalError", total_ms=9)
        await recorder.answered(trace, _result(trace), total_ms=9, asker_visibility=FULL_VISIBILITY)
        await asyncio.sleep(0.1)
        assert [(item["status"], item["totalMs"]) for item in table.items] == [("ok", 5)]

    async def test_a_statement_marked_as_not_to_be_kept_is_not_written(self, serve):
        """A metric's expression answered to an asker whose grant restricts tables or columns: the
        asker reads their own records back, so the history keeps the answer and not the text."""
        table = _enable(serve)
        kept, not_kept = self._recorder(serve._query_trace_store), self._recorder(serve._query_trace_store)
        not_kept._request_id = "r-2"
        trace = self._trace()
        await kept.answered(trace, _result(trace, tier=1), total_ms=5, asker_visibility=FULL_VISIBILITY)
        await not_kept.answered(
            trace, _result(trace, tier=1).without_kept_statement(), total_ms=5, asker_visibility=FULL_VISIBILITY
        )
        items = {item["requestId"]: item for item in await _written(table, 2)}
        assert items["r-1"]["sql"] == "SELECT region, rate FROM orders"
        assert "sql" not in items["r-2"]
        assert items["r-2"]["answeredBy"] == "tier1"

    async def test_an_asker_whose_rights_are_not_stated_is_recorded_as_holding_both(self, serve):
        """The conservative reading: the preview is then shown only to a viewer with both."""
        table = _enable(serve)
        for index, rights in enumerate((object(), None, MagicMock(spec=[]))):
            recorder = self._recorder(serve._query_trace_store)
            recorder._request_id = f"r-{index}"
            trace = self._trace()
            await recorder.answered(trace, _result(trace), total_ms=5, asker_visibility=rights)
        items = await _written(table, 3)
        assert [(i["askerViewSource"], i["askerViewOntology"]) for i in items] == [(True, True)] * 3

    @pytest.mark.parametrize("first", ["failed", "abandoned"])
    async def test_whichever_comes_first_is_the_record(self, serve, first):
        table = _enable(serve)
        recorder = self._recorder(serve._query_trace_store)
        trace = self._trace()
        if first == "failed":
            await recorder.failed(trace, status="timeout", error_type="TimeoutError", total_ms=5)
        else:
            recorder.abandoned(trace, total_ms=5)
        await recorder.answered(trace, _result(trace), total_ms=9, asker_visibility=FULL_VISIBILITY)
        recorder.abandoned(trace, total_ms=9)
        await asyncio.sleep(0.1)
        (item,) = await _written(table)
        assert len(table.items) == 1
        assert item["status"] == ("timeout" if first == "failed" else "cancelled")

    async def test_a_cancellation_while_the_session_is_touched_through_the_entrypoint(self, serve):
        """The same through invoke: the record is written, marking the session as recent is cancelled."""
        table = _enable(serve)

        async def touch(*_):
            raise asyncio.CancelledError

        with (
            patch("coa_serve.main._streaming_session", new_callable=AsyncMock, return_value=("sess-1", False, True)),
            patch("coa_serve.main._touch_session", side_effect=touch),
            contextlib.suppress(asyncio.CancelledError),
        ):
            await _invoke_collect({**QUERY, "stream": True})
        await asyncio.sleep(0.1)
        assert [item["status"] for item in table.items] == ["ok"]


class TestTheQueryIsUnaffected:
    async def test_the_response_is_the_same_with_and_without_the_store(self, serve):
        without = await _invoke_collect(dict(QUERY))
        _enable(serve)
        with_store = await _invoke_collect(dict(QUERY))
        assert _strip_timing(with_store) == _strip_timing(without)
        # No trace of the trace in the response.
        assert "atMs" not in json.dumps(with_store)

    @pytest.mark.parametrize(
        "failure",
        [
            ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "PutItem"),
            ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no table"}}, "PutItem"),
            ReadTimeoutError(endpoint_url="https://example.invalid"),
            RuntimeError("boom"),
        ],
    )
    async def test_a_failing_write_changes_nothing_for_the_caller(self, serve, failure):
        expected = await _invoke_collect(dict(QUERY))
        table = _enable(serve, _Table(fail=failure))

        result = await _invoke_collect(dict(QUERY))
        streamed = await _invoke_collect({**QUERY, "stream": True})

        assert _strip_timing(result) == _strip_timing(expected)
        assert [e for e in streamed if isinstance(e, dict) and e.get("type") == "done"]
        assert table.items == []
        counters = serve._query_trace_store.counters
        assert counters["written"] == 0
        assert counters["timeout"] + counters["failed"] == 2

    async def test_a_failing_write_does_not_turn_an_error_into_another_error(self, serve):
        _enable(serve, _Table(fail=RuntimeError("boom")))
        serve._orchestrator.resolve = _resolver(raises=NoResultError("none", tier=2))
        result = await _invoke_collect(dict(QUERY))
        assert (result["statusCode"], result["error"]) == (404, "NoResultError")

    async def test_a_stuck_write_delays_the_answer_by_the_wait_budget_at_most(self, serve):
        block = threading.Event()
        _enable(serve, _Table(block=block))
        try:
            started = time.perf_counter()
            result = await _invoke_collect(dict(QUERY))
            elapsed = time.perf_counter() - started
        finally:
            block.set()
        assert result["result"]["tier"] == 2
        assert elapsed < 1.0  # the 250 ms budget plus the test's own overhead; the table would hold 10 s
        assert serve._query_trace_store.counters["timeout"] == 1

    async def test_a_recorder_that_cannot_be_built_is_no_recorder(self, serve):
        _enable(serve)
        with patch("coa_serve.main.QueryTraceRecorder", side_effect=RuntimeError("boom")):
            result = await _invoke_collect(dict(QUERY))
        assert result["result"]["tier"] == 2

    async def test_a_recorder_that_raises_inside_is_swallowed(self, serve):
        _enable(serve)
        with patch("coa_serve.query_trace_store.answered_by_of", side_effect=RuntimeError("boom")):
            result = await _invoke_collect(dict(QUERY))
        assert result["result"]["tier"] == 2
