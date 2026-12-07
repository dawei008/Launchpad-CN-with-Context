# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A role just given counts on the person's next request, and a role just taken back no longer does.

The authorizer keeps the roles it resolved for a principal in the function's
memory. What tells it they changed is a version counter it reads on every
request. The grants table's stream advances that counter some seconds after a
change; here no stream runs at all, so anything these tests see change is
changed by whoever wrote the grant.

The requests travel as in ``test_namespace_creator_role`` (the real authorizer,
the real handlers, DynamoDB by moto), with one difference: the authorizer's
memory is left alone between requests, as in a warm function.
"""

from __future__ import annotations

from typing import Any, ClassVar
from unittest.mock import patch

import boto3
import pytest
from coa_authorization.agent_access import CAN_CHANGE_KEY
from coa_authorization.schema_visibility import COLUMN_RESTRICTED
from coa_common.dao import DynamoDBDAO
from coa_common.dao.base import PaginatedResult, QueryParams

from . import test_namespace_creator_role as chain
from .test_namespace_creator_role import ADMIN, ALICE, BOB, CAROL, World, world  # noqa: F401  (world: fixture)

pytestmark = pytest.mark.unit

_H = "coa_control_plane.authorization.handler"
_VERSIONS = "test-cache-invalidation"
_AGENT_ACCESS = "/namespaces/{namespaceId}/agent-access"
_NAMESPACE = "/namespaces/{namespaceId}"
_NAMESPACE_GRANTS = "/namespaces/{namespaceId}/grants"
_NAMESPACE_GRANT = "/namespaces/{namespaceId}/grants/{grantId}"


class _Watched(DynamoDBDAO):
    """The authorizer's view of DynamoDB: every read is noted, and the principal index can be held back.

    ``index_as_of`` is the grants table as the index still shows it (a global
    secondary index follows its table with a delay); ``None`` is an index that
    has caught up.
    """

    reads: ClassVar[list[tuple[str, str]]] = []
    index_as_of: ClassVar[list[dict[str, Any]] | None] = None

    def get(self, key: dict[str, Any], **kwargs: Any) -> dict[str, Any] | None:
        _Watched.reads.append((self._table_name, "get-consistent" if kwargs.get("consistent_read") else "get"))
        return super().get(key, **kwargs)

    def query(self, params: QueryParams) -> PaginatedResult:
        kind = f"index:{params.index_name}" if params.index_name else "table"
        _Watched.reads.append((self._table_name, kind + ("-consistent" if params.consistent_read else "")))
        if params.index_name == "PrincipalIndex" and _Watched.index_as_of is not None:
            wanted = params.expression_values[":pk"]
            return PaginatedResult(
                items=[dict(item) for item in _Watched.index_as_of if item.get("principalKey") == wanted],
                last_evaluated_key=None,
            )
        return super().query(params)


class Warm:
    """What a test does to the deployment, and what it reads back."""

    def __init__(self, deployment: World) -> None:
        self.world = deployment
        deployment.forgets_roles = False

    def allowed(self, who: str, method: str, resource: str, **params: str) -> bool:
        return self.world.allowed(who, method, resource, params or None)

    def hold_the_index(self) -> None:
        """From now on the principal index shows the grants as they are at this moment."""
        table = boto3.resource("dynamodb", region_name=chain._REGION).Table(chain._MAPPINGS)
        _Watched.index_as_of = table.scan()["Items"]

    def index_caught_up(self) -> None:
        _Watched.index_as_of = None

    def after_the_settling_time(self) -> None:
        """The few seconds in which the authorizer does not take the index's word alone are over."""
        import coa_control_plane.authorization.handler as authorizer

        authorizer._check_cache_version()  # the changes so far are seen...
        authorizer._settle_until = 0.0  # ...and the seconds after them have passed

    def grant_reads(self) -> list[str]:
        """How the grants table was read since the last call, in order."""
        seen = [kind for table, kind in _Watched.reads if table == chain._MAPPINGS]
        _Watched.reads.clear()
        return seen

    def give(self, who: str, role: str, namespace_id: str) -> str:
        status, body = self.world.call(
            ADMIN,
            "POST",
            _NAMESPACE_GRANTS,
            {"namespaceId": namespace_id},
            body={"principalType": "User", "principalId": who, "role": role},
        )
        assert status == 201, body
        return body["grant"]["grantId"]

    def take_back(self, grant_id: str, namespace_id: str | None = None) -> None:
        if namespace_id is None:
            status, body = self.world.call(ADMIN, "DELETE", "/grants/{grantId}", {"grantId": grant_id})
        else:
            status, body = self.world.call(
                ADMIN, "DELETE", _NAMESPACE_GRANT, {"namespaceId": namespace_id, "grantId": grant_id}
            )
        assert status == 200, body

    def make_creator(self, who: str) -> str:
        status, body = self.world.grant_platform_role(who, "namespace-creator")
        assert status == 201, body
        return body["grant"]["grantId"]


