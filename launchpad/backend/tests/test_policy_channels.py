"""The policy channels: every copy of the contract names the same ones, and both codecs
refuse a token on a channel that is not among them."""

from __future__ import annotations

import pytest


def test_every_copy_of_the_contract_names_the_same_channels():
    import json
    from pathlib import Path

    from app.policy import contracts
    from app.policy.contracts import codec as hub_codec
    from app.policy.interceptor import codec as interceptor_codec

    expected = {"chat", "console", "v1", "eval", "canary", "system"}
    assert set(contracts.CHANNELS) == set(hub_codec.CHANNELS) == expected
    assert set(interceptor_codec.CHANNELS) == expected
    schema = json.loads((Path(contracts.__file__).parent
                         / "principal_token_claims.schema.json").read_text())
    assert set(schema["properties"]["ch"]["enum"]) == expected


def test_a_token_on_a_channel_the_contract_does_not_name_is_refused_by_both_codecs():
    """A token on a channel the contract does not name (`assistant`) is `bad_claims` — in
    the hub's copy of the codec and in the interceptor's."""
    from app.policy.contracts import codec as hub_codec
    from app.policy.interceptor import codec as interceptor_codec

    for codec in (hub_codec, interceptor_codec):
        claims = {
            "v": codec.TOKEN_VERSION, "iss": codec.TOKEN_ISSUER, "ws": "ws1", "env": "t1",
            "agt": "a1", "aud": ["a1"], "sid": "s1", "psid": "p1", "tsv": 0, "jti": "j1",
            "iat": 1000, "exp": 1600, "ch": "chat",
            "p": {"kind": "user", "id": "u1", "role": "member"},
        }
        for channel in ("chat", "console", "v1", "eval", "canary", "system"):
            codec._check_claims({**claims, "ch": channel})  # every live channel passes
        with pytest.raises(codec.PrincipalTokenError) as refused:
            codec._check_claims({**claims, "ch": "assistant"})
        assert str(refused.value) == "bad_claims: ch"
