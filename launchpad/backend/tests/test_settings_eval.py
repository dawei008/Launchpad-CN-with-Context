"""Evaluation / optimization settings.

Every judge / actor / optimizer model id must be in the CN catalog; the
executor defaults to the AgentCore Runtime worker and `inprocess` is a hermetic-suite /
`make dev` / SCORE NOW affordance, never a silent production flag (`select_executor`
refuses it in prod — tests/evaluation/test_executor_selection.py).
"""

import pytest

from app.core.config import Settings
from app.schemas.agent import MIN_MODEL_MAX_TOKENS
from tests.model_fixtures import GW_GLM as DEFAULT_MODEL_ID


def test_evaluation_defaults(monkeypatch):
    monkeypatch.delenv("LAUNCHPAD_ONLINE_EVAL_ENABLED", raising=False)  # conftest pins 0
    s = Settings()
    assert s.eval_executor == "runtime"
    assert s.eval_judge_model_id == DEFAULT_MODEL_ID
    assert s.eval_judge_max_tokens == 1024 >= MIN_MODEL_MAX_TOKENS
    assert s.eval_judge_concurrency == 4
    assert s.eval_actor_model_id == DEFAULT_MODEL_ID
    assert s.eval_max_concurrent_runs == 3
    assert s.eval_batch_wait_s == 7200
    assert s.eval_job_budget_s == 25200
    assert s.eval_job_max_sessions == 150
    assert s.eval_job_stale_s == 600
    assert s.eval_results_log_group_prefix == ""
    assert s.eval_code_evaluators_enabled is False
    assert s.online_eval_enabled is True
    assert s.online_eval_tick_s == 60
    assert s.online_eval_batch == 20
    assert s.prompt_opt_default_model_id == DEFAULT_MODEL_ID
    assert s.prompt_opt_harness_optimizer_enabled is False
    assert s.prompt_opt_epochs == 2


@pytest.mark.parametrize("field", [
    "eval_judge_model_id", "eval_actor_model_id", "prompt_opt_default_model_id",
])
def test_a_role_field_is_unset_by_default_and_not_checked_against_a_catalog_at_startup(
        field, monkeypatch):
    """Nothing is built in, and the catalog lives in the ledger — which `Settings` cannot
    read while it is being built. A role field therefore has no default model and takes
    whatever the env file names; whether that is a usable catalog row is decided when the
    role is resolved (`model_roles.resolve`, the roles view's `default_disabled`)."""
    for name in ("LAUNCHPAD_EVAL_JUDGE_MODEL_ID", "LAUNCHPAD_EVAL_ACTOR_MODEL_ID",
                 "LAUNCHPAD_PROMPT_OPT_DEFAULT_MODEL_ID"):
        monkeypatch.delenv(name, raising=False)
    assert getattr(Settings(), field) == ""
    assert getattr(Settings(**{field: "modelgw.kimi-k3"}), field) == "modelgw.kimi-k3"
    assert getattr(Settings(**{field: "not.registered"}), field) == "not.registered"


def test_executor_accepts_only_the_two_known_values():
    assert Settings(eval_executor="inprocess").eval_executor == "inprocess"
    with pytest.raises(ValueError):
        Settings(eval_executor="lambda")


@pytest.mark.parametrize("field,value", [
    ("eval_judge_max_tokens", MIN_MODEL_MAX_TOKENS - 1),  # maxTokens >= 256
    ("eval_judge_concurrency", 0),
    ("eval_max_concurrent_runs", 21),  # one Runtime session per job; keep polling bounded
    ("eval_batch_wait_s", 28801),  # the worker's 8 h async budget
    ("eval_job_budget_s", 28801),
    ("online_eval_tick_s", 9),
    ("online_eval_batch", 0),
    ("prompt_opt_epochs", 0),
])
def test_bounds(field, value):
    with pytest.raises(ValueError):
        Settings(**{field: value})


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_EVAL_EXECUTOR", "inprocess")
    monkeypatch.setenv("LAUNCHPAD_ONLINE_EVAL_ENABLED", "0")
    monkeypatch.setenv("LAUNCHPAD_EVAL_JUDGE_MODEL_ID", "modelgw.kimi-k3")
    s = Settings()
    assert s.eval_executor == "inprocess"
    assert s.online_eval_enabled is False
    assert s.eval_judge_model_id == "modelgw.kimi-k3"


# ── `eval_max_concurrent_runs` is declared once, bound 20 ──


def test_eval_max_concurrent_runs_is_bounded_at_twenty():
    """One definition of the field, bound 20 (the CN worker model has no account batch
    quota — evaluation-engine.md). pydantic keeps the LAST of two definitions, so a second
    one with a lower `le` would shadow the bound."""
    field = Settings.model_fields["eval_max_concurrent_runs"]
    bounds = {type(m).__name__: getattr(m, "le", None) for m in field.metadata}
    assert field.default == 3
    assert bounds.get("Le") == 20, field.metadata
    assert Settings(eval_max_concurrent_runs=20).eval_max_concurrent_runs == 20
    with pytest.raises(ValueError):
        Settings(eval_max_concurrent_runs=21)
    with pytest.raises(ValueError):
        Settings(eval_max_concurrent_runs=0)


def test_no_settings_field_is_declared_twice():
    """Generic guard: a field name assigned twice in the `Settings` class body is a
    silent override (the later wins), never what the author meant."""
    import ast
    import collections
    import inspect

    import app.core.config as config_mod

    tree = ast.parse(inspect.getsource(config_mod))
    settings_cls = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Settings"
    )
    names = collections.Counter()
    for node in settings_cls.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names[node.target.id] += 1
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names[target.id] += 1
    duplicates = sorted(name for name, count in names.items() if count > 1)
    assert duplicates == [], f"Settings fields declared more than once: {duplicates}"
    assert names["eval_max_concurrent_runs"] == 1
