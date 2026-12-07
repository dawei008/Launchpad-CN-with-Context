"""platform/guard: the names no tool of this repository acts on, the operator's own list, and who reads them.

Hermetic: standard library and pytest. Run: python3 -m pytest platform/guard/tests -q
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[1]
REPO = GUARD.parents[1]

_spec = importlib.util.spec_from_file_location("frozen_guard", GUARD / "frozen_guard.py")
frozen_guard = importlib.util.module_from_spec(_spec)
sys.modules["frozen_guard"] = frozen_guard
_spec.loader.exec_module(frozen_guard)

FROZEN = frozen_guard.load(operator=None)   # the repository's list alone


def _list(tmp_path: Path, **changes) -> Path:
    data = json.loads(frozen_guard.DATA.read_text())
    for dotted, value in changes.items():
        section, key = dotted.split("__")
        if key == "":  # "hashed__": the whole section
            if value is None:
                del data[section]
            else:
                data[section] = value
        elif value is None:
            del data[section][key]
        else:
            data[section][key] = value
    path = tmp_path / "frozen-environments.json"
    path.write_text(json.dumps(data))
    return path


# ---- the list -------------------------------------------------------------------------


def test_the_shipped_list_names_a_default_deployment():
    assert FROZEN.coa_prefixes == {"coa"}
    assert FROZEN.launchpad_env_names == {"", "default"}
    assert "launchpad-base" in FROZEN.launchpad_stack_names
    assert FROZEN.launchpad_gateway_names == {"launchpad-gw"}
    assert FROZEN.launchpad_gateway_role_base == "launchpad-gateway-role"


def test_the_list_holds_names_only():
    """No account id, address or resource id: nothing the sensitive-value scan would flag."""
    text = re.sub(r"\b[0-9a-f]{64}\b", "<digest>", frozen_guard.DATA.read_text())  # digests are not values
    assert not re.search(r"\d{12}", text)
    assert not re.search(r"\d{1,3}(\.\d{1,3}){3}", text)
    # ...and no resource id in the clear: nothing shaped like a gateway id (name plus a 10-character suffix)
    for name in FROZEN.launchpad_gateway_names:
        assert not re.search(re.escape(name) + r"-[a-z0-9]{10}\b", text)


@pytest.mark.parametrize(
    "changes",
    [
        {"coa__prefixes": []},
        {"coa__prefixes": None},
        {"coa__prefixes": "coa"},
        {"coa__prefixes": [""]},
        {"coa__prefixes": [" coa"]},
        {"coa__prefixes": [7]},
        {"launchpad__env_names": []},
        {"launchpad__stack_names": None},
        {"launchpad__stack_names": [""]},
        {"launchpad__gateway_names": []},
        {"launchpad__gateway_role_base": ""},
        {"launchpad__gateway_role_base": None},
    ],
)
def test_a_list_that_cannot_be_trusted_is_an_error_never_an_empty_list(tmp_path, changes):
    with pytest.raises(ValueError, match="frozen-environments.json"):
        frozen_guard.load(_list(tmp_path, **changes), operator=None)


@pytest.mark.parametrize("content", ["", "{ not json", "[]", "null", '"coa"'])
def test_a_file_that_is_not_the_list_is_an_error(tmp_path, content):
    path = tmp_path / "frozen-environments.json"
    path.write_text(content)
    with pytest.raises(ValueError):
        frozen_guard.load(path)


def test_a_missing_list_is_an_error(tmp_path):
    with pytest.raises(OSError):
        frozen_guard.load(tmp_path / "frozen-environments.json")


def test_the_empty_launchpad_environment_name_is_a_name_of_the_list(tmp_path):
    assert "" in frozen_guard.load(_list(tmp_path, launchpad__env_names=["", "Default"])).launchpad_env_names
    assert frozen_guard.launchpad_env_frozen("", FROZEN)
    assert frozen_guard.launchpad_env_frozen("DEFAULT", FROZEN)
    assert not frozen_guard.launchpad_env_frozen("v3", FROZEN)


# ---- COA: the frozen prefix and its family --------------------------------------------


@pytest.mark.parametrize("prefix", ["coa", "COA", "Coa", "coa-v3", "coa-dev", "coa_dev", "coa-", "coa_", "COA-Demo"])
def test_the_live_prefix_and_its_family_are_frozen(prefix):
    assert frozen_guard.coa_prefix_frozen(prefix, FROZEN)


@pytest.mark.parametrize("prefix", ["coa3", "coax", "coa3-x", "acoa", "co", "a-coa", ""])
def test_a_prefix_that_only_looks_like_it_is_not(prefix):
    assert not frozen_guard.coa_prefix_frozen(prefix, FROZEN)


def test_the_new_environments_names_are_deployable_and_not_frozen():
    assert frozen_guard.COA_PREFIX.fullmatch("coa3") and frozen_guard.COA_ENV.fullmatch("v3")
    assert not frozen_guard.coa_prefix_frozen("coa3", FROZEN)
    assert not frozen_guard.coa_stack_frozen("coa3-v3-serve", FROZEN)
    assert not frozen_guard.coa_runtime_name_frozen("coa3_v3_mcp_svc_launchpad", FROZEN)
    assert not frozen_guard.coa_ssm_path_frozen("/coa3/config", FROZEN)


@pytest.mark.parametrize(
    ("value", "prefix_ok", "env_ok"),
    [
        ("coa3", True, True),
        ("v3", True, True),
        ("x", False, True),
        ("a" * 16, True, True),
        ("a" * 17, False, False),
        ("Coa3", False, False),
        ("2v", False, False),
        ("my-env", False, False),
        ("my_env", False, False),
        ("coa3\n", False, False),
        (" coa3", False, False),
        ("", False, False),
    ],
)
def test_a_deployable_name_is_a_lower_case_letter_then_lower_case_letters_and_digits(value, prefix_ok, env_ok):
    assert bool(frozen_guard.COA_PREFIX.fullmatch(value)) is prefix_ok
    assert bool(frozen_guard.COA_ENV.fullmatch(value)) is env_ok


def test_names_derived_from_the_live_prefix_are_frozen():
    for stack in ("coa-dev-api", "COA-dev-serve", "coa-builder", "coa-testdb", "coa-v9-network"):
        assert frozen_guard.coa_stack_frozen(stack, FROZEN), stack
        assert frozen_guard.stack_frozen(stack, FROZEN), stack
    for runtime in ("coa_dev_mcp_svc_launchpad", "coa_dev_context_manager", "COA_v9_x"):
        assert frozen_guard.coa_runtime_name_frozen(runtime, FROZEN), runtime
    for path in ("/coa", "/coa/config", "/COA/dev/network/vpc-id"):
        assert frozen_guard.coa_ssm_path_frozen(path, FROZEN), path
    assert not frozen_guard.coa_ssm_path_frozen("/coach/config", FROZEN)
    assert not frozen_guard.coa_stack_frozen("coastal-api", FROZEN)


# ---- Launchpad -------------------------------------------------------------------------


def test_the_unsuffixed_launchpad_stacks_are_frozen_and_a_named_environments_are_not():
    for stack in ("launchpad-base", "launchpad-memory", "launchpad-memory-domain", "launchpad-cn-ec2", "LAUNCHPAD-BASE"):
        assert frozen_guard.launchpad_stack_frozen(stack, FROZEN), stack
        assert frozen_guard.stack_frozen(stack, FROZEN), stack
    for stack in ("launchpad-base-v3", "launchpad-cn-ec2-v3", "launchpad"):
        assert not frozen_guard.stack_frozen(stack, FROZEN), stack


def test_the_live_gateway_is_frozen_by_name_and_by_the_shape_of_its_id():
    assert frozen_guard.launchpad_gateway_frozen("launchpad-gw", FROZEN)
    assert frozen_guard.launchpad_gateway_frozen("launchpad-gw-abcdefghij", FROZEN)  # a made-up 10-character suffix
    assert frozen_guard.launchpad_gateway_frozen("launchpad-gw-0123456789", FROZEN)
    for other in ("launchpad-gw-v3", "launchpad-gw-v3-abcdefghij", "launchpad-gw-abcdefghijk", "launchpad-gw-ABCDEFGH-1"):
        assert not frozen_guard.launchpad_gateway_frozen(other, FROZEN), other


def test_the_live_gateway_role_is_the_one_without_an_environment_suffix():
    assert frozen_guard.launchpad_gateway_role_frozen("launchpad-gateway-role-cn-northwest-1", FROZEN)
    assert frozen_guard.launchpad_gateway_role_frozen("launchpad-gateway-role-us-east-1", FROZEN)
    assert not frozen_guard.launchpad_gateway_role_frozen("launchpad-gateway-role-cn-northwest-1-v3", FROZEN)
    assert not frozen_guard.launchpad_gateway_role_frozen("launchpad-gateway-role", FROZEN)


# ---- one source: nobody else holds a list of its own ------------------------------------


def _tracked(*patterns: str) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(REPO), "ls-files", "--", *patterns], capture_output=True, text=True, check=True
    ).stdout
    return [line for line in out.splitlines() if line]


# ---- values kept as digests only ------------------------------------------------------

MADE_UP = "made-up-gw-abcdefghij"  # a made-up identifier; its digest is computed here, never a real value
MADE_UP_DIGEST = hashlib.sha256(MADE_UP.encode()).hexdigest()


def test_the_shipped_list_holds_no_digest():
    """A digest stands for one resource of one account: it belongs in the operator's list."""
    assert FROZEN.value_sha256 == frozenset() and "hashed" not in json.loads(frozen_guard.DATA.read_text())
    assert not frozen_guard.value_frozen("launchpad-gw", FROZEN)
    assert not frozen_guard.value_frozen(MADE_UP, FROZEN)


