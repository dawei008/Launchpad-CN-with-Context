# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/cn_deploy_config.py with an identity provider that is not deployed with the product.

``SCL_IDENTITY_PROVIDER=external``: the settings every token verifier is deployed with come from the
provider's administrator (a file) and from the provider's own discovery document, not from the entry's
address or a stack. The default - the bundled provider - is the subject of test_cn_deploy_config.py.

``aws`` and the discovery request are stand-ins. Nothing reaches AWS or a network.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cn_deploy_config.py"
_spec = importlib.util.spec_from_file_location("cn_deploy_config_external", _SCRIPT)
assert _spec is not None and _spec.loader is not None
config = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(config)
external = config.cn_external_idp

ISSUER = "https://login.example.com/tenant-a"
PROVIDER = {
    "issuerUrl": ISSUER,
    "consoleAudience": "urn:coa:console",
    "mcpClientId": "mcp-cli-7",
    "consoleClientId": "console-backend",
    "groupClaim": "roles",
    "adminGroup": "coa-admins",
}
DISCOVERY = {
    "issuer": ISSUER,
    "jwks_uri": "https://login.example.com/tenant-a/keys",
    "userinfo_endpoint": "https://login.example.com/connect/userinfo",
    "token_endpoint": "https://login.example.com/connect/token",
}
SETTINGS = {
    "issuerUrl": ISSUER,
    "clientId": "urn:coa:console",
    "mcpClientId": "mcp-cli-7",
    "groupClaim": "roles",
    "jwksUri": "https://login.example.com/tenant-a/keys",
    "consoleAuthorizedParty": "console-backend",
    "userinfoUrl": "https://login.example.com/connect/userinfo",
}
MODELS = {
    "bedrockLlmModelId": "query-model",
    "bedrockInductionLlmModelId": "induction-model",
    "bedrockChatModelId": "chat-model",
    "bedrockGroundingLlmModelId": "grounding-model",
    "bedrockEmbedModelId": "embed-model",
}
BUNDLED_STORED = {
    "issuerUrl": "https://203.0.113.10:8443/idp/realms/platform",
    "clientId": "coa-console",
    "mcpClientId": "coa-mcp-cli",
    "groupClaim": "groups",
    "jwksUri": "http://idp.coa-dev-services.local:8081/idp/realms/platform/protocol/openid-connect/certs",
}


# ── building the settings ────────────────────────────────────────────────────────────────────────────


def test_the_settings_are_the_providers_file_and_its_own_discovery_document() -> None:
    built = config.build_external_config(PROVIDER, DISCOVERY, existing={}, models=MODELS)
    assert built == {
        **MODELS,
        "idpType": "OIDC",
        "oidcSettings": SETTINGS,
        "claimsMappings": [{"groupValue": "coa-admins", "mappedRoles": ["platform-admin"]}],
    }
    # Nothing of the bundled provider's names or shape is in it.
    text = json.dumps(built)
    for word in ("coa-console", "coa-mcp-cli", "launchpad-web", "/idp/", "realms", '"Admin"', '"groups"'):
        assert word not in text


def test_what_the_provider_cannot_give_is_left_out_not_guessed() -> None:
    # No client for the console's token: the entry accepts none.
    without_client = {k: v for k, v in PROVIDER.items() if k != "consoleClientId"}
    assert "consoleAuthorizedParty" not in external.oidc_settings(without_client, DISCOVERY)
    # A userinfo that says nothing about a disabled account: not asked, and no address is stored for it.
    unasked = external.oidc_settings({**PROVIDER, "onlineCheck": False}, DISCOVERY)
    assert "userinfoUrl" not in unasked
    assert unasked == {k: v for k, v in SETTINGS.items() if k != "userinfoUrl"}
    assert external.oidc_settings({**PROVIDER, "onlineCheck": True}, DISCOVERY) == SETTINGS
    # Asked by default: a provider without the endpoint is a decision to state, not a silent "off".
    no_endpoint = {k: v for k, v in DISCOVERY.items() if k != "userinfo_endpoint"}
    with pytest.raises(ValueError, match='userinfo_endpoint must be https.*"onlineCheck": false'):
        external.oidc_settings(PROVIDER, no_endpoint)
    assert "userinfoUrl" not in external.oidc_settings({**PROVIDER, "onlineCheck": False}, no_endpoint)


