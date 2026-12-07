"""`core/secret_mask` and `core/build_env`: what counts as a secret of this process, and what
a build tool is handed instead of the process's environment."""

import ast
import re
from pathlib import Path

import pytest

from app.core import build_env, secret_mask
from app.core.config import get_settings


@pytest.fixture
def fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _settings_with(monkeypatch, **env) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def test_the_settings_secrets_are_masked(monkeypatch, fresh_settings):
    _settings_with(
        monkeypatch,
        LAUNCHPAD_AUTH_PASSWORD="Adm1n-Passw0rd-xyz",
        LAUNCHPAD_OIDC_CLIENT_SECRET="oidc-client-secret-value",
        LAUNCHPAD_SESSION_SECRET="pinned-session-signing-key",
    )
    text = ("uv said Adm1n-Passw0rd-xyz then oidc-client-secret-value and "
            "pinned-session-signing-key.")
    assert secret_mask.mask(text) == "uv said [redacted] then [redacted] and [redacted]."


def test_a_settings_secret_that_came_from_the_config_file_is_masked(monkeypatch):
    """`launchpad.yaml` can carry the secret: no environment variable names it then."""
    from pydantic import SecretStr

    settings = get_settings().model_copy(
        update={"oidc_client_secret": SecretStr("client-secret-from-yaml")})
    monkeypatch.setattr(secret_mask, "get_settings", lambda: settings)
    assert secret_mask.mask("sent client-secret-from-yaml") == "sent [redacted]"


def test_the_backends_own_variables_follow_settings_not_their_names(monkeypatch):
    """The host's env file carries the NAME of a Secrets Manager secret in a variable that
    ends in `_SECRET`; blanking that name out of every AWS error would hide what failed."""
    monkeypatch.setenv("LAUNCHPAD_CONSOLE_TLS_SECRET", "launchpad-cn-console-tls-t1")
    text = "AccessDenied for launchpad-cn-console-tls-t1 (role launchpad-cn-console-tls-t1-reader)"
    assert secret_mask.mask(text) == text


def test_the_signing_key_is_read_from_its_file_and_never_created(
        monkeypatch, fresh_settings, tmp_path):
    key_file = tmp_path / "session_secret"
    _settings_with(monkeypatch, LAUNCHPAD_SESSION_SECRET_FILE=str(key_file))
    assert secret_mask.mask("no key yet: 0123456789abcdef") == "no key yet: 0123456789abcdef"
    assert not key_file.exists()
    key_file.write_text("0123456789abcdef\n", encoding="utf-8")
    assert secret_mask.mask("the key 0123456789abcdef leaked") == "the key [redacted] leaked"
    # the file's PATH is not a secret: only the last word of a variable's name counts
    assert str(key_file) in secret_mask.mask(f"reading {key_file}")


@pytest.mark.parametrize("name", [
    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "OPENAI_API_KEY", "SOME_APIKEY",
    "DB_PASSWORD", "GITHUB_TOKEN", "TLS_PRIVATE_KEY", "SERVICE_CREDENTIALS",
])
def test_a_variable_named_like_a_credential_is_masked(monkeypatch, name):
    monkeypatch.setenv(name, "value-of-a-credential")
    assert secret_mask.mask("x value-of-a-credential y") == "x [redacted] y"


@pytest.mark.parametrize("name", [
    "LAUNCHPAD_EVAL_RUN_TOKEN_BUDGET", "LAUNCHPAD_REGION", "AWS_ACCESS_KEY_ID",
    "LAUNCHPAD_AUTH_API_CREDENTIAL_IP_LIMIT", "PATH_TO_KEYS",
])
def test_an_ordinary_variable_is_left_alone(monkeypatch, name):
    monkeypatch.setenv(name, "cn-northwest-1")
    assert secret_mask.mask("region cn-northwest-1") == "region cn-northwest-1"


def test_a_short_value_is_not_masked(monkeypatch):
    """Replacing every `1` or `secret` in a log would shred it; no real secret is that short."""
    monkeypatch.setenv("DEMO_TOKEN", "1234567")
    assert secret_mask.mask("exit status 1234567") == "exit status 1234567"


