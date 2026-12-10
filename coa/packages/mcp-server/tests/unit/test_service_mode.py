# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Service mode building blocks: configuration, the namespace pin, the option allow-list, the shared call gate
and the service token. No network: DynamoDB is moto, the identity provider is a fake opener."""

from __future__ import annotations

import datetime
import http.server
import ipaddress
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import boto3
import pytest
import structlog
from botocore.exceptions import ClientError, EndpointConnectionError
from coa_mcp import service_mode
from coa_mcp.service_mode import (
    NO_NAMESPACE_MESSAGE,
    CallGate,
    ConcurrencyBound,
    ServiceConfig,
    ServiceControl,
    ServiceRefusal,
    bounded_limit,
    check_query_options,
    default_limit,
    entry_tls_context,
    load_service_config,
    no_redirect_opener,
    pinned_namespace,
    serve_session_scope,
)
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from moto import mock_aws

pytestmark = pytest.mark.unit

PRINCIPAL = "6f1c2a4e-0000-4000-8000-00000000abcd"
NS = "1111aaaa-2222-4333-8444-555555555555"
OTHER_NS = "99999999-2222-4333-8444-555555555555"
TABLE = "coa-dev-mcp-service-calls"
REGION = "cn-northwest-1"
BASE_ENV = {
    "MCP_SERVICE_PRINCIPAL": PRINCIPAL,
    "MCP_SERVICE_RATE_TABLE": TABLE,
    "MCP_SERVICE_RUNTIME_ARN_PARAMETER": "/coa/mcp/service/launchpad/runtime-arn",
    "MCP_SERVICE_RUNTIME_NAME": "coa_dev_mcp_svc_launchpad",
    "MCP_SERVICE_CA_PARAMETER": "/coa/dev/entry/ca-certificate",
    "MCP_SERVICE_USER_ISSUER": "https://192.0.2.10:8443/idp/realms/coa",
    "MCP_SERVICE_USER_JWKS_URI": "http://idp.coa.local:8081/idp/realms/coa/protocol/openid-connect/certs",
    "MCP_SERVICE_USER_USERINFO_URL": "https://192.0.2.10:8443/idp/realms/coa/protocol/openid-connect/userinfo",
    "MCP_SERVICE_USER_AUDIENCE": "coa-mcp-delegated",
    "MCP_SERVICE_USER_AUTHORIZED_PARTIES": "launchpad-web",
}


def _config(**overrides: Any) -> ServiceConfig:
    values: dict[str, Any] = {
        "principal": PRINCIPAL,
        "table_name": TABLE,
        "runtime_arn_parameter": "/coa/mcp/service/launchpad/runtime-arn",
        "runtime_name": "coa_dev_mcp_svc_launchpad",
        "ca_parameter": "/coa/dev/entry/ca-certificate",
        "user_issuer": BASE_ENV["MCP_SERVICE_USER_ISSUER"],
        "user_userinfo_url": BASE_ENV["MCP_SERVICE_USER_USERINFO_URL"],
        "user_audience": "coa-mcp-delegated",
        "user_authorized_parties": ("launchpad-web",),
        "user_jwks_uri": BASE_ENV["MCP_SERVICE_USER_JWKS_URI"],
    }
    values.update(overrides)
    return ServiceConfig(**values)


def _control(*namespaces: str) -> ServiceControl:
    return ServiceControl(namespaces=namespaces or (NS,), calls_per_minute=120, calls_per_day=10_000)


def _refusal(call: Any) -> ServiceRefusal:
    with pytest.raises(ServiceRefusal) as caught:
        call()
    return caught.value


class TestLoadServiceConfig:
    def test_absent_principal_means_not_service_mode_whatever_else_is_set(self) -> None:
        env = {k: v for k, v in BASE_ENV.items() if k != "MCP_SERVICE_PRINCIPAL"}
        assert load_service_config(env) is None
        assert load_service_config({}) is None

    def test_defaults(self) -> None:
        config = load_service_config(BASE_ENV)
        assert config == ServiceConfig(
            principal=PRINCIPAL,
            table_name=TABLE,
            runtime_arn_parameter="/coa/mcp/service/launchpad/runtime-arn",
            runtime_name="coa_dev_mcp_svc_launchpad",
            ca_parameter="/coa/dev/entry/ca-certificate",
            user_issuer="https://192.0.2.10:8443/idp/realms/coa",
            user_userinfo_url="https://192.0.2.10:8443/idp/realms/coa/protocol/openid-connect/userinfo",
            user_audience="coa-mcp-delegated",
            user_authorized_parties=("launchpad-web",),
            user_jwks_uri="http://idp.coa.local:8081/idp/realms/coa/protocol/openid-connect/certs",
            allowed_modes=("standard",),
            allowed_strategies=("nl_to_sql",),
            allowed_tier_overrides=(),
            max_results=200,
            default_max_results=25,
            default_include_properties=True,
            max_timeout_ms=45_000,
            calls_per_minute=120,
            calls_per_day=10_000,
            max_concurrent=4,
            cm_sessions=1,
        )

    def test_the_pin_is_not_among_the_settings(self) -> None:
        """The pin is in the control item."""
        assert not any("namespace" in name for name in vars(load_service_config(BASE_ENV)))

    def test_the_table_of_data_domain_names_is_optional(self) -> None:
        """Read for the names in the list of data domains only; without it the list keeps the opening records."""
        assert load_service_config(BASE_ENV).data_domain_names_table is None
        named = load_service_config({**BASE_ENV, "MCP_SERVICE_DATA_DOMAIN_NAMES_TABLE": "coa-dev-namespaces"})
        assert named is not None and named.data_domain_names_table == "coa-dev-namespaces"

    def test_the_default_result_size(self) -> None:
        """Its own setting; never above the cap, and an explicit value above the cap does not start."""

        def loaded(**env: str) -> ServiceConfig:
            config = load_service_config({**BASE_ENV, **env})
            assert config is not None
            return config

        assert loaded().default_max_results == 25
        assert loaded(MCP_SERVICE_DEFAULT_MAX_RESULTS="40").default_max_results == 40
        assert loaded(MCP_SERVICE_DEFAULT_MAX_RESULTS="200").default_max_results == 200
        assert loaded(MCP_SERVICE_MAX_RESULTS="10").default_max_results == 10
        assert loaded(MCP_SERVICE_MAX_RESULTS="10", MCP_SERVICE_DEFAULT_MAX_RESULTS="10").default_max_results == 10
        with pytest.raises(ValueError, match="MCP_SERVICE_DEFAULT_MAX_RESULTS may not exceed MCP_SERVICE_MAX_RESULTS"):
            loaded(MCP_SERVICE_DEFAULT_MAX_RESULTS="201")
        with pytest.raises(ValueError, match="MCP_SERVICE_DEFAULT_MAX_RESULTS may not exceed"):
            loaded(MCP_SERVICE_MAX_RESULTS="10", MCP_SERVICE_DEFAULT_MAX_RESULTS="11")

    def test_what_include_properties_is_when_the_caller_does_not_say(self) -> None:
        """Absent: ``True``, which is what ``describe_schema`` does by itself. Only ``false`` changes it."""

        def loaded(**env: str) -> bool:
            config = load_service_config({**BASE_ENV, **env})
            assert config is not None
            return config.default_include_properties

        assert loaded() is True
        assert loaded(MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES="true") is True
        assert loaded(MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES="false") is False
        assert loaded(MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES=" False ") is False
        assert loaded(MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES="TRUE") is True

    def test_overrides(self) -> None:
        config = load_service_config(
            {
                **BASE_ENV,
                "MCP_SERVICE_ALLOWED_MODES": "standard, deep-reasoning",
                "MCP_SERVICE_ALLOWED_STRATEGIES": "",
                "MCP_SERVICE_ALLOWED_TIER_OVERRIDES": "1,2",
                "MCP_SERVICE_MAX_RESULTS": "50",
                "MCP_SERVICE_MAX_TIMEOUT_MS": "20000",
                "MCP_SERVICE_CALLS_PER_MINUTE": "7",
                "MCP_SERVICE_CALLS_PER_DAY": "70",
                "MCP_SERVICE_MAX_CONCURRENT_CALLS": "2",
                "MCP_SERVICE_CM_SESSIONS": "4",
            }
        )
        assert config is not None
        assert config.allowed_modes == ("standard", "deep-reasoning")
        assert config.allowed_strategies == ()
        assert config.allowed_tier_overrides == (1, 2)
        assert (config.max_results, config.max_timeout_ms) == (50, 20000)
        assert (config.calls_per_minute, config.calls_per_day) == (7, 70)
        assert (config.max_concurrent, config.cm_sessions) == (2, 4)

    def test_the_user_verifier_s_settings(self) -> None:
        config = load_service_config(
            {
                **BASE_ENV,
                "MCP_SERVICE_USER_ISSUER": " https://192.0.2.10:8443/idp/realms/coa/ ",
                "MCP_SERVICE_USER_AUTHORIZED_PARTIES": "launchpad-web, other-console",
                "MCP_SERVICE_USER_AUDIENCE": " coa-mcp-delegated ",
            }
        )
        assert config is not None
        # No trailing slash: the issuer is compared with the token's ``iss`` to the letter.
        assert config.user_issuer == "https://192.0.2.10:8443/idp/realms/coa"
        assert config.userinfo_url == "https://192.0.2.10:8443/idp/realms/coa/protocol/openid-connect/userinfo"
        # Given, never built from the issuer: another provider answers somewhere else entirely.
        elsewhere = load_service_config(
            {**BASE_ENV, "MCP_SERVICE_USER_USERINFO_URL": "https://login.example.test/connect/userinfo"}
        )
        assert elsewhere is not None
        assert elsewhere.userinfo_url == "https://login.example.test/connect/userinfo"
        assert elsewhere.user_issuer == config.user_issuer
        assert config.user_authorized_parties == ("launchpad-web", "other-console")
        assert config.user_audience == "coa-mcp-delegated"
        assert config.user_jwks_uri == BASE_ENV["MCP_SERVICE_USER_JWKS_URI"]
        # Without a key address the verifier discovers it from the issuer.
        without = load_service_config({k: v for k, v in BASE_ENV.items() if k != "MCP_SERVICE_USER_JWKS_URI"})
        assert without is not None and without.user_jwks_uri is None

    @pytest.mark.parametrize(
        ("change", "named"),
        [
            ({"MCP_SERVICE_PRINCIPAL": ""}, "MCP_SERVICE_PRINCIPAL"),
            ({"MCP_SERVICE_PRINCIPAL": "  "}, "MCP_SERVICE_PRINCIPAL"),
            ({"MCP_SERVICE_RATE_TABLE": None}, "MCP_SERVICE_RATE_TABLE"),
            ({"MCP_SERVICE_RUNTIME_ARN_PARAMETER": None}, "MCP_SERVICE_RUNTIME_ARN_PARAMETER"),
            ({"MCP_SERVICE_RUNTIME_ARN_PARAMETER": " "}, "MCP_SERVICE_RUNTIME_ARN_PARAMETER"),
            ({"MCP_SERVICE_CA_PARAMETER": None}, "MCP_SERVICE_CA_PARAMETER"),
            ({"MCP_SERVICE_CA_PARAMETER": " "}, "MCP_SERVICE_CA_PARAMETER"),
            ({"MCP_SERVICE_RUNTIME_NAME": None}, "MCP_SERVICE_RUNTIME_NAME"),
            ({"MCP_SERVICE_RUNTIME_NAME": ""}, "MCP_SERVICE_RUNTIME_NAME"),
            ({"MCP_SERVICE_RUNTIME_NAME": "coa-dev-mcp-svc"}, "MCP_SERVICE_RUNTIME_NAME"),
            ({"MCP_SERVICE_RUNTIME_NAME": "x" * 49}, "MCP_SERVICE_RUNTIME_NAME"),
            # What a user's token is verified against: all of it, or the server does not start.
            ({"MCP_SERVICE_USER_USERINFO_URL": None}, "MCP_SERVICE_USER_USERINFO_URL"),
            ({"MCP_SERVICE_USER_USERINFO_URL": " "}, "MCP_SERVICE_USER_USERINFO_URL"),
            ({"MCP_SERVICE_USER_USERINFO_URL": "http://192.0.2.10:8080/userinfo"}, "MCP_SERVICE_USER_USERINFO_URL"),
            ({"MCP_SERVICE_USER_ISSUER": None}, "MCP_SERVICE_USER_ISSUER"),
            ({"MCP_SERVICE_USER_ISSUER": " "}, "MCP_SERVICE_USER_ISSUER"),
            ({"MCP_SERVICE_USER_ISSUER": "http://192.0.2.10:8080/idp/realms/coa"}, "MCP_SERVICE_USER_ISSUER"),
            ({"MCP_SERVICE_USER_AUDIENCE": None}, "MCP_SERVICE_USER_AUDIENCE"),
            ({"MCP_SERVICE_USER_AUDIENCE": " "}, "MCP_SERVICE_USER_AUDIENCE"),
            ({"MCP_SERVICE_USER_AUTHORIZED_PARTIES": None}, "MCP_SERVICE_USER_AUTHORIZED_PARTIES"),
            ({"MCP_SERVICE_USER_AUTHORIZED_PARTIES": " , "}, "MCP_SERVICE_USER_AUTHORIZED_PARTIES"),
            ({"MCP_SERVICE_ALLOWED_TIER_OVERRIDES": "1,x"}, "MCP_SERVICE_ALLOWED_TIER_OVERRIDES"),
            ({"MCP_SERVICE_ALLOWED_TIER_OVERRIDES": "4"}, "MCP_SERVICE_ALLOWED_TIER_OVERRIDES"),
            ({"MCP_SERVICE_MAX_RESULTS": "0"}, "MCP_SERVICE_MAX_RESULTS"),
            ({"MCP_SERVICE_DEFAULT_MAX_RESULTS": "0"}, "MCP_SERVICE_DEFAULT_MAX_RESULTS"),
            ({"MCP_SERVICE_DEFAULT_MAX_RESULTS": "many"}, "MCP_SERVICE_DEFAULT_MAX_RESULTS"),
            ({"MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES": ""}, "MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES"),
            ({"MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES": "0"}, "MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES"),
            ({"MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES": "no"}, "MCP_SERVICE_DEFAULT_INCLUDE_PROPERTIES"),
            ({"MCP_SERVICE_MAX_TIMEOUT_MS": "-1"}, "MCP_SERVICE_MAX_TIMEOUT_MS"),
            ({"MCP_SERVICE_CALLS_PER_MINUTE": "many"}, "MCP_SERVICE_CALLS_PER_MINUTE"),
            ({"MCP_SERVICE_CALLS_PER_DAY": ""}, "MCP_SERVICE_CALLS_PER_DAY"),
            ({"MCP_SERVICE_MAX_CONCURRENT_CALLS": "0"}, "MCP_SERVICE_MAX_CONCURRENT_CALLS"),
            ({"MCP_SERVICE_CM_SESSIONS": "5"}, "MCP_SERVICE_CM_SESSIONS"),
            ({"MCP_SERVICE_CM_SESSIONS": "0"}, "MCP_SERVICE_CM_SESSIONS"),
        ],
    )
    def test_a_half_configured_service_runtime_does_not_start(self, change: dict, named: str) -> None:
        env = {**BASE_ENV}
        for key, value in change.items():
            if value is None:
                del env[key]
            else:
                env[key] = value
        with pytest.raises(ValueError, match=named):
            load_service_config(env)

    def test_reads_the_process_environment_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for key in BASE_ENV:
            monkeypatch.delenv(key, raising=False)
        assert load_service_config() is None
        for key, value in BASE_ENV.items():
            monkeypatch.setenv(key, value)
        assert load_service_config() == load_service_config(BASE_ENV)


class TestPin:
    """The pin against the control item as the call read it (``ServiceControl``)."""

    def test_the_pinned_namespace_passes(self) -> None:
        assert pinned_namespace(_control(), NS) == NS

    @pytest.mark.parametrize("absent", [None, ""])
    def test_absent_means_the_only_pinned_namespace(self, absent: str | None) -> None:
        assert pinned_namespace(_control(), absent) == NS

    @pytest.mark.parametrize("absent", [None, ""])
    def test_absent_with_two_pinned_is_refused(self, absent: str | None) -> None:
        refusal = _refusal(lambda: pinned_namespace(_control(NS, OTHER_NS), absent))
        assert refusal.reason == "namespace_required"
        assert "namespaceId" in str(refusal)

    @pytest.mark.parametrize("requested", [OTHER_NS, NS.upper(), NS + " ", "*", NS[:-1]])
    def test_any_other_namespace_is_refused_without_naming_the_pin(self, requested: str) -> None:
        refusal = _refusal(lambda: pinned_namespace(_control(), requested))
        assert refusal.reason == "namespace_not_pinned"
        assert NS not in str(refusal)

    def test_each_of_two_pinned_passes(self) -> None:
        control = _control(NS, OTHER_NS)
        assert pinned_namespace(control, OTHER_NS) == OTHER_NS
        assert pinned_namespace(control, NS) == NS


def _query_options(config: ServiceConfig | None = None, **given: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "mode": None,
        "strategy": None,
        "tier_override": None,
        "include_debug_info": None,
        "max_results": None,
        "timeout_ms": None,
    }
    arguments.update(given)
    return check_query_options(config or _config(), **arguments)


class TestQueryOptions:
    def test_everything_absent_takes_the_caps_and_no_debug_info(self) -> None:
        assert _query_options() == {
            "mode": None,
            "strategy": None,
            "tier_override": None,
            "include_debug_info": False,
            "max_results": 200,
            "timeout_ms": 45_000,
        }

    def test_allowed_values_pass_unchanged(self) -> None:
        options = _query_options(
            mode="standard", strategy="nl_to_sql", include_debug_info=False, max_results=200, timeout_ms=45_000
        )
        assert options == {
            "mode": "standard",
            "strategy": "nl_to_sql",
            "tier_override": None,
            "include_debug_info": False,
            "max_results": 200,
            "timeout_ms": 45_000,
        }
        assert _query_options(max_results=1, timeout_ms=1)["max_results"] == 1
        assert _query_options(max_results=1, timeout_ms=1)["timeout_ms"] == 1

    @pytest.mark.parametrize(
        ("given", "named"),
        [
            ({"mode": "deep-reasoning"}, "mode"),
            ({"mode": "Standard"}, "mode"),
            ({"mode": ""}, "mode"),
            ({"strategy": "best"}, "strategy"),
            ({"strategy": "ontop"}, "strategy"),
            ({"strategy": "deep-reasoning"}, "strategy"),
            ({"strategy": "nl_to_sql_first"}, "strategy"),
            ({"tier_override": 1}, "tierOverride"),
            ({"tier_override": 2}, "tierOverride"),
            ({"tier_override": 3}, "tierOverride"),
            ({"tier_override": 0}, "tierOverride"),
            ({"include_debug_info": True}, "includeDebugInfo"),
            ({"max_results": 201}, "maxResults"),
            ({"max_results": 0}, "maxResults"),
            ({"max_results": -5}, "maxResults"),
            ({"max_results": True}, "maxResults"),
            ({"max_results": 10.0}, "maxResults"),
            ({"timeout_ms": 45_001}, "timeoutMs"),
            ({"timeout_ms": 0}, "timeoutMs"),
            ({"timeout_ms": True}, "timeoutMs"),
            ({"timeout_ms": 1000.0}, "timeoutMs"),
        ],
    )
    def test_a_value_outside_the_allow_list_is_refused_and_named(self, given: dict, named: str) -> None:
        refusal = _refusal(lambda: _query_options(**given))
        assert refusal.reason == "option_not_allowed"
        assert str(refusal).startswith(named + " ")

    def test_the_operator_can_widen_the_allow_list(self) -> None:
        config = _config(
            allowed_modes=("standard", "deep-reasoning"),
            allowed_strategies=("nl_to_sql", "best"),
            allowed_tier_overrides=(2,),
            max_results=1000,
            max_timeout_ms=60_000,
        )
        options = _query_options(
            config, mode="deep-reasoning", strategy="best", tier_override=2, max_results=1000, timeout_ms=60_000
        )
        assert (options["mode"], options["strategy"], options["tier_override"]) == ("deep-reasoning", "best", 2)
        assert (options["max_results"], options["timeout_ms"]) == (1000, 60_000)
        assert _refusal(lambda: _query_options(config, tier_override=3)).reason == "option_not_allowed"

    def test_an_empty_allow_list_refuses_every_explicit_value(self) -> None:
        config = _config(allowed_modes=(), allowed_strategies=())
        assert _refusal(lambda: _query_options(config, mode="standard")).reason == "option_not_allowed"
        assert _refusal(lambda: _query_options(config, strategy="nl_to_sql")).reason == "option_not_allowed"
        assert _query_options(config)["mode"] is None

    def test_bounded_limit(self) -> None:
        config = _config(max_results=50)
        assert bounded_limit(config, "topK", None) == 50
        assert bounded_limit(config, "topK", 50) == 50
        assert bounded_limit(config, "topK", 1) == 1
        refusal = _refusal(lambda: bounded_limit(config, "topK", 51))
        assert str(refusal) == "topK may not exceed 50 on this endpoint"

    def test_default_limit(self) -> None:
        """Absent takes the default, not the cap; an explicit value is held to the cap."""
        config = _config(max_results=50, default_max_results=20)
        assert default_limit(config, "maxResults", None) == 20
        assert default_limit(config, "maxResults", 50) == 50
        assert default_limit(config, "maxResults", 1) == 1
        assert str(_refusal(lambda: default_limit(config, "maxResults", 51))) == (
            "maxResults may not exceed 50 on this endpoint"
        )
        assert _refusal(lambda: default_limit(config, "maxResults", 0)).reason == "option_not_allowed"
        # A configuration built by hand with the default above the cap still never exceeds the cap.
        assert default_limit(_config(max_results=4), "maxResults", None) == 4


class TestServeSessionScope:
    def test_one_session_is_the_namespace_whatever_the_mcp_session(self) -> None:
        config = _config()
        assert {serve_session_scope(config, NS, session) for session in (None, "a", "b", "c" * 40)} == {NS}

    def test_a_pool_is_bounded_and_stable(self) -> None:
        config = _config(cm_sessions=3)
        scopes = {serve_session_scope(config, NS, f"session-{i}") for i in range(200)}
        assert scopes == {NS, f"{NS}#slot-1", f"{NS}#slot-2"}
        assert serve_session_scope(config, NS, "session-7") == serve_session_scope(config, NS, "session-7")
        assert serve_session_scope(config, NS, None) == serve_session_scope(config, NS, "")


@pytest.fixture
def dynamodb(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    with mock_aws():
        client = boto3.client("dynamodb", region_name=REGION)
        client.create_table(
            TableName=TABLE,
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield client


def _items(client: Any) -> dict[str, dict]:
    return {item["sk"]["S"]: item for item in client.scan(TableName=TABLE)["Items"]}


# 2026-11-29 10:15:30 UTC
NOW = 1795947330


RUNTIME_ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/coa_dev_mcp_svc_launchpad-AbCd123456"
CONTROL_KEY = {"pk": {"S": f"SERVICE#{PRINCIPAL}"}, "sk": {"S": "CONTROL"}}


class _Ssm:
    """The stack's parameter holding the ARN of the runtime that is deployed now."""

    def __init__(self, value: str = RUNTIME_ARN) -> None:
        self.value = value
        self.reads: list[str] = []
        self.error: Exception | None = None

    def get_parameter(self, Name: str) -> dict:  # noqa: N803 - boto3's name
        self.reads.append(Name)
        if self.error:
            raise self.error
        return {"Parameter": {"Value": self.value}}