def test_a_value_is_recognised_by_its_digest_exactly_as_given(tmp_path):
    frozen = frozen_guard.load(_list(tmp_path, hashed__={"sha256": [MADE_UP_DIGEST]}), operator=None)
    assert frozen.value_sha256 == {MADE_UP_DIGEST}
    assert frozen_guard.value_frozen(MADE_UP, frozen)
    for other in (MADE_UP.upper(), MADE_UP + "\n", " " + MADE_UP, MADE_UP[:-1], ""):
        assert not frozen_guard.value_frozen(other, frozen), repr(other)
    # the name-and-shape rule is a separate one and is unchanged
    assert not frozen_guard.launchpad_gateway_frozen(MADE_UP, frozen)


def test_a_list_without_the_hashed_section_has_no_hashed_values():
    assert not frozen_guard.value_frozen(MADE_UP, FROZEN)
    assert frozen_guard.Frozen(frozenset(), frozenset(), frozenset(), frozenset(), "x").value_sha256 == frozenset()


@pytest.mark.parametrize(
    "changes",
    [
        {"hashed__": []},
        {"hashed__": "x"},
        {"hashed__": {}},
        {"hashed__": {"sha256": []}},
        {"hashed__": {"sha256": None}},
        {"hashed__": {"sha256": MADE_UP_DIGEST}},
        {"hashed__": {"sha256": [MADE_UP]}},                       # a value where a digest belongs
        {"hashed__": {"sha256": [MADE_UP_DIGEST.upper()]}},
        {"hashed__": {"sha256": [MADE_UP_DIGEST[:-1]]}},
        {"hashed__": {"sha256": [MADE_UP_DIGEST, 7]}},
    ],
)
def test_a_hashed_section_that_is_there_must_be_well_formed(tmp_path, changes):
    with pytest.raises(ValueError, match="frozen-environments.json"):
        frozen_guard.load(_list(tmp_path, **changes), operator=None)


