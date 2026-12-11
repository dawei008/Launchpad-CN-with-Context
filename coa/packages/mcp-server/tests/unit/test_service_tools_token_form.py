# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What the control item says about the token's form reaches the verifier of BOTH entrances of the service
tools - the data tools and the list of data domains - over the MCP transport, with the real verifier and the
real opener.

The other tests of the form take it in two halves: what the control item is read as (``service_mode``), and
what the verifier does once it is told ``sealed_only`` (``end_user``). The doubles between them take the
argument and drop it, so nothing there fails when ``service_tools`` stops passing it on - and "sealed only"
would quietly become "either"."""

from __future__ import annotations

from typing import Any

import pytest
import structlog
from coa_mcp.end_user import EndUserVerifier
from coa_mcp.sealed_token import KmsOpener
from coa_mcp.service_mode import ServiceControl

from tests.unit import test_end_user_identity as E
from tests.unit import test_sealed_user_token as S
from tests.unit.test_end_user_identity import deployment, idp  # noqa: F401 - fixtures

pytestmark = pytest.mark.unit


class _Passing:
    """The real verifier, handed what the tools hand it."""

    def __init__(self, verifier: EndUserVerifier) -> None:
        self._verifier = verifier
        self.seen: list[bool] = []

    def identify(self, meta: Any, *, sealed_only: bool = False) -> Any:
        self.seen.append(sealed_only)
        return self._verifier.identify(meta, sealed_only=sealed_only)


@pytest.fixture()
def sealed_deployment(idp, monkeypatch: pytest.MonkeyPatch):  # noqa: F811
    kms = S.Kms()
    passing: list[_Passing] = []
    real = E.register_service_tools

    def register(mcp: Any, config: Any, **kwargs: Any) -> Any:
        verifier = EndUserVerifier(config, ssm_client=E._Ssm(idp.ca_pem), token_opener=KmsOpener(lambda: (S.KEY,), kms))
        passing.append(_Passing(verifier))
        return real(mcp, config, **{**kwargs, "verifier": passing[-1]})

    monkeypatch.setattr(E, "register_service_tools", register)
    running = E._Deployment(idp, monkeypatch)
    running.kms, running.passing = kms, passing[0]
    form = {"sealed_only": True}
    running.form = form
    running.gate.control = lambda: ServiceControl(  # type: ignore[method-assign]
        namespaces=running.gate.namespaces, calls_per_minute=120, calls_per_day=10_000, sealed_only=form["sealed_only"]
    )
    yield running
    running.close()


def _meta(token: str) -> dict[str, Any]:
    return S.meta(token)


@pytest.mark.parametrize(("tool", "arguments"), [("query", E.QUERY), ("list_data_domains", {})])
def test_a_control_item_that_says_sealed_refuses_a_clear_token_on_every_entrance(
    sealed_deployment: Any, tool: str, arguments: dict
) -> None:
    token = sealed_deployment.idp.delegated_token()
    with structlog.testing.capture_logs() as logs:
        is_error, text = sealed_deployment.call(tool, arguments, _meta(token))
    assert is_error, "a clear token was served although the control item takes sealed tokens only"
    assert "coa.identity.token_malformed" in text
    assert sealed_deployment.passing.seen == [True]
    assert sealed_deployment.serve.calls == []
    (line,) = [entry for entry in logs if entry["event"] == "mcp_service_call"]
    assert (line["outcome"], line["reason"]) == ("refused", "user_token_not_sealed")
    # the same person's token sealed for the runtime is served
    with structlog.testing.capture_logs() as logs:
        is_error, text = sealed_deployment.call(tool, arguments, _meta(sealed_deployment.kms.seal(token)))
    (line,) = [entry for entry in logs if entry["event"] == "mcp_service_call"]
    # (this harness answers no grant question for the list of data domains: what is read here is that the
    # call got past "whose is it" with a sealed token)
    assert line["user_token_form"] == "sealed" and line["identity"] == "user", text
    assert tool != "query" or not is_error


@pytest.mark.parametrize(("tool", "arguments"), [("query", E.QUERY), ("list_data_domains", {})])
def test_while_the_item_says_either_both_forms_are_served_and_the_audit_line_says_which(
    sealed_deployment: Any, tool: str, arguments: dict
) -> None:
    sealed_deployment.form["sealed_only"] = False
    token = sealed_deployment.idp.delegated_token()
    for sent, form in ((token, "clear"), (sealed_deployment.kms.seal(token), "sealed")):
        with structlog.testing.capture_logs() as logs:
            is_error, text = sealed_deployment.call(tool, arguments, _meta(sent))
        (line,) = [entry for entry in logs if entry["event"] == "mcp_service_call"]
        assert line["user_token_form"] == form and line["identity"] == "user", text
        assert tool != "query" or not is_error
