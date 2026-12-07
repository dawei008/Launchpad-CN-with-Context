"""a canary action's progress lines carry a stable code + params.

A ``canary_service`` progress string is English
(「dispatching replay of 20 sessions to the evaluation worker…」, 「endpoint stable… status:
CREATING」, 「minting candidate runtime version…」). Every canary-owned call site passes a
``progress_steps.step(code, text, **params)``: the same ``str`` (the stored ``progress`` text is
unchanged) plus a code ``run_action`` stores additively (``progress_detail`` → the payload's
``progress_code`` / ``progress_params``) and the console words in zh / en. A plain-text line
(a shared deployer helper's) clears the code, so the console falls back to the text.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

import app.optimization.canary_service as canary_svc
from app.deployer import zip_runtime
from app.optimization import canary_infra, progress_steps, traffic
from app.optimization.progress_steps import STEP_CODES, step
from app.services import policy_enforcement
from tests.optimization.test_runtime_canaries import _mk_canary, _reload

SOURCES = [pathlib.Path(m.__file__) for m in (canary_svc, canary_infra, traffic)]
# The shared deployer helpers a candidate build hands the canary's `log` to
# (`canary_infra.mint_candidate_version`: `policy_enforcement.stage_policy`,
# `zip_runtime.bundle_skills`): the functions of each that write a line.
HELPERS = {
    pathlib.Path(policy_enforcement.__file__): {"summary"},
    pathlib.Path(zip_runtime.__file__): {"_download_skill_prefix", "bundle_skill_paths_into"},
}


def _is_step(node) -> bool:
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "step")


def _helper_functions():
    for path, names in HELPERS.items():
        found = {node.name: node for node in ast.walk(ast.parse(path.read_text()))
                 if isinstance(node, ast.FunctionDef) and node.name in names}
        assert set(found) == names, (path.name, sorted(names - set(found)))
        yield from ((path.name, fn) for fn in found.values())


def _helper_steps():
    """Every ``step(…)`` call in the helpers' line-writing functions."""
    for _name, fn in _helper_functions():
        yield from (node for node in ast.walk(fn) if _is_step(node))


def _calls():
    """Every ``progress(…)`` / ``log(…)`` call in the canary modules: (file, line, first arg)."""
    for path in SOURCES:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in ("progress", "log") and node.args):
                yield path.name, node.lineno, node.args[0]


def test_every_canary_progress_call_site_passes_a_coded_step():
    plain = [f"{name}:{line}" for name, line, arg in _calls()
             if not (isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name)
                     and arg.func.id == "step")]
    assert plain == [], "a canary progress line must be step(code, text, **params)"


def test_every_line_a_shared_helper_writes_into_a_candidate_build_is_coded():
    """The deploy-time policy summary ("policy: off · no Gateway tools"), written through
    the canary's ``log`` by a helper it shares with the deployers, carries a code: a canary's
    设置 and 回滚 do not begin with an English line on the Chinese console."""
    plain = []
    for name, fn in _helper_functions():
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "log" and node.args and not _is_step(node.args[0])):
                plain.append(f"{name}:{node.lineno}")
            if fn.name == "summary" and isinstance(node, ast.Return) and not _is_step(node.value):
                plain.append(f"{name}:{node.lineno}")
    assert plain == [], "a line that reaches a canary's progress must be step(code, text, **params)"


def test_the_policy_summary_is_coded_and_still_its_text():
    from app.services.policy_enforcement import DeployPolicy

    cases = [
        (DeployPolicy(active=False, mode="off", reason="policy_inactive"),
         "policy: not evaluated (policy_inactive)",
         {"code": "policy_not_evaluated", "params": {"reason": "policy_inactive"}}),
        (DeployPolicy(active=True, mode="enforce", reason="system_exempt"),
         "policy: system preset — exempt from the per-user carrier",
         {"code": "policy_system_exempt", "params": {}}),
        (DeployPolicy(active=True, mode="off", reason="no_gateway"),
         "policy: off · no Gateway tools",
         {"code": "policy_no_gateway_tools", "params": {"mode": "off"}}),
        (DeployPolicy(active=True, mode="log_only", declared=["a__*", "b__*"], carrier=True,
                      interceptor_decides=True),
         "policy: log_only · 2 Gateway tool pattern(s) rendered · principal carrier on · "
         "the Gateway interceptor decides every call",
         {"code": "policy_rendered",
          "params": {"mode": "log_only", "patterns": 2, "carrier": True,
                     "interceptor_decides": True}}),
    ]
    for policy, text, detail in cases:
        line = policy.summary()
        assert line == text and isinstance(line, str)  # what a deploy job logs is unchanged
        assert progress_steps.detail_of(line) == detail