def test_other_keys_and_mappings_are_kept_and_the_bundled_administrators_group_is_not() -> None:
    existing = {
        "allowedOverrideModels": ["a"],
        "claimsMappings": [
            {"groupValue": "Admin", "mappedRoles": ["platform-admin"]},  # left from the bundled provider
            {"groupValue": "analysts", "mappedRoles": ["reader"]},
            {"groupValue": "coa-admins", "mappedRoles": ["auditor"]},
        ],
    }
    built = config.build_external_config(PROVIDER, DISCOVERY, existing=existing, models={})
    assert built["allowedOverrideModels"] == ["a"]
    assert built["claimsMappings"] == [
        {"groupValue": "analysts", "mappedRoles": ["reader"]},
        {"groupValue": "coa-admins", "mappedRoles": ["platform-admin", "auditor"]},
    ]
    # A provider whose administrators' group happens to be called Admin keeps it, with what was added to it.
    same_name = config.build_external_config(
        {**PROVIDER, "adminGroup": "Admin"},
        DISCOVERY,
        existing={"claimsMappings": [{"groupValue": "Admin", "mappedRoles": ["platform-admin", "auditor"]}]},
        models={},
    )
    assert same_name["claimsMappings"] == [{"groupValue": "Admin", "mappedRoles": ["platform-admin", "auditor"]}]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"issuerUrl": "http://login.example.com/tenant-a"}, "issuerUrl must be the provider's issuer"),
        ({"issuerUrl": ISSUER + "/"}, "issuerUrl must be the provider's issuer"),
        ({"issuerUrl": " " + ISSUER}, "issuerUrl must be the provider's issuer"),
        ({"issuerUrl": "https://login.example.com:8443/tenant-a"}, "https on port 443"),
        ({"issuerUrl": "https://user@login.example.com/tenant-a"}, "issuerUrl must be the provider's issuer"),
        ({"issuerUrl": ""}, r"no value for \['issuerUrl'\]"),
        ({"groupClaim": " "}, r"no value for \['groupClaim'\]"),
        ({"adminGroup": None}, r"no value for \['adminGroup'\]"),
        ({"mcpClientId": 7}, r"no value for \['mcpClientId'\]"),
        ({"consoleAudience": "a b"}, "consoleAudience must be one name"),
        ({"mcpClientId": "a,b"}, "mcpClientId must be one name"),
        ({"consoleClientId": ""}, "consoleClientId must be one name"),
        ({"mcpClientId": "urn:coa:console"}, "consoleAudience and mcpClientId are the same name"),
        ({"onlineCheck": "off"}, "onlineCheck must be true or false"),
        ({"realm": "platform"}, r"may only hold .* it also has \['realm'\]"),
        ({"jwksUri": "https://elsewhere.example.com/keys"}, r"it also has \['jwksUri'\]"),
    ],
)
def test_a_provider_file_that_is_not_what_it_says_is_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        external.oidc_settings({**PROVIDER, **change}, DISCOVERY)


def test_a_provider_file_must_be_an_object() -> None:
    with pytest.raises(ValueError, match="must hold a JSON object"):
        external.validate_provider([PROVIDER])


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"issuer": ISSUER + "/"}, "the discovery document names the issuer"),
        ({"issuer": "https://login.example.com/tenant-b"}, "the discovery document names the issuer"),
        ({"issuer": None}, "the discovery document names the issuer"),
        ({"jwks_uri": "http://login.example.com/keys"}, "jwks_uri must be https on port 443"),
        ({"jwks_uri": "https://login.example.com:8443/keys"}, "jwks_uri must be https on port 443"),
        ({"jwks_uri": None}, "jwks_uri must be https on port 443"),
        ({"userinfo_endpoint": "http://login.example.com/userinfo"}, "userinfo_endpoint must be https on port 443"),
    ],
)
def test_a_discovery_document_that_does_not_fit_is_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        external.oidc_settings(PROVIDER, {**DISCOVERY, **change})


