"""The permissions boundary of the roles this host makes.

The hub's own role (`infra/ec2/launchpad-cn-ec2.yaml`) may create a role, or write a policy
into one, only while the environment's boundary policy is attached to it as its permissions
boundary; IAM refuses anything else. The policy is the host state stack's
(`infra/ec2/launchpad-host-state.yaml`, `launchpad-role-boundary-<env>`): the ceiling of what
any role made here can do, whatever is written into it afterwards. So every `CreateRole` the
back end issues with the hub's credentials carries it — an Agent's execution role, a
workspace's execution / gateway / build roles, the policy interceptor's role, a code
evaluator's role.

The name is derived, the same way the template derives it, so there is no setting to get
wrong and nothing to hand a running host. A grant the boundary does not cover is silently
without effect: `tests/consistency/test_role_boundary.py` builds every policy written into
these roles and fails on a statement outside the boundary.

A cross-account workspace is the one exception. There the hub acts as the spoke account's
role (`infra/spoke/launchpad-workspace-role.yaml`), in an account that has no such policy:
what that role may create is the spoke account's to decide.
"""

from __future__ import annotations

from typing import Any

from app.core import naming

BOUNDARY_BASE = "launchpad-role-boundary"


def policy_name() -> str:
    return naming.resource_name(BOUNDARY_BASE)


def arn(workspace: Any) -> str | None:
    """The boundary a role created in `workspace` must carry; None where the hub acts as
    another account's role."""
    if getattr(workspace, "role_arn", None):
        return None
    return workspace.arn("iam", f"policy/{policy_name()}", region="")


def create_role_arguments(boundary: str | None) -> dict[str, str]:
    """The extra keyword of `iam.create_role` — absent, never empty, without a boundary."""
    return {"PermissionsBoundary": boundary} if boundary else {}