@pytest.fixture()
def warm(world: World, monkeypatch):  # noqa: F811
    """The deployment with its version counter's table, and an authorizer that remembers."""
    import coa_control_plane.authorization.handler as authorizer

    chain._table(world.client, _VERSIONS, {})
    monkeypatch.setenv("CACHE_INVALIDATION_TABLE_NAME", _VERSIONS)
    monkeypatch.setattr(authorizer, "_cache_invalidation_dao", None)
    monkeypatch.setattr(authorizer, "_local_cache_version", 0)
    monkeypatch.setattr(authorizer, "_settle_until", 0.0, raising=False)
    _Watched.reads.clear()
    _Watched.index_as_of = None
    with patch(f"{_H}.DynamoDBDAO", _Watched):
        yield Warm(world)
    _Watched.index_as_of = None
    authorizer._roles_cache.clear()
    authorizer._column_restricted_cache.clear()


# ── a role just given counts on the next request ────────────────────────────────────────


def test_a_creator_opens_their_new_namespace_to_agents_with_the_very_next_request(warm: Warm):
    """The create page sends ``PUT …/agent-access`` in the same second as the 201."""
    warm.make_creator(ALICE)
    # She has been using the console: what the authorizer remembers of her has no namespace in it.
    assert warm.world.listed(ALICE) == []

    namespace_id = warm.world.created(ALICE, "sales")

    assert warm.allowed(ALICE, "PUT", _AGENT_ACCESS, namespaceId=namespace_id)
    decided = warm.world.decide(ALICE, "GET", _AGENT_ACCESS, {"namespaceId": namespace_id})
    assert decided["context"][CAN_CHANGE_KEY] == "true"


def test_a_member_refused_a_moment_ago_creates_as_soon_as_the_role_is_given(warm: Warm):
    """Carol tried first, was refused, and the authorizer remembers her without a role."""
    assert warm.world.create(CAROL, "early")[0] == 403

    warm.make_creator(CAROL)

    status, body = warm.world.create(CAROL, "marketing")
    assert status == 201, body


def test_a_namespace_role_counts_on_the_next_request(warm: Warm):
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)

    warm.give(CAROL, "data-analyst", finance)

    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)


# ── taking a role back ──────────────────────────────────────────────────────────────────


def test_a_platform_role_taken_back_is_refused_on_the_next_request(warm: Warm):
    grant_id = warm.make_creator(ALICE)
    assert warm.allowed(ALICE, "POST", "/namespaces")

    warm.take_back(grant_id)

    assert not warm.allowed(ALICE, "POST", "/namespaces")


def test_a_namespace_role_taken_back_is_refused_on_the_next_request(warm: Warm):
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    grant_id = warm.give(CAROL, "data-analyst", finance)
    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)

    warm.take_back(grant_id, finance)

    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)


def test_the_grants_of_a_deleted_namespace_stop_on_the_next_request(warm: Warm, monkeypatch):
    """The deletion pipeline's step that removes a namespace's grants."""
    from coa_control_plane.namespace import cleanup

    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)

    cleanup.delete_role_mappings(finance)

    assert not warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)


# ── while the index has not caught up ───────────────────────────────────────────────────
#
# The authorizer finds a principal's grants through an index, which shows a write
# a little later than the table does. Right after a change it must not take the
# index's word for the request in hand.


def test_the_new_owner_is_known_although_the_index_does_not_show_the_grant_yet(warm: Warm):
    warm.make_creator(ALICE)
    assert warm.world.listed(ALICE) == []
    warm.hold_the_index()

    namespace_id = warm.world.created(ALICE, "sales")

    assert warm.allowed(ALICE, "PUT", _AGENT_ACCESS, namespaceId=namespace_id)


