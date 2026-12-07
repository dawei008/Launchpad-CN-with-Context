# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``listQueryTraces`` and ``getQueryTrace``: who may read what, through the real entrypoint and real Cedar.

Interface: ``docs/cn/interfaces/query-trace-history.md`` sections 4 to 7.
The viewers are resolved by the shipped seed policies, not by stand-ins.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import boto3
import pytest
from coa_serve import query_trace_store as qts
from coa_serve.query_trace_actions import (
    Viewer,
    handle_get_query_trace,
    handle_list_query_traces,
    record_view,
    summary_view,
)
from coa_serve.query_trace_store import Position, QueryTraceInput, QueryTraceStore
from coa_serve.role_resolver import ResolvedProfile
from coa_serve.schema_visibility import FULL_VISIBILITY, NO_VISIBILITY, SchemaVisibility
from moto import mock_aws

from .test_main import _invoke_collect
from .test_main import config as config  # noqa: F401  (fixture)
from .test_main import orchestrator as orchestrator  # noqa: F401  (fixture: a real Orchestrator, real Cedar)

pytestmark = pytest.mark.unit

NS = "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c"
OTHER_NS = "11111111-2222-4333-8444-555555555555"
TABLE = "coa-test-query-traces"

ANALYST_A = "sub-analyst-a"
ANALYST_B = "sub-analyst-b"
SERVICE = "sub-service"
SECRET_TABLE = "salaries_restricted"


def _profile(
    user_id: str, *, role: str | None = None, namespace: str = NS, global_role: str | None = None, email: str = ""
):
    return ResolvedProfile(
        user_id=user_id,
        email=email,
        global_roles=[global_role] if global_role else [],
        resource_roles=[{"role": role, "resourceUID": namespace}] if role else [],
    )


# The viewers of section 6, as the grants table would resolve them.
ADMIN = _profile("sub-admin", global_role="platform-admin")
OWNER = _profile("sub-owner", role="namespace-owner")
MAINTAINER = _profile("sub-maintainer", role="namespace-maintainer")
STEWARD = _profile("sub-steward", role="data-steward")  # sees schema, does not manage
ANALYST = _profile(ANALYST_A, role="data-analyst", email="a@example.com")  # schema-blind, does not manage
OTHER_ANALYST = _profile(ANALYST_B, role="data-analyst")
SERVICE_IDENTITY = _profile(SERVICE, role="mcp-service-reader")
OWNER_ELSEWHERE = _profile("sub-owner-elsewhere", role="namespace-owner", namespace=OTHER_NS)

MANAGERS = [ADMIN, OWNER, MAINTAINER]


def _steps() -> list[dict]:
    return [
        {"step": "t1.metric_match", "status": "miss", "durationMs": 5, "atMs": 6},
        {
            "step": "t2.sql.generate",
            "status": "success",
            "durationMs": 900,
            "atMs": 950,
            "toolUsed": "bedrock",
            "detail": {"confidence": 0.86, "tables": ["orders", "returns"]},
        },
        {"step": "t2.sql.execute", "status": "success", "durationMs": 40, "atMs": 1000, "detail": {"rowCount": 4}},
    ]


def _record(request_id: str, *, minutes_ago: int, base: datetime | None = None, **overrides) -> QueryTraceInput:
    fields = {
        "request_id": request_id,
        "namespace_id": NS,
        "started_at": (base or datetime.now(UTC)) - timedelta(minutes=minutes_ago),
        "entry": "playground",
        "subject": ANALYST_A,
        "subject_label": "a@example.com",
        "question": f"question of {request_id}",
        "status": "ok",
        "total_ms": 1234,
        "steps": _steps(),
        "answered_by": "tier2-sql",
        "answer": "East 4.2%, from orders and returns.",
        "sql": "SELECT region FROM orders JOIN returns USING (order_id)",
    }
    fields.update(overrides)
    return QueryTraceInput(**fields)


CALLER_REF = {"agentId": "hr-assistant", "sessionId": "0f8f2c0e-6c1b-4a57-9f0e-2f1d3b4c5d6e", "turn": 3}


# One record of each kind the matrix needs. Newest first by ``minutes_ago``.
def _records(base: datetime) -> list[QueryTraceInput]:
    """The fixture records, timed from ``base`` (the moment the store fixture is built, not import time)."""
    return [
        _record("own-a", base=base, minutes_ago=1),
        _record("own-b", base=base, minutes_ago=2, subject=ANALYST_B, subject_label=ANALYST_B, entry="mcp"),
        _record(
            "service-1",
            base=base,
            minutes_ago=3,
            subject=SERVICE,
            subject_label=SERVICE,
            entry="mcp-service",
            # A service identity holds viewOntology and not viewSource.
            asker_view_source=False,
            asker_view_ontology=True,
            answer="East 4.2%.",
            sparql="SELECT ?r WHERE { ?r a <http://example.com/x#Region> }",
            sql=None,
            answered_by="tier2-sparql",
            # What the calling system said about its own side (section 5.4).
            caller_ref=dict(CALLER_REF),
        ),
        _record(
            "denied-a",
            base=base,
            minutes_ago=4,
            status="denied",
            error_type="AccessDeniedError",
            steps=[
                *_steps()[:2],
                {
                    "step": "t2.sql.firewall",
                    "status": "denied",
                    "durationMs": 1,
                    "atMs": 960,
                    "detail": {"reason": f"table '{SECRET_TABLE}' is not in the allow-list"},
                },
            ],
        ),
        _record(
            "timeout-b",
            base=base,
            minutes_ago=5,
            subject=ANALYST_B,
            subject_label=ANALYST_B,
            status="timeout",
            error_type="TimeoutError",
            entry="api",
        ),
        _record("elsewhere", base=base, minutes_ago=1, namespace_id=OTHER_NS, subject="sub-owner-elsewhere"),
    ]


IN_NS = ["own-a", "own-b", "service-1", "denied-a", "timeout-b"]


