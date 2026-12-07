"""The policy layer has no principal for a `/v1` API key (`ApiKey`, token kind `api_key`):
the Cedar schema, the engine's template, the baseline templates and both copies of the codec
name neither the type nor the kind.

The engine-side half (a set of an earlier contract is installed again once) is in
`tests/policy_principal/test_gateway_publish.py`; that a statement naming the type does
not compile is in `tests/policy_principal/test_dogwood_compiler.py`.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.policy import contracts
from app.policy import principal_entities as pe

CONTRACTS = Path(contracts.__file__).parent
POLICY = CONTRACTS.parent
TYPE = "ApiKey"


# ── the vocabulary ───────────────────────────────────────────────────────────────────────


def test_no_copy_of_the_contract_has_the_api_key_kind():
    from app.policy.contracts import codec as hub_codec
    from app.policy.interceptor import codec as interceptor_codec

    assert contracts.CONTRACT_VERSION == 2
    expected = {"user", "system"}
    assert set(contracts.PRINCIPAL_KINDS) == set(hub_codec.PRINCIPAL_KINDS) == expected
    assert set(interceptor_codec.PRINCIPAL_KINDS) == expected
    claims = json.loads((CONTRACTS / "principal_token_claims.schema.json").read_text())
    assert set(claims["properties"]["p"]["properties"]["kind"]["enum"]) == expected
    assert claims["properties"]["v"] == {"const": 1}, "the token's wire version did not move"
    line = json.loads((CONTRACTS / "audit_decision_line.schema.json").read_text())
    kinds = line["properties"]["launchpad.policy.decision"]["properties"]["principal"][
        "properties"]["kind"]["enum"]
    assert set(kinds) == {"user", "system", "agent", "unknown"}


def test_no_schema_template_or_interceptor_source_names_the_api_key_type():
    schema = json.loads((POLICY / "schema.cedarschema.json").read_text())
    (namespace,) = schema.values()
    assert TYPE not in namespace["entityTypes"] and "User" in namespace["entityTypes"]
    for action in namespace["actions"].values():
        assert TYPE not in action["appliesTo"]["principalTypes"]
    engine_assets = POLICY.parents[2] / "policy-engine" / "crates" / "lp-dogwood" / "assets"
    for path in (*sorted((POLICY / "templates").glob("*.cedar")),
                 *sorted((POLICY / "interceptor").glob("*.py")),
                 POLICY / "principal_entities.py", POLICY / "dogwood_compiler.py",
                 engine_assets / "launchpad-template.cedarschema",
                 engine_assets / "demo.cedarschema"):
        assert TYPE not in path.read_text(), path.name


def test_a_token_of_the_api_key_kind_is_refused_by_both_codecs():
    """Nothing mints one; a token that claims the kind is `bad_claims` in the hub's copy of
    the codec and in the interceptor's, and has no entity to stand for."""
    from app.policy.contracts import codec as hub_codec
    from app.policy.interceptor import codec as interceptor_codec

    for codec in (hub_codec, interceptor_codec):
        claims = {
            "v": codec.TOKEN_VERSION, "iss": codec.TOKEN_ISSUER, "ws": "ws1", "env": "t1",
            "agt": "a1", "aud": ["a1"], "sid": "s1", "psid": "p1", "tsv": 0, "jti": "j1",
            "iat": 1000, "exp": 1600, "ch": "v1",
            "p": {"kind": "user", "id": "u1", "role": "member"},
        }
        codec._check_claims(claims)
        codec._check_claims({**claims, "ch": "system", "p": {"kind": "system", "id": "hub"}})
        with pytest.raises(codec.PrincipalTokenError) as refused:
            codec._check_claims({**claims, "p": {"kind": "api_key", "id": "key_1"}})
        assert str(refused.value).startswith("bad_claims")
    with pytest.raises(ValueError, match="unknown principal kind"):
        pe.principal_descriptor({"kind": "api_key", "id": "key_1"})
