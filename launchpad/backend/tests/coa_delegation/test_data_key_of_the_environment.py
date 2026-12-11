"""Once a key of the data service is recorded, there is no way back to a clear token by accident
(contract amendment 20) — for ANY gateway of the environment, not only for the one the key was
recorded for.

The ledger says "attached" for a gateway from two places: the attach step, which records the
key, and the console's policy-engine attach, which does not. A gateway made anew (a rebuild)
has a row of its own; attached from the console before the attach step ran with the key, the
hub used to seal the clear token for it — refused by a data service on sealed tokens only,
but on its way all the same. Now: where any gateway of this hub has a key recorded, a gateway
without one gets nothing sealed (``seal_unavailable``) until the key is recorded for it, and
the check says so. The explicit command that forgets the key forgets it for the environment.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models.policy import PolicyChange
from app.policy.contracts import codec
from app.services import coa_gateway_identity, coa_seal, policy_gateway_state
from tests.coa_delegation.conftest import DATA_KEY as KEY
from tests.coa_delegation.conftest import (
    GW,
    WS,
    make_agent,
    principal_of,
    principal_token_of,
    signed_in,
    turn,
    why_of,
)

REPLACED = "gw-replaced-0001"  # the gateway the environment had before: its row stays in the ledger


def _key_recorded_for_the_replaced_gateway() -> None:
    with SessionLocal() as db:
        policy_gateway_state.record_data_key(db, REPLACED, KEY)


def _coa_claim(data) -> dict:
    return codec.decode_unverified(principal_token_of(data))[1]["coa"]


def test_a_gateway_attached_without_the_key_gets_nothing_sealed_where_the_environment_has_one(
        browser, provider, admin, data, carrier_on, attached, data_kms, caplog):
    """`attached` is what the console's engine attach leaves: the ledger says attached, and
    no key is recorded for this gateway. Another row of the ledger holds the environment's."""
    _key_recorded_for_the_replaced_gateway()
    user = signed_in(browser, provider, admin)
    turn(make_agent("harness"), principal_of(user))
    assert "v" not in _coa_claim(data)  # nothing sealed: not the envelope, not the clear token
    assert why_of(data) == "seal_unavailable"
    assert data_kms.requests == []  # and nothing was asked of the key service
    assert "data_key_missing" in caplog.text and KEY not in caplog.text
    seal = coa_seal.for_workspace(WS)
    assert seal is not None and seal.data_key is None and seal.data_key_required is True


def test_once_the_key_is_recorded_for_that_gateway_its_turns_are_sealed_for_the_data_service(
        browser, provider, admin, data, carrier_on, attached, data_kms):
    _key_recorded_for_the_replaced_gateway()
    with SessionLocal() as db:
        policy_gateway_state.record_data_key(db, GW, KEY)
    coa_seal.reset_cache()
    seal = coa_seal.for_workspace(WS)
    assert seal.data_key == KEY and seal.data_key_required is False
    user = signed_in(browser, provider, admin)
    turn(make_agent("harness"), principal_of(user))
    assert "v" in _coa_claim(data) and len(data_kms.requests) == 1


def test_an_environment_that_never_recorded_a_key_seals_as_before(attached):
    """No row holds a key (the attach step never ran with one): nothing is required."""
    seal = coa_seal.for_workspace(WS)
    assert seal is not None and seal.data_key is None and seal.data_key_required is False


def test_a_gateway_that_is_not_attached_is_asked_for_no_key(app):
    _key_recorded_for_the_replaced_gateway()
    assert coa_seal.for_workspace(WS) is None  # no interceptor: nothing is sealed at all


def test_the_sealing_function_refuses_a_required_key_that_is_not_there():
    claims = {"jti": "j", "ws": "default", "agt": "a", "exp": 1}
    with pytest.raises(coa_seal.SealUnavailable) as refused:
        coa_seal.sealed_claim(claims, token="a.b.c", sub="s", ref={}, key=("k", bytes(32)),
                              data_key=None, data_key_required=True)
    assert refused.value.code == "data_key_missing"
    # with the key there the flag changes nothing; without the flag the clear token is sealed
    assert "v" in coa_seal.sealed_claim(claims, token="a.b.c", sub="s", ref={},
                                        key=("k", bytes(32)), data_key=None)


def test_forgetting_the_key_forgets_it_for_the_environment(
        browser, provider, admin, data, carrier_on, attached, data_kms, monkeypatch):
    """The way back to a clear token is one explicit command, and it has to work on an
    environment whose ledger still holds the replaced gateway's row."""
    from app.services import policy_engines

    monkeypatch.setattr(policy_engines, "checked_gateway", lambda *_a, **_k: {})
    # (no application logs are delivered here; that refusal has its own tests)
    monkeypatch.setattr(coa_gateway_identity, "application_logs",
                        lambda *_a, **_k: {"state": "off"})
    _key_recorded_for_the_replaced_gateway()
    with SessionLocal() as db:
        planned = coa_gateway_identity.forget_data_key(db, "default", GW, apply=False)
        assert planned["action"] == "would_forget" and planned["others"] == [REPLACED]
        assert policy_gateway_state.gateways_with_data_key(db) == [REPLACED]
        lines: list[str] = []
        done = coa_gateway_identity.forget_data_key(db, "default", GW, apply=True,
                                                    operator="test", log=lines.append)
        assert done["action"] == "forgotten" and done["others"] == [REPLACED]
        assert policy_gateway_state.gateways_with_data_key(db) == []
        journal = db.execute(select(PolicyChange).where(
            PolicyChange.operation == "coa.data_key.forgotten")).scalars().all()
        assert [row.before["gateway_id"] for row in journal] == [REPLACED]
    assert "FORGOTTEN" in lines[0] and REPLACED in lines[0]
    coa_seal.reset_cache()
    assert coa_seal.for_workspace(WS).data_key_required is False
    user = signed_in(browser, provider, admin)
    turn(make_agent("harness"), principal_of(user))
    assert "v" in _coa_claim(data) and data_kms.requests == []  # the clear token, as before 1.0.11