def test_the_discovery_document_is_read_at_the_address_openid_connect_defines(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, float]] = []

    class Answer:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def __enter__(self) -> Answer:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return self._body

    def opener(url: str, timeout: float) -> Answer:
        asked.append((url, timeout))
        return Answer(json.dumps(DISCOVERY).encode())

    monkeypatch.setattr(external.urllib.request, "urlopen", opener)
    assert external.fetch_discovery(ISSUER) == DISCOVERY
    assert asked == [(f"{ISSUER}/.well-known/openid-configuration", 10)]

    monkeypatch.setattr(external.urllib.request, "urlopen", lambda url, timeout: Answer(b"<html>"))
    with pytest.raises(RuntimeError, match="cannot read the provider's discovery document at https://login"):
        external.fetch_discovery(ISSUER)
    monkeypatch.setattr(external.urllib.request, "urlopen", lambda url, timeout: Answer(b"[]"))
    with pytest.raises(RuntimeError, match="does not hold a JSON object"):
        external.fetch_discovery(ISSUER)

    def unreachable(url: str, timeout: float) -> Answer:
        raise OSError("name not known")

    monkeypatch.setattr(external.urllib.request, "urlopen", unreachable)
    with pytest.raises(RuntimeError, match="cannot read the provider's discovery document.*name not known"):
        external.fetch_discovery(ISSUER)


# ── the checks before a deploy ───────────────────────────────────────────────────────────────────────


def test_stored_settings_of_an_external_provider_pass_the_check_whatever_the_identity_stack_says() -> None:
    stored = {"oidcSettings": SETTINGS}
    assert config.check_config(stored, None, entry_address="203.0.113.10", provider="external") == []
    # The stack's own outputs are not the measure here: it publishes the issuer it was told.
    outputs = {"IssuerUrl": "https://login.example.com/an-earlier-tenant", "IdentityProvider": "external"}
    assert config.check_config(stored, outputs, entry_address="203.0.113.10", provider="external") == []


def test_an_external_deploy_without_stored_settings_is_refused_before_anything_is_synthesized() -> None:
    for stored in ({}, {"oidcSettings": {}}, {"oidcSettings": None}):
        (problem,) = config.check_config(stored, None, provider="external")
        assert "there are no oidcSettings" in problem and "SCL_IDENTITY_PROVIDER=external" in problem
    # The bundled provider's are derived later: nothing stored is no problem there.
    assert config.check_config({}, None) == []


def test_the_bundled_providers_settings_are_not_an_external_providers() -> None:
    problems = config.check_config(
        {"oidcSettings": BUNDLED_STORED}, None, entry_address="203.0.113.10", provider="external"
    )
    assert any("not an https address on port 443" in p for p in problems)
    # Even on 443 an issuer on the entry's own address is the bundled provider's.
    on_entry = {**SETTINGS, "issuerUrl": "https://203.0.113.10/idp"}
    (problem,) = config.check_config(
        {"oidcSettings": on_entry}, None, entry_address="203.0.113.10", provider="external"
    )
    assert "on the entry's own address" in problem
    for key in ("clientId", "mcpClientId", "groupClaim", "jwksUri"):
        broken = {k: v for k, v in SETTINGS.items() if k != key}
        assert config.check_config({"oidcSettings": broken}, None, provider="external"), key
    # And an external provider's settings do not pass as the bundled one's.
    assert config.check_config({"oidcSettings": SETTINGS}, None, entry_address="203.0.113.10")