def test_a_role_just_given_is_known_although_the_index_does_not_show_it_yet(warm: Warm):
    assert warm.world.create(CAROL, "early")[0] == 403
    warm.hold_the_index()

    warm.make_creator(CAROL)

    assert warm.allowed(CAROL, "POST", "/namespaces")


def test_a_platform_role_taken_back_is_refused_although_the_index_still_shows_it(warm: Warm):
    grant_id = warm.make_creator(ALICE)
    assert warm.allowed(ALICE, "POST", "/namespaces")
    warm.hold_the_index()

    warm.take_back(grant_id)

    assert not warm.allowed(ALICE, "POST", "/namespaces")
    # And again: the answer the index still gives was not kept either.
    assert not warm.allowed(ALICE, "POST", "/namespaces")


def test_a_namespace_role_taken_back_is_refused_although_the_index_still_shows_it(warm: Warm):
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    grant_id = warm.give(CAROL, "data-steward", finance)
    assert warm.allowed(CAROL, "POST", "/namespaces/{namespaceId}/sources", namespaceId=finance)
    warm.hold_the_index()

    warm.take_back(grant_id, finance)

    assert not warm.allowed(CAROL, "POST", "/namespaces/{namespaceId}/sources", namespaceId=finance)
    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)


def test_a_group_role_taken_back_is_refused_although_the_index_still_shows_it(warm: Warm):
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    warm.world.groups[CAROL] = ["analysts"]
    status, body = warm.world.call(
        ADMIN,
        "POST",
        _NAMESPACE_GRANTS,
        {"namespaceId": finance},
        body={"principalType": "Group", "principalId": "analysts", "role": "data-analyst"},
    )
    assert status == 201, body
    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
    warm.hold_the_index()

    warm.take_back(body["grant"]["grantId"], finance)

    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)


def test_what_was_resolved_while_settling_is_not_kept_past_it(warm: Warm):
    """A grant taken back on one namespace, a request on another, then the first: nothing stale was kept."""
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    payroll = warm.world.created(ADMIN, "payroll", owner=BOB)
    on_finance = warm.give(CAROL, "data-analyst", finance)
    warm.give(CAROL, "data-analyst", payroll)
    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
    warm.hold_the_index()

    warm.take_back(on_finance, finance)

    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=payroll)
    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
    warm.index_caught_up()
    warm.after_the_settling_time()
    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=payroll)


# ── what it costs, and what it must not cost ────────────────────────────────────────────


def test_a_refused_request_reads_the_grants_no_more_often_than_an_allowed_one(warm: Warm):
    """Being refused is not a way to make the authorizer read: Carol's 20 refusals cost one lookup."""
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    warm.after_the_settling_time()
    warm.grant_reads()

    for _ in range(20):
        assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
        assert not warm.allowed(CAROL, "POST", "/namespaces")

    # One lookup of her own grants (by her name, and by her token's subject), then memory.
    assert warm.grant_reads() == ["index:PrincipalIndex", "index:PrincipalIndex"]


def test_the_reads_of_one_request_in_each_state(warm: Warm):
    """What freshness costs in reads (grants table only; the version counter is one read per request).

    Bob has three keys (his name, one group, his token's subject) and owns two namespaces.
    """
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    payroll = warm.world.created(ADMIN, "payroll", owner=BOB)
    warm.world.groups[BOB] = ["finance-team"]

    # Right after a change: the index once per key, then the table, consistently: the two partitions
    # the index names for him, and per key the platform's and the asked namespace's.
    warm.grant_reads()
    assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)
    settling = warm.grant_reads()
    assert settling.count("index:PrincipalIndex") == 3
    assert settling.count("table-consistent") == 7
    assert len(settling) == 10
    # ...once for him and that namespace, however many requests those few seconds hold:
    for _ in range(10):
        assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)
        assert warm.allowed(BOB, "PUT", _AGENT_ACCESS, namespaceId=finance)
    assert warm.grant_reads() == []
    # ...once more for another namespace,
    assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=payroll)
    assert len(warm.grant_reads()) == 10
    # ...and without a namespace in the request, the platform's partition instead of a namespace's.
    assert warm.allowed(BOB, "GET", "/namespaces")
    assert sorted(warm.grant_reads()) == ["index:PrincipalIndex"] * 3 + ["table-consistent"] * 5
    assert warm.allowed(BOB, "GET", "/namespaces")
    assert warm.grant_reads() == []

    # Afterwards: the index once per key and the two partitions it names, then memory.
    warm.after_the_settling_time()
    assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)
    assert sorted(warm.grant_reads()) == ["index:PrincipalIndex"] * 3 + ["table-consistent"] * 2
    assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=payroll)
    assert warm.grant_reads() == []