def test_every_code_is_used_and_every_used_code_is_registered():
    used = {arg.args[0].value for _n, _l, arg in _calls()
            if isinstance(arg, ast.Call) and getattr(arg.func, "id", "") == "step"}
    used |= {node.args[0].value for node in _helper_steps()}
    assert used == STEP_CODES


def test_a_step_is_still_its_text():
    line = step("minting_candidate", "minting candidate runtime version…")
    assert line == "minting candidate runtime version…" and isinstance(line, str)
    assert line[:300] == "minting candidate runtime version…"
    assert progress_steps.detail_of(line) == {"code": "minting_candidate", "params": {}}
    assert progress_steps.detail_of("plain") is None
    with pytest.raises(ValueError):
        step("not_a_code", "x")


def test_run_action_stores_the_code_and_clears_it_with_plain_text_and_at_the_end(monkeypatch):
    row = _mk_canary()
    seen: list[tuple] = []

    def action(progress):
        progress(step("endpoint_status", "endpoint stableab status: CREATING",
                      endpoint="stableab", status="CREATING"))
        stored = _reload(row.id)
        seen.append((stored.progress, stored.progress_detail))
        progress("skill 'x' not found in registry — skipped")  # a deployer helper's line
        stored = _reload(row.id)
        seen.append((stored.progress, stored.progress_detail))

    monkeypatch.setattr(canary_svc, "_spawn", lambda target: target())
    canary_svc.run_action(row.id, "setup", lambda: action)
    assert seen == [
        ("endpoint stableab status: CREATING",
         {"code": "endpoint_status", "params": {"endpoint": "stableab", "status": "CREATING"}}),
        ("skill 'x' not found in registry — skipped", None),
    ]
    done = _reload(row.id)
    assert (done.progress, done.progress_detail, done.running_action) == (None, None, None)


def test_the_payload_carries_the_code_and_params(client):
    row = _mk_canary()
    from app.core.db import SessionLocal
    from app.optimization.models import RuntimeCanary

    db = SessionLocal()
    stored = db.get(RuntimeCanary, row.id)
    stored.running_action, stored.progress = "traffic", "dispatching replay of 20 sessions…"
    stored.progress_detail = {"code": "dispatching_replay", "params": {"sessions": 20}}
    db.commit()
    db.close()
    body = client.get(f"/api/runtime-canaries/{row.id}").json()
    assert body["progress"] == "dispatching replay of 20 sessions…"  # the text field stays
    assert (body["progress_code"], body["progress_params"]) == (
        "dispatching_replay", {"sessions": 20})


def test_the_console_mirrors_every_code():
    root = pathlib.Path(__file__).parents[3] / "frontend/src"
    src = (root / "v2/pages/canary/common.ts").read_text()
    block = re.search(r"CANARY_PROGRESS_CODES = \[(.*?)\]", src, re.S)
    assert block, "common.ts must export CANARY_PROGRESS_CODES"
    assert set(re.findall(r'"([a-z_]+)"', block.group(1))) == STEP_CODES
    import json

    for locale in ("en", "zh-CN"):
        strings = json.loads((root / f"locales/{locale}/common.json").read_text())
        assert set(strings["canaryProgress"]) == STEP_CODES, locale
        # the worker's phase inside `worker_progress` is worded too, never shown raw
        from app.evaluation.jobs import PHASES

        assert set(strings["canaryProgressPhase"]) == set(PHASES), locale
