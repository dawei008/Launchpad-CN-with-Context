"""No subprocess of the backend inherits the backend's environment by default.

`uv`, `pip` and `git` run with an allowlisted
environment (`core/build_env.py`). Two more children read what a member sent: the PDF
worker parses an uploaded attachment, and the policy engine compiles and evaluates policy
text. Both are the platform's own programs and neither talks to a network — but a parser
that can be made to misbehave should not find the built-in administrator's password and the
AWS credentials in its environment either. The rule is general: a `subprocess` call in
`app/` passes one of the allowlisted environments as `env=`, and nothing in `app/` starts a
process any other way.
"""

import ast
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.policy import dogwood_compiler
from app.services import attachments

APP = Path(attachments.__file__).resolve().parents[1]
SECRETS = {
    "LAUNCHPAD_AUTH_PASSWORD": "Pr0be-Builtin-Admin-Passw0rd",
    "LAUNCHPAD_OIDC_CLIENT_SECRET": "oidc-client-secret-0123456789",
    "AWS_SECRET_ACCESS_KEY": "aws-secret-access-key-0123456789",
    "AWS_SESSION_TOKEN": "aws-session-token-0123456789",
}

# What a call may pass as `env=`: one of the allowlisted environments.
ALLOWLISTED = ("ambient_env()", "build_env()", "_git_env(")
# The callables that stand in for `subprocess.run` where a caller may inject one.
RUNNERS = {"runner", "pip_runner", "compile_runner", "compile_runner or pip_runner"}
# Other ways to start a process, none of which takes an `env=` this scan could check.
OTHER_SPAWNS = re.compile(
    r"\bos\.(system|popen|exec[lv]p?e?|spawn[lv]p?e?|posix_spawnp?)\(|"
    r"\bsubprocess\.(getoutput|getstatusoutput)\(|"
    r"\bfrom subprocess import|\bimport subprocess as\b|"
    r"\bcreate_subprocess_(exec|shell)\(|\bpty\.spawn\("
)


@pytest.fixture
def backend_secrets(monkeypatch):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)


def _assert_minimal(env: dict[str, str]) -> None:
    assert not [name for name in env if name.startswith(("LAUNCHPAD_", "AWS_"))]
    assert not set(SECRETS.values()) & set(env.values())
    assert "PATH" in env


def test_the_pdf_worker_gets_none_of_the_backends_environment(backend_secrets, monkeypatch):
    seen: list[dict[str, str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(kwargs["env"])
        return SimpleNamespace(returncode=0, stdout=json.dumps({"pages": 1}).encode())

    monkeypatch.setattr(attachments.subprocess, "run", fake_run)
    attachments._inspect_pdf(b"%PDF-1.4", extract=False, name="a.pdf")
    assert len(seen) == 1
    _assert_minimal(seen[0])


def test_the_pdf_worker_still_works_in_that_environment(backend_secrets):
    """The real child: it imports `app.schemas.attachments` and pypdf, and must not need
    `LAUNCHPAD_ENV_NAME` or anything else of the backend's to do so."""
    with pytest.raises(Exception) as refused:  # noqa: PT011 - the module's own AppError
        attachments._inspect_pdf(b"%PDF-1.4 not really a pdf", extract=True, name="a.pdf")
    # the worker ran and answered "unreadable" — a crash at import would say the same, so
    # the code is checked against the worker's own verdict for a broken document
    assert getattr(refused.value, "code", "") == "chat.attachment_pdf_unreadable"
    import subprocess
    import sys

    from app.core.build_env import ambient_env

    done = subprocess.run(
        [sys.executable, "-m", "app.services.attachment_pdf"], input=b"%PDF-1.4 broken",
        capture_output=True, timeout=30, cwd=APP.parent, env=ambient_env())
    assert done.returncode == 0, done.stderr.decode()[-400:]
    assert json.loads(done.stdout) == {"error": "pdf_unreadable"}


def test_the_policy_engine_gets_none_of_the_backends_environment(
        backend_secrets, monkeypatch, tmp_path):
    seen: list[dict[str, str]] = []
    binary = tmp_path / "launchpad-policy-engine"
    binary.write_text("")

    def fake_run(cmd, **kwargs):
        seen.append(kwargs["env"])
        return SimpleNamespace(returncode=0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(dogwood_compiler, "engine_bin", lambda: binary)
    monkeypatch.setattr(dogwood_compiler.subprocess, "run", fake_run)
    assert dogwood_compiler._run("compile", {"policies": []}) == {}
    assert len(seen) == 1
    _assert_minimal(seen[0])


def _spawns() -> list[tuple[str, int, str | None]]:
    """(file, line, the expression that ends up as env=) for every subprocess call in app/.
    A local name passed as `env=` is followed to what the same function assigned to it."""
    found: list[tuple[str, int, str | None]] = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        scope_of: dict[ast.AST, ast.AST] = {}
        for func in ast.walk(tree):
            if isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                for node in ast.walk(func):
                    scope_of[node] = func  # the innermost function is walked last
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = ast.unparse(node.func)
            direct = name in {f"subprocess.{fn}" for fn in (
                "run", "Popen", "call", "check_call", "check_output")}
            if not (direct or name in RUNNERS):
                continue
            env = next((k.value for k in node.keywords if k.arg == "env"), None)
            text = ast.unparse(env) if env is not None else None
            if isinstance(env, ast.Name) and node in scope_of:
                assigned = [ast.unparse(stmt.value) for stmt in ast.walk(scope_of[node])
                            if isinstance(stmt, ast.Assign)
                            and any(ast.unparse(t) == env.id for t in stmt.targets)]
                # a parameter (no assignment here) is whatever the caller built: named
                text = " | ".join(assigned) if assigned else f"parameter {env.id}"
            found.append((str(path.relative_to(APP)), node.lineno, text))
    return found


def test_every_subprocess_passes_an_allowlisted_environment():
    """There is no exception: `git --version`, `sudo -n true` and the package manager that
    installs git get the allowlist as well (it keeps PATH and the proxy settings)."""
    spawns = _spawns()
    assert len(spawns) >= 12, spawns  # the scan still finds the call sites
    wrong = [(file, line, env) for file, line, env in spawns
             if not (env and env.startswith(ALLOWLISTED))
             # `_git_head_sha(repo, env)` is handed the environment `_git_clone` built
             and (file, env) != ("services/skill_ingest.py", "parameter env")]
    assert wrong == []


def test_no_process_is_started_any_other_way():
    hits = [f"{path.relative_to(APP)}:{number}"
            for path in sorted(APP.rglob("*.py"))
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if OTHER_SPAWNS.search(line)]
    assert hits == []