def _create_table():
    boto3.resource("dynamodb", region_name="us-east-1").create_table(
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
async def store():
    with mock_aws():
        _create_table()
        store = QueryTraceStore(TABLE, region="us-east-1")
        # The clock the records are timed from, so that a test's time window does
        # not depend on how long ago the module was imported.
        store.base_time = datetime.now(UTC)
        for record in _records(store.base_time):
            assert await store.write(record, wait_s=5) == "written"
        yield store


@pytest.fixture
def serve(config, orchestrator, store):  # noqa: F811
    """The serve module with a real orchestrator (real Cedar on the seed policies) and the seeded store."""
    import coa_serve.main as main_mod

    saved = (
        main_mod._config,
        main_mod._orchestrator,
        main_mod._session_metadata,
        main_mod._sources_registry,
        main_mod._query_trace_store,
    )
    main_mod._config = config
    main_mod._orchestrator = orchestrator
    main_mod._session_metadata = main_mod._sources_registry = None
    main_mod._query_trace_store = store
    # The deployment's configured service identity of the MCP endpoint.
    store.service_subjects = frozenset({SERVICE})
    with patch("coa_serve.main._ensure_initialized", new_callable=AsyncMock):
        yield main_mod
    (
        main_mod._config,
        main_mod._orchestrator,
        main_mod._session_metadata,
        main_mod._sources_registry,
        main_mod._query_trace_store,
    ) = saved


async def _call(viewer: ResolvedProfile | None, payload: dict) -> dict:
    """One action as ``viewer``: the admission gate is told who they are, everything after is real."""
    gate = AsyncMock(return_value=(viewer, None))
    with patch("coa_serve.main._authorize_namespace_access", gate):
        result = await _invoke_collect({"profile": {}, **payload})
    assert isinstance(result, dict)
    return result


async def _list(viewer, namespace: str = NS, **fields) -> dict:
    return await _call(viewer, {"action": "listQueryTraces", "namespace": namespace, **fields})


async def _get(viewer, request_id: str, namespace: str = NS) -> dict:
    return await _call(viewer, {"action": "getQueryTrace", "namespace": namespace, "traceRequestId": request_id})


def _ids(response: dict) -> list[str]:
    return [item["requestId"] for item in response["items"]]


# ── Who sees which records ──────────────────────────────────────────────────


class TestWhoSeesWhichRecords:
    @pytest.mark.parametrize("viewer", MANAGERS, ids=["admin", "owner", "maintainer"])
    async def test_a_manager_lists_every_record_of_the_namespace(self, serve, viewer):
        response = await _list(viewer)
        assert response["statusCode"] == 200
        assert response["scope"] == "namespace"
        assert _ids(response) == IN_NS
        assert response["nextToken"] is None
        assert response["retentionDays"] == 30
        # Who asked is shown to a manager.
        assert [item["principal"] for item in response["items"]] == [
            ANALYST_A,
            ANALYST_B,
            SERVICE,
            ANALYST_A,
            ANALYST_B,
        ]
        assert response["items"][0]["principalLabel"] == "a@example.com"

    @pytest.mark.parametrize("viewer", MANAGERS, ids=["admin", "owner", "maintainer"])
    @pytest.mark.parametrize("request_id", IN_NS)
    async def test_a_manager_opens_any_record_of_the_namespace(self, serve, viewer, request_id):
        response = await _get(viewer, request_id)
        assert response["statusCode"] == 200
        assert response["trace"]["requestId"] == request_id
        assert response["trace"]["namespaceId"] == NS

    @pytest.mark.parametrize(
        ("viewer", "own"),
        [(ANALYST, ["own-a", "denied-a"]), (OTHER_ANALYST, ["own-b", "timeout-b"]), (STEWARD, [])],
        ids=["analyst-a", "analyst-b", "steward"],
    )
    @pytest.mark.parametrize("fields", [{}, {"mine": True}, {"mine": False}], ids=["plain", "mine", "not-mine"])
    async def test_anyone_else_lists_their_own_records_and_no_other_record_is_read(self, serve, viewer, own, fields):
        """One's own records, read through the per-principal index."""
        table = serve._query_trace_store._read_table
        real_query = table.query
        calls: list[dict] = []

        def spy(**kwargs):
            calls.append(kwargs)
            return real_query(**kwargs)

        with patch.object(table, "query", side_effect=spy), patch.object(table, "get_item") as got:
            response = await _list(viewer, **fields)

        assert (response["statusCode"], response["scope"]) == (200, "own")
        assert _ids(response) == own
        assert response["nextToken"] is None
        # Only the viewer's own records were read: the count is theirs.
        assert response["scanned"] == len(own)
        # Who asked is not repeated to the asker.
        assert all("principal" not in item and "principalLabel" not in item for item in response["items"])
        # Every read went through the index, keyed by the subject the gate resolved.
        assert calls and all(call["IndexName"] == "principal-index" for call in calls)
        got.assert_not_called()

    async def test_a_non_managers_request_is_validated_like_anyone_elses(self, serve):
        response = await _list(ANALYST, **{"from": "not a date", "limit": -1})
        assert (response["statusCode"], response["error"]) == (400, "ValidationError")

    async def test_a_token_that_names_someone_elses_record_opens_nothing(self, serve):
        """A position is an upper bound inside the viewer's own records, wherever it came from."""
        day = serve._query_trace_store.base_time.strftime("%Y%m%d")
        stamp = serve._query_trace_store.base_time.strftime("%Y-%m-%dT00:00:00.000Z")
        token = Position(day, f"{stamp}#own-b").encode()

        response = await _list(ANALYST, nextToken=token)

        assert (response["statusCode"], response["scope"]) == (200, "own")
        assert set(_ids(response)) <= {"own-a", "denied-a"}
        assert "own-b" not in json.dumps(response)

    async def test_many_records_of_somebody_else_leave_no_trace_in_a_non_managers_answer(self, serve):
        """2,100 records of bob, alice lists.

        Read through the namespace's partition that would be items 0, scanned 2000, and
        a token whose position is one of bob's records (his request id and query time).
        """
        store = serve._query_trace_store
        base = store.base_time
        with store._write_table.batch_writer() as batch:
            for index in range(2100):
                record = _record(
                    f"bob-secret-{index}", base=base - timedelta(seconds=index), minutes_ago=10, subject="sub-bob"
                )
                batch.put_item(Item=qts.build_record(record))
        alice = _profile("sub-alice", role="data-analyst")

        response = await _list(alice)
        narrowed = await _list(
            alice,
            **{"from": (base - timedelta(minutes=30)).isoformat(), "to": (base - timedelta(minutes=10)).isoformat()},
        )

        for answer in (response, narrowed):
            assert (answer["statusCode"], answer["scope"]) == (200, "own")
            assert (answer["items"], answer["nextToken"], answer["scanned"]) == ([], None, 0)
            assert "bob" not in json.dumps(answer)
        # Her own records are found among them, and they are all that was read.
        for index in range(3):
            record = _record(
                f"alice-{index}", base=base - timedelta(seconds=index), minutes_ago=11, subject="sub-alice"
            )
            assert await store.write(record, wait_s=5) == "written"
        own = await _list(alice)
        assert (_ids(own), own["scanned"], own["nextToken"]) == (["alice-0", "alice-1", "alice-2"], 3, None)
        assert "bob" not in json.dumps(own)
        # The same listing by a manager does stop at the read bound, with a token: that is theirs to see.
        owner = await _list(OWNER, questionContains="nothing matches this")
        assert (owner["items"], owner["scanned"]) == ([], 2000)
        assert (
            Position.decode(owner["nextToken"])
            .sort_key.split("#")[1]
            .startswith(("bob-secret-", "own-", "service-", "alice-"))
        )

    async def test_mine_true_narrows_a_manager(self, serve):
        assert _ids(await _list(OWNER, mine=True)) == []
        with patch.object(qts, "LIST_MAX_RECORDS_READ", 2000):
            owner_as_asker = _profile(ANALYST_A, role="namespace-owner")
            response = await _list(owner_as_asker, mine=True)
        assert response["scope"] == "namespace"
        assert _ids(response) == ["own-a", "denied-a"]

    @pytest.mark.parametrize(
        ("viewer", "request_id", "status"),
        [
            (ANALYST, "own-a", 200),
            (ANALYST, "denied-a", 200),
            (ANALYST, "own-b", 404),
            (ANALYST, "service-1", 404),
            (ANALYST, "timeout-b", 404),
            (OTHER_ANALYST, "own-b", 200),
            (OTHER_ANALYST, "own-a", 404),
            (STEWARD, "own-a", 404),
            (STEWARD, "service-1", 404),
        ],
    )
    async def test_anyone_else_opens_only_their_own(self, serve, viewer, request_id, status):
        response = await _get(viewer, request_id)
        assert response["statusCode"] == status
        if status == 404:
            assert response["error"] == "QueryTraceNotFound"
            assert "trace" not in response

    async def test_someone_elses_record_and_a_missing_one_get_the_same_answer(self, serve):
        theirs = await _get(ANALYST, "own-b")
        missing = await _get(ANALYST, "no-such-request")
        for response in (theirs, missing):
            response.pop("requestId")
        assert theirs == missing

    @pytest.mark.parametrize("action", ["listQueryTraces", "getQueryTrace"])
    async def test_a_service_identity_is_refused(self, serve, action):
        response = await _call(SERVICE_IDENTITY, {"action": action, "namespace": NS, "traceRequestId": "service-1"})
        assert (response["statusCode"], response["error"]) == (403, "AccessDeniedError")
        assert "items" not in response
        assert "trace" not in response

    async def test_a_service_identity_that_also_manages_still_manages(self, serve):
        both = ResolvedProfile(user_id=SERVICE, resource_roles=[{"role": "namespace-owner", "resourceUID": NS}])
        assert _ids(await _list(both)) == IN_NS

    @pytest.mark.parametrize("role", ["mcp-service-reader", "ontology-analyst"])
    async def test_a_person_granted_the_services_role_sees_their_own_history(self, serve, role):
        """A person is not a service identity because of a role: the grant does not close their history."""
        person = _profile(ANALYST.user_id, role=role)
        response = await _list(person)
        assert response.get("statusCode") != 403
        assert response["scope"] == "own"
        assert _ids(response) == _ids(await _list(ANALYST))

    async def test_a_configured_service_identity_is_refused_whatever_it_is_granted(self, serve):
        response = await _list(_profile(SERVICE, role="data-analyst"))
        assert (response["statusCode"], response["error"]) == (403, "AccessDeniedError")

    @pytest.mark.parametrize("action", ["listQueryTraces", "getQueryTrace"])
    async def test_a_caller_without_an_identity_is_refused(self, serve, action):
        nobody = ResolvedProfile(user_id="")
        response = await _call(nobody, {"action": action, "namespace": NS, "traceRequestId": "own-a"})
        assert response["statusCode"] == 403

    async def test_an_owner_of_another_namespace_is_a_stranger_here(self, serve):
        # Admitted by the stand-in gate; the real gate would already have refused them.
        response = await _list(OWNER_ELSEWHERE)
        assert response["scope"] == "own"
        assert response["items"] == []
        assert (await _get(OWNER_ELSEWHERE, "own-a"))["statusCode"] == 404

    @pytest.mark.parametrize(
        "viewer", [ADMIN, _profile("sub-owner-elsewhere", role="namespace-owner", namespace=OTHER_NS)]
    )
    async def test_a_record_of_another_namespace_is_not_reachable_through_this_one(self, serve, viewer):
        assert (await _get(viewer, "elsewhere", namespace=NS))["statusCode"] == 404
        assert "elsewhere" not in _ids(await _list(viewer, namespace=NS))
        # ...and is there under its own namespace, for someone who manages that one.
        response = await _get(viewer, "elsewhere", namespace=OTHER_NS)
        assert response["trace"]["namespaceId"] == OTHER_NS

    async def test_roles_in_the_payload_are_not_rights(self, serve):
        spoofed = {
            "userId": "sub-admin",
            "globalRoles": ["platform-admin"],
            "resourceRoles": [{"role": "namespace-owner", "resourceUID": NS}],
        }
        response = await _call(ANALYST, {"action": "listQueryTraces", "namespace": NS, "profile": spoofed})
        assert response["scope"] == "own"
        assert _ids(response) == ["own-a", "denied-a"]
        opened = await _call(
            ANALYST, {"action": "getQueryTrace", "namespace": NS, "traceRequestId": "own-b", "profile": spoofed}
        )
        assert opened["statusCode"] == 404

    @pytest.mark.parametrize("action", ["listQueryTraces", "getQueryTrace"])
    async def test_not_admitted_to_the_namespace_is_403_before_anything_is_read(self, serve, action):
        from coa_serve.exceptions import AccessDeniedError

        denied = (None, AccessDeniedError("not permitted to query this namespace").to_dict("r"))
        with (
            patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=denied),
            patch.object(serve._query_trace_store, "list", new_callable=AsyncMock) as listed,
            patch.object(serve._query_trace_store, "find", new_callable=AsyncMock) as got,
        ):
            response = await _invoke_collect({"action": action, "namespace": NS, "traceRequestId": "own-a"})
        assert response["statusCode"] == 403
        listed.assert_not_called()
        got.assert_not_called()

    async def test_the_real_admission_gate_runs_for_these_actions(self, serve):
        """No stand-in gate at all: a principal with no grant is refused by Cedar itself."""
        import coa_serve.main as main_mod

        from .test_main import _REAL_ADMISSION_GATE

        stranger = ResolvedProfile(
            user_id="sub-stranger", resource_roles=[{"role": "data-analyst", "resourceUID": OTHER_NS}]
        )
        with (
            patch("coa_serve.main._authorize_namespace_access", _REAL_ADMISSION_GATE),
            patch("coa_serve.main.resolve_profile", return_value=stranger),
            patch.object(main_mod._query_trace_store, "list", new_callable=AsyncMock) as listed,
        ):
            response = await _invoke_collect(
                {"action": "listQueryTraces", "namespace": NS, "profile": {"userId": "sub-stranger"}}
            )
        assert response["statusCode"] == 403
        listed.assert_not_called()


