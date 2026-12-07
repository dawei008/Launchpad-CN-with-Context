# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the LakeFormationAdmin custom-resource handler.

The behaviour under test is which principal a Delete deregisters. CloudFormation
replacement semantics make this subtle: when an Update changes the role ARN, the
new physical resource is created first and CloudFormation then sends a cleanup
Delete carrying the OLD PhysicalResourceId. Resolving the target from SSM at that
point yields the NEW arn, so the handler deregisters the role it just registered.
"""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

_HANDLER_PATH = Path(__file__).resolve().parents[2] / "lib" / "lambdas" / "lakeformation-admin" / "index.py"

# Every Lambda handler in this repo is named ``index.py``, so importing them by
# bare module name makes them collide in ``sys.modules["index"]``: whichever test
# module imports last wins, and ``@patch("index.<attr>")`` in the other one then
# targets the wrong module (AttributeError). Load this handler under a unique
# module name via an explicit spec so it never participates in that race — and
# never mutate ``sys.path``.
_MODULE_NAME = "lakeformation_admin_index_under_test"

ACCOUNT = "111122223333"
ROLE_A = f"arn:aws:iam::{ACCOUNT}:role/provisioner-a"
ROLE_B = f"arn:aws:iam::{ACCOUNT}:role/provisioner-b"
PARAM = "/coa/sources/federation-provisioner-role-arn"


@pytest.fixture
def index(monkeypatch):
    """Import the handler under a unique module name, with boto3 clients stubbed."""
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _HANDLER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # ``setitem``, not ``sys.modules[...] = mod`` followed by ``delitem``: delitem
    # removes the entry IMMEDIATELY and restores it at teardown, which is exactly
    # backwards — the module was absent while ``exec_module`` ran and was left
    # behind in ``sys.modules`` afterwards. ``setitem`` registers it now and
    # removes it at teardown, so the module is visible to its own execution (as
    # dataclasses/pickle/relative imports would require) and leaks nothing.
    monkeypatch.setitem(sys.modules, _MODULE_NAME, mod)
    spec.loader.exec_module(mod)

    monkeypatch.setattr(mod, "_ssm", MagicMock())
    monkeypatch.setattr(mod, "_lf", LakeSettings())
    monkeypatch.setattr(mod, "_sts", MagicMock())
    monkeypatch.setattr(mod, "_iam", Iam())
    monkeypatch.setattr(mod.time, "sleep", lambda seconds: None)
    mod._sts.get_caller_identity.return_value = {"Account": ACCOUNT}
    return mod


class LakeSettings:
    """The account's one data lake settings object: read whole, written whole."""

    def __init__(self) -> None:
        self.admins: list[str] = []
        self.other = {"TrustedResourceOwners": ["444455556666"]}
        self.puts: list[list[str]] = []
        self.put_error: Exception | None = None
        self.refuse_gone_principals: set[str] = set()  # a write naming one of these is refused
        self.after_put = []  # callables run after a write lands: another writer's turn

    def get_data_lake_settings(self):
        return {
            "DataLakeSettings": {
                "DataLakeAdmins": [{"DataLakePrincipalIdentifier": a} for a in self.admins],
                **self.other,
            }
        }

    def put_data_lake_settings(self, *, DataLakeSettings):
        written = [a["DataLakePrincipalIdentifier"] for a in DataLakeSettings["DataLakeAdmins"]]
        self.puts.append(written)
        if self.put_error is not None:
            raise self.put_error
        if self.refuse_gone_principals & set(written):
            raise ClientError(
                {"Error": {"Code": "InvalidInputException", "Message": "Invalid principal"}}, "PutDataLakeSettings"
            )
        assert {k: v for k, v in DataLakeSettings.items() if k != "DataLakeAdmins"} == self.other
        self.admins = written
        if self.after_put:
            self.after_put.pop(0)(self)


class Iam:
    """IAM as far as "does this role exist"."""

    def __init__(self) -> None:
        self.gone: set[str] = set()
        self.denied = False
        self.asked: list[str] = []

    def get_role(self, *, RoleName):
        self.asked.append(RoleName)
        if self.denied:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "GetRole")
        if RoleName in self.gone:
            raise ClientError({"Error": {"Code": "NoSuchEntity", "Message": "no such role"}}, "GetRole")
        return {"Role": {"RoleName": RoleName}}


def _ssm_returns(index, arn):
    index._ssm.get_parameter.return_value = {"Parameter": {"Value": arn}}


def _lf_admins(index, *arns):
    index._lf.admins = list(arns)


def _written_admins(index):
    """Return the principals from the last PutDataLakeSettings call."""
    assert index._lf.puts, "PutDataLakeSettings was never called"
    return index._lf.puts[-1]


def _event(request_type, *, physical_id=None):
    event = {
        "RequestType": request_type,
        "ResourceProperties": {"RoleArnSsmParameterName": PARAM, "RoleArn": ROLE_B},
    }
    if physical_id is not None:
        event["PhysicalResourceId"] = physical_id
    return event