def test_keeping_the_counter_moving_costs_one_lookup_per_move_not_per_request(warm: Warm):
    """Somebody who may write grants on a namespace of their own cannot make everybody's requests read."""
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    sales = warm.world.created(ADMIN, "sales", owner=ALICE)
    assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)
    warm.grant_reads()

    reads = []
    for _ in range(5):
        # Alice gives and takes back a role on her namespace; Bob works on his meanwhile.
        status, body = warm.world.call(
            ALICE,
            "POST",
            _NAMESPACE_GRANTS,
            {"namespaceId": sales},
            body={"principalType": "User", "principalId": CAROL, "role": "data-analyst"},
        )
        assert status == 201, body
        status, body = warm.world.call(
            ALICE, "DELETE", _NAMESPACE_GRANT, {"namespaceId": sales, "grantId": body["grant"]["grantId"]}
        )
        assert status == 200, body
        warm.grant_reads()
        for _ in range(20):
            assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)
        reads.append(len(warm.grant_reads()))

    # Bob's name and subject by the index, and two partitions of the table for each: once per move.
    assert reads == [6] * 5


def test_a_restriction_added_while_settling_is_known_on_every_request_of_those_seconds(warm: Warm):
    """``columnRestricted`` is read beside the roles: a kept answer brings its own."""
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    payroll = warm.world.created(ADMIN, "payroll", owner=BOB)
    for namespace_id in (finance, payroll):
        warm.give(CAROL, "data-steward", namespace_id)
    warm.hold_the_index()
    status, body = warm.world.call(
        ADMIN,
        "POST",
        _NAMESPACE_GRANTS,
        {"namespaceId": finance},
        body={
            "principalType": "User",
            "principalId": CAROL,
            "role": "data-analyst",
            "columnDenylist": {"staff": ["salary"]},
        },
    )
    assert status == 201, body

    def restricted(namespace_id: str) -> str:
        decided = warm.world.decide(CAROL, "GET", "/namespaces/{namespaceId}/sources", {"namespaceId": namespace_id})
        assert decided["policyDocument"]["Statement"][0]["Effect"] == "Allow"
        return decided["context"][COLUMN_RESTRICTED]

    for _ in range(2):
        assert restricted(finance) == "true"
        assert restricted(payroll) == "false"
        assert restricted(finance) == "true"


def test_the_version_counter_is_read_consistently_once_per_request(warm: Warm):
    warm.world.listed(ADMIN)
    _Watched.reads.clear()

    warm.world.listed(ADMIN)

    assert [kind for table, kind in _Watched.reads if table == _VERSIONS] == ["get-consistent"]


# ── the writer's part ───────────────────────────────────────────────────────────────────


def _version(deployment: World) -> int:
    item = deployment.client.get_item(
        TableName=_VERSIONS, Key={"PK": {"S": "CACHE_VERSION"}, "SK": {"S": "CURRENT"}}, ConsistentRead=True
    ).get("Item")
    return int(item["version"]["N"]) if item else 0


def test_every_write_of_a_grant_advances_the_version_and_a_read_does_not(warm: Warm):
    before = _version(warm.world)
    creator = warm.make_creator(ALICE)
    assert _version(warm.world) == before + 1
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    assert _version(warm.world) == before + 2
    analyst = warm.give(CAROL, "data-analyst", finance)
    assert _version(warm.world) == before + 3
    warm.take_back(analyst, finance)
    assert _version(warm.world) == before + 4
    warm.take_back(creator)
    assert _version(warm.world) == before + 5

    warm.world.listed(ADMIN)
    assert warm.world.call(ADMIN, "GET", "/grants")[0] == 200
    assert warm.world.call(ADMIN, "GET", _NAMESPACE_GRANTS, {"namespaceId": finance})[0] == 200
    # A grant that was not written: the role does not exist.
    assert warm.world.grant_platform_role(CAROL, "no-such-role")[0] == 404
    assert _version(warm.world) == before + 5