# ── What of a record a viewer sees ──────────────────────────────────────────


class TestWhatAViewerSees:
    async def test_full_visibility_sees_the_whole_record(self, serve):
        response = await _get(OWNER, "own-a")
        trace = response["trace"]
        assert response["withheld"] == []
        assert trace["sql"] == "SELECT region FROM orders JOIN returns USING (order_id)"
        assert trace["answerPreview"] == "East 4.2%, from orders and returns."
        assert trace["steps"] == _steps()
        assert (trace["principal"], trace["principalLabel"]) == (ANALYST_A, "a@example.com")
        assert trace["schemaVersion"] == 1
        assert trace["expiresAt"].endswith(".000Z")
        assert datetime.fromisoformat(trace["expiresAt"]) - datetime.fromisoformat(trace["ts"]) > timedelta(
            days=29, hours=23
        )
        assert (trace["totalMs"], trace["stepCount"], trace["truncated"]) == (1234, 3, False)
        # Nothing internal leaves the store.
        for internal in ("pk", "sk", "ttl", "questionLower", "askerViewSource", "askerViewOntology"):
            assert internal not in trace
        json.dumps(response)  # plain JSON: no Decimal

    async def test_a_schema_blind_asker_sees_their_own_record_without_schema(self, serve):
        """The data-analyst role holds neither viewSource nor viewOntology."""
        response = await _get(ANALYST, "own-a")
        trace = response["trace"]
        # This record was stored for an asker who could see schema at the time; today they cannot.
        assert response["withheld"] == ["steps.detail", "sql", "answerPreview"]
        assert "sql" not in trace
        assert "answerPreview" not in trace
        assert all("detail" not in step for step in trace["steps"])
        # Names, statuses and timings stay, as on the live path.
        assert [(s["step"], s["status"], s["durationMs"], s["atMs"]) for s in trace["steps"]] == [
            ("t1.metric_match", "miss", 5, 6),
            ("t2.sql.generate", "success", 900, 950),
            ("t2.sql.execute", "success", 40, 1000),
        ]
        assert trace["steps"][1]["toolUsed"] == "bedrock"
        assert trace["question"] == "question of own-a"
        text = json.dumps(response)
        assert "orders" not in text
        assert "returns" not in text

    async def test_an_answer_written_for_an_asker_with_one_right_is_not_shown_to_a_viewer_with_neither(self, serve):
        """The asker held viewOntology only (a service identity, or a person who was an
        ontology-analyst at the time), so the answer may name classes."""
        # The record's subject, now without either right and no longer one of the deployment's
        # service identities (those are refused before any record is looked at).
        serve._query_trace_store.service_subjects = frozenset()
        blind = _profile(SERVICE, role="data-analyst")
        response = await _get(blind, "service-1")
        assert "answerPreview" not in response["trace"]
        assert response["withheld"] == ["steps.detail", "sparql", "answerPreview"]

    @pytest.mark.parametrize(
        ("asker", "viewer", "shown"),
        [
            # (asker source, asker ontology), (viewer source, viewer ontology)
            ((False, False), (False, False), True),
            ((False, False), (True, True), True),
            ((False, True), (False, False), False),
            ((False, True), (True, False), False),
            ((False, True), (False, True), True),
            ((True, False), (False, True), False),
            ((True, False), (True, False), True),
            ((True, True), (True, False), False),
            ((True, True), (False, True), False),
            ((True, True), (True, True), True),
        ],
    )
    def test_the_answer_is_shown_to_a_viewer_who_holds_every_right_the_asker_held(self, asker, viewer, shown):
        item = qts.build_record(
            _record("r", minutes_ago=1, asker_view_source=asker[0], asker_view_ontology=asker[1], sql=None)
        )
        view, held = record_view(item, SchemaVisibility(source=viewer[0], ontology=viewer[1]))
        assert ("answerPreview" in view) is shown
        assert ("answerPreview" in held) is (not shown)

    @pytest.mark.parametrize(
        ("missing", "viewer", "sees_it"),
        [
            ("askerViewSource", SchemaVisibility(source=False, ontology=True), False),
            ("askerViewSource", SchemaVisibility(source=True, ontology=False), True),
            ("askerViewOntology", SchemaVisibility(source=True, ontology=False), False),
            ("askerViewOntology", SchemaVisibility(source=False, ontology=True), True),
        ],
    )
    def test_each_missing_asker_right_is_read_as_held(self, missing, viewer, sees_it):
        """A record that says the asker lacked one right and says nothing of the other."""
        item = qts.build_record(
            _record("r", minutes_ago=1, sql=None, asker_view_source=False, asker_view_ontology=False)
        )
        del item[missing]
        assert ("answerPreview" in record_view(item, viewer)[0]) is sees_it

    def test_a_record_that_does_not_say_what_the_asker_held_is_treated_as_written_for_both_rights(self):
        item = qts.build_record(_record("r", minutes_ago=1, sql=None))
        for key in ("askerViewSource", "askerViewOntology"):
            del item[key]
        assert "answerPreview" not in record_view(item, SchemaVisibility(source=True, ontology=False))[0]
        assert "answerPreview" in record_view(item, FULL_VISIBILITY)[0]

    @pytest.mark.parametrize(
        ("visibility", "fields", "withheld"),
        [
            (FULL_VISIBILITY, {"sql", "sparql", "answerPreview", "detail"}, []),
            (SchemaVisibility(source=True, ontology=False), {"sql"}, ["steps.detail", "sparql", "answerPreview"]),
            (SchemaVisibility(source=False, ontology=True), {"sparql"}, ["steps.detail", "sql", "answerPreview"]),
            (NO_VISIBILITY, set(), ["steps.detail", "sql", "sparql", "answerPreview"]),
        ],
    )
    def test_each_right_opens_its_own_part(self, visibility, fields, withheld):
        item = qts.build_record(_record("both", minutes_ago=1, sparql="SELECT ?x {}"))
        view, held = record_view(item, visibility)
        assert held == withheld
        assert ("sql" in view) is ("sql" in fields)
        assert ("sparql" in view) is ("sparql" in fields)
        assert ("answerPreview" in view) is ("answerPreview" in fields)
        assert any("detail" in s for s in view["steps"]) is ("detail" in fields)

    def test_withheld_names_only_what_the_record_has(self):
        plain = qts.build_record(_record("plain", minutes_ago=1, sql=None, answer=None, steps=[_steps()[0]]))
        view, held = record_view(plain, NO_VISIBILITY)
        assert held == []
        assert view["steps"] == [_steps()[0]]

    @pytest.mark.parametrize("viewer", [OWNER, ANALYST], ids=["owner", "the asker"])
    async def test_a_denied_query_has_no_detail_for_anyone(self, serve, viewer):
        response = await _get(viewer, "denied-a")
        trace = response["trace"]
        assert (trace["status"], trace["errorType"], trace["answeredBy"]) == ("denied", "AccessDeniedError", "none")
        assert [s["step"] for s in trace["steps"]] == [
            "t1.metric_match",
            "t2.sql.generate",
            "t2.sql.firewall",
            "query.aborted",
        ]
        assert all("detail" not in s for s in trace["steps"])
        assert "steps.detail" not in response["withheld"]
        assert SECRET_TABLE not in json.dumps(response)
        for absent in ("sql", "answerPreview"):
            assert absent not in trace

    async def test_absent_not_empty(self, serve):
        """A field the viewer may not see, or the record does not have, is left out: never null or ''."""
        for viewer, request_id in ((OWNER, "timeout-b"), (ANALYST, "own-a"), (OWNER, "service-1")):
            response = await _get(viewer, request_id)

            def walk(value):
                if isinstance(value, dict):
                    for key, inner in value.items():
                        assert inner is not None and inner != "", key
                        walk(inner)
                elif isinstance(value, list):
                    for inner in value:
                        walk(inner)

            walk(response["trace"])
            assert isinstance(response["withheld"], list)
            assert isinstance(response["trace"]["steps"], list)

    async def test_summary_fields(self, serve):
        items = {item["requestId"]: item for item in (await _list(OWNER))["items"]}
        assert set(items["own-a"]) == {
            "requestId",
            "namespaceId",
            "ts",
            "entry",
            "principal",
            "principalLabel",
            "mode",
            "answeredBy",
            "status",
            "totalMs",
            "stepCount",
            "truncated",
            "question",
        }
        assert items["timeout-b"]["errorType"] == "TimeoutError"
        assert items["timeout-b"]["answeredBy"] == "none"
        assert items["service-1"]["entry"] == "mcp-service"
        assert items["own-a"]["ts"].endswith("Z") and len(items["own-a"]["ts"]) == 24
        json.dumps(items)

    async def test_the_callers_reference_is_returned_as_stored_in_the_list_and_in_the_record(self, serve):
        items = {item["requestId"]: item for item in (await _list(OWNER))["items"]}
        assert items["service-1"]["callerRef"] == CALLER_REF
        assert type(items["service-1"]["callerRef"]["turn"]) is int  # not a DynamoDB number
        for request_id in ("own-a", "own-b", "denied-a", "timeout-b"):
            assert "callerRef" not in items[request_id]
        opened = await _get(OWNER, "service-1")
        assert opened["trace"]["callerRef"] == CALLER_REF
        assert "callerRef" not in (await _get(OWNER, "own-a"))["trace"]
        json.dumps(opened)

    @pytest.mark.parametrize("visibility", [FULL_VISIBILITY, NO_VISIBILITY])
    def test_the_callers_reference_is_a_label_not_schema_it_is_never_withheld(self, visibility):
        item = qts.build_record(_record("r", minutes_ago=1, caller_ref=dict(CALLER_REF)))
        view, withheld = record_view(item, visibility)
        assert view["callerRef"] == CALLER_REF
        assert "callerRef" not in withheld

    @pytest.mark.parametrize(
        ("stored", "returned"),
        [
            # A table item that did not come through the writer is checked like a request.
            ({"agentId": "a b", "turn": Decimal(2)}, {"turn": 2}),
            ({"agentId": "arn:" + "aws-cn" + ":iam::" + "123456789012" + ":root"}, None),
            ({"agentId": "a-1", "extra": "x"}, {"agentId": "a-1"}),
            ("hr-assistant", None),
            ({}, None),
            ({"turn": Decimal("2.5")}, None),
        ],
    )
    def test_a_stored_reference_passes_the_same_check_when_it_is_read(self, stored, returned):
        item = qts.build_record(_record("r", minutes_ago=1))
        item["callerRef"] = stored
        for view in (record_view(item, FULL_VISIBILITY)[0], summary_view(item, with_principal=True)):
            assert view.get("callerRef") == returned

    async def test_the_reference_opens_nothing_for_someone_who_names_it(self, serve):
        """It is never compared with the viewer: another analyst does not get a record by its agent or session."""
        for viewer in (ANALYST, OTHER_ANALYST):
            response = await _call(
                viewer,
                {
                    "action": "getQueryTrace",
                    "namespace": NS,
                    "traceRequestId": "service-1",
                    "callerRef": dict(CALLER_REF),
                },
            )
            assert response["statusCode"] == 404
            listed = await _list(viewer, callerRef=dict(CALLER_REF))
            assert listed["scope"] == "own"
            assert "service-1" not in _ids(listed)