@pytest.mark.parametrize(
    ("outputs", "provider", "refused"),
    [
        (None, "external", False),  # a first deployment chooses
        (None, "bundled", False),
        ({"InitializerFunctionName": "coa-dev-idp-init"}, "bundled", False),
        ({"InitializerFunctionName": "coa-dev-idp-init"}, "external", True),
        ({"IdentityProvider": "external"}, "external", False),
        ({"IdentityProvider": "external"}, "bundled", True),
        ({"EntryOrigin": "https://203.0.113.10:8443"}, "external", False),  # a stack that says neither
    ],
)
def test_an_environment_keeps_the_kind_of_provider_it_was_deployed_with(
    outputs: dict[str, str] | None, provider: str, refused: bool
) -> None:
    problem = config.provider_switch_problem(outputs, provider)
    assert (problem is not None) == refused
    if problem:
        assert f"this deploy says the identity provider is {provider}" in problem


# ── the command ──────────────────────────────────────────────────────────────────────────────────────


class Aws:
    """A stand-in for the ``aws`` command: a stored parameter, an identity stack's outputs, and what was asked."""

    def __init__(self, *, stored: dict[str, Any] | None = None, outputs: dict[str, str] | None = None) -> None:
        self.stored = stored
        self.outputs = outputs
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(arguments)
        if arguments[:2] == ("ssm", "get-parameter"):
            if self.stored is None:
                return subprocess.CompletedProcess(arguments, 254, "", "An error occurred (ParameterNotFound)")
            return subprocess.CompletedProcess(arguments, 0, json.dumps(self.stored), "")
        if arguments[:2] == ("cloudformation", "describe-stacks"):
            if self.outputs is None:
                return subprocess.CompletedProcess(arguments, 254, "", "Stack with id x does not exist")
            listed = [{"OutputKey": k, "OutputValue": v} for k, v in self.outputs.items()]
            return subprocess.CompletedProcess(arguments, 0, json.dumps(listed), "")
        return subprocess.CompletedProcess(arguments, 0, "{}", "")

    def wrote(self) -> dict[str, Any] | None:
        for call in self.calls:
            if call[:2] == ("ssm", "put-parameter"):
                return json.loads(call[call.index("--value") + 1])
        return None


TARGET = ("--prefix", "coa3", "--env", "v3", "--region", "cn-northwest-1")


def run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    aws: Aws,
    *arguments: str,
    discovery: dict[str, Any] | None = None,
) -> tuple[int, str, str]:
    monkeypatch.setattr(config, "_aws", aws)
    monkeypatch.setattr(external, "fetch_discovery", lambda issuer: {**(discovery or DISCOVERY), "asked": issuer})
    monkeypatch.delenv("SCL_IDENTITY_PROVIDER", raising=False)
    status = config.main([*TARGET, *arguments])
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def files(tmp_path: Path, provider: dict[str, Any] | None = None) -> tuple[str, str]:
    provider_file, models_file = tmp_path / "provider.json", tmp_path / "models.json"
    provider_file.write_text(json.dumps(provider or PROVIDER))
    models_file.write_text(json.dumps(MODELS))
    return str(provider_file), str(models_file)


def test_the_command_writes_the_external_providers_settings_without_reading_any_stack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    provider_file, models_file = files(tmp_path)
    aws = Aws(stored={"allowedOverrideModels": ["a"]})
    status, out, err = run(
        monkeypatch, capsys, aws,
        "--identity-provider", "external", "--external-provider", provider_file, "--models", models_file, "--write",
    )  # fmt: skip
    assert status == 0, err
    assert json.loads(out)["oidcSettings"] == SETTINGS
    written = aws.wrote()
    assert written is not None and written["oidcSettings"] == SETTINGS
    assert written["allowedOverrideModels"] == ["a"] and written["idpType"] == "OIDC"
    assert written["claimsMappings"] == [{"groupValue": "coa-admins", "mappedRoles": ["platform-admin"]}]
    # The identity stack does not exist yet, and is not what these settings come from.
    assert not [call for call in aws.calls if call[0] == "cloudformation"]