def _enable(client: Any, principal: str = PRINCIPAL, **attributes: Any) -> None:
    item = {
        "pk": {"S": f"SERVICE#{principal}"},
        "sk": {"S": "CONTROL"},
        "enabled": {"BOOL": True},
        "verifiedRuntimeArn": {"S": RUNTIME_ARN},
        "namespaces": {"SS": [NS]},
    }
    item.update(attributes)
    client.put_item(TableName=TABLE, Item={name: value for name, value in item.items() if value is not None})


def _gate(client: Any, config: ServiceConfig | None = None, **kwargs: Any) -> CallGate:
    kwargs.setdefault("ssm_client", _Ssm())
    kwargs.setdefault("sleep", lambda _: None)
    return CallGate(config or _config(), client, **kwargs)


def _admit(gate: CallGate, now: float | None = None) -> ServiceControl:
    """One call through the gate: the control item as read, then the count."""
    control = gate.control()
    gate.admit(control, now)
    return control


def _outcome(gate: CallGate, now: float) -> str:
    """One call through the gate: ``ok``, or the reason it was refused for."""
    try:
        _admit(gate, now)
    except ServiceRefusal as refusal:
        return refusal.reason
    return "ok"


class _OneRequestAtATime:
    """The stand-in table behind a lock, for calls made from several threads.

    DynamoDB evaluates a conditional update against the latest version of the item and applies
    it as one step. moto reads the item, evaluates the condition and writes in separate steps
    with nothing held between them, so two threads can both pass ``calls < limit`` on the same
    value: the gate's own request, sent straight to moto from 32 threads, now and then counts
    21 under a limit of 20. Behind this lock the stand-in answers as the table does.
    """

    def __init__(self, client: Any) -> None:
        self._client = client
        self._lock = threading.Lock()

    def get_item(self, **kwargs: Any) -> Any:
        with self._lock:
            return self._client.get_item(**kwargs)

    def update_item(self, **kwargs: Any) -> Any:
        with self._lock:
            return self._client.update_item(**kwargs)