class TestCreate:
    def test_appends_role_and_encodes_it_in_physical_id(self, index):
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, "arn:aws:iam::111122223333:role/existing")

        result = index.handler(_event("Create"))

        assert result["PhysicalResourceId"] == f"lf-admin-{ROLE_A}"
        assert ROLE_A in _written_admins(index)

    def test_preserves_existing_admins(self, index):
        existing = f"arn:aws:iam::{ACCOUNT}:role/existing"
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, existing)

        index.handler(_event("Create"))

        assert existing in _written_admins(index)

    def test_writes_nothing_when_already_admin(self, index):
        # The settings are one object every deployment of the account writes whole: no write, no race.
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, ROLE_A)

        index.handler(_event("Create"))

        assert index._lf.puts == []
        assert index._lf.admins == [ROLE_A]


class TestDeleteTargetsThePhysicalResource:
    """Delete must deregister its OWN principal, not the current SSM value."""

    def test_replacement_cleanup_removes_the_old_role_not_the_new_one(self, index):
        # An Update repointed the parameter from A to B and registered B. CFN now
        # sends the cleanup Delete for the OLD physical resource, lf-admin-A.
        _ssm_returns(index, ROLE_B)
        _lf_admins(index, ROLE_A, ROLE_B)

        index.handler(_event("Delete", physical_id=f"lf-admin-{ROLE_A}"))

        remaining = _written_admins(index)
        assert ROLE_B in remaining, "deregistered the newly-registered role"
        assert ROLE_A not in remaining, "left the stale role registered"

    def test_delete_does_not_read_ssm(self, index):
        _lf_admins(index, ROLE_A)

        index.handler(_event("Delete", physical_id=f"lf-admin-{ROLE_A}"))

        index._ssm.get_parameter.assert_not_called()

    def test_normal_teardown_removes_the_role(self, index):
        other = f"arn:aws:iam::{ACCOUNT}:role/other-admin"
        _lf_admins(index, ROLE_A, other)

        index.handler(_event("Delete", physical_id=f"lf-admin-{ROLE_A}"))

        remaining = _written_admins(index)
        assert ROLE_A not in remaining
        assert other in remaining, "clobbered an unrelated admin"


class TestDeleteEdgeCases:
    def test_no_op_when_physical_id_carries_no_arn(self, index):
        """A failed Create returns the bare "lf-admin" sentinel — nothing to remove."""
        index.handler(_event("Delete", physical_id="lf-admin"))

        assert index._lf.puts == []

    def test_no_op_when_physical_id_is_absent(self, index):
        index.handler(_event("Delete"))

        assert index._lf.puts == []

    def test_no_op_for_unrecognized_physical_id(self, index):
        index.handler(_event("Delete", physical_id="some-other-resource"))

        assert index._lf.puts == []

    def test_a_delete_that_cannot_remove_the_role_fails_so_the_stack_keeps_it_and_retries(self, index):
        # Passed over, the stack would go on to delete the role and leave the list naming a role that is gone.
        _lf_admins(index, ROLE_A)
        index._lf.put_error = RuntimeError("LF unavailable")

        with pytest.raises(RuntimeError, match="LF unavailable"):
            index.handler(_event("Delete", physical_id=f"lf-admin-{ROLE_A}"))

    def test_a_role_already_off_the_list_is_a_finished_delete(self, index):
        _lf_admins(index, ROLE_B)

        result = index.handler(_event("Delete", physical_id=f"lf-admin-{ROLE_A}"))

        assert result["PhysicalResourceId"] == f"lf-admin-{ROLE_A}"
        assert index._lf.puts == []

    def test_cross_account_arn_in_physical_id_is_refused(self, index):
        """The cross-account guard applies on the deregister path too."""
        foreign = "arn:aws:iam::999988887777:role/attacker"
        _lf_admins(index, foreign)

        index.handler(_event("Delete", physical_id=f"lf-admin-{foreign}"))

        assert index._lf.puts == []


class TestTargetValidation:
    def test_rejects_non_role_arn_from_ssm(self, index):
        _ssm_returns(index, f"arn:aws:iam::{ACCOUNT}:user/not-a-role")

        with pytest.raises(ValueError, match="not an IAM role ARN"):
            index.handler(_event("Create"))

    def test_rejects_cross_account_role(self, index):
        _ssm_returns(index, "arn:aws:iam::999988887777:role/foreign")

        with pytest.raises(ValueError, match="cross-account"):
            index.handler(_event("Create"))

    def test_create_failure_propagates(self, index):
        """A failed registration must fail the deployment, not silently pass."""
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, ROLE_B)
        index._lf.put_error = RuntimeError("boom")

        with pytest.raises(RuntimeError):
            index.handler(_event("Create"))


OTHERS = f"arn:aws:iam::{ACCOUNT}:role/someone-elses-admin"
# Named as CloudFormation names the federation provisioner function's role in a sources stack.
OURS_GONE = f"arn:aws:iam::{ACCOUNT}:role/coa-old-sources-FederationProvisionerFnS-1A2B3C4D5E6F"
OURS_LIVE = f"arn:aws:iam::{ACCOUNT}:role/coa-live-sources-FederationProvisionerFnS-6F5E4D3C2B1A"
OTHERS_GONE = f"arn:aws:iam::{ACCOUNT}:role/a-role-that-was-deleted"