def test_the_longer_secret_wins_when_one_contains_another(monkeypatch):
    monkeypatch.setenv("A_TOKEN", "abcdefgh")
    monkeypatch.setenv("B_TOKEN", "abcdefgh-and-more")
    assert secret_mask.mask("got abcdefgh-and-more") == "got [redacted]"


def test_the_password_inside_an_index_or_proxy_address_is_masked(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://builder:pr0xy-passw0rd@proxy.internal:3128")
    monkeypatch.setattr(
        secret_mask, "get_settings",
        lambda: get_settings().model_copy(update={
            "pip_index_url": "https://reader:m1rror-passw0rd@mirror.internal/simple"}),
    )
    text = "401 from https://reader:m1rror-passw0rd@mirror.internal via pr0xy-passw0rd"
    assert secret_mask.mask(text) == (
        "401 from https://reader:[redacted]@mirror.internal via [redacted]")


def test_text_is_cut_after_it_is_masked(monkeypatch):
    """`f"{type(exc).__name__}: {exc}"[:500]` cuts first, and the cut can fall inside a
    secret: what is left is its beginning, which no exact match sees. `clip` masks, then
    cuts — whatever follows the cut text (a marker, the rest of a sentence, a JSON quote)."""
    secret = "aws-secret-access-key-0123456789"
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", secret)
    text = "y" * 490 + secret + " and more"
    assert secret[:10] in text[:500]  # what cutting first leaves behind
    assert secret_mask.clip(text, 500) == "y" * 490 + "[redacted]"
    assert secret_mask.clip_tail("first " + secret + "z" * 490, 500) == "[redacted]" + "z" * 490
    assert secret_mask.clip("short", 500) == "short"


# A slice on exception or tool text that is not a `clip` / `mask` call. What it matches and
# is not text: listed with the reason.
_CUT = re.compile(r"(exc\b|\{exc\}|exc\)|err\b|stderr|stdout)[^#\n]*(\[:\w+\]|\[-\w+:\])")
_NOT_TEXT = {
    "evaluation/plan/contract.py": "the first N validation errors of a list",
    "services/policy_engine_sync.py": "the first N entries of a list of errors",
    "optimization/bundles.py": "a template of code that runs inside the agent runtime",
    "core/secret_mask.py": "the docstring that describes the pattern",
}
# packaged into another process (the evaluation worker, the Lambda interceptor, runtime
# templates): they have no `app.core`, and their text is not this process's
_ELSEWHERE = ("templates/", "services/strands_eval/", "policy/interceptor/")


def test_exception_and_tool_text_is_only_cut_through_clip():
    app_dir = Path(secret_mask.__file__).resolve().parents[1]
    bare: list[str] = []
    for path in sorted(app_dir.rglob("*.py")):
        rel = str(path.relative_to(app_dir))
        if rel.startswith(_ELSEWHERE) or rel in _NOT_TEXT:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if (_CUT.search(line) and "logger." not in line
                    and not re.search(r"\b(clip|clip_tail|mask)\(", line)):
                bare.append(f"{rel}:{number}: {line.strip()[:90]}")
    assert bare == []


# The scan above finds text by the variable it is usually in. This one finds it by where
# it GOES: an assignment (plain, annotated, augmented, into a subscript), a keyword
# argument, a dict entry or an `append` whose target is named like failure text, and the
# `return` of a helper named like one that makes such text. The value may hold a slice to
# a length only on text that is masked already: on a `mask()` / `clip()` call itself, or
# on a name the function assigns from such a call and from nothing else. `mask(text[:n])`
# is a cut BEFORE the mask and is flagged like a bare one.
# It does not see a positional argument (it has no name to go by) or text that travels
# through a variable with an ordinary name first — a net with a finer mesh, not a proof.
_FAILURE_FIELD = re.compile(
    r"error|failure|reason|detail|message|stderr|stdout|tail|progress|warning|summary|output"
    r"|(^|_)log$", re.I)
_FAILURE_HELPER = re.compile(
    r"err|reason|failure|short|detail|message|clip|truncate|bounded", re.I)
_MASKING = {"mask", "masked", "clip", "clip_tail", "shorten"}
# (file, function, field) -> why the cut text is not failure text of this process
_NOT_FAILURE_TEXT = {
    ("evaluation/generated_prompt.py", "strip_generated_prompt", "tail"):
        "the rest of a prompt after a marker",
    ("evaluation/pipelines.py", "_clip", "return"):
        "what was said in a conversation, on its way into a dataset",
    ("evaluation/plan/prompts.py", "_clip", "return"): "the plan's own content, for a prompt",
    ("evaluation/references.py", "_bounded", "return"): "the first N of a list of references",
    ("optimization/providers/evidence.py", "truncate_text", "return"):
        "what was said in a conversation, as evidence for the optimizer",
    ("services/agentcore/runtime.py", "bounded_summary", "return"):
        "a tool's input or result in a conversation — the conversation's content, from "
        "the agent's side",
    ("services/observability.py", "transcript_preview", "output"):
        "an agent's answer, previewed",
    ("evaluation/plan/contract.py", "_short", "return"): "a field of the plan's own content",
    ("evaluation/plan/contract.py", "_seed_blocked", "reason"):
        "a field of the plan's own content",
    ("services/harness_convert.py", "graft_principal_carrier", "tail"):
        "the lines of a source file after a marker",
    ("services/opensearch_http.py", "chunk_text", "tail"):
        "the overlap between two chunks of a document (and the file is mirrored into the "
        "extractor Lambda)",
    ("services/policy_audit.py", "event_from_row", "reason"):
        "read back from `policy_decisions.reason`, a masked column: masked when it was "
        "written",
    ("services/skill_ingest.py", "_links_refused", "detail"):
        "the first N of a list of paths; each path is masked, then cut, by `_clip`",
}
# where the rule itself is written
_THE_RULE = "core/secret_mask.py"
# packaged into another process as well: the reviewed code-evaluator Lambda
_ELSEWHERE_TOO = (*_ELSEWHERE, "evaluation/plan/lambda_runtime/")


def _is_length(bound: ast.AST | None) -> bool:
    """A slice bound that is a length: anything but nothing or a small literal."""
    if bound is None:
        return False
    if isinstance(bound, ast.Constant):
        return isinstance(bound.value, int) and abs(bound.value) >= 64
    if isinstance(bound, ast.UnaryOp):
        return _is_length(bound.operand)
    return True


def _is_masking(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    called = node.func
    if isinstance(called, ast.Name):
        return called.id in _MASKING
    # `secret_mask.clip(...)`, not any object's `.clip()` / `.mask()` method
    return (isinstance(called, ast.Attribute) and called.attr in _MASKING
            and isinstance(called.value, ast.Name) and called.value.id == "secret_mask")


def _masked_names(function: ast.AST) -> set[str]:
    """Names the function assigns from a masking call — and from nothing else."""
    sources: dict[str, list[bool]] = {}
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign | ast.AugAssign | ast.NamedExpr):
            targets, value = [node.target], node.value
        elif isinstance(node, ast.For | ast.comprehension):
            targets, value = [node.target], None
        else:
            continue
        for target in targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name):
                    sources.setdefault(name.id, []).append(
                        isinstance(node, ast.Assign | ast.AnnAssign) and target is name
                        and value is not None and _is_masking(value))
    # every other way a name gets a value makes it not (only) masked text
    for node in ast.walk(function):
        bound: list[str | None] = []
        if isinstance(node, ast.arg):  # a parameter — of a nested function or lambda too
            bound = [node.arg]
        elif isinstance(node, ast.Global | ast.Nonlocal):
            bound = list(node.names)
        elif isinstance(node, ast.alias):
            bound = [(node.asname or node.name).split(".")[0]]
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
            bound = [node.name]
        elif isinstance(node, ast.MatchMapping):
            bound = [node.rest]
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            bound = [n.id for n in ast.walk(node.optional_vars) if isinstance(n, ast.Name)]
        for name in bound:
            if name:
                sources.setdefault(name, []).append(False)
    return {name for name, masked in sources.items() if all(masked)}