class TestOwnList:
    """A person's own records, through ``principal-index`` (contract sections 4.3 and 6)."""

    async def test_paging_by_token_until_null(self, serve):
        seen: list[str] = []
        token = None
        for _ in range(10):
            response = await _list(ANALYST, limit=1, nextToken=token)
            seen.extend(_ids(response))
            token = response["nextToken"]
            if token is None:
                break
            # The position is the last record returned, one of the viewer's own.
            assert Position.decode(token).sort_key.split("#")[1] in ("own-a", "denied-a")
        assert seen == ["own-a", "denied-a"]

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({"status": "denied"}, ["denied-a"]),
            ({"status": "ok"}, ["own-a"]),
            ({"entry": "mcp"}, []),
            ({"answeredBy": "tier2-sql"}, ["own-a"]),
            ({"questionContains": "OWN-A"}, ["own-a"]),
            ({"questionContains": "own-b"}, []),
        ],
        ids=["denied", "ok", "entry", "answered-by", "question", "someone-elses-question"],
    )
    async def test_filters(self, serve, fields, expected):
        assert _ids(await _list(ANALYST, **fields)) == expected

    async def test_the_time_range(self, serve):
        base = serve._query_trace_store.base_time
        response = await _list(
            ANALYST,
            **{"from": (base - timedelta(minutes=5)).isoformat(), "to": (base - timedelta(minutes=3)).isoformat()},
        )
        assert _ids(response) == ["denied-a"]

    async def test_a_record_of_theirs_in_another_namespace_is_not_listed_here(self, serve):
        store = serve._query_trace_store
        elsewhere = _record("own-a-elsewhere", base=store.base_time, minutes_ago=1, namespace_id=OTHER_NS)
        assert await store.write(elsewhere, wait_s=5) == "written"

        here = await _list(ANALYST)

        assert _ids(here) == ["own-a", "denied-a"]
        assert OTHER_NS not in json.dumps(here)

    async def test_a_read_that_stops_at_the_bound_goes_on_where_it_stopped(self, serve):
        store = serve._query_trace_store
        for index in range(5):
            record = _record(f"more-{index}", base=store.base_time - timedelta(seconds=index), minutes_ago=20)
            assert await store.write(record, wait_s=5) == "written"
        everything = ["own-a", "denied-a", *(f"more-{index}" for index in range(5))]

        seen: list[str] = []
        token = None
        with patch.object(qts, "LIST_MAX_RECORDS_READ", 2), patch.object(qts, "_LIST_QUERY_PAGE", 2):
            for _ in range(20):
                response = await _list(ANALYST, nextToken=token)
                assert response["statusCode"] == 200
                seen.extend(_ids(response))
                token = response["nextToken"]
                if token is None:
                    break
        assert seen == everything

    async def test_another_failure_of_the_read_is_still_a_502(self, serve):
        from botocore.exceptions import ClientError

        throttled = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "x"}}, "Query")
        with patch.object(serve._query_trace_store._read_table, "query", side_effect=throttled):
            response = await _list(ANALYST)
        assert (response["statusCode"], response["error"]) == (502, "DataSourceUnavailableError")

    def test_the_stack_declares_the_index_with_the_attributes_a_list_row_needs(self):
        """The index is created by the serve stack; a row attribute it does not project would be missing."""
        import re
        from pathlib import Path

        stack = Path(__file__).parents[4] / "infra" / "lib" / "stacks" / "services" / "serve-stack.ts"
        text = stack.read_text(encoding="utf-8")
        declared = re.search(r'indexName: "principal-index",.*?nonKeyAttributes: \[(.*?)\]', text, flags=re.DOTALL)
        assert declared, "serve-stack.ts does not declare principal-index"
        assert re.findall(r'"([A-Za-z]+)"', declared.group(1)) == list(qts.OWN_INDEX_ATTRIBUTES)


