# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The shared pieces of AgentCore inbound authentication: mode, forwarded header, invocation signing."""

from __future__ import annotations

import re

import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials, ReadOnlyCredentials
from coa_common import agentcore_inbound
from coa_common.agentcore_inbound import (
    FORWARDED_TOKEN_HEADER,
    current_credentials,
    forwarded_token,
    has_forwarded_token_header,
    inbound_auth_mode,
    invocation_headers,
    signed_invocation_headers,
)

pytestmark = pytest.mark.unit

REGION = "cn-northwest-1"
ACCESS_KEY, SECRET_KEY, SESSION_TOKEN = "AKIDEXAMPLECOMMON", "common-test-secret", "common-test-session"  # noqa: S105
CREDENTIALS = ReadOnlyCredentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN)
URL = (
    "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/runtimes/"
    "arn%3Aaws-cn%3Abedrock-agentcore%3Acn-northwest-1%3A111122223333%3Aruntime%2Fcoa_dev_context_manager-Ab12"
    "/invocations?qualifier=DEFAULT"
)
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
_AUTH_RE = re.compile(
    r"AWS4-HMAC-SHA256 Credential=(?P<key>[^/]+)/\d{8}/(?P<region>[\w-]+)/(?P<service>[\w-]+)/aws4_request, "
    r"SignedHeaders=(?P<signed>[\w;-]+), Signature=(?P<signature>[0-9a-f]{64})"
)


def signature_problem(url: str, headers: dict[str, str], body: bytes) -> str | None:
    """Recompute the SigV4 signature from the request as sent."""
    lowered = {name.lower(): value for name, value in headers.items()}
    match = _AUTH_RE.fullmatch(lowered.get("authorization", ""))
    if match is None:
        return "not a SigV4 Authorization header"
    if (match["key"], match["region"], match["service"]) != (ACCESS_KEY, REGION, "bedrock-agentcore"):
        return "wrong credential scope"
    signed = match["signed"].split(";")
    for required in ("host", "x-amz-date", "x-amz-security-token", "content-type", FORWARDED_TOKEN_HEADER.lower()):
        if required not in signed:
            return f"{required} is not signed"
    rebuilt = AWSRequest(
        method="POST", url=url, data=body, headers={name: lowered[name] for name in signed if name != "host"}
    )
    rebuilt.context["timestamp"] = lowered["x-amz-date"]
    auth = SigV4Auth(Credentials(ACCESS_KEY, SECRET_KEY, SESSION_TOKEN), "bedrock-agentcore", REGION)
    expected = auth.signature(auth.string_to_sign(rebuilt, auth.canonical_request(rebuilt)), rebuilt)
    return None if expected == match["signature"] else "signature mismatch"


@pytest.fixture
def iam(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "iam")
    monkeypatch.setattr(agentcore_inbound, "current_credentials", lambda: CREDENTIALS)


COMMERCIAL = "us-east-1"
CHINA = "cn-northwest-1"