# ---- the operator's own list ------------------------------------------------------------

EXAMPLE = GUARD / "frozen-environments.example.json"


def _operator(tmp_path: Path, data: object) -> Path:
    path = tmp_path / "operator.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


def test_the_operators_list_adds_to_the_repositorys(tmp_path):
    """Made-up names: an environment of the operator's account that the tools must leave alone."""
    frozen = frozen_guard.load(operator=_operator(tmp_path, {
        "//": ["a note"],
        "coa": {"prefixes": ["Acme"]},
        "launchpad": {"env_names": ["x9"], "stack_names": ["acme-console"], "gateway_names": ["acme-gw"]},
        "names": ["Acme-Lab-Gateway"],
        "substrings": ["old/branch"],
        "hashed": {"sha256": [MADE_UP_DIGEST]},
    }))
    assert frozen.coa_prefixes == {"coa", "acme"}
    assert frozen.launchpad_env_names == {"", "default", "x9"}
    assert frozen.launchpad_stack_names == FROZEN.launchpad_stack_names | {"acme-console"}
    assert frozen.launchpad_gateway_names == {"launchpad-gw", "acme-gw"}
    assert frozen.launchpad_gateway_role_base == FROZEN.launchpad_gateway_role_base
    assert frozen.names == {"acme-lab-gateway"} and frozen.substrings == {"old/branch"}
    assert frozen_guard.coa_prefix_frozen("acme", frozen) and frozen_guard.coa_stack_frozen("acme-v1-serve", frozen)
    assert frozen_guard.launchpad_env_frozen("x9", frozen) and not frozen_guard.launchpad_env_frozen("x9", FROZEN)
    assert frozen_guard.value_frozen(MADE_UP, frozen)
    assert frozen.operator_file == str(tmp_path / "operator.json") and FROZEN.operator_file is None


