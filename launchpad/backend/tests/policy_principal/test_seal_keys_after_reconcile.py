"""The seal keys after a reconcile that writes no bundle: no key is left that the bundle does
not name."""

from __future__ import annotations

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.policy.interceptor import bundle as bundle_mod
from app.services import coa_gateway_identity, coa_seal, policy_gateway_publish
from tests.graph.test_graph_policy_principal import (  # noqa: F401 — fixtures by name
    GW_A,
    cas,
    compiler,
    engine,
    engines,
    gateway,
    kms,
    s3,
    seams,
)

WS = DEFAULT_WORKSPACE_ID


@pytest.fixture(autouse=True)
def _fresh_seal_cache():
    coa_seal.reset_cache()
    yield
    coa_seal.reset_cache()


def _seal_objects(store) -> list[str]:
    return sorted(key for key in store.objects
                  if key.startswith(bundle_mod.seal_keys_prefix(GW_A)))


def test_a_reconcile_that_writes_no_bundle_leaves_no_key_the_bundle_does_not_name(
        seams, monkeypatch):  # noqa: F811
    store = seams["cas"]
    with SessionLocal() as db:  # a gateway with the COA interceptor and no policy engine
        coa_gateway_identity.attach(db, WS, GW_A, apply=True, operator="test",
                                    log=lambda _line: None)
    (first,) = _seal_objects(store)
    version = store.pointer(GW_A)["version"]
    named = store.bundle(version, GW_A)["seal"]["keys"]
    monkeypatch.setattr(coa_seal, "ROTATE_EVERY_S", 0)  # a rotation is due at every pass
    # the pointer cannot be read on this pass (S3 answered an error): "nothing live"
    monkeypatch.setattr(policy_gateway_publish, "_live_bundle", lambda *_a, **_k: None)

    with SessionLocal() as db:
        written = policy_gateway_publish.publish_gateway(
            db, GW_A, trigger="reconcile", operator=None, workspace_id=WS,
            only_if_changed=True)

    assert written is None and store.pointer(GW_A)["version"] == version  # no bundle written
    unnamed = [name.rsplit("/", 1)[-1] for name in _seal_objects(store)
               if name.rsplit("/", 1)[-1] not in named]
    assert unnamed == [], f"a seal key no live bundle names was left behind: {unnamed}"
    assert _seal_objects(store) == [first]