class _WithACallBetween:
    """The stand-in table for one call; just before that call's ``at``-th request, ``arrives`` runs."""

    def __init__(self, client: Any, at: int = 0, arrives: Callable[[], None] | None = None) -> None:
        self._client = client
        self._at = at
        self._arrives = arrives
        self.requests = 0

    def _request(self, name: str, kwargs: dict[str, Any]) -> Any:
        self.requests += 1
        if self._arrives is not None and self.requests == self._at:
            self._arrives()
        return getattr(self._client, name)(**kwargs)

    def get_item(self, **kwargs: Any) -> Any:
        return self._request("get_item", kwargs)

    def update_item(self, **kwargs: Any) -> Any:
        return self._request("update_item", kwargs)


class TestCallGate:
    def test_without_a_control_item_every_call_is_refused_and_nothing_is_counted(self, dynamodb: Any) -> None:
        refusal = _refusal(lambda: _admit(_gate(dynamodb), NOW))
        assert refusal.reason == "disabled"
        assert str(refusal) == "This service identity is not enabled"
        assert _items(dynamodb) == {}

    @pytest.mark.parametrize(
        "attributes",
        [
            {"enabled": {"BOOL": False}},
            {"enabled": {"S": "true"}},
            {"enabled": {"N": "1"}},
            {"enabled": {"NULL": True}},
        ],
    )
    def test_anything_but_enabled_true_is_disabled(self, dynamodb: Any, attributes: dict) -> None:
        _enable(dynamodb, **attributes)
        assert _refusal(lambda: _admit(_gate(dynamodb), NOW)).reason == "disabled"
        assert set(_items(dynamodb)) == {"CONTROL"}

    def test_a_control_item_without_the_flag_is_disabled(self, dynamodb: Any) -> None:
        dynamodb.put_item(TableName=TABLE, Item={**CONTROL_KEY, "verifiedRuntimeArn": {"S": RUNTIME_ARN}})
        assert _refusal(lambda: _admit(_gate(dynamodb), NOW)).reason == "disabled"

    def test_enabled_for_the_deployed_runtime_a_call_is_counted_in_the_minute_and_the_day(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        gate = _gate(dynamodb)
        _admit(gate, NOW)
        _admit(gate, NOW + 1)
        items = _items(dynamodb)
        assert set(items) == {"CONTROL", "MIN#202611291015", "DAY#20261129"}
        assert items["MIN#202611291015"]["calls"]["N"] == "2"
        assert items["DAY#20261129"]["calls"]["N"] == "2"
        assert all(item["pk"]["S"] == f"SERVICE#{PRINCIPAL}" for item in items.values())
        assert items["MIN#202611291015"]["expiresAt"]["N"] == str(NOW + 1 + 3600)
        assert items["DAY#20261129"]["expiresAt"]["N"] == str(NOW + 1 + 3 * 24 * 3600)

    def test_the_control_item_is_read_consistently_on_every_call(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        reads: list[dict] = []
        real = dynamodb.get_item

        def get_item(**kwargs: Any) -> Any:
            reads.append(kwargs)
            return real(**kwargs)

        dynamodb.get_item = get_item
        gate = _gate(dynamodb)
        _admit(gate, NOW)
        _admit(gate, NOW)
        assert len(reads) == 2
        assert all(read["ConsistentRead"] is True and read["Key"] == CONTROL_KEY for read in reads)

    def test_disabling_stops_the_same_instance_at_its_next_call_and_enabling_restores_it(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        gate = _gate(dynamodb)
        _admit(gate, NOW)
        _enable(dynamodb, enabled={"BOOL": False})
        assert _refusal(lambda: _admit(gate, NOW)).reason == "disabled"
        _enable(dynamodb)
        _admit(gate, NOW)
        assert _items(dynamodb)["DAY#20261129"]["calls"]["N"] == "2"

    def test_enabled_for_another_runtime_than_the_deployed_one_is_refused(self, dynamodb: Any) -> None:
        """A replaced runtime comes up without a resource policy: the old verification does not carry over."""
        _enable(dynamodb, verifiedRuntimeArn={"S": RUNTIME_ARN.replace("AbCd123456", "ZzZz999999")})
        with structlog.testing.capture_logs() as logs:
            refusal = _refusal(lambda: _admit(_gate(dynamodb), NOW))
        assert refusal.reason == "policy_unverified"
        assert str(refusal) == "This service identity is not enabled"
        assert [entry["event"] for entry in logs] == ["service_runtime_not_verified"]
        assert set(_items(dynamodb)) == {"CONTROL"}

    @pytest.mark.parametrize(
        "own_name",
        [
            # A replacement, created under a new name while the parameter still names the old runtime.
            "coa_dev_mcp_svc_launchpad2",
            "coa_dev_mcp_svc_launchpa",
            "coa_dev_mcp_svc",
            "coa_dev_mcp_server",
            "COA_DEV_MCP_SVC_LAUNCHPAD",
        ],
    )
    def test_a_runtime_the_parameter_does_not_name_refuses_even_though_the_named_one_is_verified_and_enabled(
        self, dynamodb: Any, own_name: str
    ) -> None:
        """A replacement has no resource policy; the stack's parameter still points at the runtime it replaces."""
        _enable(dynamodb)
        with structlog.testing.capture_logs() as logs:
            refusal = _refusal(lambda: _admit(_gate(dynamodb, _config(runtime_name=own_name)), NOW))
        assert refusal.reason == "policy_unverified"
        assert [entry["event"] for entry in logs] == ["service_runtime_is_not_the_deployed_one"]
        assert set(_items(dynamodb)) == {"CONTROL"}

    @pytest.mark.parametrize(
        "parameter",
        [
            "coa_dev_mcp_svc_launchpad-AbCd123456",
            RUNTIME_ARN + "/runtime-endpoint/DEFAULT",
            RUNTIME_ARN.replace("-AbCd123456", ""),
            RUNTIME_ARN.replace("-AbCd123456", "-"),
            RUNTIME_ARN.replace("-AbCd123456", "-Ab-Cd"),
            "not an arn",
        ],
    )
    def test_a_parameter_that_is_not_this_runtimes_arn_refuses_even_when_the_control_item_repeats_it(
        self, dynamodb: Any, parameter: str
    ) -> None:
        _enable(dynamodb, verifiedRuntimeArn={"S": parameter})
        refusal = _refusal(lambda: _admit(_gate(dynamodb, ssm_client=_Ssm(parameter)), NOW))
        assert refusal.reason == "policy_unverified"

    def test_enabled_without_a_verified_runtime_is_refused(self, dynamodb: Any) -> None:
        dynamodb.put_item(TableName=TABLE, Item={**CONTROL_KEY, "enabled": {"BOOL": True}})
        assert _refusal(lambda: _admit(_gate(dynamodb), NOW)).reason == "policy_unverified"

    def test_the_deployed_runtime_is_read_from_the_configured_parameter_and_remembered_for_30_seconds(
        self, dynamodb: Any
    ) -> None:
        _enable(dynamodb)
        ssm, clock = _Ssm(), [1000.0]
        gate = _gate(dynamodb, ssm_client=ssm, clock=lambda: clock[0])
        _admit(gate, NOW)
        clock[0] += 29.9
        _admit(gate, NOW)
        assert ssm.reads == ["/coa/mcp/service/launchpad/runtime-arn"]
        # The runtime is replaced: within the cache time this instance notices and stops.
        ssm.value = RUNTIME_ARN.replace("AbCd123456", "NewRuntime1")
        clock[0] += 0.2
        assert _refusal(lambda: _admit(gate, NOW)).reason == "policy_unverified"
        assert len(ssm.reads) == 2

    @pytest.mark.parametrize(
        "broken",
        [
            ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter"),
            ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetParameter"),
            EndpointConnectionError(endpoint_url="https://ssm.invalid"),
        ],
    )
    def test_not_knowing_the_deployed_runtime_fails_closed(self, dynamodb: Any, broken: Exception) -> None:
        _enable(dynamodb)
        ssm = _Ssm()
        ssm.error = broken
        refusal = _refusal(lambda: _admit(_gate(dynamodb, ssm_client=ssm), NOW))
        assert refusal.reason == "limiter_unavailable"
        assert set(_items(dynamodb)) == {"CONTROL"}

    def test_an_empty_parameter_fails_closed(self, dynamodb: Any) -> None:
        _enable(dynamodb, verifiedRuntimeArn={"S": ""})
        assert _refusal(lambda: _admit(_gate(dynamodb, ssm_client=_Ssm("")), NOW)).reason == "limiter_unavailable"

    def test_the_minute_limit_holds_across_two_instances_and_resets_next_minute(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        config = _config(calls_per_minute=3)
        first = _gate(dynamodb, config)
        second = _gate(boto3.client("dynamodb", region_name=REGION), config)
        _admit(first, NOW)
        _admit(second, NOW)
        _admit(first, NOW)
        for gate in (first, second):
            refusal = _refusal(lambda gate=gate: _admit(gate, NOW + 5))
            assert refusal.reason == "rate_minute"
            assert "minute" in str(refusal)
        assert _items(dynamodb)["MIN#202611291015"]["calls"]["N"] == "3"
        # A call refused by the minute limit is not counted against the day.
        assert _items(dynamodb)["DAY#20261129"]["calls"]["N"] == "3"
        _admit(second, NOW + 60)
        assert _items(dynamodb)["MIN#202611291016"]["calls"]["N"] == "1"

    def test_the_day_limit_holds_across_minutes_and_instances(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        config = _config(calls_per_day=2)
        first = _gate(dynamodb, config)
        second = _gate(boto3.client("dynamodb", region_name=REGION), config)
        _admit(first, NOW)
        _admit(second, NOW + 120)
        refusal = _refusal(lambda: _admit(first, NOW + 240))
        assert refusal.reason == "rate_day"
        assert "Daily" in str(refusal)
        assert _items(dynamodb)["DAY#20261129"]["calls"]["N"] == "2"
        _admit(second, NOW + 24 * 3600)

    def test_many_concurrent_calls_are_admitted_exactly_up_to_the_limit(self, dynamodb: Any) -> None:
        """No call is refused because another was counting at the same moment, and none is one too many."""
        _enable(dynamodb)
        config = _config(calls_per_minute=20)
        table = _OneRequestAtATime(dynamodb)
        # Two instances of the runtime, sixteen calls at once in each.
        instances = [_gate(table, config), _gate(table, config)]
        outcomes: list[str] = []
        threads = [
            threading.Thread(target=lambda gate=gate: outcomes.append(_outcome(gate, NOW)))
            for gate in instances
            for _ in range(16)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(outcomes) == ["ok"] * 20 + ["rate_minute"] * 12
        assert _items(dynamodb)["MIN#202611291015"]["calls"]["N"] == "20"
        assert _items(dynamodb)["DAY#20261129"]["calls"]["N"] == "20"

    @pytest.mark.parametrize(
        ("limit", "reason", "counter"),
        [("calls_per_minute", "rate_minute", "MIN#%Y%m%d%H%M"), ("calls_per_day", "rate_day", "DAY#%Y%m%d")],
    )
    def test_a_call_that_arrives_between_two_requests_of_another_is_never_one_over_the_limit(
        self, dynamodb: Any, limit: str, reason: str, counter: str
    ) -> None:
        """Whether a call is under the limit, and counting it, are one request to the table.

        A second call at each point of the first, made on purpose: it runs whole just before the
        first call's first request, its second, and so on to its last. With a limit of one, one of
        the two is admitted every time. A gate that read the count in one request and wrote it in
        the next would admit both when the second call arrives between the two.
        """
        _enable(dynamodb)
        config = _config(**{limit: 1})
        alone = _WithACallBetween(dynamodb)
        assert _outcome(_gate(alone, config), NOW) == "ok"
        assert alone.requests >= 3  # the control item, the minute, the day
        for at in range(1, alone.requests + 1):
            now = NOW + at * 24 * 3600  # a minute and a day nothing has been counted in
            outcomes: list[str] = []

            def arrives(now: float = now, outcomes: list[str] = outcomes) -> None:
                outcomes.append(_outcome(_gate(dynamodb, config), now))

            outcomes.append(_outcome(_gate(_WithACallBetween(dynamodb, at, arrives), config), now))
            assert sorted(outcomes) == ["ok", reason], f"the second call arrived before request {at}"
            assert _items(dynamodb)[time.strftime(counter, time.gmtime(now))]["calls"]["N"] == "1"

    def test_limits_in_the_control_item_replace_the_configured_defaults(self, dynamodb: Any) -> None:
        _enable(dynamodb, callsPerMinute={"N": "1"})
        gate = _gate(dynamodb, _config(calls_per_minute=100, calls_per_day=100))
        _admit(gate, NOW)
        assert _refusal(lambda: _admit(gate, NOW)).reason == "rate_minute"
        # Raised by the operator: effective at the next call, no restart.
        _enable(dynamodb, callsPerMinute={"N": "3"}, callsPerDay={"N": "2"})
        _admit(gate, NOW)
        assert _refusal(lambda: _admit(gate, NOW)).reason == "rate_day"

    @pytest.mark.parametrize("value", [{"S": "many"}, {"N": "0"}, {"N": "-5"}, {"BOOL": True}])
    def test_a_malformed_limit_in_the_control_item_fails_closed(self, dynamodb: Any, value: dict) -> None:
        _enable(dynamodb, callsPerDay=value)
        refusal = _refusal(lambda: _admit(_gate(dynamodb), NOW))
        assert refusal.reason == "limiter_unavailable"
        assert set(_items(dynamodb)) == {"CONTROL"}

    # ── the namespace pin, which is in the control item ─────────────────────

    def test_the_pin_is_what_the_control_item_lists(self, dynamodb: Any) -> None:
        _enable(dynamodb, namespaces={"SS": [OTHER_NS, NS]})
        control = _gate(dynamodb).control()
        assert control.namespaces == tuple(sorted((NS, OTHER_NS)))
        assert (control.calls_per_minute, control.calls_per_day) == (120, 10_000)
        # Reading the item counts nothing.
        assert set(_items(dynamodb)) == {"CONTROL"}

    def test_enabled_and_verified_but_without_a_pin_every_call_is_refused_and_nothing_is_counted(
        self, dynamodb: Any
    ) -> None:
        """No default namespace and no "all of them": an endpoint nobody has opened serves nothing."""
        _enable(dynamodb, namespaces=None)
        refusal = _refusal(lambda: _admit(_gate(dynamodb), NOW))
        assert refusal.reason == "no_namespace_pin"
        assert str(refusal) == NO_NAMESPACE_MESSAGE
        assert set(_items(dynamodb)) == {"CONTROL"}

    @pytest.mark.parametrize(
        "value",
        [
            {"S": NS},
            {"L": [{"S": NS}]},
            {"NS": ["1"]},
            {"BOOL": True},
            {"NULL": True},
            {"M": {NS: {"BOOL": True}}},
            {"SS": []},
            {"SS": ["*"]},
            {"SS": [NS, "*"]},
            {"SS": [NS, ""]},
            {"SS": [NS, f" {OTHER_NS}"]},
            {"SS": [NS, "x" * 65]},
            {"SS": [NS, NS]},
            {"SS": [f"ns-{n}" for n in range(11)]},
            {"SS": [NS], "S": NS},
            {"SS": NS},
            {"SS": [NS, 7]},
            "everything",
        ],
    )
    def test_a_pin_that_is_not_a_set_of_namespace_ids_serves_nothing(self, value: Any) -> None:
        """Not even the well-formed part of it: one bad entry and the whole pin is refused."""

        class _Table:
            writes = 0

            def get_item(self, **_: Any) -> dict:
                return {
                    "Item": {
                        **CONTROL_KEY,
                        "enabled": {"BOOL": True},
                        "verifiedRuntimeArn": {"S": RUNTIME_ARN},
                        "namespaces": value,
                    }
                }

            def update_item(self, **_: Any) -> None:
                self.writes += 1

        table = _Table()
        with structlog.testing.capture_logs() as logs:
            refusal = _refusal(lambda: _admit(_gate(table), NOW))
        assert refusal.reason == "bad_namespace_pin"
        assert str(refusal) == NO_NAMESPACE_MESSAGE
        assert table.writes == 0
        assert [line["event"] for line in logs] == ["service_bad_namespace_pin"]
        assert NS not in str(logs)

    def test_ten_namespaces_are_the_most_a_pin_holds(self, dynamodb: Any) -> None:
        _enable(dynamodb, namespaces={"SS": [f"ns-{n}" for n in range(10)]})
        assert len(_gate(dynamodb).control().namespaces) == 10

    def test_a_changed_pin_is_in_force_at_the_same_instances_next_call(self, dynamodb: Any) -> None:
        """Nothing of the item is remembered: no restart, no deployment, no waiting."""
        _enable(dynamodb)
        gate = _gate(dynamodb)
        assert pinned_namespace(_admit(gate, NOW), NS) == NS
        _enable(dynamodb, namespaces={"SS": [OTHER_NS]})
        after = _admit(gate, NOW)
        assert after.namespaces == (OTHER_NS,)
        assert _refusal(lambda: pinned_namespace(after, NS)).reason == "namespace_not_pinned"
        _enable(dynamodb, namespaces=None)
        assert _refusal(lambda: _admit(gate, NOW)).reason == "no_namespace_pin"
        _enable(dynamodb)
        assert pinned_namespace(_admit(gate, NOW), NS) == NS

    def test_a_call_is_carried_out_under_the_item_it_read(self, dynamodb: Any) -> None:
        """A call under way when the pin is taken away is not cut: it read the item before."""
        _enable(dynamodb)
        gate = _gate(dynamodb)
        read_before = gate.control()
        _enable(dynamodb, namespaces=None)
        gate.admit(read_before, NOW)
        assert pinned_namespace(read_before, NS) == NS
        assert _items(dynamodb)["DAY#20261129"]["calls"]["N"] == "1"
        assert _refusal(gate.control).reason == "no_namespace_pin"

    @pytest.mark.parametrize(
        ("attributes", "reason"),
        [
            ({"enabled": {"BOOL": False}}, "disabled"),
            ({"verifiedRuntimeArn": {"S": RUNTIME_ARN.replace("AbCd123456", "ZzZz999999")}}, "policy_unverified"),
        ],
    )
    def test_a_pin_opens_nothing_on_an_endpoint_that_is_not_enabled_and_verified(
        self, dynamodb: Any, attributes: dict, reason: str
    ) -> None:
        _enable(dynamodb, **attributes)
        assert _refusal(_gate(dynamodb).control).reason == reason

    # ── the record of a changed pin: for the log, never for a decision ──────

    def test_a_pin_that_is_not_the_one_this_process_read_last_is_logged_with_both(self, dynamodb: Any) -> None:
        """Also when nobody went through the initializer: here the table is written directly."""
        _enable(dynamodb)
        gate = _gate(dynamodb)
        with structlog.testing.capture_logs() as logs:
            gate.control()  # the first read of this process: nothing to compare with
            gate.control()  # the same pin
        assert logs == []
        _enable(dynamodb, namespaces={"SS": [OTHER_NS, NS]})
        with structlog.testing.capture_logs() as logs:
            gate.control()
            gate.control()
        (line,) = logs
        assert line == {
            "event": "service_namespace_pin_changed",
            "log_level": "warning",
            "principal": PRINCIPAL,
            "previous": [NS],
            "current": sorted([NS, OTHER_NS]),
        }

    def test_a_pin_taken_away_or_edited_into_something_else_is_logged_too(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        gate = _gate(dynamodb)
        gate.control()
        _enable(dynamodb, namespaces=None)
        with structlog.testing.capture_logs() as logs:
            assert _refusal(gate.control).reason == "no_namespace_pin"
            assert _refusal(gate.control).reason == "no_namespace_pin"
        assert [(line["event"], line["previous"], line["current"]) for line in logs] == [
            ("service_namespace_pin_changed", [NS], [])
        ]
        _enable(dynamodb, namespaces={"S": NS})
        with structlog.testing.capture_logs() as logs:
            assert _refusal(gate.control).reason == "bad_namespace_pin"
        assert [(line["event"], line.get("previous"), line.get("current")) for line in logs] == [
            ("service_bad_namespace_pin", None, None),
            ("service_namespace_pin_changed", [], None),
        ]
        _enable(dynamodb)
        with structlog.testing.capture_logs() as logs:
            gate.control()
        assert [(line["previous"], line["current"]) for line in logs] == [(None, [NS])]

    def test_a_process_whose_first_read_finds_no_pin_logs_the_first_one_it_sees_afterwards(self, dynamodb: Any) -> None:
        _enable(dynamodb, namespaces=None)
        gate = _gate(dynamodb)
        with structlog.testing.capture_logs() as logs:
            assert _refusal(gate.control).reason == "no_namespace_pin"
        assert logs == []
        _enable(dynamodb)
        with structlog.testing.capture_logs() as logs:
            gate.control()
        assert [(line["previous"], line["current"]) for line in logs] == [([], [NS])]

    def test_what_is_kept_for_the_log_decides_nothing(self, dynamodb: Any) -> None:
        """Whatever the record says, the call is decided by the item it has just read."""
        _enable(dynamodb)
        gate = _gate(dynamodb)
        gate.control()
        gate._last_pin = (OTHER_NS,)  # noqa: SLF001 - the record, made wrong on purpose
        control = gate.control()
        assert control.namespaces == (NS,)
        assert _refusal(lambda: pinned_namespace(control, OTHER_NS)).reason == "namespace_not_pinned"
        _enable(dynamodb, namespaces=None)
        gate._last_pin = (NS,)  # noqa: SLF001
        assert _refusal(gate.control).reason == "no_namespace_pin"

    def test_an_endpoint_that_is_not_enabled_reads_no_pin_and_logs_no_change(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        gate = _gate(dynamodb)
        gate.control()
        _enable(dynamodb, enabled={"BOOL": False}, namespaces={"SS": [OTHER_NS]})
        with structlog.testing.capture_logs() as logs:
            assert _refusal(gate.control).reason == "disabled"
        assert logs == []

    def test_the_gate_writes_the_two_counter_attributes_and_never_the_control_item(self, dynamodb: Any) -> None:
        """What the runtime's role is allowed to write (``pk``, ``sk``, ``calls``, ``expiresAt``) is all it writes."""
        _enable(dynamodb)
        written: list[dict] = []
        real = dynamodb.update_item

        def update_item(**kwargs: Any) -> Any:
            written.append(kwargs)
            return real(**kwargs)

        dynamodb.update_item = update_item
        before = _items(dynamodb)["CONTROL"]
        _admit(_gate(dynamodb), NOW)
        assert [write["Key"]["sk"]["S"] for write in written] == ["MIN#202611291015", "DAY#20261129"]
        assert all(
            set(write["ExpressionAttributeNames"].values()) == {"calls", "expiresAt"} and "ReturnValues" not in write
            for write in written
        )
        assert _items(dynamodb)["CONTROL"] == before

    def test_another_principal_has_its_own_control_item_and_counters(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        other = _config(calls_per_minute=1, principal="another-sub")
        assert _refusal(lambda: _admit(_gate(dynamodb, other), NOW)).reason == "disabled"
        _enable(dynamodb, principal="another-sub")
        _admit(_gate(dynamodb, other), NOW)
        _admit(_gate(dynamodb, _config(calls_per_minute=1)), NOW)
        assert _refusal(lambda: _admit(_gate(dynamodb, _config(calls_per_minute=1)), NOW)).reason == "rate_minute"

    def test_a_missing_table_fails_closed(self, dynamodb: Any) -> None:
        gate = _gate(dynamodb, _config(table_name="no-such-table"))
        with structlog.testing.capture_logs() as logs:
            refusal = _refusal(lambda: _admit(gate, NOW))
        assert refusal.reason == "limiter_unavailable"
        assert "no-such-table" not in str(refusal)
        assert [entry["event"] for entry in logs] == ["service_call_gate_unavailable"]
        assert logs[0]["step"] == "control"

    @pytest.mark.parametrize("step", ["get_item", "update_item"])
    @pytest.mark.parametrize(
        ("error", "attempts"),
        [
            (ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "x"), 1),
            (ClientError({"Error": {"Code": "ValidationException"}}, "x"), 1),
            (EndpointConnectionError(endpoint_url="https://dynamodb.invalid"), 1),
            (ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "x"), 3),
            (ClientError({"Error": {"Code": "ThrottlingException"}}, "x"), 3),
            (ClientError({"Error": {"Code": "InternalServerError"}}, "x"), 3),
        ],
    )
    def test_a_store_failure_fails_closed_after_a_bounded_number_of_tries(
        self, dynamodb: Any, step: str, error: Exception, attempts: int
    ) -> None:
        _enable(dynamodb)
        calls: list[int] = []

        def broken(**_: Any) -> None:
            calls.append(1)
            raise error

        setattr(dynamodb, step, broken)
        waits: list[float] = []
        refusal = _refusal(lambda: _admit(_gate(dynamodb, sleep=waits.append), NOW))
        assert refusal.reason == "limiter_unavailable"
        assert str(refusal) == "This service endpoint is temporarily unavailable"
        assert len(calls) == attempts
        assert len(waits) == attempts - 1
        assert all(0 < wait <= 0.25 for wait in waits)

    def test_a_throttled_call_that_then_succeeds_is_admitted_and_counted_once(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        real = dynamodb.update_item
        failures = [ClientError({"Error": {"Code": "ThrottlingException"}}, "UpdateItem")]

        def flaky(**kwargs: Any) -> Any:
            if failures:
                raise failures.pop()
            return real(**kwargs)

        dynamodb.update_item = flaky
        _admit(_gate(dynamodb), NOW)
        assert _items(dynamodb)["MIN#202611291015"]["calls"]["N"] == "1"
        assert _items(dynamodb)["DAY#20261129"]["calls"]["N"] == "1"

    def test_a_reached_limit_is_not_retried(self, dynamodb: Any) -> None:
        _enable(dynamodb)
        waits: list[float] = []
        gate = _gate(dynamodb, _config(calls_per_minute=1), sleep=waits.append)
        _admit(gate, NOW)
        assert _refusal(lambda: _admit(gate, NOW)).reason == "rate_minute"
        assert waits == []

    def test_the_clients_are_created_on_the_first_call_only(
        self, monkeypatch: pytest.MonkeyPatch, dynamodb: Any
    ) -> None:
        _enable(dynamodb)
        created: list[str] = []
        ssm = _Ssm()

        configs: list[Any] = []

        def client(name: str, **kwargs: Any) -> Any:
            created.append(name)
            configs.append(kwargs["config"])
            return dynamodb if name == "dynamodb" else ssm

        monkeypatch.setattr(service_mode.boto3, "client", client)
        gate = CallGate(_config())
        assert created == []
        _admit(gate, NOW)
        _admit(gate, NOW)
        assert created == ["dynamodb", "ssm"]
        # Both fail fast: a store that takes seconds is an outage, and it bounds how long a call
        # that has read the control item can still be on its way to the tool.
        for config in configs:
            assert (config.connect_timeout, config.read_timeout) == (2, 3)
            assert config.retries == {"mode": "standard", "max_attempts": 2}


class TestConcurrencyBound:
    def test_one_over_the_limit_is_refused_and_a_finished_call_frees_its_place(self) -> None:
        bound = ConcurrencyBound(2)
        with bound, bound:
            refusal = _refusal(bound.__enter__)
            assert refusal.reason == "busy"
        with bound, bound:
            pass

    def test_a_failed_call_frees_its_place(self) -> None:
        bound = ConcurrencyBound(1)
        with pytest.raises(RuntimeError), bound:
            raise RuntimeError("boom")
        with bound:
            pass

    def test_a_refused_call_does_not_take_a_place(self) -> None:
        bound = ConcurrencyBound(1)
        with bound:
            for _ in range(3):
                _refusal(bound.__enter__)
        with bound:
            pass


class _Authority:
    """A CA made for the tests, and server certificates it signs."""

    def __init__(self, name: str = "COA test entry CA") -> None:
        self._key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.datetime.now(datetime.UTC)
        self._certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(self._key, hashes.SHA256())
        )
        self.certificate_pem = self._certificate.public_bytes(serialization.Encoding.PEM).decode()
        self.key_pem = self._key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()

    def server_files(self, directory: Path, address: str) -> tuple[str, str]:
        """Certificate and key files of a server at IP ``address``, signed by this CA."""
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.datetime.now(datetime.UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "entry")]))
            .issuer_name(self._certificate.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]), critical=False)
            .sign(self._key, hashes.SHA256())
        )
        cert_file, key_file = directory / "server.pem", directory / "server.key"
        cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        return str(cert_file), str(key_file)


CA = _Authority()


class _CaParameter:
    """SSM, holding the entry's CA certificate under the configured name."""

    def __init__(self, value: str | None = None) -> None:
        self.value = CA.certificate_pem if value is None else value
        self.reads: list[str] = []
        self.error: Exception | None = None

    def get_parameter(self, Name: str) -> dict:  # noqa: N803 - boto3's name
        self.reads.append(Name)
        if self.error:
            raise self.error
        return {"Parameter": {"Value": self.value}}


class _TlsServer:
    """A real HTTPS server on the loopback address, standing in for the entry in front of the identity provider."""

    BODY = b'{"sub": "somebody"}'

    def __init__(self, authority: _Authority, address: str = "127.0.0.1") -> None:
        self.paths: list[str] = []
        self._directory = tempfile.TemporaryDirectory()
        cert_file, key_file = authority.server_files(Path(self._directory.name), address)
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the base class's name
                outer.paths.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.BODY)))
                self.end_headers()
                self.wfile.write(outer.BODY)

            def log_message(self, *args: Any) -> None:
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert_file, key_file)
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self.port = self._server.server_address[1]

    def __enter__(self) -> _TlsServer:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._directory.cleanup()