# ── Filters, paging, validation ─────────────────────────────────────────────


class TestListRequest:
    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            ({"entry": "mcp-service"}, ["service-1"]),
            ({"entry": "playground"}, ["own-a", "denied-a"]),
            ({"status": "denied"}, ["denied-a"]),
            ({"status": "timeout", "entry": "api"}, ["timeout-b"]),
            ({"answeredBy": "tier2-sparql"}, ["service-1"]),
            ({"answeredBy": "none"}, ["denied-a", "timeout-b"]),
            ({"questionContains": "  QUESTION OF OWN  "}, ["own-a", "own-b"]),
            ({"questionContains": "service"}, ["service-1"]),
            (
                {
                    "entry": None,
                    "status": None,
                    "answeredBy": None,
                    "questionContains": None,
                    "mine": None,
                    "nextToken": None,
                },
                IN_NS,
            ),
        ],
    )
    async def test_filters(self, serve, fields, expected):
        response = await _list(OWNER, **fields)
        assert response["statusCode"] == 200
        assert _ids(response) == expected

    async def test_paging_by_token_until_null(self, serve):
        seen: list[str] = []
        token = None
        for _ in range(10):
            response = await _list(OWNER, limit=2, nextToken=token)
            seen.extend(_ids(response))
            token = response["nextToken"]
            if token is None:
                break
            assert isinstance(token, str)
        assert seen == IN_NS

    async def test_the_time_range(self, serve):
        now = serve._query_trace_store.base_time
        response = await _list(
            OWNER,
            **{
                "from": (now - timedelta(minutes=4, seconds=30)).isoformat(),
                "to": (now - timedelta(minutes=2, seconds=30)).isoformat(),
            },
        )
        assert _ids(response) == ["service-1", "denied-a"]

    async def test_a_zone_offset_is_understood(self, serve):
        now = datetime.now(UTC)
        east8 = (now + timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%S") + "+08:00"
        assert _ids(await _list(OWNER, to=east8)) == IN_NS
        assert _ids(await _list(OWNER, to=now.strftime("%Y-%m-%dT%H:%M:%S.000Z"))) == IN_NS

    async def test_a_range_wider_than_the_retention_is_narrowed_not_refused(self, serve):
        response = await _list(OWNER, **{"from": "2020-01-01T00:00:00Z", "to": "2099-01-01T00:00:00Z"})
        assert _ids(response) == IN_NS
        assert response["scanned"] == len(IN_NS)

    async def test_a_range_entirely_before_the_retention_is_empty(self, serve):
        response = await _list(OWNER, **{"from": "2020-01-01T00:00:00Z", "to": "2020-01-02T00:00:00Z"})
        assert (response["statusCode"], response["items"], response["nextToken"]) == (200, [], None)

    @pytest.mark.parametrize(
        ("fields", "bad"),
        [
            ({"from": "yesterday"}, "from"),
            ({"from": "2026-11-30T00:00:00"}, "from"),  # no zone
            ({"to": 1764460800}, "to"),
            ({"to": "2026-11-30"}, "to"),
            ({"from": "2026-11-30T10:00:00Z", "to": "2026-11-30T09:00:00Z"}, "from"),
            ({"entry": "launchpad"}, "entry"),
            ({"entry": ["mcp"]}, "entry"),
            ({"status": "OK"}, "status"),
            ({"answeredBy": "tier2"}, "answeredBy"),
            ({"questionContains": "   "}, "questionContains"),
            ({"questionContains": "x" * 201}, "questionContains"),
            ({"questionContains": 5}, "questionContains"),
            ({"mine": "true"}, "mine"),
            ({"limit": 0}, "limit"),
            ({"limit": 101}, "limit"),
            ({"limit": "50"}, "limit"),
            ({"limit": True}, "limit"),
            ({"nextToken": "garbage"}, "nextToken"),
            ({"nextToken": 5}, "nextToken"),
            ({"nextToken": Position("19990101").encode()}, "nextToken"),
            (
                {"nextToken": Position(datetime.now(UTC).strftime("%Y%m%d"), "2020-01-01T00:00:00.000Z#x").encode()},
                "nextToken",
            ),
        ],
    )
    async def test_invalid_fields(self, serve, fields, bad):
        response = await _list(OWNER, **fields)
        assert (response["statusCode"], response["error"]) == (400, "ValidationError")
        assert response["details"][0]["field"] == bad
        assert "items" not in response

    async def test_limit_bounds_are_accepted(self, serve):
        assert len((await _list(OWNER, limit=1))["items"]) == 1
        assert len((await _list(OWNER, limit=100))["items"]) == len(IN_NS)

    async def test_the_store_being_down_is_a_retryable_502_without_its_message(self, serve):
        boom = RuntimeError("arn:" + "aws-cn" + ":dynamodb:cn-northwest-1:123456789012:table/x unreachable")
        with patch.object(serve._query_trace_store, "list", new_callable=AsyncMock, side_effect=boom):
            listed = await _list(OWNER)
        with patch.object(serve._query_trace_store, "find", new_callable=AsyncMock, side_effect=boom):
            opened = await _get(OWNER, "own-a")
        for response in (listed, opened):
            assert (response["statusCode"], response["error"]) == (502, "DataSourceUnavailableError")
            assert response["message"] == "Unable to read query traces"
            assert "123456789012" not in json.dumps(response)


class TestNavigationProbe:
    """How the web app learns whether to show the page for a namespace (contract section 4.4)."""

    @pytest.mark.parametrize(
        ("viewer", "scope"),
        [(ADMIN, "namespace"), (OWNER, "namespace"), (MAINTAINER, "namespace"), (STEWARD, "own"), (ANALYST, "own")],
        ids=["admin", "owner", "maintainer", "steward", "analyst"],
    )
    async def test_scope_only_answers_the_scope_without_touching_the_table(self, serve, viewer, scope):
        with (
            patch.object(serve._query_trace_store, "list", new_callable=AsyncMock) as listed,
            patch.object(serve._query_trace_store._read_table, "query") as queried,
        ):
            response = await _list(viewer, scopeOnly=True)
        assert response == {
            "scope": scope,
            "retentionDays": 30,
            "requestId": response["requestId"],
            "statusCode": 200,
        }
        listed.assert_not_called()
        queried.assert_not_called()

    async def test_scope_only_ignores_the_other_fields_and_validates_its_own_type(self, serve):
        response = await _list(OWNER, scopeOnly=True, limit=5000, nextToken="garbage")
        assert (response["statusCode"], response["scope"]) == (200, "namespace")
        assert _ids(await _list(OWNER, scopeOnly=False)) == IN_NS
        assert _ids(await _list(OWNER, scopeOnly=None)) == IN_NS
        bad = await _list(OWNER, scopeOnly="true")
        assert (bad["statusCode"], bad["details"]) == (400, [{"field": "scopeOnly", "type": "bool_type"}])

    async def test_scope_only_is_refused_like_the_list_itself(self, serve):
        from coa_serve.exceptions import AccessDeniedError

        assert (await _list(SERVICE_IDENTITY, scopeOnly=True))["statusCode"] == 403
        denied = (None, AccessDeniedError("not permitted to query this namespace").to_dict("r"))
        with patch("coa_serve.main._authorize_namespace_access", new_callable=AsyncMock, return_value=denied):
            response = await _invoke_collect({"action": "listQueryTraces", "namespace": NS, "scopeOnly": True})
        assert (response["statusCode"], response["error"]) == (403, "AccessDeniedError")
        assert "scope" not in response
        serve._query_trace_store = None
        assert (await _list(OWNER, scopeOnly=True))["error"] == "QueryTraceHistoryDisabled"

    @pytest.mark.parametrize(("viewer", "scope"), [(OWNER, "namespace"), (ANALYST, "own")], ids=["owner", "analyst"])
    async def test_a_list_with_from_equal_to_to_is_accepted_and_reads_next_to_nothing(self, serve, viewer, scope):
        """The probe the web app sends: limit 1, from == to == now."""
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.") + f"{datetime.now(UTC).microsecond // 1000:03d}Z"
        calls: list[dict] = []
        real_query = serve._query_trace_store._read_table.query

        def spy(**kwargs):
            calls.append(kwargs)
            return real_query(**kwargs)

        with patch.object(serve._query_trace_store._read_table, "query", side_effect=spy):
            response = await _list(viewer, limit=1, nextToken=None, **{"from": now, "to": now})
        assert response["statusCode"] == 200
        assert (response["scope"], response["items"], response["nextToken"], response["scanned"]) == (
            scope,
            [],
            None,
            0,
        )
        # One query bounded to the one millisecond asked for: of one day's partition for
        # a manager, of the viewer's own records (the per-principal index) for anyone else.
        assert len(calls) == 1
        assert calls[0].get("IndexName") == (None if scope == "namespace" else "principal-index")

    async def test_a_client_clock_ahead_of_the_server_gets_an_empty_page_and_no_query(self, serve):
        ahead = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        with patch.object(serve._query_trace_store._read_table, "query") as queried:
            response = await _list(OWNER, limit=1, **{"from": ahead, "to": ahead})
        assert (response["statusCode"], response["scope"], response["items"], response["nextToken"]) == (
            200,
            "namespace",
            [],
            None,
        )
        queried.assert_not_called()


class TestGetRequest:
    @pytest.mark.parametrize("bad", [None, "", "has space", "x" * 129, 7, {"id": "own-a"}, ["own-a"], "id#1"])
    async def test_an_invalid_id(self, serve, bad):
        payload = {"action": "getQueryTrace", "namespace": NS}
        if bad is not None:
            payload["traceRequestId"] = bad
        response = await _call(OWNER, payload)
        assert (response["statusCode"], response["error"]) == (400, "ValidationError")
        assert response["details"] == [{"field": "traceRequestId", "type": "pattern_mismatch"}]

    async def test_the_calls_own_request_id_is_not_the_trace_to_open(self, serve):
        response = await _call(OWNER, {"action": "getQueryTrace", "namespace": NS, "requestId": "own-a"})
        assert response["statusCode"] == 400  # traceRequestId is missing
        assert response["requestId"] == "own-a"  # the call's id, as for every action

        response = await _call(
            OWNER, {"action": "getQueryTrace", "namespace": NS, "requestId": "call-7", "traceRequestId": "own-a"}
        )
        assert response["requestId"] == "call-7"
        assert response["trace"]["requestId"] == "own-a"

    async def test_an_expired_record_is_not_found(self, serve):
        old = _record("expired", minutes_ago=31 * 24 * 60)
        assert await serve._query_trace_store.write(old, wait_s=5) == "written"
        assert (await _get(OWNER, "expired"))["statusCode"] == 404


class TestEntrypointWiring:
    @pytest.mark.parametrize("action", ["listQueryTraces", "getQueryTrace"])
    async def test_a_deployment_without_the_feature_says_so(self, serve, action):
        serve._query_trace_store = None
        response = await _call(OWNER, {"action": action, "namespace": NS, "traceRequestId": "own-a"})
        assert (response["statusCode"], response["error"]) == (404, "QueryTraceHistoryDisabled")
        assert set(response) == {"error", "message", "requestId", "statusCode"}

    @pytest.mark.parametrize("action", ["listQueryTraces", "getQueryTrace"])
    async def test_disabled_does_not_fall_through_to_the_query_path(self, serve, action):
        serve._query_trace_store = None
        serve._orchestrator.resolve = AsyncMock(side_effect=AssertionError("not a query"))
        response = await _call(OWNER, {"action": action, "namespace": NS, "query": "anything"})
        assert response["error"] == "QueryTraceHistoryDisabled"

    @pytest.mark.parametrize("action", ["listQueryTraces", "getQueryTrace"])
    @pytest.mark.parametrize("namespace", [None, ""])
    async def test_a_namespace_is_required(self, serve, action, namespace):
        payload = {"action": action, "traceRequestId": "own-a"}
        if namespace is not None:
            payload["namespace"] = namespace
        response = await _call(ADMIN, payload)
        assert (response["statusCode"], response["error"]) == (400, "ValidationError")
        assert response["details"] == [{"field": "namespace", "type": "missing"}]

    async def test_a_malformed_namespace_is_refused_as_for_every_action(self, serve):
        response = await _call(ADMIN, {"action": "listQueryTraces", "namespace": "../other"})
        assert response["statusCode"] == 400
        assert response["details"][0]["field"] == "namespace"

    async def test_the_actions_never_reach_query_resolution(self, serve):
        serve._orchestrator.resolve = AsyncMock(side_effect=AssertionError("not a query"))
        assert (await _list(OWNER))["statusCode"] == 200
        assert (await _get(OWNER, "own-a"))["statusCode"] == 200

    async def test_reading_does_not_write(self, serve):
        before = dict(serve._query_trace_store.counters)
        await _list(OWNER)
        await _get(OWNER, "own-a")
        assert serve._query_trace_store.counters == before

    async def test_a_right_that_cannot_be_resolved_fails_closed(self, serve):
        """A Cedar probe that breaks narrows the viewer; it never widens them."""
        with patch.object(serve._orchestrator, "can_manage_namespace", side_effect=RuntimeError("cedar down")):
            response = await _list(OWNER)
        assert response["scope"] == "own"
        assert response["items"] == []

        with patch.object(serve._orchestrator, "can_manage_namespace", return_value=MagicMock()):
            assert (await _list(OWNER))["scope"] == "own"  # truthy is not True

        # Rights that cannot be resolved at all: nothing is read, and the answer is retryable.
        with (
            patch.object(serve._orchestrator, "schema_visibility", side_effect=RuntimeError("cedar down")),
            patch.object(serve._query_trace_store, "find", new_callable=AsyncMock) as got,
        ):
            response = await _get(OWNER, "own-a")
        assert (response["statusCode"], response["error"]) == (502, "DataSourceUnavailableError")
        got.assert_not_called()

        with patch.object(serve._orchestrator._firewall, "_cedar") as cedar:
            cedar.can_view_source.side_effect = RuntimeError("boom")
            cedar.can_view_ontology.side_effect = RuntimeError("boom")
            cedar.can_manage_namespace.return_value = True
            response = await _get(OWNER, "own-a")
        assert response["withheld"] == ["steps.detail", "sql", "answerPreview"]


class TestHandlersDirectly:
    """The viewer object is the only source of rights for the two handlers."""

    async def test_scope_follows_the_viewer_not_the_payload(self, store):
        viewer = Viewer(subject=ANALYST_A, can_manage=False, visibility=FULL_VISIBILITY)
        real_list = store.list
        asked: list = []

        async def spy(query):
            asked.append(query)
            return await real_list(query)

        store.list = spy
        response = await handle_list_query_traces({"mine": False}, "r", NS, viewer, store)
        assert response["scope"] == "own"
        assert _ids(response) == ["own-a", "denied-a"]
        # Whatever the payload says, the read is of the viewer's own records only.
        assert [(query.own, query.subject) for query in asked] == [(True, ANALYST_A)]

        response = await handle_get_query_trace({"traceRequestId": "own-b"}, "r", NS, viewer, store)
        assert response["statusCode"] == 404

    async def test_a_service_viewer_is_refused_unless_it_manages(self, store):
        service = Viewer(subject=SERVICE, can_manage=False, visibility=FULL_VISIBILITY, is_service=True)
        assert (await handle_list_query_traces({}, "r", NS, service, store))["statusCode"] == 403
        assert (await handle_get_query_trace({"traceRequestId": "service-1"}, "r", NS, service, store))[
            "statusCode"
        ] == 403


class TestOneRequestIdSeveralRecords:
    """A request id is chosen by the caller, so a later record can carry an earlier one's id."""

    @pytest.fixture
    async def shadowed(self, serve):
        """bob asked ``r-A``; mallory then filed a record under the same id; then the service did."""
        store = serve._query_trace_store
        base = store.base_time
        for minutes_ago, subject, question in (
            (30, "sub-bob", "bob's question"),
            (20, "sub-mallory", "mallory's"),
            (10, SERVICE, "the service's"),
        ):
            record = _record(
                "r-A", base=base, minutes_ago=minutes_ago, subject=subject, subject_label=subject, question=question
            )
            assert await store.write(record, wait_s=5) == "written"
        return serve

    async def test_a_person_opens_their_own_record_whatever_was_filed_under_the_id_since(self, shadowed):
        bob = _profile("sub-bob", role="data-analyst")
        mallory = _profile("sub-mallory", role="data-analyst")
        opened = await _get(bob, "r-A")
        assert (opened["statusCode"], opened["trace"]["question"]) == (200, "bob's question")
        assert (await _get(mallory, "r-A"))["trace"]["question"] == "mallory's"
        # Nothing tells a non-manager that other records share the id.
        assert "sameRequestIdCount" not in opened
        assert (await _get(ANALYST, "r-A"))["statusCode"] == 404

    async def test_a_manager_gets_the_newest_and_is_told_that_more_exist(self, shadowed):
        opened = await _get(OWNER, "r-A")
        assert opened["trace"]["question"] == "the service's"
        assert opened["sameRequestIdCount"] == 3
        assert "sameRequestIdCount" not in await _get(OWNER, "own-a")

    async def test_a_manager_opens_exactly_the_row_they_clicked_by_its_ts(self, shadowed):
        rows = [row for row in (await _list(OWNER))["items"] if row["requestId"] == "r-A"]
        assert [row["principal"] for row in rows] == [SERVICE, "sub-mallory", "sub-bob"]
        for row in rows:
            opened = await _call(
                OWNER, {"action": "getQueryTrace", "namespace": NS, "traceRequestId": "r-A", "ts": row["ts"]}
            )
            assert (opened["trace"]["ts"], opened["trace"]["principal"]) == (row["ts"], row["principal"])

    async def test_with_ts_no_count_is_given_even_to_a_manager(self, shadowed):
        """With ``ts`` no other record is looked for, so there is nothing to count."""
        newest = next(row for row in (await _list(OWNER))["items"] if row["requestId"] == "r-A")
        opened = await _call(
            OWNER, {"action": "getQueryTrace", "namespace": NS, "traceRequestId": "r-A", "ts": newest["ts"]}
        )
        assert opened["statusCode"] == 200
        assert "sameRequestIdCount" not in opened
        store = shadowed._query_trace_store
        assert (await store.find(NS, "r-A", ts=newest["ts"]))[1] == 1
        assert (await store.find(NS, "r-A"))[1] == 3
        assert (await store.find(NS, "r-A", ts="2026-01-01T00:00:00.000Z")) == (None, 0)

    async def test_ts_does_not_open_somebody_elses_record_for_a_non_manager(self, shadowed):
        rows = [row for row in (await _list(OWNER))["items"] if row["requestId"] == "r-A"]
        mallorys = next(row for row in rows if row["principal"] == "sub-mallory")
        bob = _profile("sub-bob", role="data-analyst")
        response = await _call(
            bob, {"action": "getQueryTrace", "namespace": NS, "traceRequestId": "r-A", "ts": mallorys["ts"]}
        )
        assert (response["statusCode"], response["error"]) == (404, "QueryTraceNotFound")

    async def test_ts_of_another_namespaces_record_opens_nothing_here(self, shadowed):
        elsewhere = (await _list(ADMIN, namespace=OTHER_NS))["items"][0]
        response = await _call(
            ADMIN, {"action": "getQueryTrace", "namespace": NS, "traceRequestId": "elsewhere", "ts": elsewhere["ts"]}
        )
        assert response["statusCode"] == 404

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "yesterday",
            "2026-11-30T09:02:11Z",
            "2026-11-30T09:02:11.418+08:00",
            5,
            ["x"],
            # Digits of other scripts are digits to a regular expression's "any digit", not to a timestamp.
            "\u0662\u0660\u0662\u0666-11-30T09:02:11.418Z",
            "2026-11-30T09:02:11.\uff14\uff11\uff18Z",
        ],
    )
    async def test_an_invalid_ts(self, serve, bad):
        response = await _call(
            OWNER, {"action": "getQueryTrace", "namespace": NS, "traceRequestId": "own-a", "ts": bad}
        )
        assert (response["statusCode"], response["details"]) == (400, [{"field": "ts", "type": "datetime_format"}])

    async def test_a_ts_that_matches_no_record_is_not_found(self, serve):
        response = await _call(
            OWNER,
            {"action": "getQueryTrace", "namespace": NS, "traceRequestId": "own-a", "ts": "2026-01-01T00:00:00.000Z"},
        )
        assert response["statusCode"] == 404

    async def test_ts_does_not_open_an_expired_record(self, serve):
        store = serve._query_trace_store
        old = _record("expired-by-ts", base=store.base_time, minutes_ago=31 * 24 * 60)
        assert await store.write(old, wait_s=5) == "written"
        ts = qts.iso_ms(old.started_at)
        response = await _call(
            OWNER, {"action": "getQueryTrace", "namespace": NS, "traceRequestId": "expired-by-ts", "ts": ts}
        )
        assert response["statusCode"] == 404

    async def test_a_flood_under_one_id_is_bounded(self, serve, monkeypatch):
        """At most MAX_SAME_ID_RECORDS records of one id are looked at; older ones need their ts."""
        monkeypatch.setattr(qts, "MAX_SAME_ID_RECORDS", 5)
        store = serve._query_trace_store
        base = store.base_time
        await store.write(_record("r-F", base=base, minutes_ago=50, subject="sub-bob", question="bob's"), wait_s=5)
        for index in range(6):
            await store.write(_record("r-F", base=base, minutes_ago=40 - index, subject="sub-mallory"), wait_s=5)
        bob = _profile("sub-bob", role="data-analyst")
        assert (await _get(bob, "r-F"))["statusCode"] == 404
        assert (await _get(OWNER, "r-F"))["sameRequestIdCount"] == 7

    def test_the_real_bound(self):
        assert qts.MAX_SAME_ID_RECORDS == 100


