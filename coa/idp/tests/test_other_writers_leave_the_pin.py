# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The other writers of the control item.

The pin shares its item with the switch, the verification and the limits.
``test_service_identity_namespaces.py`` shows that writing the pin leaves those alone; this
file shows the reverse, which is what keeps a pin from being cleared, replaced or brought
back by an action that is about something else: every other action of the initializer that
writes the item leaves ``namespaces`` (and who set it) exactly as it was.
"""

from __future__ import annotations

from typing import Any

import boto3
import pytest

from .test_handler import handler_module, secrets_manager  # noqa: F401 - fixtures
from .test_service_identity_namespaces import NS, OTHER_NS, RATE_TABLE, REGION, _control, _set, service  # noqa: F401

RUNTIME = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/coa_dev_mcp_svc_launchpad-AbCd123456"
CALLER = "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role-cn-northwest-1-t1"
PIN_ATTRIBUTES = ("namespaces", "namespacesSetAt", "namespacesSetBy")


def _pin_attributes(service: Any) -> dict[str, Any]:  # noqa: F811
    item = _control(service) or {}
    return {name: item.get(name) for name in PIN_ATTRIBUTES}


@pytest.fixture()
def pinned(service: Any, monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: F811
    """``launchpad`` pinned to two namespaces, its policy verified for the deployed runtime."""
    ssm = boto3.client("ssm", region_name=REGION)
    ssm.put_parameter(Name="/coa/mcp/service/launchpad/runtime-arn", Value=RUNTIME, Type="String")
    ssm.put_parameter(Name="/coa/mcp/service/launchpad/caller-role-arn", Value=CALLER, Type="String")
    monkeypatch.setattr(service, "_ssm_client", ssm)
    _set(service, [NS, OTHER_NS], [])
    # What scripts/cn_service_runtime_policy.py verify records (an update of three attributes).
    service.table.update_item(
        TableName=RATE_TABLE,
        Key={"pk": {"S": f"SERVICE#{service.principal}"}, "sk": {"S": "CONTROL"}},
        UpdateExpression="SET verifiedRuntimeArn = :arn, verifiedCallerRoleArn = :role",
        ExpressionAttributeValues={":arn": {"S": RUNTIME}, ":role": {"S": CALLER}},
    )
    return service


OTHER_ACTIONS: list[dict[str, Any]] = [
    {"action": "disable-service-identity"},
    {"action": "enable-service-identity"},
    {"action": "set-service-identity-limits", "callsPerMinute": 7, "callsPerDay": 70},
    {"action": "set-service-identity-limits", "callsPerMinute": None, "callsPerDay": None},
    {"action": "rotate-service-identity"},
]


def _event_id(event: dict[str, Any]) -> str:
    return str(event["action"]) + ("-clear" if None in event.values() else "")


@pytest.mark.parametrize("event", OTHER_ACTIONS, ids=_event_id)
def test_no_other_action_touches_the_pin(pinned: Any, event: dict[str, Any]) -> None:
    before = _pin_attributes(pinned)
    assert sorted(before["namespaces"]["SS"]) == sorted([NS, OTHER_NS])
    pinned.handler({**event, "name": "launchpad"}, None)
    assert _pin_attributes(pinned) == before


def test_the_whole_round_of_them_ends_with_the_pin_it_began_with(pinned: Any) -> None:
    before = _pin_attributes(pinned)
    for event in OTHER_ACTIONS:
        pinned.handler({**event, "name": "launchpad"}, None)
    assert _pin_attributes(pinned) == before
    assert (_control(pinned) or {})["enabled"] == {"BOOL": True}


def test_no_action_of_the_initializer_touches_which_form_of_token_the_runtime_takes(pinned: Any) -> None:
    """``userTokenForm`` is an operator's to write (``scripts/cn_service_runtime_policy.py token-form``):
    the switch, the limits, a rotation and a change of the pin leave it where it was - an action
    that rewrote the item would quietly bring clear tokens back."""
    key = {"pk": {"S": f"SERVICE#{pinned.principal}"}, "sk": {"S": "CONTROL"}}
    pinned.table.update_item(
        TableName=RATE_TABLE,
        Key=key,
        UpdateExpression="SET userTokenForm = :form",
        ExpressionAttributeValues={":form": {"S": "sealed"}},
    )
    for event in OTHER_ACTIONS:
        pinned.handler({**event, "name": "launchpad"}, None)
        assert (_control(pinned) or {}).get("userTokenForm") == {"S": "sealed"}, event["action"]
    _set(pinned, [NS], [NS, OTHER_NS])
    assert (_control(pinned) or {}).get("userTokenForm") == {"S": "sealed"}


def test_deleting_the_identity_leaves_a_disabled_item_and_a_new_identity_of_the_name_starts_without_a_pin(
    pinned: Any,
) -> None:
    """The item is keyed by the principal's subject: an identity created again is another principal."""
    first = pinned.principal
    pinned.handler({"action": "delete-service-identity", "name": "launchpad"}, None)
    left = _control(pinned) or {}
    assert left["enabled"] == {"BOOL": False}
    again = pinned.handler({"action": "add-service-identity", "name": "launchpad"}, None)
    assert again["principal"] != first
    key = {"pk": {"S": f"SERVICE#{again['principal']}"}, "sk": {"S": "CONTROL"}}
    assert pinned.table.get_item(TableName=RATE_TABLE, Key=key, ConsistentRead=True).get("Item") is None