CA_PARAMETER = "/coa/dev/entry/ca-certificate"
USERINFO_PATH = "/idp/realms/coa/protocol/openid-connect/userinfo"


def _get(url: str, ca: _CaParameter) -> bytes:
    """One request as the service runtime makes it: the CA from its parameter, no redirect followed."""
    opener = no_redirect_opener(entry_tls_context(ca, CA_PARAMETER))
    with opener.open(urllib.request.Request(url), timeout=5) as response:  # noqa: S310 - https, a local server
        return response.read()


class TestTheEntrysCaIsTheOnlyTrust:
    """``entry_tls_context``: what the request to the identity provider's ``userinfo`` trusts."""

    def test_the_ca_is_read_from_the_configured_parameter_at_every_call(self) -> None:
        ca = _CaParameter()
        contexts = [entry_tls_context(ca, CA_PARAMETER) for _ in range(2)]
        # At every call, so a rotated CA is picked up without a restart.
        assert ca.reads == [CA_PARAMETER] * 2
        for context in contexts:
            assert context.verify_mode == ssl.CERT_REQUIRED
            assert context.check_hostname is True
            assert context.minimum_version == ssl.TLSVersion.TLSv1_2
            # Exactly the one CA: no system roots.
            assert [dict(x[0] for x in cert["subject"])["commonName"] for cert in context.get_ca_certs()] == [
                "COA test entry CA"
            ]

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "not a certificate",
            "-----BEGIN CERTIFICATE-----\nnot base64 at all\n-----END CERTIFICATE-----\n",
            "-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----\n",
            CA.key_pem,
            CA.certificate_pem + CA.key_pem,
        ],
    )
    def test_a_ca_parameter_that_is_not_a_certificate_gives_no_context(self, value: str) -> None:
        with pytest.raises((ValueError, ssl.SSLError)) as raised:
            entry_tls_context(_CaParameter(value), CA_PARAMETER)
        assert "PRIVATE KEY" not in str(raised.value)

    @pytest.mark.parametrize(
        "error",
        [
            ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter"),
            ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetParameter"),
            EndpointConnectionError(endpoint_url="https://ssm.invalid"),
        ],
    )
    def test_an_unreadable_ca_parameter_gives_no_context(self, error: Exception) -> None:
        ca = _CaParameter()
        ca.error = error
        with pytest.raises(type(error)):
            entry_tls_context(ca, CA_PARAMETER)

    def test_the_system_trust_store_is_never_loaded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Not by a default context and not explicitly: the only trust anchor is the parameter's CA."""

        def forbidden(*_: Any, **__: Any) -> Any:
            raise AssertionError("the system trust store must not be used for the request")

        monkeypatch.setattr(service_mode.ssl, "create_default_context", forbidden)
        monkeypatch.setattr(ssl.SSLContext, "load_default_certs", forbidden)
        monkeypatch.setattr(ssl.SSLContext, "set_default_verify_paths", forbidden)
        with _TlsServer(CA) as server:
            assert _get(f"https://127.0.0.1:{server.port}{USERINFO_PATH}", _CaParameter()) == server.BODY

    def test_over_real_tls_only_the_ca_from_the_parameter_is_trusted(self) -> None:
        """A real handshake with a multi-line PEM: the entry's CA verifies, another CA does not."""
        with _TlsServer(CA) as server:
            url = f"https://127.0.0.1:{server.port}{USERINFO_PATH}"
            assert CA.certificate_pem.count("\n") >= 5
            assert _get(url, _CaParameter()) == server.BODY

            other = _Authority("Another CA")
            with pytest.raises(urllib.error.URLError):
                _get(url, _CaParameter(other.certificate_pem))
            # The refused attempt never sent its request.
            assert server.paths == [USERINFO_PATH]

    def test_a_certificate_for_another_address_is_refused(self) -> None:
        with _TlsServer(CA, address="192.0.2.77") as server:
            with pytest.raises(urllib.error.URLError):
                _get(f"https://127.0.0.1:{server.port}{USERINFO_PATH}", _CaParameter())
            assert server.paths == []
