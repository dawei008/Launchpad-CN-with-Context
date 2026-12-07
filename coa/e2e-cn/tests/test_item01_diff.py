"""Item 1: the two readings of a `cdk diff` log must agree (no deployment, no AWS)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.judge import parse_diff_log, second_deployment

SAME = "Stack {name}\nThere were no differences\n\n"
DIFF = "Stack {name}\nResources\n[~] AWS::Lambda::Function Fn Fn1234\n └─ [~] Code\n\n"


def _log(*sections: str, summary: int | None) -> str:
    tail = "" if summary is None else f"\n✨  Number of stacks with differences: {summary}\n"
    return "start: Building ...\n" + "".join(sections) + tail


def test_readings_agree():
    d = parse_diff_log(_log(SAME.format(name="a"), DIFF.format(name="b"), SAME.format(name="c"), summary=1))
    assert {k: d[k] for k in ("stacks", "changed", "reported")} == {
        "stacks": ["a", "b", "c"],
        "changed": ["b"],
        "reported": 1,
    }
    assert d["resources"] == {"b": [{"change": "~", "type": "AWS::Lambda::Function", "resource": "Fn Fn1234"}]}
    assert d["sections"] == {"b": []} and d["unread"] == {"b": []} and d["omitted"] == []


def test_no_summary_line_is_reported_as_missing():
    assert parse_diff_log(_log(SAME.format(name="a"), summary=None))["reported"] is None


def test_decorated_stack_line_is_still_a_stack():
    """Text after the stack name on its line does not hide the stack."""
    log = _log("Stack b (coa-dev-b)\nResources\n[~] AWS::S3::Bucket B\n\n", SAME.format(name="a"), summary=1)
    d = parse_diff_log(log)
    assert d["changed"] == ["b"] and d["reported"] == 1


def test_summary_that_disagrees_is_visible():
    """A changed stack whose section the reading does not recognise shows up as a mismatch."""
    log = _log(SAME.format(name="a"), "Changes in stack-b:\n[~] AWS::S3::Bucket B\n\n", summary=1)
    d = parse_diff_log(log)
    assert d["reported"] == 1 and d["changed"] == []  # the caller's check fails on 1 != 0


def _names(checks):
    return {name.split(":")[0].split(" covers")[0]: ok for name, ok, _detail in checks}


def test_second_deployment_checks():
    deployed = ["a", "b", "c"]
    good = parse_diff_log(_log(SAME.format(name="a"), SAME.format(name="b"), SAME.format(name="c"), summary=0))
    assert all(ok for _n, ok, _d in second_deployment(good, deployed, []))
    # the summary says more than was read as changed
    lying = dict(good, reported=1)
    assert [ok for _n, ok, _d in second_deployment(lying, deployed, [])] == [False, True, True]
    # the log is of another deployment: a deployed stack has no section
    assert [ok for _n, ok, _d in second_deployment(good, deployed + ["d"], [])] == [True, False, True]
    # a stack changed that nobody expected; then the same change, expected
    changed = parse_diff_log(_log(SAME.format(name="a"), DIFF.format(name="b"), SAME.format(name="c"), summary=1))
    assert [ok for _n, ok, _d in second_deployment(changed, deployed, [])] == [True, True, False]
    assert [ok for _n, ok, _d in second_deployment(changed, deployed, ["^b$"])] == [True, True, True]
    # a log without its summary line never passes the difference check
    assert second_deployment(dict(good, reported=None), deployed, [])[2][1] is False


# ── what differs inside a stack that is expected to differ ─────────────────────────────────────
# The seed rows of one stack differ at every synth (custom resources), and nothing else may.
SEEDS = (
    "Stack {name}\nResources\n"
    "[~] Custom::AWS SeedRole-platform-admin/Resource SeedRoleplatformadmin483D30A8\n"
    ' ├─ [~] Create\n │   └─ [~] .Fn::Join:\n │          [-]     "old"\n │          [+]     "new"\n'
    "[~] Custom::AWS SeedGroupMapping-Admin-platform-admin/Resource SeedGroupMappingAdminplatformadmin72E34F23\n"
    " └─ [~] Update\n\n"
)
ONLY_SEEDS = "^b$=^Seed(Role|GroupMapping)-[A-Za-z-]+/Resource Seed[A-Za-z0-9]+$"


def _difference(log: str, allowed: list[str]):
    _name, ok, detail = second_deployment(parse_diff_log(log), ["a", "b"], allowed)[2]
    return ok, detail["unexpected"]


def test_a_stack_may_differ_in_the_named_resources_only():
    log = _log(SAME.format(name="a"), SEEDS.format(name="b"), summary=1)
    assert _difference(log, [ONLY_SEEDS]) == (True, {})
    assert _difference(log, ["^b$"]) == (True, {})  # an entry without resources allows the whole stack
    assert _difference(log, []) == (False, {"b": "not named as a stack that may differ"})
    assert _difference(log, ["^a$=^Seed"]) == (False, {"b": "not named as a stack that may differ"})
    # one of the two is not covered
    ok, why = _difference(log, ["^b$=^SeedRole-[a-z-]+/Resource "])
    assert not ok and why == {
        "b": "not expected to differ: "
        "SeedGroupMapping-Admin-platform-admin/Resource SeedGroupMappingAdminplatformadmin72E34F23"
    }
    # two entries for the same stack add up
    assert _difference(log, ["^b$=^SeedRole-", "^b$=^SeedGroupMapping-"]) == (True, {})


def test_another_resource_in_that_stack_is_an_unexpected_difference():
    more = SEEDS.format(name="b").rstrip("\n") + "\n[~] AWS::IAM::Role Api/Role ApiRole1234\n └─ [~] Policies\n\n"
    ok, why = _difference(_log(SAME.format(name="a"), more, summary=1), [ONLY_SEEDS])
    assert not ok and why == {"b": "not expected to differ: Api/Role ApiRole1234"}


def test_a_difference_that_is_not_a_resource_line_is_unexpected():
    """IAM statements, parameters and outputs are listed under their own headings."""
    iam = "Stack {name}\nIAM Statement Changes\n┌───┬──────┐\n│ + │ role │\n└───┴──────┘\n" + SEEDS.split("\n", 1)[1]
    ok, why = _difference(_log(SAME.format(name="a"), iam.format(name="b"), summary=1), [ONLY_SEEDS])
    assert not ok and why == {"b": "differs under a heading whose lines were not read: IAM Statement Changes"}
    # a line under another heading is read with its heading, and is not a seed
    bare = "Stack b\nOutputs\n[~] Output Url: old to new\n\n"
    parsed = parse_diff_log(_log(SAME.format(name="a"), bare, summary=1))
    assert parsed["resources"]["b"] == [
        {"change": "~", "type": "Output", "resource": "Url: old to new", "section": "Outputs"}
    ]
    ok, why = _difference(_log(SAME.format(name="a"), bare, summary=1), [ONLY_SEEDS])
    assert not ok and why == {"b": "not expected to differ: Outputs: Output Url: old to new"}
    # and a changed stack in which no line can be read is not waved through
    ok, why = _difference(_log(SAME.format(name="a"), "Stack b\nOutputs\n\n", summary=1), [ONLY_SEEDS])
    assert not ok and why == {"b": "no line saying what differs was read in its section"}


# A stack whose resources never changed keeps the description it was created with: CloudFormation
# does not update a stack for its description alone, so the version in it differs after every
# upgrade.
DESCRIPTION = (
    "Stack {name}\nTemplate\n"
    "[~] Description Description: (SO0376) - Accelerator - {name}. Version v1.0.8 to "
    "(SO0376) - Accelerator - {name}. Version v1.0.9\n\n"
)
ONLY_THE_VERSION = (
    r"^b$=^Template: Description Description: \(SO0376\) - Accelerator - b\. Version v1\.0\.8 to "
    r"\(SO0376\) - Accelerator - b\. Version v1\.0\.9$"
)


def test_a_stack_may_differ_in_the_version_of_its_description_only():
    log = _log(SAME.format(name="a"), DESCRIPTION.format(name="b"), summary=1)
    assert _difference(log, [ONLY_THE_VERSION]) == (True, {})
    assert _difference(log, []) == (False, {"b": "not named as a stack that may differ"})
    # the allowance for seeds does not cover it, and the allowance for it does not cover a resource
    ok, why = _difference(log, [ONLY_SEEDS])
    assert not ok and why["b"].startswith("not expected to differ: Template: Description Description: (SO0376)")
    both = DESCRIPTION.format(name="b").rstrip("\n") + "\nResources\n[~] AWS::IAM::Role Api/Role ApiRole1234\n\n"
    ok, why = _difference(_log(SAME.format(name="a"), both, summary=1), [ONLY_THE_VERSION])
    assert not ok and why == {"b": "not expected to differ: Api/Role ApiRole1234"}
    # another description than the version step that was named
    other = DESCRIPTION.format(name="b").replace("v1.0.9", "v9.9.9")
    assert _difference(_log(SAME.format(name="a"), other, summary=1), [ONLY_THE_VERSION])[0] is False


def test_changes_cdk_left_out_are_read_with_the_stack_they_follow():
    log = _log(
        SAME.format(name="a"),
        "Omitted 3 changes because they are likely mangled non-ASCII characters. Use --strict to print them.\n\n",
        SEEDS.format(name="b"),
        summary=1,
    )
    d = parse_diff_log(log)
    assert d["omitted"] == [{"after stack": "a", "changes": 3}]
    assert d["changed"] == ["b"] and len(d["resources"]["b"]) == 2 and "a" not in d["resources"]