def _bare_cuts(value: ast.AST, masked_names: set[str], *, into_dicts: bool = True) -> bool:
    """Whether `value` holds a slice to a length on text that is not masked yet."""
    if isinstance(value, ast.Dict) and not into_dicts:
        return False  # its entries are judged one by one, by their keys
    if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Slice) and (
            _is_length(value.slice.lower) or _is_length(value.slice.upper)):
        cut = value.value
        if not (_is_masking(cut) or (isinstance(cut, ast.Name) and cut.id in masked_names)):
            return True
    return any(_bare_cuts(child, masked_names, into_dicts=into_dicts)
               for child in ast.iter_child_nodes(value))


def _field_of(target: ast.AST) -> str | None:
    if isinstance(target, ast.Attribute):
        return target.attr
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Subscript):
        key = target.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            return key.value
        return _field_of(target.value)  # `errors[field] = …`: named by its container
    return None


def _writes(node: ast.AST, function: str) -> list[tuple[str | None, ast.AST]]:
    """(the name of where a value goes, the value) for every write `node` makes."""
    if isinstance(node, ast.Assign):
        out: list[tuple[str | None, ast.AST]] = []
        for target in node.targets:
            if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                out += [(_field_of(t), v) for t, v in zip(target.elts, node.value.elts,
                                                          strict=False)]
            else:
                out.append((_field_of(target), node.value))
        return out
    if isinstance(node, ast.AnnAssign | ast.AugAssign) and node.value is not None:
        return [(_field_of(node.target), node.value)]
    if isinstance(node, ast.Call):
        out = [(k.arg, k.value) for k in node.keywords]
        called = node.func
        if isinstance(called, ast.Attribute) and called.attr in ("append", "extend", "add"):
            out += [(_field_of(called.value), arg) for arg in node.args]
        return out
    if isinstance(node, ast.Dict):
        return [(k.value if isinstance(k, ast.Constant) and isinstance(k.value, str) else None, v)
                for k, v in zip(node.keys, node.values, strict=False)]
    if isinstance(node, ast.Return) and node.value is not None and _FAILURE_HELPER.search(
            function):
        return [("return", node.value)]
    return []