def _role_name(arn):
    return arn.rsplit("/", 1)[1]


class TestAnotherWriterOverwrites:
    """Every writer reads the whole list, changes it and writes it whole: the later write wins."""

    def test_a_create_whose_entry_another_write_dropped_writes_it_again(self, index):
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, OTHERS)
        # Another deployment read the list before this write and writes its own version after it.
        index._lf.after_put.append(lambda lf: setattr(lf, "admins", [OTHERS, ROLE_B]))

        index.handler(_event("Create"))

        assert index._lf.admins == [OTHERS, ROLE_B, ROLE_A]
        assert len(index._lf.puts) == 2

    def test_a_delete_whose_entry_another_write_put_back_removes_it_again(self, index):
        _lf_admins(index, ROLE_A, OTHERS)
        index._lf.after_put.append(lambda lf: setattr(lf, "admins", [ROLE_A, OTHERS, ROLE_B]))

        index.handler(_event("Delete", physical_id=f"lf-admin-{ROLE_A}"))

        assert index._lf.admins == [OTHERS, ROLE_B]

    def test_the_read_back_waits_for_a_write_that_started_before_this_one(self, index, monkeypatch):
        slept = []
        monkeypatch.setattr(index.time, "sleep", slept.append)
        _ssm_returns(index, ROLE_A)

        index.handler(_event("Create"))

        assert slept and slept[0] >= 3

    def test_an_entry_overwritten_every_time_fails_after_a_bounded_number_of_tries(self, index):
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, OTHERS)
        index._lf.after_put.extend([lambda lf: setattr(lf, "admins", [OTHERS])] * 50)

        with pytest.raises(RuntimeError, match="overwritten"):
            index.handler(_event("Create"))

        assert len(index._lf.puts) == index._WRITE_TRIES


class TestEntriesOfProvisionerRolesThatAreGone:
    """An entry naming a deleted role stays on the list; the next deployment's write carries it."""

    def test_create_drops_a_gone_provisioner_role_in_the_same_write(self, index):
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, OTHERS, OURS_GONE, OURS_LIVE)
        index._iam.gone = {_role_name(OURS_GONE)}
        index._lf.refuse_gone_principals = {OURS_GONE}

        index.handler(_event("Create"))

        assert index._lf.admins == [OTHERS, OURS_LIVE, ROLE_A]
        assert len(index._lf.puts) == 1

    def test_delete_drops_a_gone_provisioner_role_in_the_same_write(self, index):
        _lf_admins(index, ROLE_A, OURS_GONE, OTHERS)
        index._iam.gone = {_role_name(OURS_GONE)}
        index._lf.refuse_gone_principals = {OURS_GONE}

        index.handler(_event("Delete", physical_id=f"lf-admin-{ROLE_A}"))

        assert index._lf.admins == [OTHERS]

    def test_a_gone_role_is_dropped_even_when_the_target_is_already_an_admin(self, index):
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, ROLE_A, OURS_GONE)
        index._iam.gone = {_role_name(OURS_GONE)}

        index.handler(_event("Create"))

        assert index._lf.admins == [ROLE_A]

    def test_only_roles_named_like_a_provisioner_are_looked_up_and_dropped(self, index):
        # Someone else's entry is theirs, gone or not: never asked about, never removed.
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, OTHERS, OTHERS_GONE, f"arn:aws:iam::{ACCOUNT}:user/a-person", OURS_LIVE)
        index._iam.gone = {_role_name(OTHERS_GONE), _role_name(OTHERS)}

        index.handler(_event("Create"))

        assert index._iam.asked == [_role_name(OURS_LIVE)]
        assert index._lf.admins[:4] == [OTHERS, OTHERS_GONE, f"arn:aws:iam::{ACCOUNT}:user/a-person", OURS_LIVE]

    def test_a_provisioner_role_that_exists_is_kept(self, index):
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, OURS_LIVE)

        index.handler(_event("Create"))

        assert index._lf.admins == [OURS_LIVE, ROLE_A]

    def test_a_lookup_that_fails_is_not_read_as_gone(self, index):
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, OURS_GONE)
        index._iam.gone = {_role_name(OURS_GONE)}
        index._iam.denied = True

        index.handler(_event("Create"))

        assert index._lf.admins == [OURS_GONE, ROLE_A]

    def test_a_provisioner_role_of_another_account_is_left_alone(self, index):
        foreign = OURS_GONE.replace(ACCOUNT, "999988887777")
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, foreign)
        index._iam.gone = {_role_name(foreign)}

        index.handler(_event("Create"))

        assert index._iam.asked == []
        assert index._lf.admins == [foreign, ROLE_A]

    def test_a_write_refused_for_an_entry_that_is_not_ours_says_which_entries_the_list_has(self, index):
        _ssm_returns(index, ROLE_A)
        _lf_admins(index, OTHERS_GONE)
        index._lf.refuse_gone_principals = {OTHERS_GONE}

        with pytest.raises(RuntimeError, match="a-role-that-was-deleted"):
            index.handler(_event("Create"))