class TestTokensAndNamespaces:
    """A manager's token holds a position only; the partition read is always the requested namespace's."""

    async def test_a_token_from_another_namespace_reads_only_the_requested_one(self, serve):
        store = serve._query_trace_store
        base = store.base_time
        for index in range(3):
            await store.write(
                _record(f"theirs-{index}", base=base, minutes_ago=index + 1, namespace_id=OTHER_NS), wait_s=5
            )
        foreign = (await _list(ADMIN, namespace=OTHER_NS, limit=1))["nextToken"]
        assert foreign is not None
        partitions: list[str] = []
        real_query = store._read_table.query

        def spy(**kwargs):
            partitions.append(
                kwargs["KeyConditionExpression"].get_expression()["values"][0].get_expression()["values"][1]
            )
            return real_query(**kwargs)

        with patch.object(store._read_table, "query", side_effect=spy):
            page = await _list(OWNER, nextToken=foreign)
        assert page["statusCode"] == 200
        assert all(item["namespaceId"] == NS for item in page["items"])
        assert partitions and all(key.startswith(f"NS#{NS}#D#") for key in partitions)

    async def test_rights_are_asked_again_for_every_page(self, serve):
        """A token obtained as a manager is worth nothing once the right is gone."""
        token = (await _list(OWNER, limit=1))["nextToken"]
        demoted = _profile("sub-owner", role="data-analyst")
        table = serve._query_trace_store._read_table
        real_query = table.query
        calls: list[dict] = []

        def spy(**kwargs):
            calls.append(kwargs)
            return real_query(**kwargs)

        with patch.object(table, "query", side_effect=spy):
            page = await _list(demoted, nextToken=token)
        # What is left is their own records (they asked nothing here), read through the index.
        assert (page["scope"], page["items"], page["nextToken"], page["scanned"]) == ("own", [], None, 0)
        assert calls and all(call["IndexName"] == "principal-index" for call in calls)