def _environment(monkeypatch, region: str | None, value: str | None) -> None:
    for name in ("AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    if region is not None:
        monkeypatch.setenv("AWS_REGION", region)
    if value is None:
        monkeypatch.delenv("AGENTCORE_INBOUND_AUTH", raising=False)
    else:
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", value)


class TestMode:
    @pytest.mark.parametrize("region", [COMMERCIAL, "eu-west-1", "us-gov-west-1", None])
    def test_unset_is_the_stock_mode_outside_china(self, monkeypatch, region) -> None:
        _environment(monkeypatch, region, None)
        assert inbound_auth_mode() == "jwt"

    @pytest.mark.parametrize("region", [CHINA, "cn-north-1"])
    def test_unset_is_refused_in_china(self, monkeypatch, region) -> None:
        # The default deployment there is IAM inbound: an absent mode is a wiring mistake, and reading it as
        # jwt would put the stock request-body fallback behind an IAM authorizer.
        _environment(monkeypatch, region, None)
        with pytest.raises(ValueError, match="must be set explicitly"):
            inbound_auth_mode()

    @pytest.mark.parametrize(
        ("region", "expected"),
        [(CHINA, True), ("cn-north-1", True), (COMMERCIAL, False), ("us-gov-west-1", False), (None, False)],
    )
    @pytest.mark.parametrize("mode", [None, "jwt", "iam"])
    def test_only_china_requires_a_verified_identity_whatever_the_mode(self, monkeypatch, region, expected, mode):
        _environment(monkeypatch, region, mode)
        assert agentcore_inbound.requires_verified_identity() is expected

    def test_the_region_may_come_from_aws_default_region(self, monkeypatch) -> None:
        _environment(monkeypatch, None, None)
        monkeypatch.setenv("AWS_DEFAULT_REGION", CHINA)
        with pytest.raises(ValueError, match="must be set explicitly"):
            inbound_auth_mode()

    @pytest.mark.parametrize("region", [COMMERCIAL, CHINA])
    @pytest.mark.parametrize("value", ["jwt", "JWT", " Jwt "])
    def test_explicit_jwt_is_allowed_everywhere(self, monkeypatch, region, value) -> None:
        _environment(monkeypatch, region, value)
        assert inbound_auth_mode() == "jwt"

    @pytest.mark.parametrize("region", [COMMERCIAL, CHINA])
    @pytest.mark.parametrize("value", ["iam", "IAM", " iam "])
    def test_explicit_iam(self, monkeypatch, region, value) -> None:
        _environment(monkeypatch, region, value)
        assert inbound_auth_mode() == "iam"

    @pytest.mark.parametrize("region", [COMMERCIAL, CHINA])
    @pytest.mark.parametrize("value", ["", "  ", "\t"])
    def test_set_but_blank_is_refused_everywhere(self, monkeypatch, region, value) -> None:
        # A deployment tool that renders the variable as an empty string has not chosen a mode.
        _environment(monkeypatch, region, value)
        with pytest.raises(ValueError, match="AGENTCORE_INBOUND_AUTH"):
            inbound_auth_mode()

    @pytest.mark.parametrize("region", [COMMERCIAL, CHINA])
    @pytest.mark.parametrize("value", ["none", "sigv4", "off", "true", "jwt,iam"])
    def test_anything_else_is_refused_not_guessed(self, monkeypatch, region, value) -> None:
        _environment(monkeypatch, region, value)
        with pytest.raises(ValueError, match="AGENTCORE_INBOUND_AUTH"):
            inbound_auth_mode()


class TestForwardedToken:
    def test_header_name_satisfies_agentcore_and_is_the_agreed_one(self) -> None:
        # docs/cn/interfaces/entry.md. The entry service and the CDK constructs carry the same literal.
        assert FORWARDED_TOKEN_HEADER == "X-Amzn-Bedrock-AgentCore-Runtime-Custom-Coa-User-Token"

    @pytest.mark.parametrize(
        "name", [FORWARDED_TOKEN_HEADER, FORWARDED_TOKEN_HEADER.lower(), FORWARDED_TOKEN_HEADER.upper()]
    )
    def test_found_whatever_the_case_of_the_name(self, name: str) -> None:
        assert forwarded_token({"x-other": "1", name: "a.b.c"}) == "a.b.c"
        assert has_forwarded_token_header({name: ""})

    def test_a_bearer_prefix_and_whitespace_are_removed(self) -> None:
        assert forwarded_token({FORWARDED_TOKEN_HEADER: "  Bearer a.b.c "}) == "a.b.c"
        assert forwarded_token({FORWARDED_TOKEN_HEADER: "bearer a.b.c"}) == "a.b.c"

    @pytest.mark.parametrize(
        "headers",
        [
            None,
            {},
            {"authorization": "Bearer a.b.c"},
            {FORWARDED_TOKEN_HEADER: ""},
            {FORWARDED_TOKEN_HEADER: "   "},
            {FORWARDED_TOKEN_HEADER: "Bearer "},
            {FORWARDED_TOKEN_HEADER: None},
            {FORWARDED_TOKEN_HEADER: ["a.b.c"]},
            {FORWARDED_TOKEN_HEADER + "-Other": "a.b.c"},
            {42: "a.b.c"},
        ],
    )
    def test_absent_or_unusable(self, headers) -> None:
        assert forwarded_token(headers) is None

    def test_presence_is_reported_even_for_an_empty_value(self) -> None:
        assert has_forwarded_token_header({FORWARDED_TOKEN_HEADER.lower(): ""})
        assert not has_forwarded_token_header({"authorization": "Bearer x"})
        assert not has_forwarded_token_header(None)


class TestInvocationHeaders:
    @pytest.mark.parametrize("value", [None, "jwt"])
    def test_stock_mode_is_the_bearer_header_and_nothing_is_signed(self, monkeypatch, value) -> None:
        _environment(monkeypatch, COMMERCIAL, value)
        monkeypatch.setattr(agentcore_inbound, "current_credentials", lambda: pytest.fail("no signing in jwt mode"))
        assert invocation_headers(url=URL, body=b"{}", token="user.id.token", region=REGION) == {
            "Content-Type": "application/json",
            "Authorization": "Bearer user.id.token",
        }
        assert invocation_headers(
            url=URL, body=b"{}", token="user.id.token", region=REGION, extra_headers={SESSION_HEADER: "s" * 40}
        ) == {
            "Content-Type": "application/json",
            "Authorization": "Bearer user.id.token",
            SESSION_HEADER: "s" * 40,
        }

    def test_iam_mode_signs_body_token_and_extra_headers(self, iam: None) -> None:
        body = b'{"query": "revenue"}'
        headers = invocation_headers(
            url=URL, body=body, token="user.id.token", region=REGION, extra_headers={SESSION_HEADER: "s" * 40}
        )
        assert headers[FORWARDED_TOKEN_HEADER] == "user.id.token"
        assert headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert not any("Bearer" in value for value in headers.values())
        assert headers["X-Amz-Security-Token"] == SESSION_TOKEN
        assert SESSION_HEADER.lower() in headers["Authorization"]
        assert signature_problem(URL, headers, body) is None
        # Change the body, the forwarded token or the session id and the signature no longer holds.
        assert signature_problem(URL, headers, b'{"query": "other"}') == "signature mismatch"
        assert signature_problem(URL, {**headers, FORWARDED_TOKEN_HEADER: "someone.elses.token"}, body) == (
            "signature mismatch"
        )
        assert signature_problem(URL, {**headers, SESSION_HEADER: "t" * 40}, body) == "signature mismatch"

    def test_explicit_credentials_are_used_as_given(self) -> None:
        headers = signed_invocation_headers(url=URL, body=b"{}", token="t.t.t", region=REGION, credentials=CREDENTIALS)
        assert signature_problem(URL, headers, b"{}") is None

    def test_a_caller_cannot_override_the_forwarded_token_through_extra_headers(self, iam: None) -> None:
        headers = invocation_headers(
            url=URL,
            body=b"{}",
            token="the.real.token",
            region=REGION,
            extra_headers={FORWARDED_TOKEN_HEADER: "another.token"},
        )
        assert headers[FORWARDED_TOKEN_HEADER] == "the.real.token"

    def test_unknown_mode_is_an_error(self, monkeypatch) -> None:
        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "sigv4")
        with pytest.raises(ValueError, match="AGENTCORE_INBOUND_AUTH"):
            invocation_headers(url=URL, body=b"{}", token="t", region=REGION)


class TestCredentials:
    def test_no_credentials_is_an_error_not_an_unsigned_call(self, monkeypatch) -> None:
        class NoCredentials:
            def get_credentials(self):
                return None

        monkeypatch.setenv("AGENTCORE_INBOUND_AUTH", "iam")
        monkeypatch.setattr(agentcore_inbound, "_session", NoCredentials())
        with pytest.raises(RuntimeError, match="No AWS credentials"):
            invocation_headers(url=URL, body=b"{}", token="t", region=REGION)

    def test_credentials_come_from_the_process_and_are_a_snapshot(self, monkeypatch) -> None:
        class Refreshable:
            def get_frozen_credentials(self):
                return CREDENTIALS

        class Session:
            def get_credentials(self):
                return Refreshable()

        monkeypatch.setattr(agentcore_inbound, "_session", Session())
        assert current_credentials() is CREDENTIALS