def test_nothing_in_the_event_names_the_item_that_is_written(pinned: Any) -> None:
    """The principal is looked up from the identity's name; a caller cannot aim the write at another item."""
    for extra in ({"principal": "someone-else"}, {"pk": "SERVICE#someone-else"}, {"table": "another"}):
        with pytest.raises(ValueError, match="takes name, namespaces, expected and by"):
            _set(pinned, [NS], [NS, OTHER_NS], **extra)
    assert sorted((_control(pinned) or {})["namespaces"]["SS"]) == sorted([NS, OTHER_NS])


# ── The line a refused change leaves ─────────────────────────────────────────────────────────


def test_a_refused_request_logs_the_five_things_it_names_and_nothing_else_of_the_event(
    pinned: Any, caplog: Any
) -> None:
    """Whatever else was sent - a pasted credential under some other key - stays out of the log."""
    import json
    import logging

    event = {
        "action": "set-service-identity-namespaces",
        "name": "launchpad",
        "namespaces": [NS],
        "expected": [NS, OTHER_NS],
        "by": "somebody",
        "clientSecret": "FAKE-value-that-must-not-be-logged",
        "token": {"access_token": "FAKE-another-value-that-must-not-be-logged"},
    }
    with caplog.at_level(logging.INFO), pytest.raises(ValueError, match="takes name, namespaces, expected and by"):
        pinned.handler(event, None)
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "must-not-be-logged" not in text
    (line,) = [json.loads(r.getMessage()) for r in caplog.records if "_refused" in r.getMessage()]
    assert set(line) == {"event", "name", "by", "namespaces", "expected", "reason"}
    # The name of the first key it does not take is in the reason; its value is not.
    assert "clientSecret" in line["reason"] or "token" in line["reason"]


def test_both_lines_carry_the_two_terms_the_alarm_filters_on(pinned: Any, caplog: Any) -> None:
    """The MCP stack's filter is ``"idp_set-service-identity-namespaces" "<identity name>"`` (``mcp-stack.ts``).

    The line of a change holds the first term as a whole word. The line of a refusal holds it only as
    the beginning of a longer one (``…-namespaces_refused``): whether CloudWatch counts that is not
    something this test can show.
    """
    import logging

    with caplog.at_level(logging.INFO):
        _set(pinned, [NS], [NS, OTHER_NS])
        with pytest.raises(ValueError):
            _set(pinned, [OTHER_NS], [])
    changed, refused = (
        [r.getMessage() for r in caplog.records if '"event": "idp_set-service-identity-namespaces"' in r.getMessage()],
        [
            r.getMessage()
            for r in caplog.records
            if '"event": "idp_set-service-identity-namespaces_refused"' in r.getMessage()
        ],
    )
    assert len(changed) == 1 and len(refused) == 1
    for message in (*changed, *refused):
        assert "idp_set-service-identity-namespaces" in message and '"launchpad"' in message