class TestADeletedNamespace:
    """What is left of a deleted namespace's records cannot be reached through the API."""

    @pytest.mark.parametrize("viewer", [ADMIN, OWNER, ANALYST], ids=["admin", "former-owner", "former-analyst"])
    @pytest.mark.parametrize("action", ["listQueryTraces", "getQueryTrace"])
    async def test_both_actions_answer_namespace_not_found(self, serve, viewer, action):
        registry = MagicMock()
        registry.namespace_exists = AsyncMock(return_value=False)
        registry.namespaces_configured = True
        serve._sources_registry = registry
        with (
            patch.object(serve._query_trace_store, "list", new_callable=AsyncMock) as listed,
            patch.object(serve._query_trace_store, "find", new_callable=AsyncMock) as found,
        ):
            response = await _call(
                viewer, {"action": action, "namespace": NS, "traceRequestId": "own-a", "scopeOnly": False}
            )
        assert (response["statusCode"], response["error"]) == (404, "NamespaceNotFoundError")
        listed.assert_not_called()
        found.assert_not_called()

    async def test_the_request_id_index_does_not_reach_them_through_another_namespace(self, serve):
        """The id of a leftover record, asked for under a namespace that does exist."""
        for request_id in IN_NS:
            assert (await _get(ADMIN, request_id, namespace=OTHER_NS))["statusCode"] == 404