def _cut_failure_text(tree: ast.AST) -> list[tuple[str, str, ast.AST]]:
    """(function, field, value) for every failure field given text that was cut bare."""
    found: list[tuple[str, str, ast.AST]] = []

    def visit(node: ast.AST, function: str, masked_names: set[str]) -> None:
        for child in ast.iter_child_nodes(node):
            inner, names = function, masked_names
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inner, names = child.name, _masked_names(child)
            for field, value in _writes(child, function):
                if field is None or not (field == "return" or _FAILURE_FIELD.search(field)):
                    continue
                if _bare_cuts(value, masked_names, into_dicts=field != "return"):
                    found.append((function, field, value))
            visit(child, inner, names)

    visit(tree, "<module>", set())
    return found


@pytest.mark.parametrize("source, flagged", [
    ("def f(exc):\n    row.error = str(exc)[:500]", True),
    ("def f(exc):\n    row.error = mask(str(exc)[:500])", True),  # cut, THEN masked
    ("def f(exc):\n    row.error = clip(str(exc)[:500], 300)", True),
    ("def f(exc):\n    row.error = mask(str(exc))[:500]", False),
    ("def f(exc):\n    row.error = clip(str(exc), 500)", False),
    ("def f(exc):\n    text = mask(str(exc))\n    row.error = text[:LIMIT - 1] + '…'", False),
    ("def f(exc):\n    text = mask(str(exc))\n    text = str(exc)\n    row.error = text[:500]",
     True),  # the name is not only ever the masked text
    ("def f(text):\n    row.error = text[:limit]", True),  # a lower-case bound
    ("def f(text):\n    row.error = text[:settings.limit]", True),
    ("def f(text):\n    row.error = text[: LIMIT - 1]", True),
    ("def f(text):\n    row.error: str = text[:500]", True),
    ("def f(text):\n    row.log += text[:500]", True),
    ("def f(text):\n    row.catalog = text[:500]", False),  # not a `log`
    ("def f(text):\n    row.error += text[:500]", True),
    ("def f(text):\n    errors[name] = text[:500]", True),
    ("def f(text):\n    errors.append(text[:500])", True),
    ("def f(text):\n    Row(error=text[:500])", True),
    ("def f(text):\n    return {'error': text[:500]}", True),
    ("def _err(exc):\n    text = str(exc)\n    return text if len(text) < 9 else text[:299]",
     True),
    ("def short_reason(exc):\n    return shorten(str(exc), 160)", False),
    ("def f(exc):\n    text = mask(str(exc))\n    with open(p) as text:\n"
     "        row.error = text[:500]", True),
    ("def f(exc):\n    global text\n    text = mask(str(exc))\n    row.error = text[:500]",
     True),
    ("def f(exc):\n    text = mask(str(exc))\n    g = lambda text: text\n"
     "    row.error = text[:500]", True),
    ("def f(exc):\n    row.error = other.clip(str(exc))[:500]", True),  # somebody's `.clip`
    ("def f(exc):\n    row.error = secret_mask.mask(str(exc))[:500]", False),
    ("def f(out):\n    job.log = out[:500]", True),
    ("def f(out):\n    job.summary = out[-500:]", True),
    ("def f(rows):\n    row.error = rows[:3]", False),  # the first few of a list
    ("def f(text):\n    row.title = text[:500]", False),
])
def test_the_cut_guard_tells_a_bare_cut_from_a_masked_one(source, flagged):
    assert bool(_cut_failure_text(ast.parse(source))) is flagged


