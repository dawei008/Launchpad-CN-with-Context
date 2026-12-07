"""The interceptor function learns which Gateway target is COA from its environment
(``LAUNCHPAD_COA_GATEWAY_TARGET`` = ``Settings.coa_gateway_target``), written by the
bootstrap stage — and a changed target reaches a function that already exists."""

from __future__ import annotations

from app.core.config import get_settings
from app.policy.interceptor import core
from app.services import policy_interceptor as pi
from tests.policy_principal.test_interceptor_stage import world  # noqa: F401 — the fixture


def _variables(world) -> dict[str, str]:  # noqa: F811
    return world.lam.functions[pi.function_name()]["Environment"]["Variables"]


def test_the_function_is_created_knowing_the_coa_target(world):  # noqa: F811
    world.run()
    assert _variables(world)[core.COA_TARGET_ENV] == "coa" == get_settings().coa_gateway_target


def test_a_renamed_target_is_a_configuration_update_not_a_rebuild(world, monkeypatch):  # noqa: F811
    world.run()
    builds = len(world.built)
    monkeypatch.setattr(get_settings(), "coa_gateway_target", "coa-data")
    out = world.run()
    assert out["updated"] and not out["created"]
    assert _variables(world)[core.COA_TARGET_ENV] == "coa-data"
    assert len(world.built) == builds  # the code did not change
    assert not world.run()["updated"]  # and the next run finds nothing to do


def test_an_environment_without_a_coa_target_says_so(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "coa_gateway_target", "")
    world.run()
    assert _variables(world)[core.COA_TARGET_ENV] == ""
    monkeypatch.setenv(core.COA_TARGET_ENV, _variables(world)[core.COA_TARGET_ENV])
    assert core.coa_tool_prefix() == ""
