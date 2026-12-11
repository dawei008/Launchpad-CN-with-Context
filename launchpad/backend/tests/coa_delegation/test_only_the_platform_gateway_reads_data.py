"""Through which gateway an agent reads data as a person: the platform gateway of the hub's
own workspace, and no other — by the code.

Why it is pinned: once a key of the data service is recorded, a gateway without one gets
nothing sealed (``test_data_key_of_the_environment.py``), and the attach step, which records
the key, takes the platform gateway only. That is right exactly as long as no other gateway
can carry a person's token to the data service. These are the facts that make it so; a
change that breaks one of them has to give that gateway a way to record a key, or say in the
release notes that reading data through it stops.

1. A turn's token is delegated for ONE gateway: the one its workspace's bootstrap recorded
   (``resources.gateway_url`` / ``gateway_id``). A gateway an administrator adopted is a
   gateway of the console (tools, limits, a policy engine), never the gateway a token is
   sealed for — whatever the ledger says of it.
2. A sealed token is opened only by the interceptor of the gateway it was sealed for, and
   the interceptor function exists for the hub's own workspace alone: the hub bootstrap's
   ``policy-interceptor`` stage makes it; no other workspace's bootstrap does, and the
   console refuses to attach a policy engine where there is no function. Without an
   interceptor nobody reads data through a gateway (``interceptor_missing``).
3. The attach step takes a platform gateway and nothing else.
"""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import pytest

from app.core.db import SessionLocal
from app.services import coa_seal, policy_gateway_state
from tests.coa_delegation.conftest import DATA_KEY as KEY
from tests.coa_delegation.conftest import GW, WS

APP = Path(__file__).resolve().parents[2] / "app"
ADOPTED = "gw-adopted-0001"  # a gateway of the account an administrator took into the console


def _sources() -> dict[str, str]:
    return {str(path.relative_to(APP)): path.read_text(encoding="utf-8")
            for path in APP.rglob("*.py") if "node_modules" not in path.parts}


# ── 1. one gateway per turn: the workspace's own ──────────────────────────────────────


@pytest.mark.parametrize("with_key", [False, True])
def test_a_token_is_never_sealed_for_a_gateway_that_is_not_the_workspaces_own(app, with_key):
    """The ledger says "attached" for an adopted gateway (a policy engine was attached to it
    in the console), with a key recorded or without: the workspace's own gateway carries no
    interceptor, so nothing is sealed — the adopted gateway's row is not asked."""
    with SessionLocal() as db:
        policy_gateway_state.record_attach(db, ADOPTED, "arn:aws-cn:lambda:r:1:function:f")
        if with_key:
            policy_gateway_state.record_data_key(db, ADOPTED, KEY)
    assert coa_seal.for_workspace(WS) is None


def test_the_seal_of_a_workspace_is_its_own_gateways(attached):
    seal = coa_seal.for_workspace(WS)
    assert seal is not None and seal.gateway_id == GW == WS.resources["gateway_id"]


def test_one_function_builds_a_seal_and_it_reads_the_workspaces_own_gateway():
    """``GatewaySeal`` is built in one place, from ``resources.gateway_id`` and nothing else;
    the delegation names the gateway by ``resources.gateway_url`` and nothing else."""
    sources = _sources()
    builders = {name for name, text in sources.items() if "GatewaySeal(" in text}
    assert builders == {"services/coa_seal.py"}
    tree = ast.parse(sources["services/coa_seal.py"])
    (function,) = [node for node in ast.walk(tree)
                   if isinstance(node, ast.FunctionDef) and any(
                       isinstance(call, ast.Call) and getattr(call.func, "id", "") == "GatewaySeal"
                       for call in ast.walk(node))]
    assert function.name == "for_workspace"
    body = ast.unparse(function)
    assert "resources.get('gateway_id')" in body
    assert "ManagedGateway" not in body and "gateway_ownership" not in body
    delegation = sources["services/coa_delegation.py"]
    assert "gateway_ownership" not in delegation and "ManagedGateway" not in delegation
    assert delegation.count("coa_seal.for_workspace(") == 4


# ── 2. the interceptor exists for the hub's own workspace alone ───────────────────────


def test_only_the_hub_bootstrap_makes_an_interceptor_function():
    sources = _sources()
    makers = {name for name, text in sources.items() if "policy_interceptor.run_stage(" in text}
    assert makers == {"services/bootstrap.py"}
    assert "policy_interceptor" not in sources["services/workspace_bootstrap.py"]
    # the resource key the console looks the function up by: written by the stage, read by
    # the engine attach — and by nothing that could put it into another workspace's map
    named = {name for name, text in sources.items() if "policy_interceptor_function_arn" in text}
    assert named == {"services/policy_interceptor.py", "services/policy_engines.py"}


# (That the console attaches no engine to a gateway of a workspace without a function is held
# in ``tests/policy_principal/test_data_key_other_rows_and_command_line.py``, through the real
# derivation of that gateway's facts.)


# ── 3. the attach step: a platform gateway only ───────────────────────────────────────


def test_the_attach_step_takes_a_platform_gateway_only():
    path = Path(__file__).resolve().parents[2] / "scripts" / "attach_policy_interceptor.py"
    spec = importlib.util.spec_from_file_location("attach_policy_interceptor_names", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.target_allowed("launchpad-gw") and module.target_allowed("launchpad-gw-t1")
    for other in ("my-gateway", "launchpad-gw-t1-copy", "launchpad-gateway", "", "gw-t1"):
        assert not module.target_allowed(other), other
    source = path.read_text(encoding="utf-8")
    assert "--gateway-name" not in source and "--gateway-id" not in source