@pytest.mark.parametrize("data", [{}, {"//": "nothing of ours here"}, {"launchpad": {}}, {"coa": {}, "names": []}])
def test_every_section_of_the_operators_list_is_optional(tmp_path, data):
    frozen = frozen_guard.load(operator=_operator(tmp_path, data))
    assert (frozen.coa_prefixes, frozen.launchpad_env_names, frozen.names, frozen.value_sha256) == (
        FROZEN.coa_prefixes, FROZEN.launchpad_env_names, frozenset(), frozenset())


@pytest.mark.parametrize(
    "data",
    [
        "not json",
        "[]",
        {"launchapd": {"env_names": ["x9"]}},                 # a misspelt section must not read as "nothing to add"
        {"launchpad": {"env_name": ["x9"]}},
        {"launchpad": {"env_names": "x9"}},
        {"launchpad": {"env_names": [""]}},                   # the empty name is the repository's rule, not an addition
        {"launchpad": {"gateway_role_base": "acme-role"}},    # the shape of the role name is the product's
        {"coa": {"prefixes": [7]}},
        {"names": [" acme"]},
        {"substrings": [""]},
        {"hashed": {"sha256": [MADE_UP]}},
        {"hashed": {}},
    ],
)
def test_an_operators_list_that_cannot_be_trusted_is_an_error(tmp_path, data):
    with pytest.raises(ValueError, match="operator.json"):
        frozen_guard.load(operator=_operator(tmp_path, data))


def test_the_variable_names_the_operators_list_and_that_file_must_be_there(tmp_path, monkeypatch):
    path = _operator(tmp_path, {"launchpad": {"env_names": ["x9"]}})
    monkeypatch.setenv(frozen_guard.OPERATOR_VARIABLE, str(path))
    assert frozen_guard.operator_list() == path
    assert frozen_guard.launchpad_env_frozen("x9", frozen_guard.load())
    monkeypatch.setenv(frozen_guard.OPERATOR_VARIABLE, str(tmp_path / "typo.json"))
    with pytest.raises(OSError):                               # a mistyped path must not read as "nothing of mine"
        frozen_guard.load()


def test_without_the_variable_the_list_in_the_home_directory_is_read_when_it_is_there(tmp_path, monkeypatch):
    monkeypatch.delenv(frozen_guard.OPERATOR_VARIABLE, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert frozen_guard.operator_list() is None
    assert frozen_guard.load().launchpad_env_names == FROZEN.launchpad_env_names
    (tmp_path / ".lpcoa").mkdir()
    (tmp_path / ".lpcoa" / "frozen-environments.json").write_text(json.dumps({"launchpad": {"env_names": ["x9"]}}))
    assert frozen_guard.operator_list() == tmp_path / ".lpcoa" / "frozen-environments.json"
    assert frozen_guard.launchpad_env_frozen("x9", frozen_guard.load())


def test_the_shipped_example_is_an_operators_list_that_adds_nothing():
    frozen = frozen_guard.load(operator=EXAMPLE)
    assert frozen.operator_file == str(EXAMPLE)
    for field in ("coa_prefixes", "launchpad_env_names", "launchpad_stack_names", "launchpad_gateway_names",
                  "names", "substrings", "value_sha256"):
        assert getattr(frozen, field) == getattr(FROZEN, field), field


def test_the_repository_holds_its_own_list_and_an_empty_example_and_no_other():
    assert _tracked("*frozen-environments*") == [
        "platform/guard/frozen-environments.example.json", "platform/guard/frozen-environments.json"]


def test_the_readers_read_this_list():
    """Each reader names platform/guard."""
    readers = {
        "coa/scripts/lib/deploy_target.py": '"platform" / "guard"',
        "coa/infra/lib/utils/deployment-name.ts": '"platform",\n  "guard",\n  "frozen-environments.json"',
        "integration/deploy/lpcoa_preflight/guard.py": '"platform" / "guard" / "frozen_guard.py"',
        "integration/scripts/coa_wiring/guard.py": '"platform" / "guard"',
        "tools/check/scan-sensitive.py": '"platform", "guard"',
        "launchpad/scripts/tests/test_env_guard.py": '"platform" / "guard" / "frozen_guard.py"',
    }
    for relative, needle in readers.items():
        path = REPO / relative
        if not path.exists():
            pytest.skip(f"{relative} is not in this tree")
        assert needle in path.read_text(), relative