def test_a_grant_is_still_written_when_the_version_cannot_be_advanced(warm: Warm, monkeypatch):
    """The stream advances it some seconds later; the grant is not undone or failed."""
    monkeypatch.setenv("CACHE_INVALIDATION_TABLE_NAME", "no-such-table")

    status, body = warm.world.grant_platform_role(ALICE, "namespace-creator")

    assert status == 201, body


def test_a_deployment_without_the_counter_configured_writes_grants(warm: Warm, monkeypatch):
    monkeypatch.delenv("CACHE_INVALIDATION_TABLE_NAME")

    status, body = warm.world.grant_platform_role(ALICE, "namespace-creator")

    assert status == 201, body


# ── the edges: a counter that cannot be read, no token, a slow write (more in the sibling test files) ──────


def test_a_role_taken_back_is_refused_when_the_counter_cannot_be_read(warm: Warm, monkeypatch):
    """Not knowing whether the grants changed is not remembering them: the table is asked."""
    import coa_control_plane.authorization.handler as authorizer

    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    grant_id = warm.give(CAROL, "data-analyst", finance)
    warm.after_the_settling_time()
    assert warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)  # remembered from here on
    warm.take_back(grant_id, finance)

    class Unreadable:
        def get(self, *_key: Any, **_how: Any) -> None:
            raise RuntimeError("the counter's table does not answer")

    monkeypatch.setattr(authorizer, "_cache_invalidation_dao", Unreadable())

    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
    # ...and somebody whose grants stand is still served.
    assert warm.allowed(BOB, "GET", _NAMESPACE, namespaceId=finance)


def test_a_request_without_a_valid_token_reads_nothing(warm: Warm):
    import coa_control_plane.authorization.handler as authorizer

    _Watched.reads.clear()
    with patch(f"{_H}._get_token_authorizer") as tokens:
        tokens.return_value.validate.side_effect = ValueError("not a token")
        answer = authorizer.handler(
            {
                "methodArn": "arn:aws:execute-api:us-east-1:123456789012:api/stage/GET/namespaces",
                "headers": {"Authorization": "Bearer nonsense"},
                "httpMethod": "GET",
                "resource": "/namespaces",
                "pathParameters": {},
            },
            None,
        )

    assert answer["policyDocument"]["Statement"][0]["Effect"] == "Deny"
    assert _Watched.reads == []


def test_advancing_the_counter_cannot_outlast_the_request_that_does_it(monkeypatch):
    """One attempt and three seconds at most, inside the grants function's ten."""
    from coa_control_plane.authorization import cache_version

    monkeypatch.setenv("CACHE_INVALIDATION_TABLE_NAME", "anything")
    monkeypatch.setenv("AWS_REGION", chain._REGION)
    with patch.object(cache_version, "DynamoDBDAO") as dao:
        assert cache_version.advance_cache_version(after="a test", granted="Platform::GLOBAL#User::somebody")

    config = dao.call_args.kwargs["config"]
    assert config.retries["max_attempts"] == 1
    assert config.connect_timeout + config.read_timeout <= 3


def test_the_note_of_the_last_grant_names_only_its_own_principal(warm: Warm):
    """What a writer notes for a principal is a place to look in, never a grant: the table says what is there."""
    finance = warm.world.created(ADMIN, "finance", owner=BOB)
    # A note under Carol's name that points at Bob's grant.
    warm.world.client.put_item(
        TableName=_VERSIONS,
        Item={
            "PK": {"S": f"LAST_GRANT#User::{CAROL}"},
            "SK": {"S": "CURRENT"},
            "grantPartition": {"S": f"Namespace::{finance}#User::{BOB}"},
        },
    )
    warm.hold_the_index()
    warm.make_creator(ALICE)  # the counter moves: everybody is looked up again

    assert not warm.allowed(CAROL, "GET", _NAMESPACE, namespaceId=finance)
    assert not warm.allowed(CAROL, "GET", "/namespaces")