def test_the_variable_selects_the_provider_like_the_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    provider_file, models_file = files(tmp_path)
    aws = Aws()
    monkeypatch.setattr(config, "_aws", aws)
    monkeypatch.setattr(external, "fetch_discovery", lambda issuer: DISCOVERY)
    monkeypatch.setenv("SCL_IDENTITY_PROVIDER", " external ")
    assert config.main([*TARGET, "--external-provider", provider_file, "--models", models_file]) == 0
    assert json.loads(capsys.readouterr().out)["oidcSettings"] == SETTINGS
    assert aws.wrote() is None  # printed only without --write


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("--identity-provider", "keycloak"), "SCL_IDENTITY_PROVIDER must be 'bundled' or 'external'"),
        (("--identity-provider", "external"), "give them with --external-provider"),
        (("--external-provider", "{file}"), "goes with neither a check nor the bundled provider"),
        (("--identity-provider", "external", "--external-provider", "{file}", "--check"), "goes with neither a check"),
    ],
)
def test_usage_that_mixes_the_two_providers_is_refused_before_anything_is_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    arguments: tuple[str, ...],
    message: str,
) -> None:
    provider_file, _ = files(tmp_path)
    aws = Aws()
    status, _, err = run(monkeypatch, capsys, aws, *[a.replace("{file}", provider_file) for a in arguments])
    assert status == 2 and message in err
    assert aws.calls == []


def test_a_provider_file_that_does_not_fit_its_discovery_document_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    provider_file, models_file = files(tmp_path)
    aws = Aws()
    status, out, err = run(
        monkeypatch, capsys, aws,
        "--identity-provider", "external", "--external-provider", provider_file, "--models", models_file, "--write",
        discovery={**DISCOVERY, "issuer": "https://login.example.com/tenant-b"},
    )  # fmt: skip
    assert status == 1 and out == ""
    assert "the discovery document names the issuer" in err
    assert aws.wrote() is None


def test_the_check_of_an_external_deployment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    check = ("--identity-provider", "external", "--check", "--entry-address", "203.0.113.10")
    # Stored and of the right shape, before the first deployment: clear.
    status, out, err = run(monkeypatch, capsys, Aws(stored={"oidcSettings": SETTINGS}), *check)
    assert status == 0, err
    assert "holds an external identity provider's settings" in out
    # Nothing stored: refused, with the command that stores it.
    status, _, err = run(monkeypatch, capsys, Aws(), *check)
    assert status == 1
    assert "there are no oidcSettings" in err and "--external-provider <file>" in err
    # The bundled provider's settings left in the parameter: refused the same way.
    status, _, err = run(monkeypatch, capsys, Aws(stored={"oidcSettings": BUNDLED_STORED}), *check)
    assert status == 1 and "is not an external provider's" in err


@pytest.mark.parametrize("mode", ["--check", "--check-addresses"])
def test_both_checks_refuse_to_change_the_kind_of_provider_of_a_deployed_environment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    deployed_bundled = {
        "InitializerFunctionName": "coa3-v3-idp-init",
        "IssuerUrl": BUNDLED_STORED["issuerUrl"],
        "InternalJwksUri": BUNDLED_STORED["jwksUri"],
    }
    status, _, err = run(
        monkeypatch, capsys, Aws(stored={"oidcSettings": SETTINGS}, outputs=deployed_bundled),
        "--identity-provider", "external", mode,
    )  # fmt: skip
    assert status == 1
    assert "would get another identity provider" in err and "deployed with the bundled one" in err
    assert "holds every account" in err
    # The other way round.
    status, _, err = run(
        monkeypatch, capsys,
        Aws(stored={"oidcSettings": BUNDLED_STORED}, outputs={"IdentityProvider": "external", "IssuerUrl": ISSUER}),
        mode,
    )  # fmt: skip
    assert status == 1 and "deployed with the external one" in err
    # And the deployment that stays what it is passes, in both kinds.
    status, _, err = run(
        monkeypatch, capsys, Aws(stored={"oidcSettings": BUNDLED_STORED}, outputs=deployed_bundled), mode
    )
    assert status == 0, err
    status, _, err = run(
        monkeypatch, capsys,
        Aws(stored={"oidcSettings": SETTINGS}, outputs={"IdentityProvider": "external", "IssuerUrl": ISSUER}),
        "--identity-provider", "external", mode,
    )  # fmt: skip
    assert status == 0, err
