# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``set-service-identity-namespaces``: the pin of a service runtime, written to its control item.

The table here is DynamoDB as moto implements it, so the condition of the write is
evaluated and not merely sent: what the runtime reads (``coa_mcp.service_mode.CallGate``)
is what these tests leave in the item.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import boto3
import pytest
from moto import mock_aws

from .test_handler import handler_module, secrets_manager  # noqa: F401 - fixtures

RATE_TABLE = "coa-dev-mcp-service-calls"
REGION = "cn-northwest-1"
NS = "1111aaaa-2222-4333-8444-555555555555"
OTHER_NS = "99999999-2222-4333-8444-555555555555"
BY = "arn:aws-cn:sts::123456789012:assumed-role/Admin/operator"
ACTION = "set-service-identity-namespaces"


@pytest.fixture()
def service(handler_module, monkeypatch):  # noqa: F811
    """The handler with a real (moto) table; the realm is initialized and ``launchpad`` exists."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("IDP_SERVICE_SECRET_PREFIX", "coa-dev-idp/service/")
    monkeypatch.setenv("IDP_SERVICE_RATE_TABLE", RATE_TABLE)
    monkeypatch.setenv("IDP_SERVICE_RUNTIME_PARAMETER_PREFIX", "/coa/mcp/service/")
    with mock_aws():
        table = boto3.client("dynamodb", region_name=REGION)
        table.create_table(
            TableName=RATE_TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        monkeypatch.setattr(handler_module, "_dynamodb_client", table)
        handler_module.handler({"action": "initialize"}, None)
        handler_module.table = table
        added = handler_module.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        handler_module.principal = added["principal"]
        yield handler_module


def _control(service: Any) -> dict[str, Any] | None:
    key = {"pk": {"S": f"SERVICE#{service.principal}"}, "sk": {"S": "CONTROL"}}
    return service.table.get_item(TableName=RATE_TABLE, Key=key, ConsistentRead=True).get("Item")


def _set(service: Any, namespaces: Any, expected: Any, **extra: Any) -> dict[str, Any]:
    event = {"action": ACTION, "name": "launchpad", "namespaces": namespaces, "expected": expected, "by": BY, **extra}
    return service.handler(event, None)


def _pin(service: Any) -> list[str] | None:
    item = _control(service) or {}
    return sorted(item["namespaces"]["SS"]) if "namespaces" in item else None


class TestSettingThePin:
    def test_the_first_pin_is_written_as_a_string_set_with_who_and_when(self, service, monkeypatch):
        monkeypatch.setattr(service.time, "time", lambda: 1_795_947_330.9)
        response = _set(service, [NS], [])
        assert response == {
            "name": "launchpad",
            "principal": service.principal,
            "namespaces": [NS],
            "previous": [],
            "by": BY,
            "at": 1_795_947_330,
        }
        item = _control(service)
        assert item["namespaces"] == {"SS": [NS]}
        assert item["namespacesSetAt"] == {"N": "1795947330"}
        assert item["namespacesSetBy"] == {"S": BY}

    def test_the_log_line_says_who_when_and_from_which_pin_to_which(self, service, caplog):
        _set(service, [NS], [])
        with caplog.at_level(logging.INFO):
            _set(service, [OTHER_NS], [NS])
        *_, line = [json.loads(record.message) for record in caplog.records if ACTION in record.message]
        assert line["event"] == f"idp_{ACTION}"
        assert (line["previous"], line["namespaces"], line["by"]) == ([NS], [OTHER_NS], BY)
        assert (line["name"], line["principal"]) == ("launchpad", service.principal)
        assert isinstance(line["at"], int)

    def test_setting_the_pin_enables_nothing_and_leaves_the_rest_of_the_item_alone(self, service):
        key = {"pk": {"S": f"SERVICE#{service.principal}"}, "sk": {"S": "CONTROL"}}
        before = {
            **key,
            "enabled": {"BOOL": False},
            "verifiedRuntimeArn": {"S": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/x-1"},
            "callsPerDay": {"N": "9"},
        }
        service.table.put_item(TableName=RATE_TABLE, Item=before)
        _set(service, [NS, OTHER_NS], [])
        after = _control(service)
        assert {name: after[name] for name in before} == before
        assert sorted(after["namespaces"]["SS"]) == sorted([NS, OTHER_NS])

    def test_without_a_control_item_the_pin_is_kept_and_the_identity_stays_not_enabled(self, service):
        """The pin may be set before the resource policy is verified and the identity enabled."""
        assert _control(service) is None
        _set(service, [NS], [])
        assert "enabled" not in _control(service)

    def test_an_empty_list_takes_the_pin_away(self, service):
        _set(service, [NS], [])
        response = _set(service, [], [NS])
        assert (response["previous"], response["namespaces"]) == ([NS], [])
        item = _control(service)
        assert "namespaces" not in item
        assert item["namespacesSetBy"] == {"S": BY}

    def test_the_order_of_the_ids_does_not_matter(self, service):
        _set(service, [OTHER_NS, NS], [])
        _set(service, [NS], [NS, OTHER_NS])
        assert _pin(service) == [NS]


class TestTheWriteIsConditional:
    def test_a_pin_changed_since_it_was_read_is_not_overwritten(self, service):
        _set(service, [NS], [])
        # Somebody else moved the pin; this caller still believes it is NS.
        _set(service, [OTHER_NS], [NS])
        with pytest.raises(ValueError, match="are not what expected says") as refused:
            _set(service, ["third"], [NS])
        assert OTHER_NS in str(refused.value)
        assert _pin(service) == [OTHER_NS]

    def test_expecting_none_does_not_replace_a_pin_that_is_there(self, service):
        _set(service, [NS], [])
        with pytest.raises(ValueError, match="are not what expected says"):
            _set(service, [OTHER_NS], [])
        assert _pin(service) == [NS]

    def test_expecting_a_pin_does_not_write_where_there_is_none(self, service):
        with pytest.raises(ValueError, match=r"they are \[\]"):
            _set(service, [OTHER_NS], [NS])
        assert _control(service) is None

    def test_a_subset_or_a_superset_of_the_pin_is_not_the_pin(self, service):
        _set(service, [NS, OTHER_NS], [])
        for believed in ([NS], [NS, OTHER_NS, "third"]):
            with pytest.raises(ValueError, match="are not what expected says"):
                _set(service, [NS], believed)
        assert _pin(service) == sorted([NS, OTHER_NS])

    def test_a_refused_write_changes_nothing_not_even_who_set_it(self, service):
        _set(service, [NS], [])
        before = _control(service)
        with pytest.raises(ValueError, match="are not what expected says"):
            _set(service, [OTHER_NS], [], by="somebody else")
        assert _control(service) == before

    def test_a_pin_somebody_edited_into_another_type_is_reported_and_left(self, service):
        key = {"pk": {"S": f"SERVICE#{service.principal}"}, "sk": {"S": "CONTROL"}}
        service.table.put_item(TableName=RATE_TABLE, Item={**key, "namespaces": {"S": NS}})
        for believed in ([], [NS]):
            with pytest.raises(ValueError, match="not a set of namespace ids"):
                _set(service, [NS], believed)
        assert _control(service)["namespaces"] == {"S": NS}


class TestWhatIsRefusedBeforeAnythingIsWritten:
    @pytest.mark.parametrize(
        "namespaces",
        [
            None,
            NS,
            {"ids": [NS]},
            [NS, NS],
            ["*"],
            [NS, ""],
            [NS, " " + OTHER_NS],
            [NS, 7],
            ["x" * 65],
            ["-leading-dash"],
            [f"ns-{n}" for n in range(11)],
        ],
    )
    def test_namespaces_that_are_not_a_list_of_distinct_ids(self, service, namespaces):
        with pytest.raises(ValueError, match="namespaces must be a list"):
            _set(service, namespaces, [])
        assert _control(service) is None

    @pytest.mark.parametrize("expected", [None, NS, ["*"], [NS, NS]])
    def test_an_expected_that_is_not_a_list_of_distinct_ids(self, service, expected):
        with pytest.raises(ValueError, match="expected must be a list"):
            _set(service, [NS], expected)
        assert _control(service) is None

    @pytest.mark.parametrize("missing", ["namespaces", "expected", "by"])
    def test_each_of_the_three_must_be_given(self, service, missing):
        event = {"action": ACTION, "name": "launchpad", "namespaces": [NS], "expected": [], "by": BY}
        del event[missing]
        with pytest.raises(ValueError, match=f"give {missing}"):
            service.handler(event, None)
        assert _control(service) is None

    @pytest.mark.parametrize("by", ["", "   ", None, 7, ["me"], "x" * 257, "line\nbreak", "名字"])
    def test_a_by_that_is_not_a_printable_name(self, service, by):
        with pytest.raises(ValueError, match="give by"):
            _set(service, [NS], [], by=by)
        assert _control(service) is None

    @pytest.mark.parametrize("by", ["console:sub-owner", "console:", "Console:x", "CONSOLE:x", "  console:x"])
    def test_a_by_that_claims_to_be_the_console_is_refused(self, service, caplog, by):
        """``console:<sub>`` is what the agent-access function writes, and what it reads to decide
        whether its records of who opened a namespace still stand. Stated by an invoker here, it
        would make records stand that a change by this way had made stale."""
        with caplog.at_level(logging.INFO), pytest.raises(ValueError, match="may not begin with 'console:'"):
            _set(service, [NS], [], by=by)
        assert _control(service) is None
        refused = [r.message for r in caplog.records if f"idp_{ACTION}_refused" in r.message]
        assert len(refused) == 1 and "may not begin with" in refused[0]

    @pytest.mark.parametrize(
        "by", ["ops console:1", "consoles", "console", "arn:aws-cn:sts::111122223333:assumed-role/console:x/y"]
    )
    def test_a_by_that_only_holds_the_word_is_accepted(self, service, by):
        assert _set(service, [NS], [], by=by)
        assert _control(service)["namespacesSetBy"] == {"S": by}

    def test_a_key_the_action_does_not_take(self, service):
        with pytest.raises(ValueError, match="not 'enabled'"):
            _set(service, [NS], [], enabled=True)
        assert _control(service) is None

    def test_an_unknown_identity(self, service):
        event = {"action": ACTION, "name": "ghost", "namespaces": [NS], "expected": [], "by": BY}
        with pytest.raises(ValueError, match="no service identity named 'ghost'"):
            service.handler(event, None)

    def test_ten_namespaces_are_accepted(self, service):
        ids = [f"ns-{n}" for n in range(10)]
        _set(service, ids, [])
        assert _pin(service) == sorted(ids)

    def test_without_the_table_nothing_is_deployed_to_pin(self, service, monkeypatch):
        monkeypatch.setenv("IDP_SERVICE_RATE_TABLE", "coa-dev-no-such-table")
        with pytest.raises(ValueError, match="no service runtime is deployed for 'launchpad'"):
            _set(service, [NS], [])


class TestARefusedChangeLeavesALine:
    """Somebody tried to change which namespaces the endpoint serves: who (as stated), what, why not."""

    def _refused(self, caplog) -> list[dict[str, Any]]:
        return [
            json.loads(record.message)
            for record in caplog.records
            if record.levelno == logging.WARNING and f"{ACTION}_refused" in record.message
        ]

    def test_a_pin_changed_in_between_is_logged_with_who_asked_and_what_they_wanted(self, service, caplog):
        _set(service, [NS], [])
        caplog.clear()
        with caplog.at_level(logging.INFO), pytest.raises(ValueError, match="are not what expected says"):
            _set(service, [OTHER_NS], [], by="somebody else")
        (line,) = self._refused(caplog)
        assert line["event"] == f"idp_{ACTION}_refused"
        assert (line["name"], line["by"]) == ("launchpad", "somebody else")
        assert json.loads(line["namespaces"]) == [OTHER_NS] and json.loads(line["expected"]) == []
        assert "are not what expected says" in line["reason"]
        # And it is not the line of a change: nothing was changed.
        changes = [r.message for r in caplog.records if f'"idp_{ACTION}"' in r.message and "refused" not in r.message]
        assert len(changes) == 0

    @pytest.mark.parametrize(
        ("change", "reason"),
        [
            ({"namespaces": ["*"]}, "namespaces must be a list"),
            ({"expected": "everything"}, "expected must be a list"),
            ({"by": ""}, "give by"),
            ({"enabled": True}, "not 'enabled'"),
            ({"name": "ghost"}, "no service identity named"),
        ],
    )
    def test_a_request_refused_before_the_table_is_touched_is_logged_as_sent(self, service, caplog, change, reason):
        event = {"action": ACTION, "name": "launchpad", "namespaces": [NS], "expected": [], "by": BY, **change}
        with caplog.at_level(logging.INFO), pytest.raises(ValueError, match=reason):
            service.handler(event, None)
        (line,) = self._refused(caplog)
        assert line["name"] == event["name"] and line["by"] == event["by"]
        assert reason in line["reason"]
        assert _control(service) is None

    def test_what_is_logged_of_a_refused_request_is_one_line_and_cut(self, service, caplog):
        event = {
            "action": ACTION,
            "name": "launchpad",
            "namespaces": ["x" * 5000],
            "expected": {"nested": ["y" * 5000]},
            "by": "line one\nline two " + "z" * 5000,
        }
        with caplog.at_level(logging.INFO), pytest.raises(ValueError):
            service.handler(event, None)
        (line,) = self._refused(caplog)
        assert len(line["by"]) == 300 and "\n" not in line["by"] and line["by"].startswith("line one?line two")
        assert len(line["namespaces"]) == 800 and len(line["expected"]) == 800
        (record,) = [r for r in caplog.records if f"{ACTION}_refused" in r.message]
        assert "\n" not in record.message

    def test_a_change_that_is_made_writes_the_one_line_of_a_change_and_no_refusal(self, service, caplog):
        with caplog.at_level(logging.INFO):
            _set(service, [NS], [])
        assert self._refused(caplog) == []