def test_a_failure_field_is_never_given_text_that_was_cut_without_the_mask():
    app_dir = Path(secret_mask.__file__).resolve().parents[1]
    bare: list[str] = []
    excused: set[tuple[str, str, str]] = set()
    for path in sorted(app_dir.rglob("*.py")):
        rel = str(path.relative_to(app_dir))
        if rel.startswith(_ELSEWHERE_TOO) or rel == _THE_RULE:
            continue
        for function, field, value in _cut_failure_text(
                ast.parse(path.read_text(encoding="utf-8"))):
            if (rel, function, field) in _NOT_FAILURE_TEXT:
                excused.add((rel, function, field))
            else:
                bare.append(f"{rel}:{value.lineno}: {function}: {field} = "
                            f"{ast.unparse(value)[:80]}")
    assert bare == []
    assert excused == set(_NOT_FAILURE_TEXT)  # an excuse nothing needs any more goes


def test_empty_text_stays_empty():
    assert secret_mask.mask("") == ""


# ── the build tools' environment ─────────────────────────────────────────────────────


def test_only_what_a_build_needs_is_passed_through(monkeypatch):
    for name, value in {
        "LAUNCHPAD_AUTH_PASSWORD": "Adm1n-Passw0rd-xyz",
        "LAUNCHPAD_ENV_NAME": "t1",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "AWS_PROFILE": "admin",
        # ambient tool options would widen the index boundary
        "PIP_CONFIG_FILE": "/tmp/pip.conf",
        "PIP_FIND_LINKS": "https://elsewhere.invalid/",
        "UV_EXTRA_INDEX_URL": "https://elsewhere.invalid/simple",
        "UV_INDEX_URL": "https://ambient.invalid/simple",
        "UV_CACHE_DIR": "/data/.uv-cache",
        "HTTPS_PROXY": "http://proxy.internal:3128",
        "SSL_CERT_FILE": "/etc/ssl/ca.pem",
        "PYTHONPATH": "/somewhere",
    }.items():
        monkeypatch.setenv(name, value)
    env = build_env.build_env()
    index = get_settings().pip_index_url
    assert env["UV_CACHE_DIR"] == "/data/.uv-cache"
    assert env["HTTPS_PROXY"] == "http://proxy.internal:3128"
    assert env["SSL_CERT_FILE"] == "/etc/ssl/ca.pem"
    assert "PATH" in env
    # the index is the configured one, whatever the process inherited
    assert env["UV_INDEX_URL"] == env["UV_DEFAULT_INDEX"] == env["PIP_INDEX_URL"] == index
    allowed = set(build_env.PASSED_THROUGH) | {
        "UV_INDEX_URL", "UV_DEFAULT_INDEX", "PIP_INDEX_URL", "UV_INDEX", "PIP_EXTRA_INDEX_URL"}
    assert set(env) <= allowed
    assert not any(name.startswith(("LAUNCHPAD_", "AWS_")) for name in allowed)
